from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.state import runtime_state
from aistudio_api.application import account_rotator, cookie_keepalive
from aistudio_api.application.account_service import AccountService
from aistudio_api.config import settings
from aistudio_api.infrastructure.account import (
    account_prober,
    credential_cache,
    extension_bridge,
)
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.config import invalidate_config_cache
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils import request_dumper


def _sample_cookies(
    *,
    sapisid: str = "sap_anchor_1",
    sid: str = "sid_1",
    psidts: str = "psidts_init",
    lsid: str = "lsid_seed_1",
) -> list[dict[str, object]]:
    return [
        {"name": "SAPISID", "value": sapisid, "domain": ".google.com"},
        {"name": "SID", "value": sid, "domain": ".google.com"},
        {"name": "HSID", "value": "hsid_1", "domain": ".google.com"},
        {"name": "SSID", "value": "ssid_1", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": psidts, "domain": ".google.com"},
        {"name": "LSID", "value": lsid, "domain": "accounts.google.com"},
    ]


@pytest.fixture
def isolated_pool_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    accounts_dir = data_dir / "accounts"
    cfg_path = tmp_path / "config.yaml"
    rot_state_path = data_dir / "rotator_state.json"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        "logging:\n  level: INFO\n"
        "cookie_keepalive:\n"
        "  enabled: true\n"
        "  interval_minutes: 7\n"
        "  extension_interval_minutes: 5\n"
        "  refresh_on_expired: true\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AISTUDIO_ROTATOR_STATE_FILE", str(rot_state_path))
    monkeypatch.setattr(settings, "config_file", str(cfg_path))
    monkeypatch.setattr(settings, "data_dir", str(data_dir))
    monkeypatch.setattr(settings, "rotator_state_file", str(rot_state_path))
    monkeypatch.setattr(settings, "proxy_url", None)
    monkeypatch.setattr(settings, "web_password", None)
    invalidate_config_cache()

    cookie_keepalive.reset_keepalive_state()
    extension_bridge.reset_runtime_state()

    store = AccountStore(accounts_dir=accounts_dir)
    service = AccountService(store)
    rotator = account_rotator.AccountRotator(store)
    ai_client = AIStudioClient()

    orig_service = runtime_state.account_service
    orig_rotator = runtime_state.rotator
    orig_client = runtime_state.client

    runtime_state.account_service = service
    runtime_state.rotator = rotator
    runtime_state.client = ai_client

    try:
        yield {
            "tmp_path": tmp_path,
            "data_dir": data_dir,
            "cfg_path": cfg_path,
            "store": store,
            "service": service,
            "rotator": rotator,
            "client": ai_client,
        }
    finally:
        cookie_keepalive.reset_keepalive_state()
        extension_bridge.reset_runtime_state()
        runtime_state.account_service = orig_service
        runtime_state.rotator = orig_rotator
        runtime_state.client = orig_client
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_extension_cors_and_bearer_web_auth(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "web_password", "top_secret_admin")
    ext_origin = f"chrome-extension://{extension_bridge.EXTENSION_ID}"
    moz_origin = "moz-extension://12345678-abcd-ef00-1111-222233334444"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as cli:
        # 1. Chrome extension preflight OPTIONS /pool/* succeeds with 204 before auth check
        opt_resp = await cli.options(
            "/pool/extension/sync",
            headers={
                "Origin": ext_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Authorization",
            },
        )
        assert opt_resp.status_code == 204
        assert opt_resp.headers["access-control-allow-origin"] == ext_origin
        assert (
            opt_resp.headers["access-control-allow-methods"]
            == "GET, POST, PUT, DELETE, OPTIONS"
        )
        assert (
            opt_resp.headers["access-control-allow-headers"]
            == "Content-Type, Authorization, x-goog-api-key, x-api-key"
        )
        assert opt_resp.headers["access-control-max-age"] == "600"

        # 2. Firefox extension origin also gets exact 204 CORS headers
        moz_resp = await cli.options(
            "/pool/extension/wait",
            headers={"Origin": moz_origin},
        )
        assert moz_resp.status_code == 204
        assert moz_resp.headers["access-control-allow-origin"] == moz_origin

        # 3. Non-extension web origin NEVER receives CORS headers on /pool/*
        evil_opt = await cli.options(
            "/pool/extension/sync",
            headers={"Origin": "http://evil.example"},
        )
        assert "access-control-allow-origin" not in evil_opt.headers

        evil_post = await cli.post(
            "/pool/extension/sync",
            headers={
                "Origin": "http://evil.example",
                "Authorization": "Bearer top_secret_admin",
            },
            json={"cookies": []},
        )
        assert evil_post.status_code == 200
        assert "access-control-allow-origin" not in evil_post.headers

        # 4. Unauthenticated POST /pool/extension/sync returns 401 when auth_enabled is True
        unauth_resp = await cli.post(
            "/pool/extension/sync",
            headers={"Origin": ext_origin},
            json={"cookies": _sample_cookies()},
        )
        assert unauth_resp.status_code == 401
        assert unauth_resp.headers["access-control-allow-origin"] == ext_origin

        # 5. Authenticated POST /pool/extension/sync with Bearer <web_password> succeeds
        auth_resp = await cli.post(
            "/pool/extension/sync",
            headers={
                "Origin": ext_origin,
                "Authorization": "Bearer top_secret_admin",
            },
            json={"cookies": _sample_cookies()},
        )
        assert auth_resp.status_code == 200
        assert auth_resp.headers["access-control-allow-origin"] == ext_origin
        assert auth_resp.json()["ok"] is True

        # 6. SPA navigation middleware never hijacks /pool/* even with text/html Accept
        html_accept_resp = await cli.get(
            "/pool/cookies",
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Authorization": "Bearer top_secret_admin",
            },
        )
        assert html_accept_resp.status_code == 200
        assert "config" in html_accept_resp.json()


