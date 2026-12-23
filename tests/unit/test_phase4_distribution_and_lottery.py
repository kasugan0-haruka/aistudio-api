"""Phase 4 Batch 4A unit tests: distribution groups/tokens, custom scheduled lottery (ZERO auto 16:00 draw), fault-free billing, GE channel, and diagnostics."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client
from aistudio_api.api.routes_claim import sign_claim_cookie
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.config import settings
from aistudio_api.distribution import diagnostics, enforcer, ge_channel, lottery
from aistudio_api.distribution.store import distribution_store
from aistudio_api.domain.errors import EmptyOutputError, RequestError
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.config import (
    add_configured_api_key,
    delete_configured_api_key,
    get_configured_api_key_items,
    invalidate_config_cache,
    update_configured_api_key_name,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


@pytest.fixture
def mock_discovered_models(monkeypatch):
    rows = [
        [
            "models/gemini-3.7-flash",
            None,
            "001",
            "Gemini 3.7 Flash",
            "Fast model",
            1048576,
            65536,
            ["generateContent", "countTokens"],
        ],
        [
            "models/gemini-4-carbon",
            None,
            "001",
            "Gemini 4 Carbon",
            "Flagship model",
            1048576,
            65536,
            ["generateContent", "countTokens"],
        ],
    ]
    parsed = model_discovery._parse_raw_models([rows])
    monkeypatch.setattr(model_discovery, "_cached_models", parsed)
    monkeypatch.setattr(model_discovery, "_last_fetched_at", float("inf"))
    return parsed


@pytest.mark.asyncio
async def test_zero_automatic_lottery_pools_on_startup_and_scheduler_tick(
    tmp_path, monkeypatch
):
    """CRITICAL REDLINE: 初始状态下绝对不能自动创建下午四点（16:00）或任何默认抽奖奖池！"""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "web_password", "admin-pass")

    async with _client() as client:
        # 1. Cold start status check before DB even exists
        claim_res = await client.get(
            "/claim/status",
            headers={
                "X-Forwarded-Proto": "https",
                "Host": "pg.kasugano-haruka.com",
            },
        )
        assert claim_res.status_code == 200
        claim_data = claim_res.json()
        assert claim_data["pools"] == []
        assert claim_data["active_keys"] == []
        assert claim_data["primary_key"] is None
        assert claim_data["base_url"] == "https://pg.kasugano-haruka.com/v1"

        # 2. Admin pools list must also be 100% empty []
        admin_headers = {"Authorization": "Bearer admin-pass"}
        pools_res = await client.get("/api/distribution/pools", headers=admin_headers)
        assert pools_res.status_code == 200
        assert pools_res.json() == {"items": []}

        # 3. Force DB initialization (groups query) + multiple scheduler ticks across 16:00 BJT
        groups_res = await client.get("/api/distribution/groups", headers=admin_headers)
        assert groups_res.status_code == 200
        assert [g["id"] for g in groups_res.json()["items"]] == ["default"]

        for fake_ts in (1760006399.0, 1760006400.0, 1760006460.0, time.time() + 86400):
            drawn_ids = lottery.tick_lottery_scheduler(now_ts=fake_ts)
            assert drawn_ids == []

        # Run actual background loop briefly and cancel cleanly
        loop_task = asyncio.create_task(lottery_scheduler_loop_short())
        await loop_task

        assert (
            await client.get("/api/distribution/pools", headers=admin_headers)
        ).json() == {"items": []}
        assert (await client.get("/claim/status")).json()["pools"] == []


async def lottery_scheduler_loop_short() -> None:
    task = asyncio.create_task(lottery.lottery_scheduler_loop(interval=0.01))
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_legacy_daily_claim_verified_users_import_creates_no_pools(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "legacy_data"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    distribution_store.reset_cache()

    now = time.time()
    legacy_db = data_dir / "daily_claim.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE verified_users (
                discord_id TEXT PRIMARY KEY,
                username TEXT,
                display_name TEXT,
                verified_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO verified_users VALUES (?, ?, ?, ?, ?)",
            ("88881234", "haruka_user", "春日野穹", now - 60, now - 60),
        )
        conn.commit()

    migrated = distribution_store.get_verified_user("88881234", now_ts=now)
    assert migrated is not None
    assert migrated["username"] == "haruka_user"
    assert migrated["display_name"] == "春日野穹"
    # Migrated verified user automatically gets 1 permanent 0-quota fixed personal key
    personal_tok = distribution_store.ensure_user_personal_token(
        discord_id="88881234", now_ts=now
    )
    assert personal_tok["source"] == "user"
    assert personal_tok["key"].startswith("sk-kasu-")
    assert personal_tok["unlimited_quota"] is False
    assert personal_tok["quota_requests"] == 0
    assert personal_tok["expires_at"] is None
    # ZERO pools created during legacy import!
    assert lottery.list_pools() == []


@pytest.mark.asyncio
async def test_custom_multi_pool_scheduled_lottery_oauth_role_gating_and_timed_draw(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "lottery_data"
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setattr(settings, "web_password", "admin-secret")
    monkeypatch.setattr(settings, "discord_client_id", "dc_client_id")
    monkeypatch.setattr(settings, "discord_client_secret", "dc_client_secret")
    monkeypatch.setattr(
        settings,
        "discord_redirect_uri",
        "https://pg.kasugano-haruka.com/claim/callback",
    )
    monkeypatch.setattr(settings, "discord_guild_id", "guild_odysseia")
    monkeypatch.setattr(settings, "discord_verified_role_id", "role_verified")
    monkeypatch.setattr(settings, "proxy_url", None)

    admin_headers = {"Authorization": "Bearer admin-secret"}
    now = time.time()

    async with _client() as client:
        # 1. Verify /claim serves real Kasugano portal HTML (and is NOT hijacked by admin SPA index.html)
        portal_html = await client.get("/claim", headers={"Accept": "text/html"})
        assert portal_html.status_code == 200
        assert "Kasugano · 公益站" in portal_html.text

        # Path traversal on /claim/assets must be rejected with 404
        trav = await client.get("/claim/assets/../../api/app.py")
        assert trav.status_code == 404

        # 2. Discord OAuth login + callback flow saving roles
        login_res = await client.get("/claim/login")
        assert login_res.status_code == 302
        assert "discord.com/oauth2/authorize" in login_res.headers["location"]
        state_cookie = login_res.cookies.get("claim_state")
        assert state_cookie is not None
        raw_state = state_cookie.split(".", 1)[0]

        def _mock_discord_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/oauth2/token"):
                return httpx.Response(200, json={"access_token": "dc_tok_1"})
            if "/guilds/guild_odysseia/member" in req.url.path:
                return httpx.Response(
                    200,
                    json={
                        "nick": "普通坛友A",
                        "roles": ["role_verified"],
                        "user": {"id": "100001", "username": "player_a"},
                    },
                )
            return httpx.Response(404)

        orig_async_client = httpx.AsyncClient
        monkeypatch.setattr(
            "aistudio_api.api.routes_claim.httpx.AsyncClient",
            lambda **kw: (
                orig_async_client(**kw)
                if "transport" in kw
                else orig_async_client(
                    transport=httpx.MockTransport(_mock_discord_handler)
                )
            ),
        )
        cb_res = await client.get(
            "/claim/callback",
            params={"state": raw_state, "code": "oauth_code_abc"},
            headers={
                "Cookie": f"claim_state={state_cookie}",
                "CF-Connecting-IP": "2001:db8:0::a",
            },
        )
        assert cb_res.status_code == 302
        assert cb_res.headers["location"] == "/claim"
        player_a_cookie = cb_res.cookies.get("claim_session")
        assert player_a_cookie is not None
        with distribution_store.connect() as conn:
            assert conn is not None
            login = conn.execute(
                """SELECT u.last_ip, u.last_ip_at, r.* FROM verified_users u
                   JOIN user_ip_records r ON r.discord_id=u.discord_id AND r.ip=u.last_ip
                   WHERE u.discord_id='100001'"""
            ).fetchone()
            assert login["last_ip"] == "2001:db8::a"
            assert (
                login["last_ip_at"] == login["first_seen_at"] == login["last_seen_at"]
            )
            assert login["last_source"] == "oauth_callback" and login["hit_count"] == 1

        # Also seed two additional verified users (one VIP, one regular)
        distribution_store.upsert_verified_user(
            discord_id="100002",
            username="player_b",
            display_name="普通坛友B",
            roles=["role_verified"],
            now_ts=now,
        )
        distribution_store.upsert_verified_user(
            discord_id="100003",
            username="vip_c",
            display_name="核心赞助者C",
            roles=["role_verified", "role_vip"],
            now_ts=now,
        )
        player_b_cookie = sign_claim_cookie("claim_session", "100002", now)
        vip_c_cookie = sign_claim_cookie("claim_session", "100003", now)

        # 3. Admin creates two custom scheduled pools with explicit draw_at
        draw_ts = now + 300.0
        p1_res = await client.post(
            "/api/distribution/pools",
            headers=admin_headers,
            json={
                "title": "晚八点高阶体验池",
                "description": "定制分桶额度测试",
                "mode": "scheduled",
                "draw_at": draw_ts,
                "winner_count": 2,
                "allowed_models": ["gemini-4-carbon*", "gemini-3.7-flash*"],
                "reward_model_quotas": {"*carbon*": 5, "*": 50},
                "reward_key_ttl_hours": 12.0,
                "reward_rpm": 3,
                "reward_max_concurrency": 2,
            },
        )
        assert p1_res.status_code == 200
        pool_1 = p1_res.json()
        assert pool_1["status"] == "open"

        p2_res = await client.post(
            "/api/distribution/pools",
            headers=admin_headers,
            json={
                "title": "VIP 身份组限定池",
                "mode": "scheduled",
                "draw_at": draw_ts,
                "winner_count": 1,
                "allowed_role_ids": ["role_vip"],
                "allowed_models": ["*"],
                "reward_total_requests": 100,
                "reward_key_ttl_hours": 24.0,
            },
        )
        assert p2_res.status_code == 200
        pool_2 = p2_res.json()

        # 4. Player A checks /claim/status: immediately owns fixed personal key (even before any lottery win!), eligible for pool_1, NOT eligible for pool_2
        st_a = (
            await client.get(
                "/claim/status",
                headers={"Cookie": f"claim_session={player_a_cookie}"},
            )
        ).json()
        assert st_a["verified"] is True
        assert st_a["key_disabled"] is False
        player_a_fixed_key = st_a["primary_key"]
        assert isinstance(player_a_fixed_key, str) and player_a_fixed_key.startswith(
            "sk-kasu-"
        )
        pools_by_id = {p["id"]: p for p in st_a["pools"]}
        assert pools_by_id[pool_1["id"]]["eligible"] is True
        assert pools_by_id[pool_2["id"]]["eligible"] is False

        # Player A joins pool_1 (idempotently!) and is rejected (403) from pool_2
        join_a1 = await client.post(
            f"/claim/pools/{pool_1['id']}/join",
            headers={"Cookie": f"claim_session={player_a_cookie}"},
        )
        assert join_a1.status_code == 200
        assert join_a1.json()["entry"]["status"] == "registered"

        join_a1_dup = await client.post(
            f"/claim/pools/{pool_1['id']}/join",
            headers={"Cookie": f"claim_session={player_a_cookie}"},
        )
        assert join_a1_dup.status_code == 200
        assert join_a1_dup.json()["entry"]["status"] == "registered"

        join_a2_forbidden = await client.post(
            f"/claim/pools/{pool_2['id']}/join",
            headers={"Cookie": f"claim_session={player_a_cookie}"},
        )
        assert join_a2_forbidden.status_code == 403

        # Player B and VIP C also join pool_1 (3 signups for 2 winner slots), VIP C joins pool_2
        await client.post(
            f"/claim/pools/{pool_1['id']}/join",
            headers={"Cookie": f"claim_session={player_b_cookie}"},
        )
        await client.post(
            f"/claim/pools/{pool_1['id']}/join",
            headers={"Cookie": f"claim_session={vip_c_cookie}"},
        )
        join_c2 = await client.post(
            f"/claim/pools/{pool_2['id']}/join",
            headers={"Cookie": f"claim_session={vip_c_cookie}"},
        )
        assert join_c2.status_code == 200

        # 5. Advance clock past draw_ts -> automatic scheduled draw mints scoped keys!
        drawn = lottery.tick_lottery_scheduler(now_ts=draw_ts + 1.0)
        assert set(drawn) == {pool_1["id"], pool_2["id"]}

        detail_1 = (
            await client.get(
                f"/api/distribution/pools/{pool_1['id']}", headers=admin_headers
            )
        ).json()
        assert detail_1["status"] == "drawn"
        assert detail_1["signup_count"] == 3
        assert detail_1["won_count"] == 2
        assert len(detail_1["winners"]) == 2
        lost_entries = [e for e in detail_1["entries"] if e["status"] == "lost"]
        assert len(lost_entries) == 1
        assert lost_entries[0]["issued_key"] is None

        for winner in detail_1["winners"]:
            issued_key = winner["issued_key"]
            assert isinstance(issued_key, str) and issued_key.startswith("sk-kasu-")
            tok_meta = distribution_store.get_managed_token(
                issued_key, now_ts=draw_ts + 1.0
            )
            assert tok_meta is not None
            assert tok_meta["source"] == "user"
            assert tok_meta["expires_at"] is None
            assert tok_meta["unlimited_quota"] is False
            assert tok_meta["quota_requests"] == 0
            grants = distribution_store.list_active_grants_for_user(
                winner["discord_id"], now_ts=draw_ts + 1.0
            )
            p1_grant = next(g for g in grants if g["pool_id"] == pool_1["id"])
            assert p1_grant["allowed_models"] == [
                "gemini-4-carbon*",
                "gemini-3.7-flash*",
            ]
            assert p1_grant["model_quotas"] == {"*carbon*": 5, "*": 50}
            assert p1_grant["rpm_limit"] == 3
            assert p1_grant["max_concurrency"] == 2
            assert p1_grant["expires_at"] == pytest.approx(
                (draw_ts + 1.0) + 12.0 * 3600.0
            )

        # VIP C won pool_2 -> /claim/status shows permanent primary_key and active_grants
        st_c = (
            await client.get(
                "/claim/status",
                headers={"Cookie": f"claim_session={vip_c_cookie}"},
            )
        ).json()
        assert len(st_c["active_keys"]) == 1
        assert st_c["primary_key"] is not None
        assert st_c["primary_key"].startswith("sk-kasu-")
        assert len(st_c["active_keys"][0]["active_grants"]) >= 1

        # 6. Also test instant mode pool (winning NEVER changes Player A's fixed key!) + admin draw-now / delete
        p_inst = (
            await client.post(
                "/api/distribution/pools",
                headers=admin_headers,
                json={
                    "title": "即抽即开福利池",
                    "mode": "instant",
                    "draw_at": now + 600.0,
                    "winner_count": 1,
                    "win_probability": 1.0,
                    "reward_total_requests": 20,
                    "reward_key_ttl_hours": 6.0,
                },
            )
        ).json()
        inst_join = await client.post(
            f"/claim/pools/{p_inst['id']}/join",
            headers={"Cookie": f"claim_session={player_a_cookie}"},
        )
        assert inst_join.status_code == 200
        assert inst_join.json()["entry"]["status"] == "won"
        assert inst_join.json()["entry"]["issued_key"] == player_a_fixed_key
        assert inst_join.json()["status"]["primary_key"] == player_a_fixed_key
        inst_detail = (
            await client.get(
                f"/api/distribution/pools/{p_inst['id']}", headers=admin_headers
            )
        ).json()
        assert inst_detail["status"] == "drawn"

        p_manual = (
            await client.post(
                "/api/distribution/pools",
                headers=admin_headers,
                json={
                    "title": "手动提前开奖池",
                    "mode": "scheduled",
                    "draw_at": now + 3600.0,
                    "winner_count": 1,
                    "reward_total_requests": 10,
                    "reward_key_ttl_hours": 4.0,
                },
            )
        ).json()
        await client.post(
            f"/claim/pools/{p_manual['id']}/join",
            headers={"Cookie": f"claim_session={player_b_cookie}"},
        )
        drawn_now = await client.post(
            f"/api/distribution/pools/{p_manual['id']}/draw-now",
            headers=admin_headers,
        )
        assert drawn_now.status_code == 200
        assert drawn_now.json()["status"] == "drawn"
        assert drawn_now.json()["won_count"] == 1
        assert (
            await client.delete(
                f"/api/distribution/pools/{p_manual['id']}", headers=admin_headers
            )
        ).status_code == 200


@pytest.mark.asyncio
async def test_model_whitelist_pg_vs_ge_separation_and_model_list_filtering(
    tmp_path, monkeypatch, mock_discovered_models
):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "web_password", "admin-pass")
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.mock")

    # Mock GE /v1/models
    orig_async_client = httpx.AsyncClient

    def _mock_ge(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "gemini-2.5-pro", "object": "model"}]}
            )
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        "aistudio_api.distribution.ge_channel.httpx.AsyncClient",
        lambda **kw: (
            orig_async_client(**kw)
            if "transport" in kw
            else orig_async_client(transport=httpx.MockTransport(_mock_ge))
        ),
    )

    # Create a PG-only key ("gemini-3.7-flash*") and a GE+Flash key
    distribution_store.create_group(
        group_id="pg_flash_only",
        name="仅 Flash 分组",
        allowed_models=["gemini-3.7-flash*"],
    )
    pg_tok = distribution_store.create_managed_token(
        name="pg-flash-user",
        key="sk-kasu-pgflashonly0000000000001",
        group_id="pg_flash_only",
    )["key"]
    ge_tok = distribution_store.create_managed_token(
        name="ge-only-user",
        key="sk-kasu-geonlyuser00000000000002",
        allowed_models=["ge/*"],
    )["key"]

    async with _client() as client:
        # 1. PG-only key filtering on /v1/models: sees gemini-3.7-flash*, does NOT see gemini-4-carbon or ge/*
        res_models_pg = await client.get(
            "/v1/models", headers={"Authorization": f"Bearer {pg_tok}"}
        )
        assert res_models_pg.status_code == 200
        pg_ids = [m["id"] for m in res_models_pg.json()["data"]]
        assert any(mid.startswith("gemini-3.7-flash") for mid in pg_ids)
        assert not any("carbon" in mid for mid in pg_ids)
        assert not any(mid.startswith("ge/") for mid in pg_ids)

        # 2. GE-only key filtering on /v1/models & /v1beta/models
        res_models_ge = await client.get(
            "/v1/models", headers={"Authorization": f"Bearer {ge_tok}"}
        )
        assert res_models_ge.status_code == 200
        ge_ids = [m["id"] for m in res_models_ge.json()["data"]]
        assert ge_ids == ["ge/gemini-2.5-pro（不支持工具调用）"]

        res_v1beta_ge = await client.get(
            "/v1beta/models", headers={"x-goog-api-key": ge_tok}
        )
        assert res_v1beta_ge.status_code == 200
        assert res_v1beta_ge.json()["models"] == []

        # 3. Unauthorized model calls return 403 model_not_allowed without touching rotator!
        res_403_ge = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {pg_tok}"},
            json={
                "model": "ge/gemini-2.5-pro",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert res_403_ge.status_code == 403
        assert res_403_ge.json()["error"]["code"] == "model_not_allowed"

        res_403_carbon = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {pg_tok}"},
            json={
                "model": "gemini-4-carbon-抗截断:xhigh",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert res_403_carbon.status_code == 403
        assert res_403_carbon.json()["error"]["code"] == "model_not_allowed"

        # 4. Invalid key on /v1/models returns 401
        res_401 = await client.get(
            "/v1/models", headers={"Authorization": "Bearer sk-kasu-nonexistent"}
        )
        assert res_401.status_code == 401


@pytest.mark.asyncio
async def test_per_model_bucket_quotas_concurrency_rpm_and_fault_free_billing(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "data"))
    tok = distribution_store.create_managed_token(
        name="quota-tester",
        key="sk-kasu-quotatester0000000000001",
        allowed_models=["*"],
        model_quotas={"*carbon*": 1, "*": 2},
        max_concurrency=1,
        rpm_limit=5,
    )["key"]

    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)

    try:
        async with _client() as client:
            headers = {"Authorization": f"Bearer {tok}"}

            # 1. Fault-free billing: 502 EmptyOutputError and 500 RequestError deduct 0 quota!
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._do_generate_content",
                AsyncMock(side_effect=EmptyOutputError("no visible output")),
            )
            r_502 = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-4-carbon-抗截断:xhigh",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_502.status_code == 502

            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._do_generate_content",
                AsyncMock(side_effect=RequestError(500, "upstream 500")),
            )
            r_500 = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-4-carbon",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_500.status_code == 500

            snap = distribution_store.get_managed_token(tok)
            assert snap is not None
            assert snap["used_requests"] == 0
            assert snap["used_model_quotas"] == {}
            assert enforcer.active_concurrency_for_key(tok) == 0

            # 2. Valid HTTP 200 response deducts 1 from "*carbon*" bucket (most specific pattern!)
            from aistudio_api.api.response_models import (
                GeminiCandidateResponse,
                GeminiContentResponse,
                GeminiGenerateContentResponse,
                GeminiPartResponse,
            )

            valid_resp = GeminiGenerateContentResponse(
                candidates=[
                    GeminiCandidateResponse(
                        content=GeminiContentResponse(
                            role="model",
                            parts=[GeminiPartResponse(text="你好，世界！")],
                        ),
                        finishReason="STOP",
                        index=0,
                    )
                ]
            )
            gen_mock = AsyncMock(return_value=valid_resp)
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._do_generate_content", gen_mock
            )

            r_ok_carbon = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-4-carbon-抗截断:xhigh",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_ok_carbon.status_code == 200
            snap = distribution_store.get_managed_token(tok)
            assert snap is not None
            assert snap["used_requests"] == 1
            assert snap["used_model_quotas"] == {"*carbon*": 1}

            # 3. Next call to carbon is blocked pre-flight with 429 token_quota_exhausted (upstream NOT called!)
            gen_mock.reset_mock()
            r_exhausted_carbon = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-4-carbon",
                    "messages": [{"role": "user", "content": "again"}],
                },
            )
            assert r_exhausted_carbon.status_code == 429
            assert r_exhausted_carbon.json()["error"]["code"] == "token_quota_exhausted"
            assert not gen_mock.called

            # 4. Call to flash still succeeds using the "*" bucket, and enforces max_concurrency=1 while in flight!
            entered = asyncio.Event()
            release = asyncio.Event()

            async def _slow_gen(*_a, **_kw):
                entered.set()
                await release.wait()
                return valid_resp

            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._do_generate_content", _slow_gen
            )
            in_flight_task = asyncio.create_task(
                client.post(
                    "/v1/chat/completions",
                    headers=headers,
                    json={
                        "model": "gemini-3.7-flash",
                        "messages": [{"role": "user", "content": "first"}],
                    },
                )
            )
            await entered.wait()
            assert enforcer.active_concurrency_for_key(tok) == 1

            # Concurrent second call hits 429 token_rate_limited
            r_conc = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "second"}],
                },
            )
            assert r_conc.status_code == 429
            assert r_conc.json()["error"]["code"] == "token_rate_limited"

            release.set()
            r_first_done = await in_flight_task
            assert r_first_done.status_code == 200
            assert enforcer.active_concurrency_for_key(tok) == 0

            snap = distribution_store.get_managed_token(tok)
            assert snap is not None
            assert snap["used_requests"] == 2
            assert snap["used_model_quotas"] == {"*carbon*": 1, "*": 1}
    finally:
        app.dependency_overrides.pop(get_client, None)


def test_config_yaml_api_keys_preserves_allowed_models_across_crud(
    tmp_path, monkeypatch
):
    cfg_path = tmp_path / "prod_like_config.yaml"
    cfg_path.write_text(
        yaml.dump(
            {
                "api_keys": [
                    {
                        "name": "owner-local",
                        "key": "sk-owner-111",
                        "created_at": "2026-01-01 00:00:00",
                        "allowed_models": ["*"],
                    },
                    {
                        "name": "friend-flash",
                        "key": "sk-friend-222",
                        "created_at": "2026-01-02 00:00:00",
                        "allowed_models": ["gemini-3.7-flash*", "ge/*"],
                    },
                ]
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    invalidate_config_cache()

    items = get_configured_api_key_items()
    assert len(items) == 2
    assert items[1]["allowed_models"] == ["gemini-3.7-flash*", "ge/*"]

    # Add a third key, rename second key, then delete third key -> allowed_models on key 1 & 2 MUST survive!
    add_configured_api_key(name="temp-key", key="sk-temp-333")
    update_configured_api_key_name("sk-friend-222", "friend-flash-renamed")
    assert delete_configured_api_key("sk-temp-333") is True

    raw_after = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    by_key = {entry["key"]: entry for entry in raw_after["api_keys"]}
    assert by_key["sk-owner-111"]["allowed_models"] == ["*"]
    assert by_key["sk-friend-222"]["name"] == "friend-flash-renamed"
    assert by_key["sk-friend-222"]["allowed_models"] == [
        "gemini-3.7-flash*",
        "ge/*",
    ]


@pytest.mark.asyncio
async def test_ge_channel_forwarding_and_atomic_key_sync(tmp_path, monkeypatch):
    data_dir = tmp_path / "ge_data"
    cfg_path = tmp_path / "config.yaml"
    ge_cfg_path = tmp_path / "ge-config.json"

    cfg_path.write_text(
        yaml.dump(
            {
                "api_keys": [
                    {
                        "name": "owner-local",
                        "key": "sk-owner-ge",
                        "created_at": "2026-01-01 00:00:00",
                        "allowed_models": ["*"],
                    },
                    {
                        "name": "pg-only-friend",
                        "key": "sk-pg-only",
                        "created_at": "2026-01-01 00:00:00",
                        "allowed_models": ["gemini-3.7-flash*"],
                    },
                ]
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    ge_cfg_path.write_text(
        json.dumps(
            {
                "port": 8800,
                "keys": [
                    {
                        "name": "native-ge-key",
                        "key": "sk-native-unmanaged",
                        "enabled": True,
                        "quota_daily": 999,
                    },
                    {
                        "name": "stale-expired-pg-key",
                        "key": "sk-stale-old",
                        "enabled": True,
                        "managed_by": "pg",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("AISTUDIO_GE_CONFIG_PATH", str(ge_cfg_path))
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.local")
    invalidate_config_cache()

    # Add one active GE-enabled lottery token and one expired lottery token
    now = time.time()
    active_ge_tok = distribution_store.create_managed_token(
        name="lottery:GE池:alice",
        key="sk-kasu-gelotteryactive00000001",
        source="lottery",
        allowed_models=["ge/*"],
        quota_requests=3,
        expires_at=now + 3600,
    )["key"]
    distribution_store.create_managed_token(
        name="lottery:GE池:expired",
        key="sk-kasu-gelotteryexpired0000002",
        source="lottery",
        allowed_models=["ge/*"],
        expires_at=now - 10,
    )

    sync_res = ge_channel.sync_keys_to_ge()
    assert (
        sync_res["ok"] is True
        and sync_res["skipped"] is False
        and sync_res["synced"] == 2
        and sync_res["reason"] is None
    )

    synced_conf = json.loads(ge_cfg_path.read_text(encoding="utf-8"))
    synced_by_key = {k["key"]: k for k in synced_conf["keys"]}
    # Unmanaged GE key preserved intact
    assert synced_by_key["sk-native-unmanaged"]["quota_daily"] == 999
    assert "managed_by" not in synced_by_key["sk-native-unmanaged"]
    # Active GE-authorized keys synced
    assert synced_by_key["sk-owner-ge"]["managed_by"] == "pg"
    assert synced_by_key[active_ge_tok]["managed_by"] == "pg"
    # Stale PG key, expired key, and PG-only key excluded!
    assert "sk-stale-old" not in synced_by_key
    assert "sk-pg-only" not in synced_by_key
    assert "sk-kasu-gelotteryexpired0000002" not in synced_by_key

    # Forward non-streaming & streaming /v1/chat/completions to mock GE
    orig_async_client = httpx.AsyncClient
    forwarded_bodies: list[dict[str, object]] = []

    def _ge_transport(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        forwarded_bodies.append(body)
        if body.get("stream"):
            sse = (
                b'data: {"id":"1","choices":[{"delta":{"role":"assistant","content":"GE stream ok"}}],"usage":{"prompt_tokens":5,"completion_tokens":3,"total_tokens":8}}\n\n'
                b"data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                content=sse,
                headers={"Content-Type": "text/event-stream"},
            )
        if body.get("messages", [{}])[0].get("content") == "trigger_error":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "[upstream error] boom",
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "ge-1",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello from GE!"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 4,
                    "total_tokens": 8,
                },
            },
        )

    monkeypatch.setattr(
        "aistudio_api.distribution.ge_channel.httpx.AsyncClient",
        lambda **kw: (
            orig_async_client(**kw)
            if "transport" in kw
            else orig_async_client(transport=httpx.MockTransport(_ge_transport))
        ),
    )

    async with _client() as client:
        headers = {"Authorization": f"Bearer {active_ge_tok}"}
        # Non-streaming with Chinese suffix stripped before upstream GE
        r_sync = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ge/gemini-2.5-pro（不支持工具调用）",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_sync.status_code == 200
        assert forwarded_bodies[-1]["model"] == "gemini-2.5-pro"
        assert r_sync.json()["choices"][0]["message"]["content"] == "Hello from GE!"

        # Streaming
        r_stream = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ge/gemini-2.5-pro",
                "stream": True,
                "messages": [{"role": "user", "content": "stream hi"}],
            },
        )
        assert r_stream.status_code == 200
        assert "GE stream ok" in r_stream.text

        # Upstream error marker in content -> fault-free billing deducts 0!
        r_err = await client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "ge/gemini-2.5-pro",
                "messages": [{"role": "user", "content": "trigger_error"}],
            },
        )
        assert r_err.status_code == 200
        tok_after = distribution_store.get_managed_token(active_ge_tok)
        assert tok_after is not None
        assert tok_after["used_requests"] == 2


@pytest.mark.asyncio
async def test_diag_gateway_endpoints_failure_slots_and_analytics(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "diag_data"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.dump(
            {
                "api_keys": [
                    {
                        "name": "alice-tavern",
                        "key": "sk-alice-secret-key-99999",
                        "created_at": "2026-01-01 00:00:00",
                        "allowed_models": ["gemini-3.7-flash*"],
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setattr(settings, "web_password", "diag-admin-pass")
    monkeypatch.setattr(settings, "persist_stats", True)
    invalidate_config_cache()

    # Set up an account in rotator with network_avoid_until > now
    acc_store = AccountStore(accounts_dir=data_dir / "accounts")
    acc = acc_store.save_account(
        name="Pool Acc 1",
        email="pooluser1@gmail.com",
        storage_state={"cookies": [{"name": "SID", "value": "v"}]},
        tier="Ultra",
    )
    rotator = AccountRotator(acc_store)
    rotator.add_account(acc.id)
    st = rotator.get_account_stats(acc.id)
    assert st is not None
    st.network_avoid_until = time.time() + 45.0
    runtime_state.rotator = rotator

    # Record 6 failure slots for alice-tavern -> bounded to 5, secret redacted, preset markers detected
    for idx in range(6):
        diagnostics.record_failure_slot(
            failure_kind="empty_or_blocked" if idx % 2 == 0 else "http_error",
            caller="alice-tavern",
            protocol="openai",
            path="/v1/chat/completions",
            requested_model="gemini-3.7-flash-抗截断",
            resolved_model="gemini-3.7-flash",
            stream=True,
            duration_ms=1234.5,
            http_status=502,
            error_code="upstream_empty_or_blocked",
            error_message="无有效正文 sk-alice-secret-key-99999",
            account_id=acc.id,
            request_payload={
                "model": "gemini-3.7-flash-抗截断",
                "messages": [
                    {
                        "role": "user",
                        "content": f"测试双马尾标记 ⟦U: hello {idx} data:image/png;base64,AAAA",
                    }
                ],
            },
        )

    diagnostics.append_usage_record(
        channel="pg",
        model="gemini-3.7-flash",
        caller="alice-tavern",
        account_id=acc.id,
        protocol="openai",
        stream=True,
        status="ok",
        http_status=200,
        duration_ms=850.0,
        prompt_tokens=120,
        completion_tokens=80,
        total_tokens=200,
    )

    admin_headers = {"Authorization": "Bearer diag-admin-pass"}
    async with _client() as client:
        # 1. /rotation/accounts includes network_avoid_remaining
        rot_res = await client.get("/rotation/accounts", headers=admin_headers)
        assert rot_res.status_code == 200
        acc_info = rot_res.json()[acc.id]
        assert "network_avoid_remaining" in acc_info
        assert acc_info["network_avoid_remaining"] > 0

        # 2. /api/pool/activity & /pool/activity
        act_res = await client.get("/api/pool/activity?limit=50", headers=admin_headers)
        assert act_res.status_code == 200
        act_body = act_res.json()
        assert "active" in act_body and "totals" in act_body and "items" in act_body

        # 3. /api/pool/failure-slots bounded to 5 & sanitized
        slots_res = await client.get("/api/pool/failure-slots", headers=admin_headers)
        assert slots_res.status_code == 200
        slots_body = slots_res.json()
        assert slots_body["capacity"] == 5
        alice_group = next(
            g for g in slots_body["groups"] if g["caller"] == "alice-tavern"
        )
        assert len(alice_group["items"]) == 5
        assert "request_payload" not in alice_group["items"][0]

        slot_id = alice_group["items"][0]["slot_id"]
        detail_res = await client.get(
            f"/api/pool/failure-slots/{slot_id}", headers=admin_headers
        )
        assert detail_res.status_code == 200
        detail_json = json.dumps(detail_res.json(), ensure_ascii=False)
        assert "sk-alice-secret-key-99999" not in detail_json
        assert "<base64 omitted:" in detail_json
        assert (
            "双马尾"
            in detail_res.json()["inspection"]["message_topology"]["detected_markers"]
        )

        # 4. /api/distribution/analytics?days=7
        ana_res = await client.get(
            "/api/distribution/analytics?days=7", headers=admin_headers
        )
        assert ana_res.status_code == 200
        ana_body = ana_res.json()
        assert ana_body["totals"]["requests"] >= 1
        assert ana_body["by_channel"]["pg"]["requests"] >= 1

        # 5. Clear failure slots
        del_res = await client.delete(
            "/api/pool/failure-slots?caller=alice-tavern", headers=admin_headers
        )
        assert del_res.status_code == 200
        assert del_res.json()["cleared"] == 5

    # Also verify scripts/diag.py exists in repo and collect()+encode() works cleanly
    import importlib.util

    diag_script = Path(__file__).resolve().parents[2] / "scripts" / "diag.py"
    assert diag_script.is_file()
    spec = importlib.util.spec_from_file_location("diag_script", diag_script)
    assert spec is not None and spec.loader is not None
    diag_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(diag_mod)

    (tmp_path / ".env").write_text(
        "AISTUDIO_WEB_PASSWORD=diag-admin-pass\n", encoding="utf-8"
    )
    async with _client() as client:
        pre_fetched: dict[str, tuple[int | str, dict[str, object]]] = {}
        for p in (
            "/api/pool/activity?limit=500",
            "/rotation/accounts",
            "/api/pool/failure-slots",
        ):
            r = await client.get(p, headers=admin_headers)
            pre_fetched[p] = (r.status_code, r.json())

    def _fake_probe(port: int, path: str, password: str | None = None):
        if port == 8080 and password == "diag-admin-pass" and path in pre_fetched:
            return pre_fetched[path]
        if port == 8800 and path == "/health":
            return 200, {"ok": True}
        return "unavailable", {}

    diag_args = diag_mod.parse(["--limit", "10"])
    report, diag_secrets = diag_mod.collect(
        diag_args, root=tmp_path, fetch=_fake_probe, lines=[]
    )
    encoded_bytes = diag_mod.encode(report, diag_secrets)
    assert b"sk-alice-secret-key-99999" not in encoded_bytes
    assert b"diag-admin-pass" not in encoded_bytes
    parsed_diag = json.loads(encoded_bytes.decode("utf-8"))
    assert parsed_diag["GE"]["ok"] is True
    assert len(parsed_diag["accounts"]["rows"]) == 1


@pytest.mark.asyncio
async def test_streaming_fault_free_billing_rpm_limit_and_group_daily_limit(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "stream_quota_data"))

    # Group with daily_request_limit = 2, token with rpm_limit = 2
    distribution_store.create_group(
        group_id="daily_capped_grp",
        name="每日限额分组",
        allowed_models=["*"],
        daily_request_limit=2,
    )
    tok = distribution_store.create_managed_token(
        name="stream-billing-user",
        key="sk-kasu-streambilling0000000001",
        group_id="daily_capped_grp",
        quota_requests=5,
        rpm_limit=2,
    )["key"]

    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)

    def _fake_stream_resp(frames: list[str]):
        async def _gen():
            for f in frames:
                yield f

        resp = MagicMock()
        resp.body_iterator = _gen()
        return resp

    try:
        async with _client() as client:
            headers = {"Authorization": f"Bearer {tok}"}

            # 1. Streaming empty/error frame deducts 0 quota!
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._build_gemini_streaming_response",
                lambda **_kw: _fake_stream_resp(
                    [
                        'data: {"error":{"code":502,"message":"empty","status":"UNAVAILABLE","type":"upstream_empty_or_blocked"}}\n\n'
                    ]
                ),
            )
            enforcer.reset_enforcer_state()
            r_fail_sse = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-3.7-flash",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_fail_sse.status_code == 502
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 0

            # 2. Two valid streaming responses succeed -> consume 2 RPM & 2 group daily requests
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._build_gemini_streaming_response",
                lambda **_kw: _fake_stream_resp(
                    [
                        'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Hello SSE"}]},"index":0}]}\n\n',
                        'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP","index":0}],"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2,"totalTokenCount":5}}\n\n',
                    ]
                ),
            )
            enforcer.reset_enforcer_state()
            for _ in range(2):
                r_ok_sse = await client.post(
                    "/v1/chat/completions",
                    headers=headers,
                    json={
                        "model": "gemini-3.7-flash",
                        "stream": True,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r_ok_sse.status_code == 200
                assert "Hello SSE" in r_ok_sse.text

            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 2

            # 3. Third request hits group daily_request_limit (429 token_quota_exhausted)
            r_grp_cap = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-3.7-flash",
                    "stream": True,
                    "messages": [{"role": "user", "content": "third"}],
                },
            )
            assert r_grp_cap.status_code == 429
            assert r_grp_cap.json()["error"]["code"] == "token_quota_exhausted"

            # Raise group daily limit to 10 -> now hits rolling 60s rpm_limit=2 (429 token_rate_limited + Retry-After)
            distribution_store.update_group(
                "daily_capped_grp", {"daily_request_limit": 10}
            )
            r_rpm_cap = await client.post(
                "/v1/chat/completions",
                headers=headers,
                json={
                    "model": "gemini-3.7-flash",
                    "stream": True,
                    "messages": [{"role": "user", "content": "rpm-blocked"}],
                },
            )
            assert r_rpm_cap.status_code == 429
            assert r_rpm_cap.json()["error"]["code"] == "token_rate_limited"
            assert "retry-after" in r_rpm_cap.headers
    finally:
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_admin_distribution_crud_and_portal_static_serving(
    tmp_path, monkeypatch, mock_discovered_models
):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "admin_crud_data"))
    monkeypatch.setattr(settings, "web_password", "crud-admin-pass")
    admin_headers = {"Authorization": "Bearer crud-admin-pass"}

    # Temp portal dir for static rain.js & assets test
    portal_dir = tmp_path / "portal"
    (portal_dir / "assets").mkdir(parents=True)
    (portal_dir / "index.html").write_text(
        "<html>Portal Ready</html>", encoding="utf-8"
    )
    (portal_dir / "rain.js").write_text("console.log('rain');", encoding="utf-8")
    (portal_dir / "assets" / "app.css").write_text("body{margin:0}", encoding="utf-8")
    monkeypatch.setattr("aistudio_api.api.routes_claim._PORTAL_DIR", portal_dir)

    async with _client() as client:
        # Static portal routes
        r_idx = await client.get("/claim")
        assert r_idx.status_code == 200 and "Portal Ready" in r_idx.text
        r_rain = await client.get("/claim/rain.js")
        assert r_rain.status_code == 200
        assert "max-age=86400" in r_rain.headers["cache-control"]
        r_css = await client.get("/claim/assets/app.css")
        assert r_css.status_code == 200 and "margin:0" in r_css.text

        # Groups CRUD
        g_create = await client.post(
            "/api/distribution/groups",
            headers=admin_headers,
            json={
                "id": "vip_tier",
                "name": "VIP 组",
                "allowed_models": ["gemini-4-carbon*"],
                "rpm_limit": 10,
            },
        )
        assert g_create.status_code == 200
        g_upd = await client.put(
            "/api/distribution/groups/vip_tier",
            headers=admin_headers,
            json={"rpm_limit": 20},
        )
        assert g_upd.status_code == 200 and g_upd.json()["rpm_limit"] == 20

        # Cannot delete default group
        g_del_def = await client.delete(
            "/api/distribution/groups/default", headers=admin_headers
        )
        assert g_del_def.status_code == 400

        # Unified Tokens CRUD + Available Models
        t_create = await client.post(
            "/api/distribution/tokens",
            headers=admin_headers,
            json={
                "name": "vip-token-1",
                "group_id": "vip_tier",
                "quota_requests": 100,
                "ttl_hours": 48.0,
            },
        )
        assert t_create.status_code == 200
        t_key = t_create.json()["key"]

        t_list = await client.get("/api/distribution/tokens", headers=admin_headers)
        assert any(item["key"] == t_key for item in t_list.json()["items"])

        t_upd = await client.put(
            f"/api/distribution/tokens/{t_key}",
            headers=admin_headers,
            json={"quota_requests": 250, "enabled": False},
        )
        assert t_upd.status_code == 200 and t_upd.json()["enabled"] is False

        # Disabled token rejected with 401
        r_disabled = await client.get(
            "/v1/models", headers={"Authorization": f"Bearer {t_key}"}
        )
        assert r_disabled.status_code == 401

        avail = await client.get(
            "/api/distribution/available-models", headers=admin_headers
        )
        assert avail.status_code == 200
        assert len(avail.json()["pg_models"]) >= 2

        assert (
            await client.delete(
                f"/api/distribution/tokens/{t_key}", headers=admin_headers
            )
        ).status_code == 200
        assert (
            await client.delete(
                "/api/distribution/groups/vip_tier", headers=admin_headers
            )
        ).status_code == 200


@pytest.mark.asyncio
async def test_batch4b_real_portal_bundle_assets_mime_types_and_no_1600_hardcode():
    """Verify real bundled `/claim` portal HTML, nested font/4K/WebP/JS assets, MIME headers, and security."""
    async with _client() as client:
        html_res = await client.get("/claim", headers={"Accept": "text/html"})
        assert html_res.status_code == 200
        assert "text/html" in html_res.headers["content-type"]
        assert "no-store" in html_res.headers["cache-control"]
        body = html_res.text

        # Required rewritten `/claim/*` asset references & latest 14:11 visual elements
        assert "Kasugano · 公益站" in body
        assert "/claim/assets/fonts/marcellus.woff2" in body
        assert "/claim/assets/hero-4k.jpg" in body
        assert "/claim/rain.js" in body
        assert 'class="wordmark"' in body
        assert 'id="pool-list"' in body
        assert "/claim/status" in body
        assert "/claim/login" in body

        # Strictly ZERO debug mock leftovers or hardcoded 16:00 / 16:01 auto-draw text
        assert ".demo" not in body
        assert "sk-kasu-7Qe2b9Xr4LmN8pT1vZ3f9a" not in body
        assert "nextBeijing" not in body
        assert "16:00" not in body
        assert "16:01" not in body

        # Verify all static portal assets return 200, accurate MIME types, and public cache headers
        expected_assets = [
            ("/claim/rain.js", "application/javascript", 10_000),
            ("/claim/assets/hero-4k.jpg", "image/jpeg", 500_000),
            ("/claim/assets/rain-drops.webp", "image/webp", 20_000),
            ("/claim/assets/rain-shaft.webp", "image/webp", 5_000),
            ("/claim/assets/fonts/marcellus.woff2", "font/woff2", 500),
        ]
        for url, expected_mime, min_bytes in expected_assets:
            res = await client.get(url)
            assert res.status_code == 200, f"{url} returned {res.status_code}"
            assert expected_mime in res.headers["content-type"], (
                f"{url} unexpected content-type {res.headers['content-type']}"
            )
            assert res.headers.get("cache-control") == "public, max-age=86400"
            assert len(res.content) >= min_bytes

        # Path traversal attempts must be blocked (403 or 404)
        for bad_url in (
            "/claim/assets/../../config.yaml",
            "/claim/assets/..%2F..%2Fconfig.yaml",
            "/claim/assets/..\\..\\config.yaml",
            "/claim/assets/../../../pyproject.toml",
        ):
            bad_res = await client.get(bad_url)
            assert bad_res.status_code in (403, 404)


@pytest.mark.asyncio
async def test_batch4b_admin_spa_routes_and_built_chunks_coexist_with_portal():
    """Verify unified 5+1 SPA navigation and built chunks coexist with `static/portal/`."""
    static_root = (
        Path(__file__).resolve().parents[2] / "src" / "aistudio_api" / "static"
    )
    assets_dir = static_root / "assets"
    assert (static_root / "index.html").is_file()
    assert (static_root / "portal" / "index.html").is_file()
    assert any(assets_dir.glob("IssuanceHubView-*.js"))
    assert any(assets_dir.glob("PlayersView-*.js"))
    assert any(assets_dir.glob("ChannelsView-*.js"))
    assert any(assets_dir.glob("CallsView-*.js"))

    async with _client() as client:
        for spa_path in (
            "/issuance",
            "/players",
            "/channels",
            "/calls",
            "/lottery",
            "/distribution",
        ):
            res = await client.get(spa_path, headers={"Accept": "text/html"})
            assert res.status_code == 200
            assert "Kasugano · 公益站" not in res.text
            assert "/assets/" in res.text


# ─── Batch 4C Pre-Launch Red-Team Regression Tests (All 6 P1s + 4 P2s) ───


def test_batch4c_p1_1_and_p1_6_frontend_number_step_and_portal_expired_note():
    """[P1-1], [P1-6], [P2-4]: Verify consolidated Vue sources, built SPA chunks, and portal HTML contain fixes."""
    repo_root = Path(__file__).resolve().parents[2]
    issuance_vue = (repo_root / "web/src/views/IssuanceHubView.vue").read_text(
        encoding="utf-8"
    )
    players_vue = (repo_root / "web/src/views/PlayersView.vue").read_text(
        encoding="utf-8"
    )
    assert 'step="0.5"' not in issuance_vue
    assert 'step="0.5"' not in players_vue
    assert 'min="0"' in issuance_vue and 'step="any"' in issuance_vue
    assert 'min="0.0001"' in issuance_vue
    assert "isPoolModeLocked" in issuance_vue

    assets_dir = repo_root / "src/aistudio_api/static/assets"
    issuance_chunks = list(assets_dir.glob("IssuanceHubView-*.js"))
    players_chunks = list(assets_dir.glob("PlayersView-*.js"))
    assert issuance_chunks and players_chunks
    for chunk_file in issuance_chunks:
        chunk_js = chunk_file.read_text(encoding="utf-8")
        assert 'step:"0.5"' not in chunk_js
        assert 'min:"0",step:"any"' in chunk_js

    portal_html = (repo_root / "src/aistudio_api/static/portal/index.html").read_text(
        encoding="utf-8"
    )
    assert "issued_key_active" in portal_html
    assert "本轮限时奖励已到期" in portal_html


@pytest.mark.asyncio
async def test_batch4c_p1_2_and_p2_3_mid_stream_failures_deduct_zero_quota_and_safe_error_code(
    tmp_path, monkeypatch
):
    """[P1-2] & [P2-3]: Mid-stream errors, missing terminal frames, and string error codes deduct 0 quota."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "p1_2_data"))
    tok = distribution_store.create_managed_token(
        name="midstream-user",
        key="sk-kasu-midstreamuser0000000001",
        allowed_models=["*"],
        quota_requests=10,
        max_concurrency=1,
    )["key"]

    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)

    def _mock_sse_resp(frames: list[str | Exception]):
        from aistudio_api.api.sse import RequestStreamingResponse

        async def _gen():
            for item in frames:
                if isinstance(item, Exception):
                    raise item
                yield item

        return RequestStreamingResponse(_gen(), media_type="text/event-stream")

    try:
        async with _client() as client:
            oai_headers = {"Authorization": f"Bearer {tok}"}
            gem_headers = {"x-goog-api-key": tok}

            # 1. OpenAI stream: visible text emitted, THEN string-coded error frame ("rate_limit_exceeded") -> 0 quota & no ValueError!
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._build_gemini_streaming_response",
                lambda **_kw: _mock_sse_resp(
                    [
                        'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Partial hello"}]},"index":0}]}\n\n',
                        'data: {"error":{"code":"rate_limit_exceeded","status":"RESOURCE_EXHAUSTED","message":"mid-stream quota hit"}}\n\n',
                    ]
                ),
            )
            r_mid_err = await client.post(
                "/v1/chat/completions",
                headers=oai_headers,
                json={
                    "model": "gemini-3.7-flash",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_mid_err.status_code == 200
            assert "Partial hello" in r_mid_err.text
            assert "rate_limit_exceeded" in r_mid_err.text
            assert "invalid literal for int()" not in r_mid_err.text
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 0
            assert enforcer.active_concurrency_for_key(tok) == 0

            # 2. OpenAI stream (-抗截断 / -假流式): visible text emitted, THEN stream ends WITHOUT terminal finishReason -> 0 quota!
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._build_gemini_streaming_response",
                lambda **_kw: _mock_sse_resp(
                    [
                        'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Truncated reply"}]},"index":0}]}\n\n',
                    ]
                ),
            )
            r_no_term = await client.post(
                "/v1/chat/completions",
                headers=oai_headers,
                json={
                    "model": "gemini-3.7-flash-假流式",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_no_term.status_code == 200
            assert "Truncated reply" in r_no_term.text
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 0

            # 3. Gemini native :streamGenerateContent: visible text emitted, THEN SSE error frame -> 0 quota!
            monkeypatch.setattr(
                "aistudio_api.api.routes_gemini.handle_gemini_generate_content",
                AsyncMock(
                    return_value=_mock_sse_resp(
                        [
                            'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Gemini partial"}]},"index":0}]}\n\n',
                            'data: {"error":{"code":502,"message":"Connection reset","status":"UNAVAILABLE"}}\n\n',
                        ]
                    )
                ),
            )
            r_gem_drop = await client.post(
                "/v1beta/models/gemini-3.7-flash:streamGenerateContent?alt=sse",
                headers=gem_headers,
                json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            assert r_gem_drop.status_code == 200
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 0
            assert enforcer.active_concurrency_for_key(tok) == 0

            # 4. Gemini native :streamGenerateContent with visible text + terminal finishReason -> deducts 1 quota!
            monkeypatch.setattr(
                "aistudio_api.api.routes_gemini.handle_gemini_generate_content",
                AsyncMock(
                    return_value=_mock_sse_resp(
                        [
                            'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Gemini complete"}]},"index":0}]}\n\n',
                            'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP","index":0}]}\n\n',
                        ]
                    )
                ),
            )
            r_gem_ok = await client.post(
                "/v1beta/models/gemini-3.7-flash:streamGenerateContent?alt=sse",
                headers=gem_headers,
                json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            assert r_gem_ok.status_code == 200
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 1
    finally:
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_batch4c_p1_3_cancelled_error_and_unstarted_streaming_response_release_concurrency(
    tmp_path, monkeypatch
):
    """[P1-3]: max_concurrency=1 never deadlocks on CancelledError, mid-stream abort, or unstarted StreamingResponse."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "p1_3_data"))
    tok = distribution_store.create_managed_token(
        name="conc-lock-tester",
        key="sk-kasu-conclocktester00000001",
        allowed_models=["*"],
        quota_requests=10,
        max_concurrency=1,
    )["key"]

    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)

    try:
        # 1. Pre-stream CancelledError inside route handler must release concurrency slot
        from starlette.requests import ClientDisconnect

        monkeypatch.setattr(
            "aistudio_api.api.routes_openai._resolve_pg_generation_client",
            AsyncMock(side_effect=asyncio.CancelledError("client aborted pre-stream")),
        )
        async with _client() as client:
            with pytest.raises((asyncio.CancelledError, RuntimeError)):
                await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={
                        "model": "gemini-3.7-flash",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
        assert enforcer.active_concurrency_for_key(tok) == 0

        # 2. Unstarted RequestStreamingResponse (send fails before generator's first line ever runs!)
        from aistudio_api.api.sse import RequestStreamingResponse

        gen_started = False
        dummy_req = MagicMock()
        dummy_req.query_params = {}
        dummy_req.headers = {"authorization": f"Bearer {tok}"}
        dummy_req.state = MagicMock(token_policy=None)

        lease = enforcer.acquire_token_lease(dummy_req, "gemini-3.7-flash")
        assert enforcer.active_concurrency_for_key(tok) == 1

        async def _never_iterated():
            nonlocal gen_started
            gen_started = True
            yield b'{"ok":true}'

        resp = RequestStreamingResponse(
            enforcer.wrap_gemini_keepalive_json_with_lease(_never_iterated(), lease),
            media_type="application/json",
            lease=lease,
        )

        async def _failing_send(_msg):
            raise OSError("socket closed before response start")

        async def _dummy_receive():
            return {"type": "http.disconnect"}

        with pytest.raises((OSError, ClientDisconnect)):
            await resp(
                {"type": "http", "asgi": {"spec_version": "2.4"}},
                _dummy_receive,
                _failing_send,
            )

        assert gen_started is False
        assert enforcer.active_concurrency_for_key(tok) == 0
        # Idempotent repeated release/settle calls
        lease.release()
        lease.settle(False)
        assert enforcer.active_concurrency_for_key(tok) == 0

        # 3. Subsequent normal request with max_concurrency=1 succeeds with 200 (not stuck at 429!)
        from aistudio_api.api.response_models import (
            GeminiCandidateResponse,
            GeminiContentResponse,
            GeminiGenerateContentResponse,
            GeminiPartResponse,
        )

        async def _return_mock_cli(_req):
            return mock_cli

        monkeypatch.setattr(
            "aistudio_api.api.routes_openai._resolve_pg_generation_client",
            _return_mock_cli,
        )
        monkeypatch.setattr(
            "aistudio_api.api.routes_openai._do_generate_content",
            AsyncMock(
                return_value=GeminiGenerateContentResponse(
                    candidates=[
                        GeminiCandidateResponse(
                            content=GeminiContentResponse(
                                role="model",
                                parts=[GeminiPartResponse(text="Recovered cleanly!")],
                            ),
                            finishReason="STOP",
                            index=0,
                        )
                    ]
                )
            ),
        )
        async with _client() as client:
            r_ok = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "after cancel"}],
                },
            )
            assert r_ok.status_code == 200
            assert "Recovered cleanly!" in r_ok.text
        assert enforcer.active_concurrency_for_key(tok) == 0
        meta = distribution_store.get_managed_token(tok)
        assert meta is not None and meta["used_requests"] == 1
    finally:
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_batch4c_p1_4_and_p1_5_interactions_imagen_empty_and_video_long_running_settlement(
    tmp_path, monkeypatch
):
    """[P1-4] & [P1-5]: Interactions start-only/failed stream, empty Imagen predictions, and failed video jobs deduct 0."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "p1_45_data"))
    tok = distribution_store.create_managed_token(
        name="media-quota-user",
        key="sk-kasu-mediaquotauser000000001",
        allowed_models=["*"],
        quota_requests=10,
        max_concurrency=1,
    )["key"]
    headers = {"x-goog-api-key": tok}

    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=True)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)

    try:
        async with _client() as client:
            # 1. Interactions stream: emits interaction.start then error (no content.delta) -> 0 quota!
            async def _start_only_failed_stream():
                yield 'event: interaction.start\ndata: {"event_type":"interaction.start","interaction":{"id":"int_1"}}\n\n'
                yield 'event: error\ndata: {"event_type":"error","error":{"code":502,"message":"upstream failed"}}\n\n'

            monkeypatch.setattr(
                "aistudio_api.api.routes_gemini.run_create_interaction",
                AsyncMock(return_value=_start_only_failed_stream()),
            )
            r_int_fail = await client.post(
                "/v1beta/interactions",
                headers=headers,
                json={"model": "gemini-3.7-flash", "input": "hi", "stream": True},
            )
            assert r_int_fail.status_code == 200
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 0

            # Interactions stream: emits interaction.start + content.delta + interaction.complete -> 1 quota!
            async def _ok_interaction_stream():
                yield 'event: interaction.start\ndata: {"event_type":"interaction.start","interaction":{"id":"int_2"}}\n\n'
                yield 'event: content.delta\ndata: {"event_type":"content.delta","index":0,"delta":{"type":"text","text":"Hi there"}}\n\n'
                yield 'event: interaction.complete\ndata: {"event_type":"interaction.complete","interaction":{"id":"int_2","status":"completed"}}\n\n'

            monkeypatch.setattr(
                "aistudio_api.api.routes_gemini.run_create_interaction",
                AsyncMock(return_value=_ok_interaction_stream()),
            )
            r_int_ok = await client.post(
                "/v1beta/interactions",
                headers=headers,
                json={"model": "gemini-3.7-flash", "input": "hi", "stream": True},
            )
            assert r_int_ok.status_code == 200
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 1

            # 2. Imagen :predict: empty predictions {"predictions": []} -> 0 quota! Non-empty -> +1 quota!
            monkeypatch.setattr(
                "aistudio_api.api.routes_gemini.handle_gemini_predict",
                AsyncMock(return_value={"predictions": []}),
            )
            r_img_empty = await client.post(
                "/v1beta/models/imagen-3.0-generate-002:predict",
                headers=headers,
                json={"instances": [{"prompt": "cat"}]},
            )
            assert r_img_empty.status_code == 200
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 1

            monkeypatch.setattr(
                "aistudio_api.api.routes_gemini.handle_gemini_predict",
                AsyncMock(
                    return_value={
                        "predictions": [
                            {
                                "mimeType": "image/png",
                                "bytesBase64Encoded": "A" * 64,
                            }
                        ]
                    }
                ),
            )
            r_img_ok = await client.post(
                "/v1beta/models/imagen-3.0-generate-002:predict",
                headers=headers,
                json={"instances": [{"prompt": "cat"}]},
            )
            assert r_img_ok.status_code == 200
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 2

            # 3. Video :predictLongRunning: failed background task deducts 0; succeeded background task deducts 1!
            from aistudio_api.application import media_operations
            from aistudio_api.infrastructure.gateway.session import SessionContext

            monkeypatch.setattr(
                media_operations,
                "ensure_active_account",
                AsyncMock(return_value=SessionContext(cookies={"SID": "sid"})),
            )

            async def _failing_video_rpc(*_a, **_kw):
                yield ("error", "upstream video generation failed")

            monkeypatch.setattr(
                media_operations, "send_upstream_interaction_stream", _failing_video_rpc
            )
            r_vid_fail = await client.post(
                "/v1beta/models/veo-2.0-generate-001:predictLongRunning",
                headers=headers,
                json={"instances": [{"prompt": "ocean waves"}]},
            )
            assert r_vid_fail.status_code == 200
            op_fail_name = r_vid_fail.json()["name"]
            await asyncio.gather(*list(media_operations.operation_store._tasks))
            op_fail_res = await client.get(f"/v1beta/{op_fail_name}", headers=headers)
            assert op_fail_res.json()["done"] is True
            assert "error" in op_fail_res.json()
            assert enforcer.active_concurrency_for_key(tok) == 0
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 2

            async def _ok_video_rpc(*_a, **_kw):
                yield ("status", 200)
                yield ("headers", {"content-type": "application/json"})
                yield ("chunk", b"video-wire-payload")

            monkeypatch.setattr(
                media_operations, "send_upstream_interaction_stream", _ok_video_rpc
            )
            monkeypatch.setattr(
                media_operations,
                "decode_base64_media_from_interaction_raw",
                lambda _raw: (b"FAKE_MP4_BYTES", "video/mp4"),
            )
            r_vid_ok = await client.post(
                "/v1beta/models/veo-2.0-generate-001:predictLongRunning",
                headers=headers,
                json={"instances": [{"prompt": "sunrise"}]},
            )
            assert r_vid_ok.status_code == 200
            op_ok_name = r_vid_ok.json()["name"]
            await asyncio.gather(*list(media_operations.operation_store._tasks))
            op_ok_res = await client.get(f"/v1beta/{op_ok_name}", headers=headers)
            assert op_ok_res.json()["done"] is True
            assert "response" in op_ok_res.json()
            assert enforcer.active_concurrency_for_key(tok) == 0
            meta = distribution_store.get_managed_token(tok)
            assert meta is not None and meta["used_requests"] == 3
    finally:
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_batch4c_p1_6_and_p2_4_pool_mode_lock_after_signup_and_immediate_claim_status_draw(
    tmp_path, monkeypatch
):
    """[P1-6] & [P2-4]: Mode lock after first signup; first /claim/status after draw_at returns primary_key; expired key marks issued_key_active=False."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "p1_6_p2_4_data"))
    monkeypatch.setattr(settings, "web_password", "admin-p16")
    admin_headers = {"Authorization": "Bearer admin-p16"}
    now = time.time()

    distribution_store.upsert_verified_user(
        discord_id="200001",
        username="haruka_fan",
        display_name="春日野粉丝",
        roles=["role_verified"],
        now_ts=now,
    )
    session_cookie = sign_claim_cookie("claim_session", "200001", now)

    async with _client() as client:
        # 1. Create scheduled pool; switching mode BEFORE anyone joins is allowed
        p_res = await client.post(
            "/api/distribution/pools",
            headers=admin_headers,
            json={
                "title": "模式锁定与即时发卡测试池",
                "mode": "scheduled",
                "draw_at": now + 120.0,
                "winner_count": 1,
                "reward_total_requests": 30,
                "reward_key_ttl_hours": 1.0,
            },
        )
        assert p_res.status_code == 200
        pool_id = p_res.json()["id"]

        sw_ok = await client.put(
            f"/api/distribution/pools/{pool_id}",
            headers=admin_headers,
            json={"mode": "instant"},
        )
        assert sw_ok.status_code == 200 and sw_ok.json()["mode"] == "instant"
        sw_back = await client.put(
            f"/api/distribution/pools/{pool_id}",
            headers=admin_headers,
            json={"mode": "scheduled"},
        )
        assert sw_back.status_code == 200 and sw_back.json()["mode"] == "scheduled"

        # 2. Player signs up -> switching mode now MUST fail with HTTP 400!
        j_res = await client.post(
            f"/claim/pools/{pool_id}/join",
            headers={"Cookie": f"claim_session={session_cookie}"},
        )
        assert j_res.status_code == 200

        sw_blocked = await client.put(
            f"/api/distribution/pools/{pool_id}",
            headers=admin_headers,
            json={"mode": "instant"},
        )
        assert sw_blocked.status_code == 400
        err_body = sw_blocked.json()
        err_msg = err_body.get("detail") or (err_body.get("error") or {}).get(
            "message", ""
        )
        assert "已有用户参与的奖池不能切换开奖模式" in err_msg

        # Editing non-mode fields on the same pool still succeeds
        upd_title = await client.put(
            f"/api/distribution/pools/{pool_id}",
            headers=admin_headers,
            json={"title": "模式已锁定池（改名成功）", "mode": "scheduled"},
        )
        assert upd_title.status_code == 200

        # 3. [P2-4]: First build_claim_status call right at draw_at + 1s (WITHOUT prior manual scheduler tick!)
        from aistudio_api.api.routes_claim import build_claim_status

        fake_req = MagicMock()
        fake_req.cookies = {"claim_session": session_cookie}
        fake_req.headers = {
            "x-forwarded-proto": "https",
            "host": "pg.kasugano-haruka.com",
        }
        fake_req.url.scheme = "https"
        fake_req.url.netloc = "pg.kasugano-haruka.com"

        st_at_draw = build_claim_status(fake_req, now_ts=now + 121.0)
        won_pool = next(p for p in st_at_draw["pools"] if p["id"] == pool_id)
        assert won_pool["status"] == "drawn"
        assert won_pool["my_entry"]["status"] == "won"
        assert won_pool["my_entry"]["issued_key_active"] is True
        issued_key = won_pool["my_entry"]["issued_key"]
        assert isinstance(issued_key, str) and issued_key.startswith("sk-kasu-")
        assert st_at_draw["primary_key"] == issued_key
        assert [k["key"] for k in st_at_draw["active_keys"]] == [issued_key]

        # 4. After 1h TTL expires (within 48h drawn window): pool grant expires (issued_key_active=False), while permanent personal key stays alive!
        st_after_expiry = build_claim_status(fake_req, now_ts=now + 121.0 + 3605.0)
        assert st_after_expiry["primary_key"] == issued_key
        assert st_after_expiry["key_disabled"] is False
        assert [k["key"] for k in st_after_expiry["active_keys"]] == [issued_key]
        assert st_after_expiry["active_keys"][0]["active_grants"] == []
        expired_pool = next(p for p in st_after_expiry["pools"] if p["id"] == pool_id)
        assert expired_pool["my_entry"]["status"] == "won"
        assert expired_pool["my_entry"]["issued_key_active"] is False


@pytest.mark.asyncio
async def test_batch4c_p2_1_and_p2_2_ge_sync_statuses_and_line_aligned_sse_heartbeat(
    tmp_path, monkeypatch
):
    """[P2-1] & [P2-2]: Accurate GE sync status dict & line-aligned SSE keepalive across partial chunks."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "p2_ge_data"))
    monkeypatch.setattr(settings, "web_password", "admin-ge")
    admin_headers = {"Authorization": "Bearer admin-ge"}

    async with _client() as client:
        # 1. [P2-1]: GE disabled -> skipped=True, synced=0
        monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "off")
        monkeypatch.setenv("AISTUDIO_GE_CONFIG_PATH", str(tmp_path / "missing.json"))
        r_off = await client.post("/api/distribution/ge/sync", headers=admin_headers)
        assert r_off.status_code == 200
        assert r_off.json()["ok"] is True
        assert r_off.json()["skipped"] is True
        assert r_off.json()["synced"] == 0
        assert r_off.json()["reason"]

        # GE enabled, config file missing -> skipped=True, synced=0
        monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.local")
        r_missing = await client.post(
            "/api/distribution/ge/sync", headers=admin_headers
        )
        assert r_missing.json()["ok"] is True
        assert r_missing.json()["skipped"] is True
        assert r_missing.json()["synced"] == 0

        # Malformed JSON config -> ok=False, skipped=False, synced=0
        bad_cfg = tmp_path / "bad-ge.json"
        bad_cfg.write_text("{broken json", encoding="utf-8")
        monkeypatch.setenv("AISTUDIO_GE_CONFIG_PATH", str(bad_cfg))
        r_bad = await client.post("/api/distribution/ge/sync", headers=admin_headers)
        assert r_bad.json()["ok"] is False
        assert r_bad.json()["skipped"] is False
        assert r_bad.json()["synced"] == 0
        assert r_bad.json()["reason"]

    # 2. [P2-2]: Fragmented GE SSE chunks with mid-line delay > keepalive interval NEVER corrupt JSON lines!
    monkeypatch.setenv("AISTUDIO_SSE_KEEPALIVE_INTERVAL", "0.02")
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.local")
    tok = distribution_store.create_managed_token(
        name="ge-frag-user",
        key="sk-kasu-gefraguser000000000001",
        allowed_models=["ge/*"],
        quota_requests=5,
    )["key"]

    class _FragmentedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            # Pause before first byte -> heartbeat allowed at initial boundary
            await asyncio.sleep(0.035)
            # Partial JSON line WITHOUT trailing \n, followed by delay > keepalive interval!
            yield b'data: {"id":"1","choices":[{"delta":{"role":"assistant","content":"Hel'
            await asyncio.sleep(0.035)
            # Complete the JSON line + blank event boundary, then pause again
            yield b'lo GE!"}}]}\n\n'
            await asyncio.sleep(0.035)
            yield b"data: [DONE]\n\n"

    orig_async_client = httpx.AsyncClient

    def _frag_transport(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_FragmentedStream(),
            headers={"Content-Type": "text/event-stream"},
        )

    monkeypatch.setattr(
        "aistudio_api.distribution.ge_channel.httpx.AsyncClient",
        lambda **kw: (
            orig_async_client(**kw)
            if "transport" in kw
            else orig_async_client(transport=httpx.MockTransport(_frag_transport))
        ),
    )

    async with _client() as client:
        res = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "model": "ge/gemini-2.5-pro",
                "stream": True,
                "messages": [{"role": "user", "content": "test fragmentation"}],
            },
        )
        assert res.status_code == 200
        data_payloads = []
        keepalive_count = 0
        for line in res.text.splitlines():
            if line == ": keepalive":
                keepalive_count += 1
            elif line.startswith("data: "):
                raw = line[6:].strip()
                if raw != "[DONE]":
                    data_payloads.append(json.loads(raw))
        assert keepalive_count >= 1
        assert len(data_payloads) == 1
        assert data_payloads[0]["choices"][0]["delta"]["content"] == "Hello GE!"
        meta = distribution_store.get_managed_token(tok)
        assert meta is not None and meta["used_requests"] == 1


