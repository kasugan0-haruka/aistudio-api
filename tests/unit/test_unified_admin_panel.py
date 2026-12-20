"""Track A contract at the HTTP boundary, isolated from real accounts and GE."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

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
    ge_channel,
    lottery,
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