@pytest.mark.asyncio
async def test_pool_cookies_schema_update_and_wait_config_notification(
    isolated_pool_env: dict[str, object],
):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as cli:
        get_resp = await cli.get("/pool/cookies")
        assert get_resp.status_code == 200
        body = get_resp.json()
        assert body["config"] == {
            "enabled": True,
            "interval_minutes": 7,
            "extension_interval_minutes": 5,
            "refresh_on_expired": True,
        }
        assert isinstance(body["rows"], list)

        # Start long-poll wait on an extension instance, then update /pool/cookies
        wait_task = asyncio.create_task(
            cli.get(
                "/pool/extension/wait",
                params={
                    "timeout": "10",
                    "version": "2.2.0",
                    "browser": "edge",
                    "instance_id": "br_cfg_notify",
                    "browser_label": "Edge Profile 1",
                },
            )
        )
        await asyncio.sleep(0.05)

        put_resp = await cli.put(
            "/pool/cookies",
            json={
                "enabled": True,
                "interval_minutes": 15,
                "extension_interval_minutes": 9,
                "refresh_on_expired": False,
            },
        )
        assert put_resp.status_code == 200
        put_data = put_resp.json()
        assert put_data["ok"] is True
        assert put_data["config"]["interval_minutes"] == 15
        assert put_data["config"]["extension_interval_minutes"] == 9
        assert put_data["config"]["refresh_on_expired"] is False

        wait_resp = await asyncio.wait_for(wait_task, timeout=2.0)
        assert wait_resp.status_code == 200
        cmd = wait_resp.json()
        assert cmd["config_updated"] is True
        assert cmd["refresh_requested"] is False

        # Verify invalid ranges and unknown fields return HTTP 400
        bad_resp = await cli.put("/pool/cookies", json={"interval_minutes": 0})
        assert bad_resp.status_code == 400
        bad_ext = await cli.put(
            "/pool/cookies", json={"extension_interval_minutes": 300}
        )
        assert bad_ext.status_code == 400
        bad_key = await cli.put("/pool/cookies", json={"unknown_field": 1})
        assert bad_key.status_code == 400