# ─── One User, One Fixed Key + Stacked Grants & Quota Management Tests ───


@pytest.mark.asyncio
async def test_one_user_one_fixed_key_zero_default_quota_and_ban_safety(
    tmp_path, monkeypatch, mock_discovered_models
):
    """Verify OAuth & verified users get 1 permanent 0-quota fixed key: /v1/models=200, generation=429, ban=401 & no bypass."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "fixed_key_data"))
    monkeypatch.setattr(settings, "web_password", "admin-fixed")
    admin_headers = {"Authorization": "Bearer admin-fixed"}
    now = time.time()

    # Bind VIP Discord role to an identity group to verify initial group auto-matching
    distribution_store.create_group(
        group_id="vip_member",
        name="赞助组",
        discord_role_ids=["role_sponsor"],
        allowed_models=["*"],
    )

    distribution_store.upsert_verified_user(
        discord_id="300001",
        username="newbie_tavern",
        display_name="酒馆萌新",
        roles=["role_verified"],
        now_ts=now,
    )
    distribution_store.upsert_verified_user(
        discord_id="300002",
        username="sponsor_user",
        display_name="sponsor_user",
        roles=["role_verified", "role_sponsor"],
        now_ts=now,
    )
    cookie_1 = sign_claim_cookie("claim_session", "300001", now)
    cookie_2 = sign_claim_cookie("claim_session", "300002", now)

    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    gen_mock = AsyncMock()
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)
    monkeypatch.setattr("aistudio_api.api.routes_openai._do_generate_content", gen_mock)

    try:
        async with _client() as client:
            # 1. Existing verified users visiting /claim/status immediately receive 1 fixed sk-kasu-* key
            st_1 = (
                await client.get(
                    "/claim/status", headers={"Cookie": f"claim_session={cookie_1}"}
                )
            ).json()
            assert st_1["verified"] is True
            assert st_1["key_disabled"] is False
            fixed_key_1 = st_1["primary_key"]
            assert isinstance(fixed_key_1, str) and fixed_key_1.startswith("sk-kasu-")

            # Repeated /claim/status calls are strictly idempotent (exact same key!)
            st_1_again = (
                await client.get(
                    "/claim/status", headers={"Cookie": f"claim_session={cookie_1}"}
                )
            ).json()
            assert st_1_again["primary_key"] == fixed_key_1

            tok_1 = distribution_store.get_managed_token(fixed_key_1)
            assert tok_1 is not None
            assert tok_1["source"] == "user"
            assert tok_1["name"] == "酒馆萌新 (@newbie_tavern)"
            assert tok_1["group_id"] == "default"
            assert tok_1["unlimited_quota"] is False
            assert tok_1["quota_requests"] == 0
            assert tok_1["model_quotas"] == {}
            assert tok_1["expires_at"] is None

            st_2 = (
                await client.get(
                    "/claim/status", headers={"Cookie": f"claim_session={cookie_2}"}
                )
            ).json()
            tok_2 = distribution_store.get_managed_token(st_2["primary_key"])
            assert tok_2 is not None
            assert tok_2["name"] == "@sponsor_user"
            assert tok_2["group_id"] == "vip_member"

            # 2. Default 0-quota player: /v1/models returns 200 with empty list [] (no ungranted models shown!), generation returns 429!
            r_models = await client.get(
                "/v1/models", headers={"Authorization": f"Bearer {fixed_key_1}"}
            )
            assert r_models.status_code == 200
            assert r_models.json()["data"] == []

            r_single_403 = await client.get(
                "/v1/models/gemini-3.7-flash",
                headers={"Authorization": f"Bearer {fixed_key_1}"},
            )
            assert r_single_403.status_code == 403

            r_chat_429 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {fixed_key_1}"},
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_chat_429.status_code == 429
            assert r_chat_429.json()["error"]["code"] == "token_quota_exhausted"
            assert "领卡中心" in r_chat_429.json()["error"]["message"]
            assert not gen_mock.called

            r_gem_429 = await client.post(
                "/v1beta/models/gemini-3.7-flash:generateContent",
                headers={"x-goog-api-key": fixed_key_1},
                json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            )
            assert r_gem_429.status_code == 429
            assert r_gem_429.json()["error"]["reason"] == "token_quota_exhausted"
            assert not gen_mock.called

            # 3. Ban safety redline: disabling player's key blocks API with 401 and /claim/status NEVER mints a 2nd key!
            ban_res = await client.put(
                f"/api/distribution/tokens/{fixed_key_1}",
                headers=admin_headers,
                json={"enabled": False},
            )
            assert ban_res.status_code == 200 and ban_res.json()["enabled"] is False

            st_banned = (
                await client.get(
                    "/claim/status", headers={"Cookie": f"claim_session={cookie_1}"}
                )
            ).json()
            assert st_banned["primary_key"] is None
            assert st_banned["key_disabled"] is True
            assert st_banned["active_keys"] == []

            r_models_401 = await client.get(
                "/v1/models", headers={"Authorization": f"Bearer {fixed_key_1}"}
            )
            assert r_models_401.status_code == 401

            # Verify still only 1 user token row in DB for discord_id 300001 and enabled is still False
            all_tokens = (
                await client.get("/api/distribution/tokens", headers=admin_headers)
            ).json()["items"]
            u1_tokens = [t for t in all_tokens if t["discord_id"] == "300001"]
            assert len(u1_tokens) == 1
            assert u1_tokens[0]["key"] == fixed_key_1
            assert u1_tokens[0]["enabled"] is False
    finally:
        app.dependency_overrides.pop(get_client, None)


@pytest.mark.asyncio
async def test_stacked_multi_pool_grants_earliest_expiry_priority_base_quota_protection_and_rotate(
    tmp_path, monkeypatch, mock_discovered_models
):
    """Verify multi-pool stacked grants (PG + GE, timed + permanent ttl=0), earliest-expiry billing, base quota preservation, grant deletion, and key rotation."""
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path / "stacked_grants_data"))
    monkeypatch.setattr(settings, "web_password", "admin-stack")
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.mock")
    admin_headers = {"Authorization": "Bearer admin-stack"}
    now = time.time()

    # Narrow default group to gemini-3.7-flash* so special models (carbon, ge/*) come purely from grants!
    distribution_store.update_group(
        "default", {"allowed_models": ["gemini-3.7-flash*"]}
    )

    distribution_store.upsert_verified_user(
        discord_id="400001",
        username="lucky_player",
        display_name="欧皇坛友",
        roles=["role_verified"],
        now_ts=now,
    )
    player_cookie = sign_claim_cookie("claim_session", "400001", now)

    orig_async_client = httpx.AsyncClient

    def _mock_ge_upstream(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "gemini-2.5-pro", "object": "model"}]}
            )
        return httpx.Response(
            200,
            json={
                "id": "ge-ok",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "GE grant ok!"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 3,
                    "total_tokens": 6,
                },
            },
        )

    monkeypatch.setattr(
        "aistudio_api.distribution.ge_channel.httpx.AsyncClient",
        lambda **kw: (
            orig_async_client(**kw)
            if "transport" in kw
            else orig_async_client(transport=httpx.MockTransport(_mock_ge_upstream))
        ),
    )

    from aistudio_api.api.response_models import (
        GeminiCandidateResponse,
        GeminiContentResponse,
        GeminiGenerateContentResponse,
        GeminiPartResponse,
    )

    valid_pg_resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model",
                    parts=[GeminiPartResponse(text="PG grant ok!")],
                ),
                finishReason="STOP",
                index=0,
            )
        ]
    )
    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)
    monkeypatch.setattr(
        "aistudio_api.api.routes_openai._do_generate_content",
        AsyncMock(return_value=valid_pg_resp),
    )

    try:
        async with _client() as client:
            st_init = (
                await client.get(
                    "/claim/status",
                    headers={"Cookie": f"claim_session={player_cookie}"},
                )
            ).json()
            fixed_key = st_init["primary_key"]
            assert isinstance(fixed_key, str) and fixed_key.startswith("sk-kasu-")

            # Admin manually grants 3 permanent base requests on player's fixed key
            upd_base = await client.put(
                f"/api/distribution/tokens/{fixed_key}",
                headers=admin_headers,
                json={"quota_requests": 3, "unlimited_quota": False},
            )
            assert (
                upd_base.status_code == 200 and upd_base.json()["quota_requests"] == 3
            )

            # Pool A: Scheduled PG Carbon+Flash pool, 2 requests, expires in 1h
            pool_a = (
                await client.post(
                    "/api/distribution/pools",
                    headers=admin_headers,
                    json={
                        "title": "限时高阶 PG 池",
                        "mode": "scheduled",
                        "draw_at": now + 60.0,
                        "winner_count": 1,
                        "allowed_models": ["gemini-4-carbon*", "gemini-3.7-flash*"],
                        "reward_total_requests": 2,
                        "reward_key_ttl_hours": 1.0,
                    },
                )
            ).json()
            await client.post(
                f"/claim/pools/{pool_a['id']}/join",
                headers={"Cookie": f"claim_session={player_cookie}"},
            )
            await client.post(
                f"/api/distribution/pools/{pool_a['id']}/draw-now",
                headers=admin_headers,
            )

            # Pool B: Instant GE+Flash pool, 2 requests, permanent grant (reward_key_ttl_hours=0!)
            pool_b = (
                await client.post(
                    "/api/distribution/pools",
                    headers=admin_headers,
                    json={
                        "title": "永久 GE 叠加池",
                        "mode": "instant",
                        "draw_at": now + 600.0,
                        "winner_count": 1,
                        "win_probability": 1.0,
                        "allowed_models": ["ge/*", "gemini-3.7-flash*"],
                        "reward_total_requests": 2,
                        "reward_key_ttl_hours": 0,
                    },
                )
            ).json()
            assert pool_b["reward_key_ttl_hours"] == 0.0
            join_b = await client.post(
                f"/claim/pools/{pool_b['id']}/join",
                headers={"Cookie": f"claim_session={player_cookie}"},
            )
            assert join_b.status_code == 200
            assert join_b.json()["entry"]["issued_key"] == fixed_key

            # Verify key NEVER changed and both grants are active (Pool A first because it expires sooner; Pool B has expires_at=None)
            tok_snap = distribution_store.get_managed_token(fixed_key)
            assert tok_snap is not None
            grants = tok_snap["active_grants"]
            assert [g["pool_id"] for g in grants] == [pool_a["id"], pool_b["id"]]
            assert grants[0]["expires_at"] is not None
            assert grants[1]["expires_at"] is None

            # 1. /v1/models shows union of base (flash) + Pool A (carbon) + Pool B (ge/*)!
            models_res = await client.get(
                "/v1/models", headers={"Authorization": f"Bearer {fixed_key}"}
            )
            model_ids = [m["id"] for m in models_res.json()["data"]]
            assert any("flash" in m for m in model_ids)
            assert any("carbon" in m for m in model_ids)
            assert "ge/gemini-2.5-pro（不支持工具调用）" in model_ids

            # 2. Calling flash (matched by Pool A, Pool B, AND base) MUST deduct from earliest-expiring Pool A first, touching 0 base quota!
            r_flash = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {fixed_key}"},
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "use earliest grant"}],
                },
            )
            assert r_flash.status_code == 200

            # Calling GE (matched only by Pool B) deducts from Pool B, touching 0 base quota!
            r_ge = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {fixed_key}"},
                json={
                    "model": "ge/gemini-2.5-pro",
                    "messages": [{"role": "user", "content": "use ge grant"}],
                },
            )
            assert r_ge.status_code == 200

            tok_after_2 = distribution_store.get_managed_token(fixed_key)
            assert tok_after_2 is not None
            assert tok_after_2["used_requests"] == 0  # Base quota untouched!
            g_by_pool = {g["pool_id"]: g for g in tok_after_2["active_grants"]}
            assert g_by_pool[pool_a["id"]]["used_requests"] == 1
            assert g_by_pool[pool_b["id"]]["used_requests"] == 1

            # 3. Rotate player's fixed key -> old key returns 401, new key inherits base quota + all grants + lottery_entries!
            rot_res = await client.post(
                f"/api/distribution/tokens/{fixed_key}/rotate",
                headers=admin_headers,
            )
            assert rot_res.status_code == 200
            new_key = rot_res.json()["key"]
            assert new_key != fixed_key and new_key.startswith("sk-kasu-")
            assert rot_res.json()["quota_requests"] == 3
            assert len(rot_res.json()["active_grants"]) == 2

            # Old key is immediately 401
            assert (
                await client.get(
                    "/v1/models", headers={"Authorization": f"Bearer {fixed_key}"}
                )
            ).status_code == 401

            # /claim/status and pool entries now return new_key
            st_rotated = (
                await client.get(
                    "/claim/status",
                    headers={"Cookie": f"claim_session={player_cookie}"},
                )
            ).json()
            assert st_rotated["primary_key"] == new_key
            assert all(
                p["my_entry"]["issued_key"] == new_key for p in st_rotated["pools"]
            )

            # 4. Simulate Pool A expiry (1h + 10s later): key does NOT become 401! Carbon loses access (403), GE & base flash still work!
            future_ts = time.time() + 3700.0
            dummy_req = MagicMock()
            dummy_req.query_params = {}
            dummy_req.headers = {"authorization": f"Bearer {new_key}"}
            dummy_req.state = MagicMock(token_policy=None)
            with pytest.raises(Exception) as exc_carbon:
                enforcer.acquire_token_lease(
                    dummy_req, "gemini-4-carbon", now_ts=future_ts
                )
            assert getattr(exc_carbon.value, "status_code", None) == 403

            # Exhaust remaining 1 request on Pool B via GE, then next GE call hits 429 while flash falls back to base quota!
            r_ge_2 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {new_key}"},
                json={
                    "model": "ge/gemini-2.5-pro",
                    "messages": [{"role": "user", "content": "last ge unit"}],
                },
            )
            assert r_ge_2.status_code == 200

            r_ge_exhausted = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {new_key}"},
                json={
                    "model": "ge/gemini-2.5-pro",
                    "messages": [{"role": "user", "content": "ge exhausted"}],
                },
            )
            assert r_ge_exhausted.status_code == 429
            assert r_ge_exhausted.json()["error"]["code"] == "token_quota_exhausted"

            # Remove Pool A grant via admin DELETE /api/distribution/grants/{grant_id}, then flash uses base quota!
            grant_a_id = g_by_pool[pool_a["id"]]["id"]
            del_grant_res = await client.delete(
                f"/api/distribution/grants/{grant_a_id}", headers=admin_headers
            )
            assert del_grant_res.status_code == 200

            r_base_flash = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {new_key}"},
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "use base quota"}],
                },
            )
            assert r_base_flash.status_code == 200
            tok_final = distribution_store.get_managed_token(new_key)
            assert tok_final is not None
            assert tok_final["used_requests"] == 1
    finally:
        app.dependency_overrides.pop(get_client, None)


def test_ge_sync_excludes_zero_quota_idle_users_and_refreshes_quota_total_zero_on_second_win(
    tmp_path, monkeypatch
):
    """Verify ge-vps/config.json skips 0-quota idle users and writes quota_total=0 (refreshing stale PG entries on 2nd win)."""
    data_dir = tmp_path / "ge_user_sync_data"
    ge_cfg_path = tmp_path / "ge-config.json"
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.local")
    monkeypatch.setenv("AISTUDIO_GE_CONFIG_PATH", str(ge_cfg_path))

    now = time.time()
    # Create 2 idle 0-quota verified players (default group allows "*", so allows_any_ge_model is True, but 0 quota!)
    for uid, uname in (("500001", "idle_a"), ("500002", "idle_b")):
        distribution_store.upsert_verified_user(
            discord_id=uid, username=uname, display_name=uname, now_ts=now
        )
        distribution_store.ensure_user_personal_token(
            discord_id=uid, username=uname, display_name=uname, now_ts=now
        )

    # Create 1 active player who wins a GE pool
    distribution_store.upsert_verified_user(
        discord_id="500003", username="ge_winner", display_name="GE中签者", now_ts=now
    )
    winner_tok = distribution_store.ensure_user_personal_token(
        discord_id="500003", username="ge_winner", display_name="GE中签者", now_ts=now
    )
    winner_key = winner_tok["key"]

    # Seed ge-vps/config.json with a stale old entry for winner_key having quota_total=2 and enabled=False
    ge_cfg_path.write_text(
        json.dumps(
            {
                "port": 8800,
                "keys": [
                    {
                        "name": "GE中签者 (@ge_winner)",
                        "key": winner_key,
                        "enabled": False,
                        "rpm": 1,
                        "max_concurrency": 1,
                        "quota_daily": 0,
                        "quota_total": 2,
                        "managed_by": "pg",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Before winning any GE grant: 0-quota winner_key is NOT eligible -> removed from ge-vps/config.json!
    res_idle = ge_channel.sync_keys_to_ge()
    assert res_idle["ok"] is True and res_idle["synced"] == 0
    assert json.loads(ge_cfg_path.read_text(encoding="utf-8"))["keys"] == []

    # Re-seed stale quota_total=2 entry, then player wins GE lottery pool -> synced with enabled=True, quota_total=0!
    ge_cfg_path.write_text(
        json.dumps(
            {
                "port": 8800,
                "keys": [
                    {
                        "name": "stale",
                        "key": winner_key,
                        "enabled": False,
                        "rpm": 1,
                        "max_concurrency": 1,
                        "quota_daily": 0,
                        "quota_total": 2,
                        "managed_by": "pg",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ge_pool = lottery.create_pool(
        {
            "title": "GE 二次中签池",
            "mode": "instant",
            "draw_at": now + 600.0,
            "winner_count": 1,
            "win_probability": 1.0,
            "allowed_models": ["ge/*"],
            "reward_total_requests": 15,
            "reward_key_ttl_hours": 12.0,
            "reward_rpm": 4,
            "reward_max_concurrency": 2,
        },
        now_ts=now,
    )
    entry = lottery.join_pool(ge_pool["id"], "500003", now_ts=now)
    assert entry["status"] == "won" and entry["issued_key"] == winner_key

    conf_after = json.loads(ge_cfg_path.read_text(encoding="utf-8"))
    by_key = {k["key"]: k for k in conf_after["keys"]}
    assert list(by_key.keys()) == [winner_key]
    assert by_key[winner_key]["enabled"] is True
    assert by_key[winner_key]["quota_total"] == 0
    assert by_key[winner_key]["rpm"] == 4
    assert by_key[winner_key]["max_concurrency"] == 2


@pytest.mark.asyncio
async def test_db_migration_grant_cases_abcd_concurrency_and_unlimited_toggle(
    tmp_path, monkeypatch
):
    """Verify legacy DB ALTER TABLE migration, grant cases A/B/C/D, concurrent anti-overspend on grants, config.yaml rotation, and unlimited_quota toggle."""
    data_dir = tmp_path / "migration_and_cases_data"
    data_dir.mkdir(parents=True)
    cfg_path = tmp_path / "cfg_rotate.yaml"
    cfg_path.write_text(
        yaml.dump(
            {
                "api_keys": [
                    {
                        "name": "yaml-const",
                        "key": "sk-yaml-const-001",
                        "created_at": "2026-01-01 00:00:00",
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setattr(settings, "web_password", "admin-mig")
    invalidate_config_cache()
    distribution_store.reset_cache()

    now = time.time()
    # 1. Create an OLD-SCHEMA distribution.db (without unlimited_quota column and without token_grants table!)
    db_file = data_dir / "distribution.db"
    with sqlite3.connect(db_file) as raw_conn:
        raw_conn.executescript(
            """
            CREATE TABLE identity_groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                discord_role_ids_json TEXT NOT NULL DEFAULT '[]',
                allowed_models_json TEXT NOT NULL DEFAULT '["*"]',
                rpm_limit INTEGER NOT NULL DEFAULT 0,
                max_concurrency INTEGER NOT NULL DEFAULT 0,
                daily_request_limit INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE managed_tokens (
                key TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'admin',
                pool_id TEXT,
                discord_id TEXT,
                group_id TEXT NOT NULL DEFAULT 'default',
                allowed_models_json TEXT,
                quota_requests INTEGER NOT NULL DEFAULT 0,
                used_requests INTEGER NOT NULL DEFAULT 0,
                model_quotas_json TEXT NOT NULL DEFAULT '{}',
                used_model_quotas_json TEXT NOT NULL DEFAULT '{}',
                rpm_limit INTEGER NOT NULL DEFAULT 0,
                max_concurrency INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                expires_at REAL
            );
            CREATE TABLE verified_users (
                discord_id TEXT PRIMARY KEY,
                username TEXT,
                display_name TEXT,
                roles_json TEXT NOT NULL DEFAULT '[]',
                verified_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        raw_conn.execute(
            "INSERT INTO managed_tokens VALUES ('sk-kasu-oldadminunlimited001', 'old-admin-unlim', 'admin', NULL, NULL, 'default', NULL, 0, 0, '{}', '{}', 0, 0, 1, ?, NULL)",
            (now,),
        )
        raw_conn.execute(
            "INSERT INTO managed_tokens VALUES ('sk-kasu-oldadminbucket00002', 'old-admin-bucket', 'admin', NULL, NULL, 'default', NULL, 0, 0, '{\"*carbon*\": 1}', '{}', 0, 0, 1, ?, NULL)",
            (now,),
        )
        raw_conn.execute(
            "INSERT INTO verified_users VALUES ('600001', 'old_verified', '老认证坛友', '[\"role_verified\"]', ?, ?)",
            (now, now),
        )
        raw_conn.commit()

    # Trigger _initialize_db smooth migration
    old_unlim = distribution_store.get_managed_token("sk-kasu-oldadminunlimited001")
    old_bucket = distribution_store.get_managed_token("sk-kasu-oldadminbucket00002")
    assert old_unlim is not None and old_unlim["unlimited_quota"] is True
    assert old_bucket is not None and old_bucket["unlimited_quota"] is False

    # Existing verified_users row got auto-provisioned a 0-quota fixed personal key
    u_tok = distribution_store.ensure_user_personal_token(
        discord_id="600001", now_ts=now
    )
    u_key = u_tok["key"]
    assert u_tok["unlimited_quota"] is False and u_tok["quota_requests"] == 0

    from aistudio_api.api.response_models import (
        GeminiCandidateResponse,
        GeminiContentResponse,
        GeminiGenerateContentResponse,
        GeminiPartResponse,
    )

    valid_resp = GeminiGenerateContentResponse(
        candidates=[
            GeminiCandidateResponse(
                content=GeminiContentResponse(
                    role="model",
                    parts=[GeminiPartResponse(text="OK")],
                ),
                finishReason="STOP",
                index=0,
            )
        ]
    )
    mock_cli = MagicMock()
    mock_cli.session = MagicMock(is_ready=False)
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: mock_cli)
    monkeypatch.setattr(
        "aistudio_api.api.routes_openai._do_generate_content",
        AsyncMock(return_value=valid_resp),
    )

    admin_headers = {"Authorization": "Bearer admin-mig"}
    try:
        async with _client() as client:
            # 2. Rotating a config.yaml key preserves its name and invalidates the old key
            rot_yaml = await client.post(
                "/api/distribution/tokens/sk-yaml-const-001/rotate",
                headers=admin_headers,
            )
            assert rot_yaml.status_code == 200
            assert rot_yaml.json()["name"] == "yaml-const"
            assert rot_yaml.json()["key"] != "sk-yaml-const-001"
            assert get_configured_api_key_items()[0]["key"] == rot_yaml.json()["key"]

            # 3. Grant Case C (quota_requests=0, model_quotas={"*carbon*": 1}): unmatched flash MUST NOT get free unlimited ride!
            p_case_c = lottery.create_pool(
                {
                    "title": "仅分桶奖励池(Case C)",
                    "mode": "instant",
                    "draw_at": now + 600.0,
                    "winner_count": 1,
                    "win_probability": 1.0,
                    "allowed_models": ["*"],
                    "reward_total_requests": 0,
                    "reward_model_quotas": {"*carbon*": 1},
                    "reward_key_ttl_hours": 2.0,
                },
                now_ts=now,
            )
            lottery.join_pool(p_case_c["id"], "600001", now_ts=now)

            # Flash has no bucket in Case C grant and user has 0 base quota -> 429!
            r_flash_c = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {u_key}"},
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "no free ride"}],
                },
            )
            assert r_flash_c.status_code == 429

            # Carbon matches "*carbon*": 1 -> 1st call 200, 2nd call 429!
            r_carb_1 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {u_key}"},
                json={
                    "model": "gemini-4-carbon",
                    "messages": [{"role": "user", "content": "carbon 1"}],
                },
            )
            assert r_carb_1.status_code == 200
            r_carb_2 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {u_key}"},
                json={
                    "model": "gemini-4-carbon",
                    "messages": [{"role": "user", "content": "carbon 2"}],
                },
            )
            assert r_carb_2.status_code == 429

            # 4. Concurrent anti-overspend on a 1-request grant (Case B): 2 concurrent requests -> exactly 1 succeeds, 1 gets 429!
            p_conc = lottery.create_pool(
                {
                    "title": "并发防超扣测试池",
                    "mode": "instant",
                    "draw_at": now + 600.0,
                    "winner_count": 1,
                    "win_probability": 1.0,
                    "allowed_models": ["gemini-3.7-flash*"],
                    "reward_total_requests": 1,
                    "reward_key_ttl_hours": 1.0,
                },
                now_ts=now,
            )
            lottery.join_pool(p_conc["id"], "600001", now_ts=now)

            entered = asyncio.Event()
            release = asyncio.Event()

            async def _slow_pg(*_a, **_kw):
                entered.set()
                await release.wait()
                return valid_resp

            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._do_generate_content", _slow_pg
            )
            t1 = asyncio.create_task(
                client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {u_key}"},
                    json={
                        "model": "gemini-3.7-flash",
                        "messages": [{"role": "user", "content": "req 1"}],
                    },
                )
            )
            await entered.wait()
            r2 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {u_key}"},
                json={
                    "model": "gemini-3.7-flash",
                    "messages": [{"role": "user", "content": "req 2 concurrent"}],
                },
            )
            assert r2.status_code == 429
            assert r2.json()["error"]["code"] == "token_quota_exhausted"
            release.set()
            r1 = await t1
            assert r1.status_code == 200

            # 5. Admin toggles unlimited_quota=True (with model_quotas={"*carbon*": 1}) on player key -> flash unlimited, carbon capped at 1!
            monkeypatch.setattr(
                "aistudio_api.api.routes_openai._do_generate_content",
                AsyncMock(return_value=valid_resp),
            )
            upd_unlim = await client.put(
                f"/api/distribution/tokens/{u_key}",
                headers=admin_headers,
                json={
                    "unlimited_quota": True,
                    "quota_requests": 0,
                    "model_quotas": {"*carbon*": 1},
                },
            )
            assert (
                upd_unlim.status_code == 200
                and upd_unlim.json()["unlimited_quota"] is True
            )

            for _ in range(3):
                rf = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {u_key}"},
                    json={
                        "model": "gemini-3.7-flash",
                        "messages": [{"role": "user", "content": "unlim flash"}],
                    },
                )
                assert rf.status_code == 200

            rc_ok = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {u_key}"},
                json={
                    "model": "gemini-4-carbon",
                    "messages": [{"role": "user", "content": "base carbon 1"}],
                },
            )
            assert rc_ok.status_code == 200
            rc_cap = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {u_key}"},
                json={
                    "model": "gemini-4-carbon",
                    "messages": [{"role": "user", "content": "base carbon 2"}],
                },
            )
            assert rc_cap.status_code == 429
    finally:
        app.dependency_overrides.pop(get_client, None)
