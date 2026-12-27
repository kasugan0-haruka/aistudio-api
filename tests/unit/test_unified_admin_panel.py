"""Track A contract at the HTTP boundary, isolated from real accounts and GE."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from unittest.mock import MagicMock
from urllib.parse import quote

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_client
from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.routes_claim import sign_claim_cookie
from aistudio_api.api.state import runtime_state
from aistudio_api.config import settings
from aistudio_api.distribution import (
    call_journal as journal,
    capacity,
    diagnostics,
    enforcer,
    ge_channel,
    issuance,
    lottery,
    players,
    public_pool,
)
from aistudio_api.distribution.store import distribution_store as db
from aistudio_api.infrastructure.config import resolve_tier_quota_limits
from aistudio_api.infrastructure.config.defaults import _minimal_fallback_config
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

API = "/api/distribution"
CARBON = "gemini-4-carbon"
DIRECT = API + "/issuance/direct"
REWARD = {"allowed_models": [CARBON], "quota_requests": 5, "title": "晚场"}
USER = "123456789012345678"
USER2 = "202600002"


def auth(key):
    return {"Authorization": f"Bearer {key}"}


def claim(uid):
    return {"Cookie": "claim_session=" + sign_claim_cookie("claim_session", uid)}


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "off")
    monkeypatch.setenv("AISTUDIO_GE_CONFIG_PATH", "off")
    monkeypatch.setattr(settings, "web_password", "test-admin")
    monkeypatch.setattr(runtime_state, "rotator", None)
    monkeypatch.setattr(runtime_state, "account_service", None)
    monkeypatch.setattr(ge_channel, "sync_keys_to_ge", MagicMock())
    monkeypatch.setitem(app.dependency_overrides, get_client, lambda: MagicMock())
    raw = [
        [
            "models/" + CARBON,
            None,
            "001",
            "Gemini 4 Carbon",
            "PG",
            1048576,
            65536,
            ["generateContent", "countTokens"],
        ]
    ]
    monkeypatch.setattr(
        model_discovery, "_cached_models", model_discovery._parse_raw_models([raw])
    )
    monkeypatch.setattr(model_discovery, "_last_fetched_at", float("inf"))
    for uid, name in [(USER, "Yu"), (USER2, "Yuki")]:
        db.upsert_verified_user(
            discord_id=uid, username=name, display_name="玩家" + name
        )
    db.provision_personal_tokens_for_verified_users()
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=auth("test-admin"),
    )


def key_for(uid):
    return db.ensure_user_personal_token(discord_id=uid)["key"]


def test_quota_matrix():
    fallback = _minimal_fallback_config()["tier_quotas"]
    assert isinstance(fallback, dict)
    matrix = [
        [
            (0, 0),
            (0, 0),
            (50, 10),
            (50, 10),
            (0, 0),
            (50, 5),
            (50, 5),
            (50, 5),
            (100, 11),
            (100, 5),
            (0, 0),
        ],
        [
            (0, 0),
            (50, 15),
            (100, 25),
            (100, 25),
            (50, 13),
            (100, 25),
            (100, 25),
            (100, 11),
            (100, 25),
            (100, 11),
            (0, 0),
        ],
        [
            (150, 20),
            (100, 13.33),
            (150, 35),
            (150, 35),
            (100, 16),
            (150, 30),
            (150, 30),
            (150, 15),
            (150, 30),
            (150, 15),
            (0, 0),
        ],
    ]
    for i, tier in enumerate(("Free", "Pro", "Ultra", "Ultra_20X")):
        for model, (count, millions) in zip(
            capacity.MODELS, matrix[min(i, 2)], strict=True
        ):
            limits = resolve_tier_quota_limits(tier, model)
            assert (limits.daily_limit, limits.daily_token_limit) == (
                count,
                int(millions * 1e6),
            )
            rule = next(
                r
                for r in fallback[tier].values()
                if isinstance(r, dict) and model in r["match"].get("exact", [])
            )
            assert (rule["daily_limit"], rule["daily_token_limit"]) == (
                count,
                int(millions * 1e6),
            )


@pytest.mark.asyncio
async def test_capacity_and_preview(panel, monkeypatch, tmp_path):
    def row(req, tok):
        return {
            "tier": "Ultra",
            "enabled": True,
            "today_models": {CARBON: {"success": req, "total_tokens": tok}},
        }

    stats = {
        "a": row(140, 1_000_000),
        "b": row(10, 19_000_000),
        "c": {**row(0, 0), "model_cooldowns": {CARBON: 99999}},
    }
    monkeypatch.setattr(capacity, "account_stats", lambda state: stats)
    for i, size in enumerate([10_000, 100_000, 200_000, 300_000]):
        diagnostics.append_usage_record(
            channel="pg",
            model=CARBON,
            caller="Yu",
            account_id="a",
            protocol="openai",
            stream=False,
            status="ok",
            http_status=200,
            duration_ms=i,
            total_tokens=size,
        )
    diagnostics.append_usage_record(
        channel="pg",
        model=CARBON,
        caller="Yu",
        account_id="a",
        protocol="openai",
        stream=False,
        status="error",
        http_status=503,
        duration_ms=1,
    )
    async with panel as c:
        snap = (await c.get(API + "/capacity")).json()
        assert snap["pg_reset"]["mode"] == "fixed_bjt_16"
        assert snap["models"][-1]["model"] == "ge/*" and snap["ge_status"]["stale"]
        supply = snap["models"][0]["supply"]
        assert supply["effective_remaining"] == 7 + 5
        assert supply["p75_tokens_per_call"] == 200000
        assert supply["accounts_locked"] == 1 and supply["loss_503_requests"] == 3
        preview = (
            await c.post(
                API + "/issuance/preview",
                json={**REWARD, "recipient_count": 2, "ttl_hours": 48},
            )
        ).json()
        assert preview["projected_issuance"] == 10 and preview["crosses_reset"]
        assert preview["targets"][0]["after_safe_to_issue"] == 0
        cal = {
            "account_id": "a",
            "model": CARBON,
            "actual_remaining_requests": 2,
            "actual_remaining_tokens": None,
        }
        assert (await c.post(API + "/capacity/calibrate", json=cal)).is_success
        assert (await c.get(API + "/capacity")).json()["models"][0]["supply"][
            "effective_remaining"
        ] == 7
        assert (
            await c.post(API + "/capacity/calibrate", json={**cal, "clear": True})
        ).is_success
        local = tmp_path / "test.yaml"
        local.write_text("rotator: {}")
        monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(local))
        saved = (
            await c.post(
                API + "/capacity/settings",
                json={
                    "k503": 1.5,
                    "reserve_ratio": 0.2,
                    "reset_mode": "pacific_midnight",
                },
            )
        ).json()
        assert (
            saved["pg_reset"]["hour"] == 0
            and "America/Los_Angeles" in local.read_text()
        )
        assert (await c.get(API + "/capacity")).json()["k503"] == 1.5


@pytest.mark.asyncio
async def test_direct_simulation_revoke_and_zero(panel, monkeypatch):
    key = key_for(USER)
    async with panel as c:
        assert (await c.get(API + "/players", headers=auth(key))).status_code == 401
        req = {
            **REWARD,
            "player_identifiers": [USER, "Yu", key, "Yuki"],
            "idempotency_key": "123",
            "rpm_limit": 1,
        }
        for bad in (0, False, -1, 0.3):
            assert (
                await c.post(DIRECT, json={**req, "quota_requests": bad})
            ).status_code == 400
        assert (
            await c.post(
                API + "/pools",
                json={
                    "mode": "instant",
                    "title": "空",
                    "draw_at": time.time() + 3600,
                    "winner_count": 1,
                    "reward_total_requests": 0,
                },
            )
        ).status_code == 400
        res = (await c.post(DIRECT, json=req)).json()
        assert res["recipient_count"] == 2 and res["total_quota_issued"] == 10
        assert (await c.post(DIRECT, json=req)).json() == res
        detail = (await c.get(f"{API}/players/{key}")).json()
        assert (
            detail["grants"][0]["is_next_deduct"] and CARBON in detail["visible_models"]
        )
        assert (
            await c.get(API + "/players", params={"filter": "has_quota", "q": key[-4:]})
        ).json()["total"] == 1
        sim = None
        for _ in range(2):
            sim = (
                await c.post(
                    f"{API}/players/{USER}/simulate",
                    headers={"CF-Connecting-IP": "192.0.2.2"},
                    json={"model": CARBON + "-抗截断:xhigh"},
                )
            ).json()
            assert (
                sim["base_model"] == CARBON
                and sim["allowed"]
                and sim["remaining_in_source"] == 5
            )
        assert sim is not None
        assert not (await c.get(f"{API}/players/{USER}")).json()["ip_records"]
        pg = GeminiGenerateContentResponse.model_validate(
            {
                "candidates": [
                    {
                        "index": 0,
                        "content": {"role": "model", "parts": [{"text": "hi"}]},
                        "finishReason": "STOP",
                    }
                ]
            }
        )

        async def generate(*args, **kwargs):
            journal.failed_attempt("a", "PG-01", 503, "busy", 40)
            diagnostics.append_usage_record(
                channel="pg",
                model=CARBON,
                caller="Yu",
                account_id="b",
                account_name="PG-02",
                protocol="openai",
                stream=False,
                status="ok",
                http_status=200,
                duration_ms=50,
                total_tokens=500,
                ttft_ms=42,
            )
            return pg

        monkeypatch.setattr(
            "aistudio_api.api.routes_openai._do_generate_content", generate
        )
        r = await c.post(
            "/v1/chat/completions",
            headers={
                **auth(key),
                "CF-Connecting-IP": "192.0.2.2",
                "CF-IPCountry": "CN",
                "User-Agent": "SillyTavern/1.3",
            },
            json={"model": CARBON, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r.status_code == 200, r.text
        assert all(
            s not in r.text
            for s in ("192.0.2.2", "country", "SillyTavern", "device_id")
        )
        (record,) = (await c.get(f"{API}/players/{USER}")).json()["ip_records"]
        assert (record["ip"], record["country"], record["ua_summary"]) == (
            "192.0.2.2",
            "CN",
            "SillyTavern",
        )
        assert record["last_source"] == "api_call" and record["hit_count"] == 1
        event = (await c.get(API + "/calls?account_id=a")).json()["items"][0]
        assert (
            event["settlement_label"] == "-1 活动包"
            and event["grant_id"] == sim["grant_id"]
        )
        assert (
            event["attempt_count"] == 2
            and event["ttft_ms"] == 42
            and event["total_tokens"] == 500
        )
        revoke = API + "/issuance/batches/" + res["batch_id"] + "/revoke"
        assert (await c.post(revoke)).json()["revoked_requests"] == 9
        assert (await c.post(revoke)).json()["revoked_requests"] == 0
        batch = (await c.get(API + "/issuance/batches")).json()["items"][0]
        assert (
            batch["total_used"] == 1
            and batch["total_revoked"] == 9
            and batch["active_remaining"] == 0
        )
        grant = (await c.get(f"{API}/players/{USER}")).json()["grants"][0]
        assert (
            grant["revoked_at"]
            and grant["used_requests"] == grant["quota_requests"] == 1
        )
        with db.connect() as conn, conn:
            conn.execute(
                "INSERT INTO token_grants(id,discord_id,created_at) VALUES('empty',?,?)",
                (USER2, time.time()),
            )
        sim = (
            await c.post(f"{API}/players/{USER2}/simulate", json={"model": CARBON})
        ).json()
        assert not sim["allowed"]


@pytest.mark.asyncio
async def test_claim_ip_history_sharing_and_admin_only_results(panel):
    pool = lottery.create_pool(
        {
            "title": "同池报名",
            "draw_at": time.time() + 600,
            "winner_count": 1,
            "reward_total_requests": 1,
        }
    )
    ip = "192.168.1.4"
    other = "2001:db8::1"
    third = "10.0.0.3"
    pid = pool["id"]

    def private(response):
        assert response.status_code == 200
        for value in (
            ip,
            other,
            third,
            "join_ip",
            "country",
            "device_id",
            "last_ua",
            "ua_summary",
            "claim_ip",
            "last_ip",
            "ip_records",
            "same_ip_in_pool",
            "shared_ip",
        ):
            assert value not in response.text

    async with panel as c:
        for uid in (USER, USER2):
            headers = {
                **claim(uid),
                "X-Real-IP": ip,
                "CF-IPCountry": "JP",
                "User-Agent": "curl/8",
            }
            private(await c.post(f"/claim/pools/{pid}/join", headers=headers))
            private(await c.post(f"/claim/pools/{pid}/join", headers=headers))
            private(await c.get("/claim/status", headers=headers))
        with db.connect() as conn:
            assert conn is not None
            rows = conn.execute("SELECT * FROM user_ip_records").fetchall()
            assert len(rows) == 2
            assert all(
                r["ip"] == ip
                and r["country"] == "JP"
                and r["last_ua"] == "curl/8"
                and r["last_source"] == "lottery_join"
                and r["hit_count"] == 1
                for r in rows
            )
        entries = (await c.get(f"{API}/pools/{pid}")).json()["entries"]
        assert len(entries) == 2
        assert all(
            e["join_ip"] == ip
            and e["join_country"] == "JP"
            and e["same_ip_in_pool"] == 1
            for e in entries
        )
        lottery.draw_pool_now(pid)
        assert (await c.get(API + "/pools")).json()["items"][0]["winners"][0][
            "same_ip_in_pool"
        ] == 1

        campaign = (
            await c.post(API + "/redeem-codes", json={**REWARD, "max_claims": 1})
        ).json()
        data = {"code": campaign["code"]}
        private(
            await c.post(
                "/claim/redeem",
                headers={
                    **claim(USER),
                    "X-Real-IP": other,
                    "CF-IPCountry": "CN",
                    "User-Agent": "RisuAI/1",
                },
                json=data,
            )
        )
        failed = await c.post(
            "/claim/redeem", headers={**claim(USER), "X-Real-IP": third}, json=data
        )
        assert failed.status_code == 409
        with db.connect() as conn:
            assert conn is not None
            row = conn.execute(
                """SELECT * FROM redeem_claims c JOIN verified_users u USING(discord_id)
                   JOIN user_ip_records r ON r.discord_id=c.discord_id AND r.ip=c.claim_ip"""
            ).fetchone()
            assert row["claim_ip"] == row["last_ip"] == other
            assert row["claimed_at"] == row["last_ip_at"] == row["last_seen_at"]
            assert row["last_source"] == "redeem" and row["hit_count"] == 1
            assert row["country"] == "CN" and row["last_ua"] == "RisuAI/1"

        private(
            await c.get("/claim/status", headers={**claim(USER2), "X-Real-IP": other})
        )
        private(
            await c.get("/claim/status", headers={**claim(USER2), "X-Real-IP": third})
        )
        db.upsert_verified_user(
            discord_id="12345", username="solo", display_name="solo", client_ip=ip + "0"
        )
        for query in (ip, "2001:0DB8:0000::1"):
            result = (await c.get(API + "/players", params={"q": query})).json()
            assert {p["discord_id"] for p in result["items"]} == {USER, USER2}
        result = (await c.get(API + "/players", params={"filter": "shared_ip"})).json()
        assert result["total"] == 2
        assert all(p["shared_ip_user_count"] == 1 for p in result["items"])
        detail = (await c.get(f"{API}/players/{USER}")).json()
        assert detail["player"]["distinct_ip_count"] == 2
        assert detail["player"]["last_ua_summary"] == "Risu"
        assert detail["player"]["last_ip_country"] == "CN"
        assert {"lottery_join", "redeem"} <= {
            r["last_source"] for r in detail["device_records"]
        }
        assert [r["ip"] for r in detail["ip_records"]] == [other, ip]
        (peer,) = detail["shared_ip_accounts"]
        assert peer["discord_id"] == USER2 and peer["display_name"] == "玩家Yuki"
        assert peer["discord_username"] == "Yuki" and set(peer["shared_ips"]) == {
            ip,
            other,
        }
        assert peer["last_seen_at"] > 0
        assert (await c.get(f"{API}/players/{USER2}")).json()["player"][
            "last_ip"
        ] == third


@pytest.mark.asyncio
async def test_atomic_redeem_and_game_budget(panel):
    async with panel as c:
        path = API + "/redeem-codes"
        campaign = (await c.post(path, json={**REWARD, "max_claims": 1})).json()
        assert len(campaign["code"]) == 8

        async def redeem(uid):
            return await c.post(
                "/claim/redeem", headers=claim(uid), json={"code": campaign["code"]}
            )

        responses = await asyncio.gather(redeem(USER), redeem(USER2))
        assert sorted(r.status_code for r in responses) == [200, 409]
        uid = USER if responses[0].is_success else USER2
        assert (
            await c.patch(path + "/" + campaign["id"], json={"max_claims": 2})
        ).is_success
        assert (await redeem(uid)).status_code == 409
        assert (await c.get(path)).json()["items"][0]["remaining_claims"] == 1
        assert (await c.delete(path + "/" + campaign["id"])).is_success
        url = API + "/issuance/method-budgets"
        game = {
            "source_type": "game",
            "player_identifiers": [USER],
            "model_quotas": {CARBON: 2},
        }
        assert (await c.post(DIRECT, json=game)).status_code == 400
        game["idempotency_key"] = "game-1"
        assert (await c.post(DIRECT, json=game)).status_code == 403
        cfg = {"game": {"enabled": True, "daily_model_caps": {CARBON: 3}}}
        assert (await c.put(url, json=cfg)).json() == cfg
        assert (await c.get(url)).json() == cfg
        results = await asyncio.gather(*(c.post(DIRECT, json=game) for _ in range(2)))
        assert results[0].json() == results[1].json() and results[0].is_success
        assert (
            await c.post(DIRECT, json={**game, "idempotency_key": "game-2"})
        ).status_code == 409


@pytest.mark.asyncio
async def test_rp_window_and_rejected_calls(panel):
    key = key_for(USER)
    async with panel as c:
        for text in ("old", "last", "old"):
            response = await c.post(
                "/v1/chat/completions",
                headers=auth(key),
                json={
                    "model": CARBON,
                    "api_key": key,
                    "messages": [{"role": "user", "content": text}],
                },
            )
            assert response.status_code == 429
        samples = journal.samples(USER)
        assert len(samples) == 2 and samples[0]["hit_count"] == 2
        assert samples[0]["request_payload"]["api_key"] == "***"
        body = {
            "contents": [
                {"role": "user", "parts": [{"text": str(i) + "楼" * 2000}]}
                for i in range(300)
            ],
            "systemInstruction": {"parts": [{"text": "系统原文"}]},
        }
        body["contents"][100]["parts"].append(
            {"inlineData": {"mimeType": "image/png", "data": "ABCD" * 4096}}
        )
        response = await c.post(
            f"/v1beta/models/{CARBON}:generateContent", headers=auth(key), json=body
        )
        assert response.status_code == 429, response.text
        detail = (await c.get(f"{API}/players/{USER}")).json()
        assert detail["recent_calls"][0]["settlement_label"] == "0 额度不足"
        rows = detail["rp_samples"]
        assert len(rows) == 2 and rows[1]["sample_id"] == samples[0]["sample_id"]
        assert "request_payload" not in rows[0]
        path = f"/rp-samples/{rows[0]['sample_id']}"
        actual = (await c.get(API + "/players/" + USER + path)).json()[
            "request_payload"
        ]
        assert actual["systemInstruction"] == body["systemInstruction"]
        assert (
            actual["contents"][150] == body["contents"][150]
            and len(actual["contents"]) == 300
        )
        assert actual["contents"][100]["parts"][1]["inlineData"]["data"].startswith(
            "<base64 omitted"
        )
        assert (await c.get(API + "/players/" + USER2 + path)).status_code == 404


@pytest.mark.asyncio
async def test_ge_ledger_history_and_fault_compensation(panel, monkeypatch):
    key = key_for(USER)
    diagnostics.append_usage_record(
        channel="pg",
        model=CARBON,
        caller="old",
        account_id="a",
        protocol="openai",
        stream=False,
        status="ok",
        http_status=200,
        duration_ms=20,
        total_tokens=40,
        ts=time.time() - 5,
    )
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.mock")
    monkeypatch.setattr(capacity, "_ge_admin", lambda: None)
    original = httpx.AsyncClient
    results = iter(
        ["answer", "[Gemini Enterprise skipped this query: blocked]", "error"]
    )

    def upstream(request):
        content = next(results)
        if content == "error":
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 2,
                    "total_tokens": 5,
                },
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(upstream)),
    )
    async with panel as c:
        req = {
            **REWARD,
            "target_mode": "group",
            "group_id": "default",
            "allowed_models": ["ge/*"],
        }
        assert (await c.post(DIRECT, json=req)).json()["recipient_count"] == 2
        for _ in range(3):
            await c.post(
                "/v1/chat/completions",
                headers=auth(key),
                json={
                    "model": "ge/demo",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
        calls = (await c.get(API + "/calls?window=24h")).json()
        assert [r["settlement_label"] for r in calls["items"]] == [
            "0 故障免扣",
            "0 GE跳过",
            "-1 活动包",
            "历史记录",
        ]
        assert (await c.get(API + "/calls?group_by=player&channel=ge")).json()[
            "player_groups"
        ][0]["requests"] == 3
        snap = (await c.get(API + "/capacity")).json()
        assert snap["ge_status"]["used_today"] == 2
        assert snap["models"][-1]["liabilities"]["granted_unspent"] == 9
        overview = (await c.get(API + "/overview?window=24h")).json()
        assert (
            overview["kpis"]["total_requests"] == 4
            and overview["kpis"]["charged_quota_total"] == 1
        )
        fault = await c.post(
            DIRECT,
            json={
                **REWARD,
                "target_mode": "fault_window",
                "fault_window_start": time.time() - 60,
                "fault_window_end": time.time(),
            },
        )
        assert fault.json()["recipient_count"] == 1


@pytest.mark.asyncio
async def test_ge_admin_cache_and_pending_obligations(panel, monkeypatch):
    now = journal.ge_quota_window(time.time())[0] + 3600
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.local.test")
    monkeypatch.setenv("AISTUDIO_GE_ADMIN_KEY", "mock-admin")
    monkeypatch.setattr(capacity, "_ge_cache", (None, 0, None))
    response = httpx.Response(
        200,
        request=httpx.Request("GET", "http://ge.local.test/admin/api/state"),
        json={"quota_daily": 180, "used_today": 60, "skipped_today": 5, "inflight": 1},
    )
    get = MagicMock(return_value=response)
    monkeypatch.setattr(httpx, "get", get)
    async with panel as c:
        pool = (
            await c.post(
                API + "/pools",
                json={
                    "title": "企业池",
                    "draw_at": time.time() + 7200,
                    "winner_count": 3,
                    "reward_total_requests": 2,
                    "allowed_models": ["ge/*"],
                },
            )
        ).json()
        assert (
            await c.post(
                API + "/redeem-codes",
                json={**REWARD, "allowed_models": ["ge/*"], "max_claims": 3},
            )
        ).is_success
        data = (await c.get(API + "/capacity")).json()
        assert (
            data["ge_status"]["source"] == "ge_admin_api"
            and data["ge_status"]["remaining_today"] == 120
        )
        assert data["models"][-1]["liabilities"]["outstanding_total"] == 21
        preview = (
            await c.post(
                API + "/issuance/preview",
                json={
                    **REWARD,
                    "allowed_models": ["ge/*"],
                    "exclude_pool_id": pool["id"],
                    "recipient_count": 3,
                },
            )
        ).json()
        assert preview["targets"][0]["existing_outstanding"] == 15
        assert get.call_count == 1


def test_discord_caller_labels_preserve_any_player_username():
    from aistudio_api.distribution.diagnostics import safe_caller_label

    for name in (
        "dadaluozi (@dadaluozi_34019)",
        "@rkmydca",
        "Estella (@estella.yy)",
        "run🎄\ufe0f\u200d◟(˶> ᎑ <˶)◞🎄 (@run0529)",
        "alice@gmail.com",
        "super_long_ascii_username_over_32_characters_123456",
        "anonymous",
    ):
        assert safe_caller_label(name) == name
    assert safe_caller_label("") == "default"


def _beijing(ts):
    return datetime.fromisoformat(ts).replace(tzinfo=journal.BJT).timestamp()


@pytest.mark.parametrize(
    "start,end",
    [
        ("2026-12-20 16:00", "2026-12-21 16:00"),
        ("2026-07-01 15:00", "2026-07-02 15:00"),
        ("2026-03-08 16:00", "2026-03-09 15:00"),
        ("2026-11-01 15:00", "2026-11-02 16:00"),
    ],
)
def test_ge_calendar_day(start, end):
    a, b = _beijing(start), _beijing(end)
    for ts in (a, a + 10 * 3600, b - 0.01):
        assert journal.ge_quota_window(ts) == (a, b)
    assert journal.ge_quota_window(b)[0] == b


def test_ge_summer_snapshot_and_admin_fallback(monkeypatch):
    now = _beijing("2026-07-02 17:00")
    reset = _beijing("2026-07-03 15:00")
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(capacity, "account_stats", lambda state: {})
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "off")
    monkeypatch.setattr(capacity, "_ge_cache", (None, 0, None))
    for n, stamp in enumerate(("14:59", "15:00", "15:30", "16:00")):
        journal.persist(
            {
                "request_id": str(n),
                "started_at": _beijing("2026-07-02 " + stamp),
                "discord_id": None,
                "caller": "external",
                "channel": "ge",
                "base_model": "ge/demo",
                "status": "ok",
                "total_tokens": 50,
                "settlement_delta": -1,
                "settlement_status": "charged",
            }
        )
    snap = capacity.snapshot(runtime_state)
    ge = snap["models"][-1]
    assert snap["ge_status"]["used_today"] == 3
    assert snap["ge_status"]["next_reset_at"] == reset
    assert ge["supply"]["sample_count"] == 3
    assert ge["liabilities"]["player_consumed_today"] == 3
    monkeypatch.setenv("AISTUDIO_GE_BASE_URL", "http://ge.local.test")
    for provided in (0, -1, reset + 13):
        monkeypatch.setattr(capacity, "_ge_cache", (None, 0, None))
        response = httpx.Response(
            200,
            request=httpx.Request("GET", "http://ge.local.test"),
            json={
                "next_reset_at": provided,
                "settings": {"timezone": "Asia/Shanghai"},
                "today_total": {"ok": 7, "skipped": 1},
            },
        )
        monkeypatch.setattr(httpx, "get", MagicMock(return_value=response))
        state = capacity.ge_state([], now)
        assert state["used_today"] == 8
        assert state["next_reset_at"] == (provided if provided > 0 else reset)


@pytest.mark.parametrize("yaml_account", [True, False])
async def test_unified_account_lifecycle(panel, yaml_account):
    name = "梦宇/会干活(测试版) #1"
    db.upsert_verified_user(discord_id=USER, username="Yu", display_name=name)
    token = db.create_managed_token(
        name=name,
        allowed_models=[CARBON],
        quota_requests=4,
        model_quotas={CARBON: 3},
        max_concurrency=3,
        rpm_limit=30,
        persist_to_config=yaml_account,
        expires_at=time.time() + 7200,
    )
    uid = token["player_id"]
    assert uid.startswith("acct:") and "/" not in uid
    assert players.token_for(token["key"])["player_id"] == uid
    assert players.token_for(name)["player_id"] == uid
    assert players.token_for(USER)["player_id"] == USER
    for i, owner in enumerate((None, "", USER, uid)):
        journal.persist(
            {
                "request_id": f"legacy{i}",
                "started_at": time.time() - 10 + i,
                "discord_id": owner,
                "caller": diagnostics.safe_caller_label(name),
                "channel": "pg",
                "requested_model": CARBON,
                "base_model": CARBON,
                "status": "error",
                "http_status": 503,
                "error_message": "test",
                "settlement_status": "free_fault",
                "settlement_label": "free",
                "settlement_delta": 0,
                "failure_slot_id": f"slot_{i}",
            }
        )
    account = f"{API}/accounts/{uid}"
    url = f"{API}/players/{uid}"
    alias = f"{API}/players/{quote(name, safe='')}"
    async with panel as c:
        listed = (await c.get(API + "/players?filter=external")).json()
        assert listed["total"] == 1
        assert listed["items"][0]["errors_24h"] == 3
        assert (await c.get(API + "/players")).json()["items"][0]["player_id"] == uid
        assert (await c.get(API + "/players?filter=discord")).json()["total"] == 2
        assert (await c.get(alias)).json()["player"]["player_id"] == uid
        data = (await c.get(url)).json()
        assert len(data["recent_calls"]) == 3
        assert {r["slot_id"] for r in data["failure_slots"]} == {
            "slot_0",
            "slot_1",
            "slot_3",
        }
        assert len((await c.get(f"{API}/players/{USER}")).json()["recent_calls"]) == 1
        sim = (await c.post(alias + "/simulate", json={"model": CARBON})).json()
        assert sim["allowed"] and sim["remaining_in_source"] == 3
        assert not (await c.get(url)).json()["ip_records"]
        req = players.request_as(token, "POST")
        enforcer.acquire_token_lease(req, CARBON).settle(True)
        reward = {**REWARD, "allowed_models": ["ge/*"], "player_identifiers": [uid]}
        assert (await c.post(DIRECT, json=reward)).json()["recipient_count"] == 1
        grant = (await c.post(url + "/simulate", json={"model": "ge/demo"})).json()
        assert grant["allowed"] and grant["funding_source"] == "grant"
        assert any(
            t["key"] == token["key"] for t in ge_channel._collect_ge_eligible_keys()
        )
        enforcer.acquire_token_lease(req, "ge/demo").settle(True)
        headers = {
            "X-Real-IP": "192.0.2.72",
            "CF-IPCountry": "CA",
            "User-Agent": "SillyTavern/1.0",
            "X-Device-ID": "test-device",
        }
        for key in (token["key"], key_for(USER)):
            for marker in ("a", "b", "a"):
                r = await c.post(
                    "/v1/chat/completions",
                    headers={**auth(key), **headers},
                    json={
                        "model": "denied-model",
                        "messages": [{"role": "user", "content": marker}],
                    },
                )
                assert r.status_code in (403, 429)
        data = (await c.get(url)).json()
        assert data["player"]["last_ip"] == "192.0.2.72"
        assert data["player"]["last_ip_country"] == "CA"
        assert data["player"]["last_ua_summary"] == "SillyTavern"
        assert data["player"]["last_ip_source"] == "api_call"
        assert data["player"]["last_ip_at"]
        assert data["player"]["shared_device_user_count"] == 1
        assert data["player"]["shared_ip_user_count"] == 1
        assert data["recent_calls"][0]["discord_id"] == uid
        assert data["grants"][0]["used_requests"] == 1
        assert len(data["rp_samples"]) == 2 and data["rp_samples"][0]["hit_count"] == 2
        sample = "/rp-samples/" + data["rp_samples"][0]["sample_id"]
        assert (await c.get(alias + sample)).status_code == 200
        with db.connect() as conn:
            assert not conn.execute(
                "SELECT 1 FROM verified_users WHERE discord_id=?", (uid,)
            ).fetchone()
        rotated = (await c.post(account + "/rotate")).json()
        assert rotated["player_id"] == uid and rotated["key"] != token["key"]
        assert rotated["used_requests"] == 1 and rotated["used_model_quotas"] == {
            CARBON: 1
        }
        for field in (
            "name",
            "group_id",
            "allowed_models",
            "quota_requests",
            "expires_at",
            "max_concurrency",
            "rpm_limit",
        ):
            assert rotated[field] == token[field]
        assert rotated["active_grants"][0]["id"] == grant["grant_id"]
        assert (await c.get(url + sample)).status_code == 200
        assert (
            await c.get("/v1/models", headers=auth(token["key"]))
        ).status_code == 401
        if yaml_account:
            assert db.get_yaml_token_usage(token["key"]) == (0, {})
        assert (await c.post(API + "/grants/" + grant["grant_id"] + "/revoke")).json()[
            "revoked_requests"
        ] == 4
        assert not (await c.post(url + "/simulate", json={"model": "ge/demo"})).json()[
            "allowed"
        ]
        assert (await c.put(account, json={"enabled": False})).status_code == 200
        assert not (await c.get(API + "/players?filter=has_quota")).json()["total"]
        edited = (
            await c.put(
                account,
                json={
                    "enabled": True,
                    "expires_at": None,
                    "reset_usage": True,
                    "unlimited_quota": True,
                    "model_quotas": {},
                    "quota_requests": 0,
                },
            )
        ).json()
        assert edited["used_requests"] == 0 and edited["expires_at"] is None
        rows = (await c.get(API + "/players?filter=has_quota")).json()["items"]
        assert rows[0]["available_summary"][0]["remaining"] == -1
        assert (await c.post(url + "/simulate", json={"model": CARBON})).json()[
            "remaining_in_source"
        ] == -1
        assert (await c.put(account, json={"name": "new name"})).status_code == 200
        detail = (await c.get(url)).json()
        assert "slot_0" in {r["slot_id"] for r in detail["failure_slots"]}
        assert (await c.delete(f"{API}/accounts/{USER}")).status_code == 403
        assert (await c.delete(account)).status_code == 200
        assert (await c.get(url)).status_code == 404


async def test_issuance_iso_timestamps_and_null_ttl(panel):
    future_iso = datetime.fromtimestamp(time.time() + 7200, journal.BJT).isoformat(
        timespec="seconds"
    )
    async with panel as c:
        prev = await c.post(
            API + "/issuance/preview",
            json={
                "method": "direct",
                "recipient_count": 2,
                "quota_requests": 10,
                "allowed_models": [
                    "gemini-4-neon*",
                    "gemini-4-hydrogen*",
                    "gemini-helium*",
                ],
                "ttl_hours": None,
                "expires_at": future_iso,
            },
        )
        assert prev.status_code == 200, prev.text

        prev_lottery = await c.post(
            API + "/issuance/preview",
            json={
                "method": "lottery",
                "recipient_count": 5,
                "quota_requests": 10,
                "allowed_models": ["gemini-4-neon*"],
                "ttl_hours": 12,
                "draw_at": future_iso,
            },
        )
        assert prev_lottery.status_code == 200, prev_lottery.text

        prev_blank_strings = await c.post(
            API + "/issuance/preview",
            json={
                "method": "direct",
                "recipient_count": 2,
                "quota_requests": 10,
                "allowed_models": ["gemini-4-neon*"],
                "ttl_hours": "   ",
                "expires_at": "",
                "draw_at": "",
            },
        )
        assert prev_blank_strings.status_code == 200, prev_blank_strings.text

        issued = await c.post(
            DIRECT,
            json={
                "source_type": "direct",
                "title": "ISO截止点直充测试",
                "target_mode": "players",
                "player_identifiers": [USER],
                "allowed_models": [
                    "gemini-4-neon*",
                    "gemini-4-hydrogen*",
                    "gemini-helium*",
                ],
                "quota_requests": 30,
                "ttl_hours": None,
                "expires_at": future_iso,
            },
        )
        assert issued.status_code == 200, issued.text
        assert issued.json()["total_quota_issued"] == 30

        missing_both = await c.post(
            DIRECT,
            json={
                "source_type": "direct",
                "title": "空截止时间拦截",
                "target_mode": "players",
                "player_identifiers": [USER],
                "allowed_models": ["gemini-4-neon*"],
                "quota_requests": 10,
                "ttl_hours": None,
                "expires_at": None,
            },
        )
        assert missing_both.status_code == 400

        redeem_resp = await c.post(
            API + "/redeem-codes",
            json={
                "title": "ISO口令截止测试",
                "max_claims": 5,
                "allowed_models": ["gemini-4-neon*"],
                "quota_requests": 10,
                "reward_ttl_hours": 12,
                "expires_at": future_iso,
            },
        )
        assert redeem_resp.status_code == 200, redeem_resp.text


async def test_lottery_history_auto_and_manual_visibility_control(panel):
    now = time.time()
    async with panel as c:
        cfg_resp = await c.get(API + "/pools/settings")
        assert cfg_resp.status_code == 200
        assert cfg_resp.json() == {"history_hide_after_hours": 12.0}

        # 创建两个奖池并立即开奖
        p_old = (
            await c.post(
                API + "/pools",
                json={
                    "title": "存量17小时前开奖池",
                    "mode": "scheduled",
                    "draw_at": now + 600,
                    "winner_count": 5,
                    "allowed_models": [CARBON],
                    "reward_total_requests": 10,
                },
            )
        ).json()
        p_recent = (
            await c.post(
                API + "/pools",
                json={
                    "title": "2小时前开奖池",
                    "mode": "scheduled",
                    "draw_at": now + 600,
                    "winner_count": 5,
                    "allowed_models": [CARBON],
                    "reward_total_requests": 10,
                },
            )
        ).json()
        assert (await c.post(f"{API}/pools/{p_old['id']}/draw-now")).status_code == 200
        assert (
            await c.post(f"{API}/pools/{p_recent['id']}/draw-now")
        ).status_code == 200

        # 模拟存量记录（public_hidden IS NULL）：一个开奖于 17 小时前，一个开奖于 2 小时前
        with db.connect() as conn, conn:
            conn.execute(
                "UPDATE lottery_pools SET drawn_at=?, draw_at=?, public_hidden=NULL WHERE id=?",
                (now - 17 * 3600, now - 17 * 3600, p_old["id"]),
            )
            conn.execute(
                "UPDATE lottery_pools SET drawn_at=?, draw_at=?, public_hidden=NULL WHERE id=?",
                (now - 2 * 3600, now - 2 * 3600, p_recent["id"]),
            )

        # 1. 默认 12 小时自动隐藏：用户前端仅见 2h 池，17h 存量池已自动隐藏；管理后台均保留
        pub1 = (await c.get("/claim/status")).json()["pools"]
        assert [p["id"] for p in pub1] == [p_recent["id"]]

        admin_list = (await c.get(API + "/pools")).json()
        by_id = {p["id"]: p for p in admin_list["items"]}
        assert by_id[p_old["id"]]["public_visible"] is False
        assert by_id[p_old["id"]]["public_visibility"] == "auto"
        assert by_id[p_recent["id"]]["public_visible"] is True
        assert by_id[p_recent["id"]]["public_visibility"] == "auto"

        # 2. 手动隐藏未满 12 小时的历史池 -> 用户前端立即消失，再恢复则回到 auto 可见
        hide_res = await c.post(
            f"{API}/pools/{p_recent['id']}/visibility", json={"hidden": True}
        )
        assert hide_res.status_code == 200
        assert hide_res.json()["public_visible"] is False
        assert hide_res.json()["public_visibility"] == "hidden"
        assert (await c.get("/claim/status")).json()["pools"] == []

        unhide_res = await c.post(
            f"{API}/pools/{p_recent['id']}/visibility", json={"hidden": False}
        )
        assert unhide_res.status_code == 200
        assert unhide_res.json()["public_visible"] is True
        assert unhide_res.json()["public_visibility"] == "auto"
        assert [p["id"] for p in (await c.get("/claim/status")).json()["pools"]] == [
            p_recent["id"]
        ]

        # 3. 手动强制显示已超 12 小时的存量池 -> 用户前端重新可见，再隐藏则消失
        force_show = await c.post(
            f"{API}/pools/{p_old['id']}/visibility", json={"hidden": False}
        )
        assert force_show.status_code == 200
        assert force_show.json()["public_visible"] is True
        assert force_show.json()["public_visibility"] == "visible"
        pub_ids = {p["id"] for p in (await c.get("/claim/status")).json()["pools"]}
        assert pub_ids == {p_old["id"], p_recent["id"]}

        rehide = await c.post(
            f"{API}/pools/{p_old['id']}/visibility", json={"hidden": True}
        )
        assert rehide.status_code == 200
        assert rehide.json()["public_visible"] is False

        # 4. 调整全局自动隐藏时长为 1 小时 -> 2 小时前的自动池也自动隐藏；非法值返 400
        bad_cfg = await c.put(
            API + "/pools/settings", json={"history_hide_after_hours": -1}
        )
        assert bad_cfg.status_code == 400

        upd_cfg = await c.put(
            API + "/pools/settings", json={"history_hide_after_hours": 1.0}
        )
        assert upd_cfg.status_code == 200
        assert upd_cfg.json() == {"history_hide_after_hours": 1.0}
        assert (await c.get("/claim/status")).json()["pools"] == []


@pytest.mark.asyncio
async def test_call_admission_pause_custom_message(panel):
    async with panel as c:
        await c.post(DIRECT, json={**REWARD, "player_identifiers": [USER]})
        ukey = key_for(USER)

        init_state = (await c.get(API + "/calls/pause")).json()
        assert init_state["paused"] is False

        custom_msg = "服务器正在维护升级，大约 10 分钟后恢复哦～"
        paused_res = await c.put(
            API + "/calls/pause",
            json={"paused": True, "message": custom_msg},
        )
        assert paused_res.status_code == 200
        assert paused_res.json()["paused"] is True
        assert paused_res.json()["message"] == custom_msg

        # 1. OpenAI /v1/chat/completions 被 503 拒绝并返回自定义文字，不扣额度、不写失败槽
        r_oai = await c.post(
            "/v1/chat/completions",
            headers=auth(ukey),
            json={
                "model": CARBON,
                "messages": [{"role": "user", "content": "测试暂停拦截"}],
            },
        )
        assert r_oai.status_code == 503
        err_oai = r_oai.json()["error"]
        assert err_oai["message"] == custom_msg
        assert err_oai["code"] == "calls_temporarily_paused"

        # 2. Gemini 原生 :generateContent 同样返回 503 与自定义文字
        r_gem = await c.post(
            f"/v1beta/models/{CARBON}:generateContent",
            headers=auth(ukey),
            json={"contents": [{"role": "user", "parts": [{"text": "测试暂停"}]}]},
        )
        assert r_gem.status_code == 503
        assert r_gem.json()["error"]["message"] == custom_msg

        # 3. GET /v1/models 列表刷新与后台 simulate 诊断不受影响，管理员主密钥亦不受限
        assert (await c.get("/v1/models", headers=auth(ukey))).status_code == 200
        sim = (
            await c.post(f"{API}/players/{USER}/simulate", json={"model": CARBON})
        ).json()
        assert sim["allowed"] is True and sim["remaining_in_source"] == 5
        admin_lease = enforcer.acquire_token_lease(
            players.request_as({"key": "test-admin"}, "POST"), CARBON
        )
        assert admin_lease.policy.is_admin is True

        # 4. /calls 返回当前暂停状态且记录为 0 暂停接单 (rejected)，不产生上游失败槽
        calls_data = (await c.get(API + "/calls")).json()
        assert calls_data["admission_pause"]["paused"] is True
        assert calls_data["admission_pause"]["message"] == custom_msg
        latest_call = calls_data["items"][0]
        assert latest_call["status"] == "rejected"
        assert latest_call["http_status"] == 503
        assert latest_call["settlement_status"] == "free_paused"
        assert latest_call["settlement_label"] == "0 暂停接单"
        assert latest_call["settlement_delta"] == 0
        assert latest_call["attempt_count"] == 0
        pdetail = (await c.get(f"{API}/players/{USER}")).json()
        assert pdetail["failure_slots"] == []
        assert pdetail["grants"][0]["used_requests"] == 0

        # 5. Overview 顶部告警提示已暂停
        ov = (await c.get(API + "/overview")).json()
        assert any(a["code"] == "calls_paused" for a in ov["alerts"])

        # 6. 热更新文案与恢复接单
        updated_msg = "维护延长 5 分钟，马上好啦！"
        await c.put(API + "/calls/pause", json={"paused": True, "message": updated_msg})
        r_oai2 = await c.post(
            "/v1/chat/completions",
            headers=auth(ukey),
            json={"model": CARBON, "messages": [{"role": "user", "content": "再试"}]},
        )
        assert r_oai2.status_code == 503
        assert r_oai2.json()["error"]["message"] == updated_msg

        resumed = (
            await c.put(
                API + "/calls/pause", json={"paused": False, "message": updated_msg}
            )
        ).json()
        assert resumed["paused"] is False
        assert resumed["message"] == updated_msg
        user_lease = enforcer.acquire_token_lease(
            players.request_as({"key": ukey}, "POST"), CARBON
        )
        user_lease.release()


@pytest.mark.asyncio
async def test_public_notes_library(panel):
    url = API + "/public-pool/notes"
    async with panel as client:

        async def add(text, **kwargs):
            res = await client.post(url, json={"content": text, **kwargs})
            assert res.status_code == 200
            return res.json()

        async def notes(**query):
            return (await client.get(url, params=query)).json()["items"]

        for content in ("\n ", "云" * 21):
            assert (
                await client.post(url, json={"content": content})
            ).status_code == 400
        first = await add("早\n安")
        assert first["content"] == "早安" and first["author"] == "公益站寄语"
        assert first["expires_at"] - first["created_at"] == pytest.approx(86400, abs=1)
        path = f"{url}/{first['id']}"
        edited = await client.put(
            path,
            json={
                "author": "小明",
                "model": CARBON,
                "amount": 3,
                "content": "晚安",
                "expires_at": None,
            },
        )
        assert edited.json()["expires_at"] is None
        for term in ("小明", "晚安", CARBON.upper()):
            assert [row["id"] for row in await notes(q=term, status="active")] == [
                first["id"]
            ]
        assert not await notes(q="早安")
        assert (await client.put(path, json={"expires_at": 1})).json()[
            "content"
        ] == "晚安"
        assert not await notes(status="active")
        assert len(await notes(status="expired")) == 1
        assert (await client.delete(path)).status_code == 200
        assert (await client.delete(path)).status_code == 404
        ids = [(await add(text))["id"] for text in ("一", "二")]
        await add("长期", expires_at=None)
        await add("过期", expires_at=1)
        for invalid in ({}, {"ids": []}, {"ids": ids, "scope": "all"}):
            assert (await client.post(url + "/clear", json=invalid)).status_code == 400
        for body, count in [
            ({"ids": ids}, 2),
            ({"scope": "expired"}, 1),
            ({"scope": "active"}, 1),
        ]:
            assert (await client.post(url + "/clear", json=body)).json()[
                "deleted"
            ] == count
        await add("甲")
        await add("乙", expires_at=1)
        assert (await client.post(url + "/clear", json={"scope": "all"})).json()[
            "deleted"
        ] == 2
        assert not await notes()


@pytest.mark.asyncio
async def test_public_pool_admin_and_capacity(panel, monkeypatch):
    monkeypatch.setattr(capacity, "account_stats", lambda state: {})
    monkeypatch.setattr(capacity, "_ge_admin", lambda: None)
    url = API + "/public-pool"
    async with panel as client:
        for path in [
            "/health",
            "/claim",
            "/claim/status",
            API + "/available-models",
            API + "/capacity",
        ]:
            assert (await client.get(path)).status_code == 200
        saved = await client.put(url, json={"model_limits": {CARBON: {"rpm_limit": 1}}})
        assert saved.status_code == 200
        assert saved.json()["models"][0]["remaining"] == 0
        assert (
            await client.post(url + "/add", json={"model": CARBON, "amount": 0})
        ).status_code == 400
        added = await client.post(
            url + "/add",
            json={"model": CARBON + "-假流式:xhigh", "amount": 5, "expires_at": None},
        )
        assert added.json()["models"][0]["remaining"] == 5
        capacity_data = (await client.get(API + "/capacity")).json()
        carbon = next(r for r in capacity_data["models"] if r["model"] == CARBON)
        assert carbon["liabilities"]["public_pool_unspent"] == 5
        assert carbon["liabilities"]["outstanding_total"] == 5
        cleared = await client.post(url + "/clear", json={"model": CARBON})
        assert cleared.json()["models"][0]["remaining"] == 0


async def test_pool_group_actions_and_conflicts(panel, monkeypatch):
    now = lottery.quota_day_end(time.time()) - 1800
    monkeypatch.setattr(time, "time", lambda: now)
    url = API + "/public-pool"
    neon = "gemini-4-neon"
    group = {
        "name": "4C / 4N",
        "models": [CARBON, neon],
        "daily_amount": 12,
        "model_amounts": {neon: 5},
        "auto_drop_enabled": True,
    }
    async with panel as client:
        conflict = await client.put(
            url,
            json={"groups": [group, {"name": "重复", "models": [CARBON + "-流式"]}]},
        )
        assert conflict.status_code == 400 and "不能同时属于" in conflict.text
        for bad in [
            {"drop_time_bjt": "24:00"},
            {"drop_time_bjt": "8:01"},
            {"id": "a/b"},
            {"model_amounts": {"other": 3}},
        ]:
            assert (
                await client.put(url, json={"groups": [{**group, **bad}]})
            ).status_code == 400
        data = (await client.put(url, json={"groups": [group]})).json()
        saved = data["groups"][0]
        assert saved["drop_time_bjt"] == "16:01" and not saved["last_drop_date"]
        group_url = url + "/groups/" + saved["id"]
        assert (await client.post(url + "/groups/missing/topup")).status_code == 404
        for model, n in [(CARBON, 4), (neon, 7), ("other", 2)]:
            assert (
                await client.post(url + "/add", json={"model": model, "amount": n})
            ).is_success
        for _ in range(2):
            data = (await client.post(group_url + "/topup")).json()
            assert {r["model"]: r["remaining"] for r in data["models"]} == {
                CARBON: 12,
                neon: 7,
                "other": 2,
            }
            assert not data["groups"][0]["last_drop_date"]
        data = (await client.post(group_url + "/clear")).json()
        assert {r["model"]: r["remaining"] for r in data["models"]} == {
            CARBON: 0,
            neon: 0,
            "other": 2,
        }
        now += 1860
        data = (await client.get(url)).json()
        assert {r["model"]: r["remaining"] for r in data["models"]} == {
            CARBON: 12,
            neon: 5,
        }
        assert (
            data["groups"][0]["last_drop_date"]
            == datetime.fromtimestamp(now, journal.BJT).date().isoformat()
        )


def test_capacity_isolates_quota_days_and_previews_net_topup(panel, monkeypatch):
    reset = lottery.quota_day_end(time.time())
    now = reset - 3600
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(capacity, "_ge_admin", lambda: None)
    stats = {
        "spent": {"today_models": {CARBON: {"requests": 149}}},
        "locked": {"model_cooldowns": {CARBON: 99999}},
        "cooling": {"model_cooldowns": {CARBON: 60}},
        "offline": {"offline": True},
        "disabled": {"enabled": False},
        "expired": {"session_expired": True},
        "verify": {"needs_verification": True},
    }
    monkeypatch.setattr(
        capacity,
        "account_stats",
        lambda state: {k: dict(v, tier="Ultra") for k, v in stats.items()},
    )
    diagnostics.append_usage_record(
        channel="pg",
        model=CARBON,
        caller="Yu",
        account_id="spent",
        protocol="openai",
        stream=False,
        status="ok",
        http_status=200,
        duration_ms=1,
        total_tokens=200000,
    )
    public_pool.add(public_pool.Credit(model=CARBON, amount=11, expires_at=reset))
    public_pool.add(public_pool.Credit(model=CARBON, amount=4, expires_at=None))
    for expiry in [reset, reset + 86400]:
        issuance.create_code(
            issuance.Campaign(**REWARD, max_claims=1, expires_at=expiry)
        )
        issuance.direct(
            issuance.Direct(**REWARD, player_identifiers=[USER], expires_at=expiry)
        )
    before = capacity.snapshot(runtime_state)["models"][0]
    assert before["liabilities"]["outstanding_total"] == 35
    group = public_pool.PublicPoolGroup(
        name="自动", models=[CARBON], daily_amount=40, auto_drop_enabled=True
    )
    public_pool.configure(public_pool.Settings(groups=[group]))
    params = {
        "title": "预排",
        "winner_count": 3,
        "reward_total_requests": 10,
        "allowed_models": [CARBON],
        "draw_at": reset + 60,
    }
    scheduled = lottery.create_pool(params)
    lottery.create_pool(
        {**params, "mode": "instant", "signup_start_at": reset, "winner_count": 1}
    )
    lottery.create_pool({**params, "draw_at": reset + 86400, "winner_count": 5})
    after = capacity.snapshot(runtime_state)["models"][0]
    assert after["evaluation"] == before["evaluation"]
    assert after["liabilities"] == {
        **before["liabilities"],
        "next_window_pending": 30 + 10 + 36,
    }
    assert after["liabilities"]["pending_lottery"] == 0
    payload = {
        "allowed_models": [CARBON],
        "recipient_count": 1,
        "draw_at": reset + 60,
        "ttl_hours": 1,
    }
    preview = capacity.preview(
        runtime_state, capacity.Preview(**payload, quota_requests=20)
    )
    assert preview["evaluates_next_period"] and preview["period_note"]
    assert preview["today_window_fraction"] == 1
    (target,) = preview["targets"]
    assert target["effective_remaining"] == 300  # 3 accounts x min(150, 20M / 200k)
    assert target["existing_outstanding"] == 4 + 5 + 5 + 76
    assert target["after_safe_to_issue"] == 160 and target["verdict"] == "green"
    edited = capacity.preview(
        runtime_state,
        capacity.Preview(
            **payload,
            method="public_pool_topup",
            model_quotas={CARBON: 40},
            exclude_public_group_id=group.id,
        ),
    )
    assert edited["projected_issuance"] == 36
    assert edited["targets"][0]["existing_outstanding"] == 54
    assert edited["targets"][0]["projected_outstanding"] == 90
    edited = capacity.preview(
        runtime_state,
        capacity.Preview(**payload, quota_requests=20, exclude_pool_id=scheduled["id"]),
    )
    assert edited["targets"][0]["existing_outstanding"] == 60
    far = capacity.preview(
        runtime_state,
        capacity.Preview(**{**payload, "draw_at": reset + 86400}, quota_requests=20),
    )
    assert far["targets"][0]["existing_outstanding"] == 4 + 50 + 36
    group.drop_time_bjt = "15:30"
    public_pool.configure(public_pool.Settings(groups=[group]))
    today = capacity.snapshot(runtime_state)["models"][0]["liabilities"]
    assert today["pending_schedule"] == 25 and today["outstanding_total"] == 60
    assert today["next_window_pending"] == 40


def test_channel_reset_boundaries_are_independent(panel, monkeypatch):
    reset = lottery.quota_day_end(time.time())
    now = reset - 3600
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(
        capacity, "account_stats", lambda state: {"one": {"tier": "Ultra"}}
    )
    monkeypatch.setattr(
        capacity,
        "_ge_admin",
        lambda: {
            "quota_daily": 180,
            "used_today": 178,
            "remaining_today": 2,
            "inflight": 0,
            "next_reset_at": reset - 1800,
        },
    )
    donor = "donor-carbon"
    monkeypatch.setattr(
        capacity.external_channel,
        "slots",
        lambda: [
            {
                "model_id": donor,
                "status": "ok",
                "max_requests": 90,
                "used_requests": 50,
                "max_tokens": 0,
                "used_tokens": 0,
                "inflight": 0,
            }
        ],
    )
    models = [CARBON, "ge/" + CARBON, donor]
    lottery.create_pool(
        {
            "title": "多渠道",
            "draw_at": reset - 900,
            "allowed_models": models,
            "reward_total_requests": 10,
        }
    )
    snap = {
        r["channel"]: r["liabilities"]
        for r in capacity.snapshot(runtime_state)["models"]
        if r["model"] in [CARBON, "ge/*", donor]
    }
    assert (
        snap["ge"]["pending_lottery"] == 0 and snap["ge"]["next_window_pending"] == 10
    )
    for channel in ["pg", "ext"]:
        assert (
            snap[channel]["pending_lottery"] == 10
            and snap[channel]["next_window_pending"] == 0
        )
    data = capacity.preview(
        runtime_state,
        capacity.Preview(
            allowed_models=models,
            recipient_count=1,
            quota_requests=10,
            draw_at=reset - 900,
        ),
    )
    assert data["evaluates_next_period"]
    assert {r["channel"]: r["effective_remaining"] for r in data["targets"]} == {
        "pg": 150,
        "ge": 180,
        "ext": 40,
    }
    assert all(r["existing_outstanding"] == 10 for r in data["targets"])


def test_equivalent_api_pricing_valuation(monkeypatch):
    from aistudio_api.distribution import pricing

    monkeypatch.setattr(
        db,
        "external_upstreams",
        {"donor_4c": [{"model_id": "donor_4c", "target_model": CARBON}]},
    )
    rows = [
        # Carbon > 200k long input (250k prompt, 50k cached -> 200k * $4 + 50k * $0.5 = $0.825)
        # + output (8k comp + 2k reasoning = 10k * $12 = $0.12) => $0.945
        {
            "status": "ok",
            "channel": "pg",
            "base_model": CARBON,
            "prompt_tokens": 250_000,
            "cached_tokens": 50_000,
            "completion_tokens": 8_000,
            "reasoning_tokens": 2_000,
            "total_tokens": 260_000,
        },
        # GE Hydrogen (pro tier <= 200k: 100k * $1.25 + 10k * $10 = $0.125 + $0.10 = $0.225)
        {
            "status": "ok",
            "channel": "ge",
            "base_model": "ge/gemini-4-hydrogen",
            "prompt_tokens": 100_000,
            "cached_tokens": 0,
            "completion_tokens": 10_000,
            "reasoning_tokens": 0,
            "total_tokens": 110_000,
        },
        # External donor mapped to Carbon via target_model (50k * $2 + 5k * $12 = $0.10 + $0.06 = $0.16)
        {
            "status": "ok",
            "channel": "ext",
            "base_model": "donor_4c",
            "prompt_tokens": 50_000,
            "cached_tokens": 0,
            "completion_tokens": 5_000,
            "reasoning_tokens": 0,
            "total_tokens": 55_000,
        },
        # Failed call should not be billed as delivered equivalent API value
        {
            "status": "error",
            "channel": "ge",
            "base_model": "ge/gemini-4-argon",
            "prompt_tokens": 80_000,
            "cached_tokens": 0,
            "completion_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 80_000,
        },
    ]
    summary = pricing.summarize_window_costs(rows, overrides={})
    assert summary["pg_cost_usd"] == pytest.approx(0.945)
    assert summary["ge_cost_usd"] == pytest.approx(0.225)
    assert summary["ext_cost_usd"] == pytest.approx(0.16)
    assert summary["equivalent_cost_usd"] == pytest.approx(1.33)
    assert pricing.model_rates("chaos_mio的4c", {}) == (2.0, 4.0, 0.5, 12.0)
    assert pricing.model_rates("gemini-4-neon", {}) == (0.30, 0.30, 0.075, 2.50)