@pytest.mark.asyncio
async def test_multi_instance_command_pairing_and_partial_timeout(
    isolated_pool_env: dict[str, object],
):
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    acc = service.save_account_from_cookies(
        name="Fast Browser Account",
        email="fast@example.test",
        storage_state={"cookies": _sample_cookies(sapisid="sap_fast")},
        auth_user="0",
        cookie_id="cid_fast",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as cli:
        # Both br_fast and br_slow connect to long-poll
        wait_fast = asyncio.create_task(
            cli.get(
                "/pool/extension/wait",
                params={
                    "timeout": "5",
                    "version": "2.2.0",
                    "browser": "chrome",
                    "instance_id": "br_fast",
                    "browser_label": "Chrome Fast",
                },
            )
        )
        wait_slow = asyncio.create_task(
            cli.get(
                "/pool/extension/wait",
                params={
                    "timeout": "5",
                    "version": "2.2.0",
                    "browser": "edge",
                    "instance_id": "br_slow",
                    "browser_label": "Edge Slow",
                },
            )
        )
        await asyncio.sleep(0.05)

        # Trigger refresh across all connected instances with a short timeout (0.35s)
        trigger_task = asyncio.create_task(
            extension_bridge.request_refresh(
                force_tab=False,
                mode="update_only",
                reason="manual",
                timeout=0.35,
            )
        )

        resp_fast, resp_slow = await asyncio.wait_for(
            asyncio.gather(wait_fast, wait_slow), timeout=2.0
        )
        cmd_fast = resp_fast.json()
        cmd_slow = resp_slow.json()
        assert cmd_fast["refresh_requested"] is True
        assert cmd_slow["refresh_requested"] is True
        rid_fast = cmd_fast["request_id"]
        rid_slow = cmd_slow["request_id"]
        assert rid_fast != rid_slow

        # Mismatched instance_id reporting rid_fast MUST NOT resolve br_fast's command
        await cli.post(
            "/pool/extension/report",
            json={
                "request_id": rid_fast,
                "instance_id": "br_slow",
                "ok": False,
                "logged_in": False,
                "message": "wrong instance",
            },
        )
        assert not trigger_task.done()

        # br_fast delivers valid cookies for its own rid_fast, while br_slow never responds (times out)
        sync_resp = await cli.post(
            "/pool/extension/sync",
            json={
                "cookies": _sample_cookies(
                    sapisid="sap_fast", psidts="psidts_rotated_fast"
                ),
                "request_id": rid_fast,
                "instance_id": "br_fast",
                "browser_hint": "chrome",
                "browser_label": "Chrome Fast",
                "extension_version": "2.2.0",
                "reason": "gateway-command",
            },
        )
        assert sync_resp.status_code == 200

        trigger_res = await asyncio.wait_for(trigger_task, timeout=2.0)
        assert trigger_res["ok"] is True
        assert trigger_res["updated_count"] == 1
        assert trigger_res["changed_count"] == 1
        assert trigger_res["partial_timeout"] is True
        assert trigger_res["timed_out_count"] == 1
        matched_ids = [m["id"] for m in trigger_res["matched_accounts"]]
        assert matched_ids == [acc.id]


@pytest.mark.asyncio
async def test_extension_sync_incremental_merge_preserves_cookie_id_and_429_cooldown(
    isolated_pool_env: dict[str, object],
):
    cfg_path: Path = isolated_pool_env["cfg_path"]  # type: ignore[assignment]
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    rotator: account_rotator.AccountRotator = isolated_pool_env["rotator"]  # type: ignore[assignment]

    cfg_path.write_text(
        "account_proxy_rules:\n"
        "  u0@lax.example:\n"
        "    name: LAX Dedicated\n"
        "    outbound_proxy: http://127.0.0.1:7895\n"
        "    desktop_proxy_url: http://127.0.0.1:7895\n",
        encoding="utf-8",
    )
    invalidate_config_cache()

    acc_u0 = service.save_account_from_cookies(
        name="LAX u/0",
        email="u0@lax.example",
        storage_state={
            "cookies": _sample_cookies(
                sapisid="sap_shared_lax", psidts="old_ts", lsid="keep_my_lsid"
            )
        },
        auth_user="0",
        cookie_id="cid_must_not_rotate",
        tier="Pro",
    )
    acc_u1 = service.save_account_from_cookies(
        name="LAX u/1",
        email="u1@lax.example",
        storage_state={
            "cookies": _sample_cookies(
                sapisid="sap_shared_lax", psidts="old_ts", lsid="keep_my_lsid"
            )
        },
        auth_user="1",
        cookie_id="cid_must_not_rotate",
        tier="Free",
        outbound_proxy="http://127.0.0.1:7895",
    )
    rotator.add_account(acc_u0.id)
    rotator.add_account(acc_u1.id)

    # Mark acc_u0 as BOTH session_expired AND rate-limited (429) on gemini-3.1-pro-preview
    rotator.record_session_expired(acc_u0.id)
    rotator.record_rate_limited(acc_u0.id, "gemini-3.1-pro-preview", daily=True)
    st_before = rotator.get_account_stats(acc_u0.id)
    assert st_before is not None
    assert st_before.session_expired is True
    assert st_before.daily_models["gemini-3.1-pro-preview"].cooldown_until > time.time()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as cli:
        # 1. Unmatched browser account is strictly skipped (never creates a new account)
        monkeypatch_emails = AsyncMock(return_value={"0": "stranger@other.example"})
        orig_probe_map = extension_bridge.probe_account_emails_map
        extension_bridge.probe_account_emails_map = monkeypatch_emails
        try:
            unmatched_resp = await cli.post(
                "/pool/extension/sync",
                json={
                    "cookies": _sample_cookies(sapisid="sap_unmatched_999"),
                    "instance_id": "br_other",
                },
            )
        finally:
            extension_bridge.probe_account_emails_map = orig_probe_map

        unmatched_data = unmatched_resp.json()
        assert unmatched_data["ok"] is True
        assert unmatched_data["skipped_unmatched"] is True
        assert unmatched_data["updated_count"] == 0
        assert len(service.list_accounts()) == 2

        # 2. Matching anchor updates ONLY changed keys in place without rotating cookie_id
        incoming = [
            c
            for c in _sample_cookies(
                sapisid="sap_shared_lax", psidts="brand_new_ts_777"
            )
            if c["name"] != "LSID"
        ]
        sync_resp = await cli.post(
            "/pool/extension/sync",
            json={
                "proxy_url": "http://127.0.0.1:7894",
                "cookies": incoming,
                "instance_id": "br_lax_1",
                "browser_hint": "edge",
                "browser_label": "Edge LAX",
                "extension_version": "2.2.0",
                "reason": "alarm",
            },
        )
        assert sync_resp.status_code == 200
        data = sync_resp.json()
        assert data["ok"] is True
        assert data["updated_count"] == 2
        assert data["changed_count"] == 2
        assert data["skipped_unmatched"] is False
        assert data["recommended_proxy_url"] == "http://127.0.0.1:7895"
        assert data["recommended_browser_label"] == "LAX Dedicated"
        assert data["enforce_recommended_proxy"] is True

        # Verify cookie_id did NOT rotate and LSID was preserved via incremental merge
        refreshed_u0 = service.get_account(acc_u0.id)
        refreshed_u1 = service.get_account(acc_u1.id)
        assert refreshed_u0 is not None and refreshed_u0.cookie_id == "cid_must_not_rotate"
        assert refreshed_u1 is not None and refreshed_u1.cookie_id == "cid_must_not_rotate"

        u0_disk = credential_cache.load_cookies_from_auth_file(
            service.get_account_auth_path(acc_u0.id)
        )
        assert u0_disk["__Secure-1PSIDTS"] == "brand_new_ts_777"
        assert u0_disk["LSID"] == "keep_my_lsid"

        # Verify session_expired & auth_errors cleared, while 429 model cooldown is INTACT!
        st_u0 = rotator.get_account_stats(acc_u0.id)
        assert st_u0 is not None
        assert st_u0.session_expired is False
        assert st_u0.auth_errors == 0
        assert st_u0.get_cooldown_remaining("gemini-3.1-pro-preview") > 0
        assert rotator.is_account_available(acc_u0.id, "gemini-3.1-pro-preview") is False
        assert rotator.is_account_available(acc_u0.id, "gemini-3.7-flash") is True

        # 3. Re-sending identical cookies reports changed_count == 0 (no auth.json disk churn)
        u0_path = service.get_account_auth_path(acc_u0.id)
        assert u0_path is not None
        mtime_before = u0_path.stat().st_mtime_ns
        repeat_resp = await cli.post(
            "/pool/extension/sync",
            json={
                "proxy_url": "http://127.0.0.1:7895",
                "cookies": incoming,
                "instance_id": "br_lax_1",
                "reason": "alarm",
            },
        )
        repeat_data = repeat_resp.json()
        assert repeat_data["ok"] is True
        assert repeat_data["updated_count"] == 2
        assert repeat_data["changed_count"] == 0
        assert u0_path.stat().st_mtime_ns == mtime_before


@pytest.mark.asyncio
async def test_extension_import_all_multilogin_proxy_binding_and_conflict_rejection(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    cfg_path: Path = isolated_pool_env["cfg_path"]  # type: ignore[assignment]
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]

    cfg_path.write_text(
        "account_proxy_rules:\n"
        "  alpha@lax.example:\n"
        "    name: LAX Group\n"
        "    outbound_proxy: http://127.0.0.1:7895\n"
        "    desktop_proxy_url: http://127.0.0.1:7895\n"
        "  beta@lax.example:\n"
        "    name: LAX Group\n"
        "    outbound_proxy: http://127.0.0.1:7895\n"
        "    desktop_proxy_url: http://127.0.0.1:7895\n"
        "  conflict@tokyo.example:\n"
        "    name: Tokyo Group\n"
        "    outbound_proxy: http://127.0.0.1:7896\n"
        "    desktop_proxy_url: http://127.0.0.1:7896\n",
        encoding="utf-8",
    )
    invalidate_config_cache()

    monkeypatch.setattr(
        extension_bridge,
        "probe_google_accounts_infinite",
        AsyncMock(
            return_value=[
                {
                    "auth_user": "0",
                    "status_code": 200,
                    "name": "Google Account (u/0)",
                    "email": "alpha@lax.example",
                    "tier": "Pro",
                    "tier_probed": True,
                },
                {
                    "auth_user": "1",
                    "status_code": 200,
                    "name": "Google Account (u/1)",
                    "email": "beta@lax.example",
                    "tier": "Ultra",
                    "tier_probed": True,
                },
            ]
        ),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as cli:
        # 1. Valid multi-login u/0..u/1 sharing consistent proxy rule imports both accounts
        imp_resp = await cli.post(
            "/pool/extension/import-all",
            json={
                "proxy_url": None,
                "stores": [_sample_cookies(sapisid="sap_multi_ok")],
                "name_prefix": "LAX Team",
                "group": "production",
                "instance_id": "br_import_1",
                "browser_hint": "chrome",
                "browser_label": "Chrome LAX",
                "extension_version": "2.2.0",
            },
        )
        assert imp_resp.status_code == 200
        imp_data = imp_resp.json()
        assert imp_data["ok"] is True
        assert imp_data["imported_count"] == 2
        assert imp_data["updated_count"] == 0
        assert imp_data["recommended_proxy_url"] == "http://127.0.0.1:7895"
        assert imp_data["enforce_recommended_proxy"] is True

        accounts = service.list_accounts()
        assert len(accounts) == 2
        assert accounts[0].cookie_id and accounts[0].cookie_id == accounts[1].cookie_id
        assert {a.email for a in accounts} == {
            "alpha@lax.example",
            "beta@lax.example",
        }
        assert all(a.outbound_proxy == "http://127.0.0.1:7895" for a in accounts)
        assert all(a.group == "production" for a in accounts)

        # 2. Conflicting proxy rules on the same browser session anchor MUST be rejected
        monkeypatch.setattr(
            extension_bridge,
            "probe_google_accounts_infinite",
            AsyncMock(
                return_value=[
                    {
                        "auth_user": "0",
                        "status_code": 200,
                        "email": "alpha@lax.example",
                        "tier": "Pro",
                        "tier_probed": True,
                    },
                    {
                        "auth_user": "1",
                        "status_code": 200,
                        "email": "conflict@tokyo.example",
                        "tier": "Free",
                        "tier_probed": True,
                    },
                ]
            ),
        )
        conflict_resp = await cli.post(
            "/pool/extension/import-all",
            json={
                "proxy_url": "http://127.0.0.1:7895",
                "stores": [_sample_cookies(sapisid="sap_conflict_anchor")],
                "instance_id": "br_conflict",
            },
        )
        assert conflict_resp.status_code == 200
        conflict_data = conflict_resp.json()
        assert conflict_data["ok"] is False
        assert conflict_data["imported_count"] == 0
        assert len(service.list_accounts()) == 2


@pytest.mark.asyncio
async def test_genuine_2s_continuous_idle_gate_and_zero_503_generation_priority(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    rotator: account_rotator.AccountRotator = isolated_pool_env["rotator"]  # type: ignore[assignment]
    client: AIStudioClient = isolated_pool_env["client"]  # type: ignore[assignment]

    acc_u0 = service.save_account_from_cookies(
        name="Idle Gate u/0",
        email="gate0@example.test",
        storage_state={"cookies": _sample_cookies(sapisid="sap_gate", psidts="ts_0")},
        auth_user="0",
        cookie_id="cid_gate_group",
    )
    acc_u1 = service.save_account_from_cookies(
        name="Idle Gate u/1",
        email="gate1@example.test",
        storage_state={"cookies": _sample_cookies(sapisid="sap_gate", psidts="ts_0")},
        auth_user="1",
        cookie_id="cid_gate_group",
    )
    rotator.add_account(acc_u0.id)
    rotator.add_account(acc_u1.id)

    rotate_call_times: list[float] = []

    async def fake_rotate_google_cookies(
        cookies: dict[str, str], **_kwargs: object
    ) -> dict[str, object]:
        rotate_call_times.append(time.monotonic())
        await asyncio.sleep(0.08)
        cookies["__Secure-1PSIDTS"] = f"ts_rot_{len(rotate_call_times)}"
        return {"ok": True, "status": 200, "updated": ["__Secure-1PSIDTS"]}

    monkeypatch.setattr(
        account_prober, "rotate_google_cookies", fake_rotate_google_cookies
    )
    monkeypatch.setattr(
        account_prober,
        "probe_aistudio_session",
        AsyncMock(return_value=(True, "ok")),
    )

    # 1. While sibling u/1 has an active inflight generation, scheduled refresh on u/0 defers cleanly
    rotator.acquire_inflight(acc_u1.id)
    try:
        deferred = await cookie_keepalive.refresh_account(
            acc_u0.id,
            reason="scheduled",
            idle_max_wait_seconds=0.12,
        )
        assert deferred["skipped"] == "busy"
        assert len(rotate_call_times) == 0

        # Manual refresh bypasses the 2.0s idle gate and runs immediately even while busy!
        t_manual_start = time.monotonic()
        manual_res = await cookie_keepalive.refresh_account(
            acc_u0.id,
            reason="manual",
        )
        assert manual_res["ok"] is True
        assert (time.monotonic() - t_manual_start) < 0.5
        assert len(rotate_call_times) == 1
    finally:
        rotator.release_inflight(acc_u1.id)

    # 2. Right after u/1's generation finishes (inflight == 0, completed < 2.0s ago!),
    # scheduled refresh on sibling u/0 MUST wait the genuine 2.0s continuous quiet window!
    idle_zero_mono = rotator.get_last_idle_mono(acc_u1.id)
    assert idle_zero_mono is not None
    assert rotator.get_inflight_count(acc_u0.id) == 0
    assert rotator.get_inflight_count(acc_u1.id) == 0

    rotate_call_times.clear()
    service._rotate_recent_ok_until.clear()
    sched_res = await cookie_keepalive.refresh_account(
        acc_u0.id,
        reason="scheduled",
        idle_max_wait_seconds=5.0,
    )
    assert sched_res["ok"] is True
    assert len(rotate_call_times) == 1
    quiet_elapsed = rotate_call_times[0] - idle_zero_mono
    assert quiet_elapsed >= 1.98, (
        f"Scheduled refresh violated 2.0s continuous idle gate: elapsed={quiet_elapsed:.3f}s"
    )

    # 3. Guarantee 1: Concurrent generation during keepalive NEVER blocks and NEVER fails with 503 / StaleSessionError
    u0_auth_path = service.get_account_auth_path(acc_u0.id)
    assert u0_auth_path is not None
    await service.activate_account(acc_u0.id, client.session)
    active_ctx = client.session.active_context
    assert isinstance(active_ctx, SessionContext)
    monkeypatch.setattr(
        client.session._signer,
        "generate_snapshot",
        AsyncMock(return_value="mock_waa_proof"),
    )

    async def slow_rotate(
        cookies: dict[str, str], **_kwargs: object
    ) -> dict[str, object]:
        await asyncio.sleep(0.2)
        cookies["__Secure-1PSIDTS"] = "ts_during_stream"
        return {"ok": True, "status": 200, "updated": ["__Secure-1PSIDTS"]}

    monkeypatch.setattr(account_prober, "rotate_google_cookies", slow_rotate)
    service._rotate_recent_ok_until.clear()

    keepalive_bg = asyncio.create_task(
        cookie_keepalive.refresh_account(acc_u0.id, reason="manual")
    )
    await asyncio.sleep(0.03)
    # Generation acquires inflight, generates snapshot, and verifies session currency mid-keepalive & post-keepalive
    gen_t0 = time.monotonic()
    rotator.acquire_inflight(acc_u0.id)
    try:
        proof = await client.session.generate_snapshot([], ctx=active_ctx)
        assert proof == "mock_waa_proof"
        assert (time.monotonic() - gen_t0) < 0.12
        await keepalive_bg
        assert client.session.is_context_current(active_ctx) is True
        assert active_ctx.cookie_id == "cid_gate_group"
    finally:
        rotator.release_inflight(acc_u0.id)


@pytest.mark.asyncio
async def test_strict_http_200_unfreeze_and_cookie_dump_redaction(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    tmp_path: Path = isolated_pool_env["tmp_path"]  # type: ignore[assignment]
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    rotator: account_rotator.AccountRotator = isolated_pool_env["rotator"]  # type: ignore[assignment]

    acc = service.save_account_from_cookies(
        name="Expired Account",
        email="expired@example.test",
        storage_state={"cookies": _sample_cookies(sapisid="sap_exp")},
        auth_user="0",
        cookie_id="cid_exp",
    )
    rotator.add_account(acc.id)
    rotator.record_session_expired(acc.id)
    rotator.record_rate_limited(acc.id, "gemini-3.1-pro-preview", daily=True)

    async def ok_rotate(
        cookies: dict[str, str], **_kwargs: object
    ) -> dict[str, object]:
        cookies["__Secure-1PSIDTS"] = f"ts_{time.monotonic()}"
        return {"ok": True, "status": 200, "updated": ["__Secure-1PSIDTS"]}

    monkeypatch.setattr(account_prober, "rotate_google_cookies", ok_rotate)

    # 1. Probe returning probe_error or http_503 MUST NOT unfreeze session_expired
    for non_200_reason in ("probe_error:ConnectTimeout", "http_503"):
        service._rotate_recent_ok_until.clear()
        monkeypatch.setattr(
            account_prober,
            "probe_aistudio_session",
            AsyncMock(return_value=(True, non_200_reason)),
        )
        res_fail = await cookie_keepalive.refresh_account(acc.id, reason="manual")
        assert res_fail["ok"] is False
        st = rotator.get_account_stats(acc.id)
        assert st is not None and st.session_expired is True

    # 2. Strict HTTP 200 ("ok") unfreezes session_expired while keeping 429 cooldown intact
    service._rotate_recent_ok_until.clear()
    monkeypatch.setattr(
        account_prober,
        "probe_aistudio_session",
        AsyncMock(return_value=(True, "ok")),
    )
    res_ok = await cookie_keepalive.refresh_account(acc.id, reason="manual")
    assert res_ok["ok"] is True
    st_after = rotator.get_account_stats(acc.id)
    assert st_after is not None
    assert st_after.session_expired is False
    assert st_after.get_cooldown_remaining("gemini-3.1-pro-preview") > 0

    # 3. Debug request dumping MUST redact raw cookie payloads on cookie-carrying routes
    dump_dir = tmp_path / "debug_dumps"
    request_dumper.set_dump_requests(True)
    request_dumper.set_dump_to_file(True)
    request_dumper.set_dump_dir(dump_dir)
    secret_marker = "ULTRA_SECRET_COOKIE_VALUE_DO_NOT_LOG_98765"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as cli:
            sync_r = await cli.post(
                "/pool/extension/sync",
                json={
                    "cookies": _sample_cookies(
                        sapisid="sap_exp", psidts=secret_marker
                    ),
                    "instance_id": "br_dump_test",
                },
            )
            assert sync_r.status_code == 200

            imp_r = await cli.post(
                "/pool/import",
                json={
                    "content": json.dumps(
                        _sample_cookies(sapisid="sap_exp", psidts=secret_marker)
                    ),
                    "verify": False,
                    "dedupe": True,
                },
            )
            assert imp_r.status_code == 200

        dump_files = list(dump_dir.glob("*.json"))
        assert dump_files, "Expected dump files to be written when dump_to_file=True"
        for df in dump_files:
            text = df.read_text(encoding="utf-8")
            assert secret_marker not in text, f"Raw cookie leaked into {df.name}!"
            assert "REDACTED" in text
    finally:
        request_dumper.set_dump_requests(None)
        request_dumper.set_dump_to_file(None)
        request_dumper.set_dump_dir(None)


@pytest.mark.asyncio
async def test_scheduled_extension_refresh_idle_gate_yaml_hot_reload_and_clean_boundaries(
    isolated_pool_env: dict[str, object],
):
    import inspect

    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    rotator: account_rotator.AccountRotator = isolated_pool_env["rotator"]  # type: ignore[assignment]

    # 1. Verify zero Playwright / zero subprocess browser launching in extension_bridge & cookie_keepalive
    for mod in (extension_bridge, cookie_keepalive):
        src = inspect.getsource(mod)
        assert "playwright" not in src.lower()
        assert "subprocess" not in src.lower()
        assert "browser_session" not in src.lower()

    acc = service.save_account_from_cookies(
        name="Ext Scheduled Gate",
        email="extgate@example.test",
        storage_state={"cookies": _sample_cookies(sapisid="sap_ext_gate")},
        auth_user="0",
        cookie_id="cid_ext_gate",
    )
    rotator.add_account(acc.id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as cli:
        # 2. YAML hot-reload via PUT /config/yaml also notifies connected extensions (config_updated: True)
        wait_yaml = asyncio.create_task(
            cli.get(
                "/pool/extension/wait",
                params={
                    "timeout": "10",
                    "version": "2.2.0",
                    "browser": "chrome",
                    "instance_id": "br_yaml_watch",
                },
            )
        )
        await asyncio.sleep(0.05)
        yaml_put = await cli.put(
            "/config/yaml",
            json={
                "yaml_content": (
                    "logging:\n  level: INFO\n"
                    "cookie_keepalive:\n"
                    "  enabled: true\n"
                    "  interval_minutes: 10\n"
                    "  extension_interval_minutes: 6\n"
                    "  refresh_on_expired: true\n"
                )
            },
        )
        assert yaml_put.status_code == 200
        woken_resp = await asyncio.wait_for(wait_yaml, timeout=2.0)
        assert woken_resp.json()["config_updated"] is True

        # 3. Server-dispatched scheduled extension refresh ALSO enforces the 2.0s continuous idle gate
        rotator.acquire_inflight(acc.id)
        try:
            busy_ext = await extension_bridge.request_refresh(
                account_id=acc.id,
                reason="scheduled",
                timeout=0.5,
                idle_max_wait_seconds=0.1,
            )
            assert busy_ext["skipped"] == "busy"
        finally:
            rotator.release_inflight(acc.id)

        # Right after release_inflight, start a background extension listener and dispatch scheduled extension refresh
        cmd_received_at: list[float] = []

        async def _fake_ext_client() -> None:
            w = await cli.get(
                "/pool/extension/wait",
                params={
                    "timeout": "10",
                    "version": "2.2.0",
                    "browser": "chrome",
                    "instance_id": "br_yaml_watch",
                },
            )
            cmd = w.json()
            cmd_received_at.append(time.monotonic())
            if cmd.get("refresh_requested"):
                await cli.post(
                    "/pool/extension/sync",
                    json={
                        "cookies": _sample_cookies(
                            sapisid="sap_ext_gate", psidts="ts_ext_sched"
                        ),
                        "request_id": cmd["request_id"],
                        "instance_id": "br_yaml_watch",
                    },
                )

        rotator.acquire_inflight(acc.id)
        rotator.release_inflight(acc.id)
        t_zero = rotator.get_last_idle_mono(acc.id)
        assert t_zero is not None

        ext_listener = asyncio.create_task(_fake_ext_client())
        await asyncio.sleep(0.03)
        ext_sched_res = await extension_bridge.request_refresh(
            account_id=acc.id,
            reason="scheduled",
            timeout=5.0,
        )
        await ext_listener
        assert ext_sched_res["ok"] is True
        assert cmd_received_at and (cmd_received_at[0] - t_zero) >= 1.98


@pytest.mark.asyncio
async def test_rotate_cookies_delta_preserves_concurrent_extension_sync(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    client: AIStudioClient = isolated_pool_env["client"]  # type: ignore[assignment]

    init_cookies = [
        *_sample_cookies(sapisid="sap_delta", psidts="psidts_v0"),
        {"name": "SIDCC", "value": "sidcc_v0", "domain": ".google.com"},
    ]
    acc = service.save_account_from_cookies(
        name="Delta Merge Account",
        email="delta@example.test",
        storage_state={"cookies": init_cookies},
        auth_user="0",
        cookie_id="cid_delta_1",
    )
    await service.activate_account(acc.id, client.session)

    rotate_entered = asyncio.Event()
    allow_rotate_finish = asyncio.Event()
    upstream_calls = 0

    async def fake_rotate(cookies: dict[str, str], **_kw: object) -> dict[str, object]:
        nonlocal upstream_calls
        upstream_calls += 1
        rotate_entered.set()
        await allow_rotate_finish.wait()
        # 上游仅旋转 __Secure-1PSIDTS，cookies 里的 SIDCC 仍是旧快照 sidcc_v0
        cookies["__Secure-1PSIDTS"] = "psidts_rotated_v1"
        return {"ok": True, "status": 200, "updated": ["__Secure-1PSIDTS"]}

    monkeypatch.setattr(account_prober, "rotate_google_cookies", fake_rotate)

    rot_task = asyncio.create_task(
        service.rotate_account_cookies(acc.id, client.session, respect_backoff=False)
    )
    await asyncio.wait_for(rotate_entered.wait(), timeout=2.0)

    # [P2-16]: 保活持锁轮换期间，401/403 恢复调用 respect_backoff=True 应在锁释放后直接合并复用，不发第二次上游请求
    coalesced_task = asyncio.create_task(
        service.rotate_account_cookies(acc.id, client.session, respect_backoff=True)
    )
    await asyncio.sleep(0.02)

    # [P1-2]: 并发扩展同步在 RotateCookies 返回前更新了 SIDCC
    ext_cookies = [
        *_sample_cookies(sapisid="sap_delta", psidts="psidts_v0"),
        {"name": "SIDCC", "value": "sidcc_from_extension_v1", "domain": ".google.com"},
    ]
    await extension_bridge.sync_pool_cookies_only(
        ext_cookies,
        runtime_state=runtime_state,
        instance_id="br_delta",
        reason="cookie-changed",
    )

    allow_rotate_finish.set()
    res_primary, res_coalesced = await asyncio.wait_for(
        asyncio.gather(rot_task, coalesced_task), timeout=2.0
    )
    assert res_primary["ok"] is True
    assert res_coalesced["ok"] is True
    assert res_coalesced["skipped"] == "recent_rotation_reused"
    assert upstream_calls == 1

    disk_after = credential_cache.load_cookies_from_auth_file(
        service.get_account_auth_path(acc.id)
    )
    assert disk_after["__Secure-1PSIDTS"] == "psidts_rotated_v1"
    assert disk_after["SIDCC"] == "sidcc_from_extension_v1"
    assert client.session.active_context is not None
    assert client.session.active_context.cookies["__Secure-1PSIDTS"] == "psidts_rotated_v1"
    assert client.session.active_context.cookies["SIDCC"] == "sidcc_from_extension_v1"


@pytest.mark.asyncio
async def test_extension_email_fallback_skips_reimported_generation(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]

    acc = service.save_account_from_cookies(
        name="Reimport Guard Account",
        email="guard@example.test",
        storage_state={"cookies": _sample_cookies(sapisid="sap_old_gen", psidts="ts_old")},
        auth_user="0",
        cookie_id="cid_gen_1",
    )

    async def probe_and_concurrently_reimport(*_args: object, **_kwargs: object) -> dict[str, str]:
        # 在异步邮箱探测期间，用户手动为该账号重新导入了全新代际凭据
        service.save_account_from_cookies(
            name="Reimport Guard Account",
            email="guard@example.test",
            storage_state={
                "cookies": _sample_cookies(
                    sapisid="sap_fresh_manual", psidts="ts_fresh_manual"
                )
            },
            account_id=acc.id,
            auth_user="0",
            cookie_id="cid_gen_2",
        )
        return {"0": "guard@example.test"}

    monkeypatch.setattr(
        extension_bridge, "probe_account_emails_map", probe_and_concurrently_reimport
    )

    sync_res = await extension_bridge.sync_pool_cookies_only(
        _sample_cookies(sapisid="sap_stale_ext", psidts="ts_stale_ext"),
        runtime_state=runtime_state,
        instance_id="br_stale_probe",
        reason="alarm",
    )
    assert sync_res["updated_count"] == 0
    disk_cookies = credential_cache.load_cookies_from_auth_file(
        service.get_account_auth_path(acc.id)
    )
    assert disk_cookies["SAPISID"] == "sap_fresh_manual"
    assert disk_cookies["__Secure-1PSIDTS"] == "ts_fresh_manual"


@pytest.mark.asyncio
async def test_keepalive_verifies_sibling_snapshot_and_live_ws_releases_inflight_on_upstream_stop(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    from aistudio_api.api import routes_live

    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]
    rotator: account_rotator.AccountRotator = isolated_pool_env["rotator"]  # type: ignore[assignment]

    # 1. [P2-11] & [P2-17]: 兄弟账号在探活期间发生重导换代时，旧保活结果不得误解冻该兄弟账号
    shared = _sample_cookies(sapisid="sap_sib_guard", psidts="ts_0")
    u0 = service.save_account_from_cookies(
        name="Sib u/0",
        email="sibu0@example.test",
        storage_state={"cookies": shared},
        auth_user="0",
        cookie_id="cid_sib_v1",
    )
    u1 = service.save_account_from_cookies(
        name="Sib u/1",
        email="sibu1@example.test",
        storage_state={"cookies": shared},
        auth_user="1",
        cookie_id="cid_sib_v1",
    )
    rotator.add_account(u0.id)
    rotator.add_account(u1.id)
    rotator.record_session_expired(u0.id)
    rotator.record_session_expired(u1.id)

    async def rotate_and_mutate_sibling(cookies: dict[str, str], **_kw: object) -> dict[str, object]:
        cookies["__Secure-1PSIDTS"] = "ts_1"
        # u1 在保活期间被单独重导为新代际（且发生过期）
        service.save_account_from_cookies(
            name="Sib u/1 Reimported",
            email="sibu1@example.test",
            storage_state={"cookies": _sample_cookies(sapisid="sap_u1_new", psidts="ts_u1_new")},
            account_id=u1.id,
            auth_user="1",
            cookie_id="cid_sib_v2",
        )
        rotator.record_session_expired(u1.id)
        return {"ok": True, "status": 200, "updated": ["__Secure-1PSIDTS"]}

    monkeypatch.setattr(account_prober, "rotate_google_cookies", rotate_and_mutate_sibling)
    monkeypatch.setattr(
        account_prober, "probe_aistudio_session", AsyncMock(return_value=(True, "ok"))
    )

    res = await cookie_keepalive.refresh_account(u0.id, reason="manual")
    assert res["ok"] is True
    st_u0 = rotator.get_account_stats(u0.id)
    st_u1 = rotator.get_account_stats(u1.id)
    assert st_u0 is not None and st_u0.session_expired is False
    assert st_u1 is not None and st_u1.session_expired is True

    # 2. [P2-18]: Live WS 上游流结束时即使客户端静默不发帧，也立即关闭 WS 并释放 rotator inflight
    client_obj: AIStudioClient = isolated_pool_env["client"]  # type: ignore[assignment]
    await service.activate_account(u0.id, client_obj.session)
    monkeypatch.setattr(
        client_obj.session, "generate_snapshot", AsyncMock(return_value="proof_live")
    )

    class _FakeBridge:
        def __init__(self, *, ctx: SessionContext, model: str, proof: str) -> None:
            self.ctx = ctx
            self.closed = False

        async def open_and_send_setup(self, _setup: dict[str, object]) -> None:
            return None

        async def send_client_message(self, _msg: dict[str, object]) -> None:
            return None

        async def read_server_messages(self, ws: object) -> None:
            await asyncio.sleep(0.03)
            # 模拟上游正常发送 stop 结束，无需客户端断开即可主动收尾

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(routes_live, "WebChannelBidiBridge", _FakeBridge)
    monkeypatch.setattr(routes_live, "_check_ws_api_key", lambda _ws: True)

    class _IdleClientWebSocket:
        def __init__(self) -> None:
            self.sent: list[dict[str, object]] = []
            self.closed_codes: list[int] = []
            self._first = True

        async def accept(self) -> None:
            return None

        async def receive_text(self) -> str:
            if self._first:
                self._first = False
                return json.dumps({"setup": {"model": "models/gemini-2.5-flash"}})
            # 模拟客户端一直静默挂起，验证上游流结束后 writer_task 被及时取消释放
            await asyncio.Future()
            return "{}"

        async def send_json(self, payload: dict[str, object]) -> None:
            self.sent.append(payload)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            _ = reason
            self.closed_codes.append(code)

    fake_ws = _IdleClientWebSocket()
    await asyncio.wait_for(
        routes_live.bidi_generate_content_ws(fake_ws, "v1beta"),  # type: ignore[arg-type]
        timeout=2.0,
    )
    assert fake_ws.sent == [{"setupComplete": {}}]
    assert fake_ws.closed_codes == [1000]
    assert rotator.get_inflight_count(u0.id) == 0


@pytest.mark.asyncio
async def test_multi_browser_concurrent_import_all_and_partial_failure_summary(
    isolated_pool_env: dict[str, object], monkeypatch: pytest.MonkeyPatch
):
    service: AccountService = isolated_pool_env["service"]  # type: ignore[assignment]

    p1_entered = asyncio.Event()
    p2_entered = asyncio.Event()

    async def fake_probe_infinite(raw_or_dict: object, **_kw: object) -> list[dict[str, object]]:
        assert isinstance(raw_or_dict, dict)
        sap = raw_or_dict.get("SAPISID")
        if sap == "sap_profile_1":
            p1_entered.set()
            await p2_entered.wait()
            return [{"auth_user": "0", "status_code": 200, "email": "p1@example.test", "tier": "Free", "tier_probed": True}]
        p2_entered.set()
        await p1_entered.wait()
        await asyncio.sleep(0.05)  # 确保 profile_1 先完成写盘，检验 profile_2 不会误报号池变化
        return [{"auth_user": "0", "status_code": 200, "email": "p2@example.test", "tier": "Pro", "tier_probed": True}]

    monkeypatch.setattr(
        extension_bridge, "probe_google_accounts_infinite", fake_probe_infinite
    )

    r1, r2 = await asyncio.gather(
        extension_bridge.import_all_from_extension(
            [_sample_cookies(sapisid="sap_profile_1")],
            runtime_state=runtime_state,
            instance_id="br_p1",
            browser_label="Chrome Profile 1",
        ),
        extension_bridge.import_all_from_extension(
            [_sample_cookies(sapisid="sap_profile_2")],
            runtime_state=runtime_state,
            instance_id="br_p2",
            browser_label="Edge Profile 2",
        ),
    )
    assert r1["ok"] is True and r1["imported_count"] == 1
    assert r2["ok"] is True and r2["imported_count"] == 1
    assert len(service.list_accounts()) == 2

    # 验证 request_refresh 聚合单实例失败摘要 ([P2-19])
    extension_bridge.reset_runtime_state()
    extension_bridge.mark_extension_seen(
        instance_id="br_ok_1", browser_label="Chrome 主力", version="2.2.0"
    )
    extension_bridge.mark_extension_seen(
        instance_id="br_fail_2", browser_label="Edge 备用", version="2.2.0"
    )

    async def _drive_responses() -> None:
        c1 = await extension_bridge.wait_for_command(
            timeout=2.0, instance_id="br_ok_1", browser_label="Chrome 主力"
        )
        c2 = await extension_bridge.wait_for_command(
            timeout=2.0, instance_id="br_fail_2", browser_label="Edge 备用"
        )
        await extension_bridge.sync_pool_cookies_only(
            _sample_cookies(sapisid="sap_profile_1", psidts="ts_ok_new"),
            runtime_state=runtime_state,
            request_id=c1["request_id"],
            instance_id="br_ok_1",
            browser_label="Chrome 主力",
        )
        extension_bridge.report_from_extension(
            request_id=c2["request_id"],
            instance_id="br_fail_2",
            browser_label="Edge 备用",
            ok=False,
            logged_in=False,
            message="未登录 AI Studio",
        )

    driver = asyncio.create_task(_drive_responses())
    agg = await extension_bridge.request_refresh(mode="update_only", timeout=3.0)
    await driver
    assert agg["ok"] is True
    assert agg["updated_count"] == 1
    assert agg["failed_count"] == 1
    assert "Edge 备用" in str(agg["error_summary"])
    assert "未登录 AI Studio" in str(agg["error_summary"])

