"""Unit tests for per-account outbound proxy configuration, rules, session guards, and transport pool isolation."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.dependencies import get_account_service
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_service import AccountService
from aistudio_api.application.auth_retry import Auth403RetryManager
from aistudio_api.application.retry_context import (
    is_prepared_binding_current,
    is_request_generation_current,
)
from aistudio_api.config import settings
from aistudio_api.infrastructure.account import account_prober
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.credential_cache import (
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.account.proxy_policy import (
    bind_rule_if_unset,
    format_ipc_proxy_url,
    mask_proxy_url,
    merge_proxy_input,
    resolve_effective_proxy,
    validate_proxy_url,
)
from aistudio_api.infrastructure.config.config_validator import (
    normalize_account_proxy_rules,
    validate_config_sections,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_discovery import ModelDiscoveryService
from aistudio_api.infrastructure.gateway.session import GatewaySession, SessionContext
from aistudio_api.infrastructure.gateway.transport import (
    MAX_PROXY_POOLS,
    HTTPStreamTransport,
)
from aistudio_api.infrastructure.gateway.transport_auth import _sync_raw_set_cookies
from aistudio_api.infrastructure.waa.binary_staging import (
    build_child_env,
    build_signer_command,
)
from aistudio_api.infrastructure.waa.signer import LocalIpcProofSigner


def test_validate_and_mask_proxy_url_and_merge_input():
    assert validate_proxy_url(None) == ""
    assert validate_proxy_url("   ") == ""
    assert validate_proxy_url("direct") == "direct"
    assert validate_proxy_url("  DIRECT ") == "direct"
    assert validate_proxy_url("HTTP://127.0.0.1:7890/") == "http://127.0.0.1:7890"
    assert validate_proxy_url("https://proxy.example.com") == "https://proxy.example.com"
    assert (
        validate_proxy_url("socks5://alice:s3cr3t@127.0.0.1:1080")
        == "socks5://alice:s3cr3t@127.0.0.1:1080"
    )
    assert validate_proxy_url("http://[::1]:7895") == "http://[::1]:7895"

    for invalid in (
        "ftp://127.0.0.1:21",
        "socks5h://127.0.0.1:1080",
        "127.0.0.1:7890",
        "http://:7890",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:7890/path",
        "http://127.0.0.1:7890?x=1",
        "http://127.0.0.1:7890#frag",
        "http://@127.0.0.1:7890",
        "http://127.0.0.1:7890 extra",
    ):
        with pytest.raises(ValueError):
            validate_proxy_url(invalid)

    raw_secret = "http://alice:my_p%40ss@127.0.0.1:7895"
    masked = mask_proxy_url(raw_secret)
    assert masked == "http://alice:***@127.0.0.1:7895"
    assert mask_proxy_url("direct") == "direct"
    assert mask_proxy_url("") == ""

    # Submitting unchanged masked URL preserves original secret password
    assert merge_proxy_input(masked, raw_secret) == raw_secret
    # Submitting *** on a different host/account is rejected
    with pytest.raises(ValueError, match="脱敏"):
        merge_proxy_input("http://alice:***@10.0.0.2:7895", raw_secret)

    assert format_ipc_proxy_url(None) is None
    assert format_ipc_proxy_url("direct") is None
    assert format_ipc_proxy_url("socks5://proxy.example.com") == "socks5://proxy.example.com:1080"
    assert format_ipc_proxy_url("http://127.0.0.1:7890") == "http://127.0.0.1:7890"


def test_resolve_effective_proxy_precedence_and_rule_validation(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "proxy_url", "http://127.0.0.1:7890")
    raw_rules = {
        "  Special.User@Gmail.com ": {
            "name": "LAX Dedicated",
            "outbound_proxy": "http://127.0.0.1:7895",
            "desktop_proxy_url": "http://127.0.0.1:7895",
        },
        "direct.user@gmail.com": {
            "outbound_proxy": "DIRECT",
        },
    }
    validate_config_sections({"account_proxy_rules": raw_rules})
    rules = normalize_account_proxy_rules(raw_rules)
    assert "special.user@gmail.com" in rules
    assert rules["direct.user@gmail.com"]["outbound_proxy"] == "direct"

    with pytest.raises(ValueError):
        validate_config_sections(
            {"account_proxy_rules": {"bad@gmail.com": {"outbound_proxy": "ftp://bad:21"}}}
        )

    # 1. Unset account without matching rule inherits global default
    acc_default = AccountMeta(
        id="acc_def", name="Def", email="normal@gmail.com", created_at="2026-01-01"
    )
    assert resolve_effective_proxy(acc_default, rules=rules) == "http://127.0.0.1:7890"

    # 2. Unset account with matching rule uses rule's outbound_proxy
    acc_rule = AccountMeta(
        id="acc_rule",
        name="Rule",
        email="SPECIAL.USER@gmail.com",
        created_at="2026-01-01",
    )
    assert resolve_effective_proxy(acc_rule, rules=rules) == "http://127.0.0.1:7895"

    # 3. Rule specifying "direct" overrides global proxy -> None
    acc_rule_direct = AccountMeta(
        id="acc_rdir",
        name="RuleDirect",
        email="direct.user@gmail.com",
        created_at="2026-01-01",
    )
    assert resolve_effective_proxy(acc_rule_direct, rules=rules) is None

    # 4. Explicit account.outbound_proxy overrides rule and global default
    acc_explicit = AccountMeta(
        id="acc_exp",
        name="Exp",
        email="special.user@gmail.com",
        created_at="2026-01-01",
        outbound_proxy="socks5://127.0.0.1:1080",
    )
    assert resolve_effective_proxy(acc_explicit, rules=rules) == "socks5://127.0.0.1:1080"

    acc_explicit_direct = AccountMeta(
        id="acc_edir",
        name="ExpDirect",
        email="special.user@gmail.com",
        created_at="2026-01-01",
        outbound_proxy="direct",
    )
    assert resolve_effective_proxy(acc_explicit_direct, rules=rules) is None

    # 5. bind_rule_if_unset persists rule onto unset account and increments proxy_version
    store = AccountStore(accounts_dir=tmp_path / "accounts_bind")
    saved = store.save_account(
        name="Unbound",
        email=None,
        storage_state={"cookies": [{"name": "SID", "value": "sid_b"}]},
    )
    assert saved.outbound_proxy == ""
    assert saved.proxy_version == 0
    store.update_account_email(saved.id, "Special.User@gmail.com")
    reloaded = store.get_account(saved.id)
    assert reloaded is not None
    bound = bind_rule_if_unset(store, reloaded, rules=rules)
    assert bound == "http://127.0.0.1:7895"
    persisted = store.get_account(saved.id)
    assert persisted is not None
    assert persisted.outbound_proxy == "http://127.0.0.1:7895"
    assert persisted.proxy_version == 1


def test_same_session_anchor_proxy_conflict_and_sibling_sync(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "proxy_url", None)
    store = AccountStore(accounts_dir=tmp_path / "accounts_siblings")
    shared_state: dict[str, object] = {
        "cookies": [
            {"name": "SID", "value": "shared_sid_anchor"},
            {"name": "SAPISID", "value": "shared_sapisid_anchor"},
            {"name": "__Secure-1PSIDTS", "value": "ts_v1"},
        ]
    }

    acc_u0 = store.save_account(
        name="Multi u/0",
        email="u0@example.com",
        storage_state=shared_state,
        auth_user="0",
        cookie_id="cid_multi",
        outbound_proxy="http://127.0.0.1:7895",
    )
    assert acc_u0.outbound_proxy == "http://127.0.0.1:7895"

    # Importing a sibling sharing the same session anchor with a conflicting proxy is rejected
    with pytest.raises(ValueError, match="出站代理"):
        store.save_account(
            name="Multi u/1 Conflict",
            email="u1@example.com",
            storage_state=shared_state,
            auth_user="1",
            cookie_id="cid_multi_2",
            outbound_proxy="http://127.0.0.1:7896",
        )

    with pytest.raises(ValueError, match="出站代理"):
        store.save_account(
            name="Multi u/1 Direct Conflict",
            email="u1@example.com",
            storage_state=shared_state,
            auth_user="1",
            outbound_proxy="direct",
        )

    # Importing sibling with matching proxy succeeds
    acc_u1 = store.save_account(
        name="Multi u/1",
        email="u1@example.com",
        storage_state=shared_state,
        auth_user="1",
        cookie_id="cid_multi",
        outbound_proxy="http://127.0.0.1:7895",
    )
    assert acc_u1.outbound_proxy == "http://127.0.0.1:7895"

    # Updating only one sibling with apply_to_siblings=False raises ValueError
    with pytest.raises(ValueError, match="兄弟账号"):
        store.update_account_proxy(
            acc_u0.id, "socks5://127.0.0.1:1080", apply_to_siblings=False
        )

    # Updating with apply_to_siblings=True atomically updates both and increments proxy_version
    updated_u0 = store.update_account_proxy(
        acc_u0.id, "socks5://127.0.0.1:1080", apply_to_siblings=True
    )
    updated_u1 = store.get_account(acc_u1.id)
    assert updated_u0 is not None and updated_u1 is not None
    assert updated_u0.outbound_proxy == "socks5://127.0.0.1:1080"
    assert updated_u1.outbound_proxy == "socks5://127.0.0.1:1080"
    assert updated_u0.proxy_version == 1
    assert updated_u1.proxy_version == 1

    # No-op update does not increment proxy_version
    noop = store.update_account_proxy(
        acc_u0.id, "socks5://127.0.0.1:1080", apply_to_siblings=True
    )
    assert noop is not None and noop.proxy_version == 1


@pytest.mark.asyncio
async def test_put_account_proxy_api_masked_preservation_and_session_invalidation(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "proxy_url", "http://127.0.0.1:7890")

    store = AccountStore(accounts_dir=tmp_path / "accounts_api")
    svc = AccountService(store)
    client = AIStudioClient()

    orig_svc = runtime_state.account_service
    orig_client = runtime_state.client
    runtime_state.account_service = svc
    runtime_state.client = client
    app.dependency_overrides[get_account_service] = lambda: svc

    try:
        acc = svc.save_account_from_cookies(
            name="Primary",
            email="primary@example.com",
            storage_state={
                "cookies": [
                    {"name": "SID", "value": "sid_api"},
                    {"name": "SAPISID", "value": "sapisid_api"},
                ]
            },
            cookie_id="cid_api_1",
        )
        await svc.activate_account(acc.id, client.session)

        old_ctx = client.session.active_context
        assert old_ctx is not None
        assert old_ctx.proxy_version == 0
        assert old_ctx.proxy_url == "http://127.0.0.1:7890"
        assert client.session.is_context_current(old_ctx) is True
        assert is_request_generation_current(old_ctx) is True

        auth_mgr = Auth403RetryManager()
        auth_mgr.pinned_ctx = old_ctx
        auth_mgr.current_prepared = PreparedRequest(
            url="https://example.test/rpc", headers={}, body="[]", ctx=old_ctx
        )
        assert is_prepared_binding_current(auth_mgr.current_prepared) is True

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as http_cli:
            # 1. PUT /api/accounts/{id}/proxy sets credentialed proxy and masks response
            resp = await http_cli.put(
                f"/api/accounts/{acc.id}/proxy",
                json={
                    "outbound_proxy": "http://proxyuser:TopSecret123@127.0.0.1:7895",
                    "apply_to_siblings": True,
                },
            )
            assert resp.status_code == 200
            payload = resp.json()
            assert payload["outbound_proxy"] == "http://proxyuser:***@127.0.0.1:7895"
            assert payload["effective_proxy"] == "http://proxyuser:***@127.0.0.1:7895"
            assert payload["proxy_version"] == 1

            # Unmasked secret is preserved in store
            stored = svc.get_account(acc.id)
            assert stored is not None
            assert stored.outbound_proxy == "http://proxyuser:TopSecret123@127.0.0.1:7895"

            # Old SessionContext is immediately invalidated across all guards!
            assert client.session.is_context_current(old_ctx) is False
            assert is_request_generation_current(old_ctx) is False
            assert auth_mgr.current_prepared is not None
            assert is_prepared_binding_current(auth_mgr.current_prepared) is False
            assert auth_mgr.resolve_pinned_context(client) is None
            assert auth_mgr.pinned_ctx is None

            # Active session context was refreshed to v1 + new proxy
            new_ctx = client.session.active_context
            assert new_ctx is not None
            assert new_ctx.proxy_version == 1
            assert new_ctx.proxy_url == "http://proxyuser:TopSecret123@127.0.0.1:7895"
            assert client.session.is_context_current(new_ctx) is True

            # Stale in-flight Set-Cookie from old proxy_version=0 is dropped!
            stale_cookies = dict(old_ctx.cookies)
            _sync_raw_set_cookies(
                ["SIDCC=poisoned_from_old_proxy; Path=/; Domain=.google.com"],
                auth_file=old_ctx.auth_file,
                cookies=stale_cookies,
                expected_cookie_id=old_ctx.cookie_id,
                expected_proxy_version=old_ctx.proxy_version,
            )
            disk_cookies = load_cookies_from_auth_file(old_ctx.auth_file)
            assert disk_cookies.get("SIDCC") != "poisoned_from_old_proxy"

            # 2. Editing name/notes via PUT /accounts/{id} with masked proxy keeps secret password intact
            edit_resp = await http_cli.put(
                f"/accounts/{acc.id}",
                json={
                    "name": "Primary Renamed",
                    "notes": "LAX residential",
                    "outbound_proxy": payload["outbound_proxy"],
                },
            )
            assert edit_resp.status_code == 200
            edited = edit_resp.json()
            assert edited["name"] == "Primary Renamed"
            assert edited["proxy_version"] == 1
            stored_after_edit = svc.get_account(acc.id)
            assert stored_after_edit is not None
            assert (
                stored_after_edit.outbound_proxy
                == "http://proxyuser:TopSecret123@127.0.0.1:7895"
            )
            assert stored_after_edit.notes == "LAX residential"

            # 3. Legacy PUT /accounts/{id}/proxy setting "direct" overrides global proxy -> effective_proxy is None
            direct_resp = await http_cli.put(
                f"/accounts/{acc.id}/proxy",
                json={"outbound_proxy": "direct"},
            )
            assert direct_resp.status_code == 200
            direct_payload = direct_resp.json()
            assert direct_payload["outbound_proxy"] == "direct"
            assert direct_payload["effective_proxy"] is None
            assert direct_payload["proxy_version"] == 2
            assert client.session.active_context is not None
            assert client.session.active_context.proxy_url is None

            # 4. Invalid proxy URL returns HTTP 400
            bad_resp = await http_cli.put(
                f"/api/accounts/{acc.id}/proxy",
                json={"outbound_proxy": "not-a-valid-proxy"},
            )
            assert bad_resp.status_code == 400
    finally:
        await client.close()
        app.dependency_overrides.pop(get_account_service, None)
        runtime_state.account_service = orig_svc
        runtime_state.client = orig_client


@pytest.mark.asyncio
async def test_waa_signer_env_sanitization_and_per_ipc_proxy_forwarding(
    monkeypatch, tmp_path
):
    for key in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.setenv(key, "http://leak.invalid:9999")
    monkeypatch.setattr(settings, "proxy_url", "direct")

    cmd = build_signer_command(tmp_path / "waa-signer", tmp_path / "state")
    assert not any(arg.startswith("-proxy=") for arg in cmd)

    for platform_name in ("win32", "linux"):
        with patch("sys.platform", platform_name):
            env = build_child_env()
        lowered = {k.lower() for k in env}
        assert lowered.isdisjoint(
            {"aistudio_proxy", "https_proxy", "http_proxy", "all_proxy"}
        )

    captured_payloads: list[dict[str, object]] = []
    fake_proc = MagicMock()

    async def fake_request(
        method: str, params: dict[str, object], **_kwargs: object
    ) -> dict[str, object]:
        assert method == "proof.mint"
        captured_payloads.append(dict(params))
        return {"ok": True, "proof": "!proof_ok", "poolState": "hot"}

    fake_proc.request = fake_request
    signer = LocalIpcProofSigner(process=fake_proc)

    # Explicit proxy_url -> forwarded in payload["proxy"]
    await signer.mint_proof(
        cookies={"SAPISID": "sap", "SID": "sid"},
        proxy_url="http://127.0.0.1:7895",
    )
    assert captured_payloads[-1].get("proxy") == "http://127.0.0.1:7895"

    # Explicit None or "direct" -> "proxy" omitted from payload
    await signer.mint_proof(
        cookies={"SAPISID": "sap", "SID": "sid"},
        proxy_url=None,
    )
    assert "proxy" not in captured_payloads[-1]

    await signer.mint_proof(
        cookies={"SAPISID": "sap", "SID": "sid"},
        proxy_url="direct",
    )
    assert "proxy" not in captured_payloads[-1]


@pytest.mark.asyncio
async def test_http_stream_transport_per_proxy_pool_isolation_and_deferred_eviction(
    monkeypatch,
):
    monkeypatch.setattr(settings, "proxy_url", "http://127.0.0.1:7890")
    transport = HTTPStreamTransport(use_ipc=False)
    try:
        ctx_direct = SessionContext(account_id="acc_direct", proxy_url=None)
        ctx_p1 = SessionContext(
            account_id="acc_p1", proxy_url="http://127.0.0.1:7895"
        )
        ctx_p1_same = SessionContext(
            account_id="acc_p1_b", proxy_url="http://127.0.0.1:7895"
        )
        ctx_p2 = SessionContext(
            account_id="acc_p2", proxy_url="socks5://127.0.0.1:1080"
        )

        cli_direct = await transport._get_client(ctx=ctx_direct)
        cli_p1 = await transport._get_client(ctx=ctx_p1)
        cli_p1_same = await transport._get_client(ctx=ctx_p1_same)
        cli_p2 = await transport._get_client(ctx=ctx_p2)

        assert cli_p1 is cli_p1_same
        assert cli_direct is not cli_p1
        assert cli_p1 is not cli_p2
        assert set(transport._clients.keys()) == {
            None,
            "http://127.0.0.1:7895",
            "socks5://127.0.0.1:1080",
        }

        # IPC params include proxy when non-empty and omit when None
        ipc_with_proxy = transport._build_ipc_send_params(
            url="https://alkalimakersuite-pa.clients6.google.com/$rpc/MakerSuiteService/GenerateContent",
            headers={},
            body="[]",
            auth_user="0",
            tier="Free",
            request_cookies={"SAPISID": "sap", "SID": "sid"},
            stream=False,
            proxy_url="http://127.0.0.1:7895",
        )
        assert ipc_with_proxy["proxy"] == "http://127.0.0.1:7895"

        ipc_direct = transport._build_ipc_send_params(
            url="https://alkalimakersuite-pa.clients6.google.com/$rpc/MakerSuiteService/GenerateContent",
            headers={},
            body="[]",
            auth_user="0",
            tier="Free",
            request_cookies={"SAPISID": "sap", "SID": "sid"},
            stream=False,
            proxy_url=None,
        )
        assert "proxy" not in ipc_direct
    finally:
        await transport.close()

    # Verify LRU pool eviction defers aclose() when all pools have active inflight requests
    evict_transport = HTTPStreamTransport(use_ipc=False)
    active_mocks: list[MagicMock] = []
    for idx in range(MAX_PROXY_POOLS):
        mock_cli = MagicMock(spec=httpx.AsyncClient)
        mock_cli.is_closed = False
        mock_cli.aclose = AsyncMock()
        key = f"http://127.0.0.1:{10000 + idx}"
        evict_transport._clients[key] = mock_cli
        evict_transport._acquire_inflight(mock_cli)
        active_mocks.append(mock_cli)

    oldest_cli = active_mocks[0]
    overflow_client = await evict_transport._get_client(
        proxy_url="http://127.0.0.1:29999"
    )
    try:
        assert "http://127.0.0.1:10000" not in evict_transport._clients
        # Oldest client is still inflight, so aclose() must be deferred
        oldest_cli.aclose.assert_not_awaited()
        assert id(oldest_cli) in evict_transport._stale_clients

        # Once the inflight request finishes, deferred aclose() executes immediately
        await evict_transport._release_inflight(oldest_cli)
        oldest_cli.aclose.assert_awaited_once()
        assert id(oldest_cli) not in evict_transport._stale_clients
    finally:
        await overflow_client.aclose()
        await evict_transport.close()


@pytest.mark.asyncio
async def test_prober_and_model_discovery_per_proxy_clients(monkeypatch):
    monkeypatch.setattr(settings, "proxy_url", "http://127.0.0.1:7890")
    observed_proxies: list[object] = []
    real_async_client = httpx.AsyncClient

    class RecordingAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            observed_proxies.append(kwargs.get("proxy"))
            kwargs.pop("proxy", None)
            kwargs.pop("http2", None)
            kwargs["transport"] = httpx.MockTransport(
                lambda _req: httpx.Response(200, text="[1]")
            )
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingAsyncClient)

    cookies = {"SID": "s1", "SAPISID": "sap1"}
    # Omitted proxy_url uses settings.proxy_url
    await account_prober.probe_account_benefit_tier(cookies)
    # Explicit proxy_url=None uses direct (None) even when settings.proxy_url is set
    await account_prober.probe_account_benefit_tier(cookies, proxy_url=None)
    # Explicit dedicated proxy
    await account_prober.probe_account_benefit_tier(
        cookies, proxy_url="http://127.0.0.1:7895"
    )
    assert observed_proxies == [
        "http://127.0.0.1:7890",
        None,
        "http://127.0.0.1:7895",
    ]

    svc = ModelDiscoveryService()
    c1 = svc._get_http_client(None)
    c2 = svc._get_http_client("http://127.0.0.1:7895")
    assert c1 is not c2
    assert set(svc._http_clients.keys()) == {None, "http://127.0.0.1:7895"}
    await svc.close()
    assert svc._http_clients == {}
    assert c1.is_closed and c2.is_closed


@pytest.mark.asyncio
async def test_cookie_sync_and_import_api_proxy_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "proxy_url", None)

    store = AccountStore(accounts_dir=tmp_path / "accounts_cookie_iso")
    svc = AccountService(store)

    orig_svc = runtime_state.account_service
    runtime_state.account_service = svc
    app.dependency_overrides[get_account_service] = lambda: svc

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as http_cli:
            r1 = await http_cli.post(
                "/api/accounts/import-cookies",
                json={
                    "cookies": "SID=anchor_sid_1; SAPISID=anchor_sap_1; __Secure-1PSIDTS=ts_a",
                    "name": "Acc A",
                    "email": "acca@example.com",
                    "auth_user": "0",
                    "tier": "Free",
                    "outbound_proxy": "http://127.0.0.1:7895",
                },
            )
            assert r1.status_code == 200

            # Conflicting proxy on same session anchor returns HTTP 400
            r_conflict = await http_cli.post(
                "/api/accounts/import-cookies",
                json={
                    "cookies": "SID=anchor_sid_1; SAPISID=anchor_sap_1; __Secure-1PSIDTS=ts_b",
                    "name": "Acc B",
                    "email": "accb@example.com",
                    "auth_user": "1",
                    "tier": "Free",
                    "outbound_proxy": "http://127.0.0.1:7896",
                },
            )
            assert r_conflict.status_code == 400

        # Distinct session anchors on distinct proxies never cross-pollinate cookies even if cookie_id matches
        acc1 = store.get_account(r1.json()["account_id"])
        assert acc1 is not None
        acc2 = svc.save_account_from_cookies(
            name="Acc Different Proxy",
            email="diff@example.com",
            storage_state={
                "cookies": [
                    {"name": "SID", "value": "anchor_sid_2"},
                    {"name": "SAPISID", "value": "anchor_sap_2"},
                    {"name": "__Secure-1PSIDTS", "value": "orig_ts_2"},
                ]
            },
            auth_user="1",
            cookie_id=acc1.cookie_id,
            outbound_proxy="http://127.0.0.1:7896",
        )
        updated_ids = store.update_account_cookies(
            account_id=acc1.id,
            new_cookies={"__Secure-1PSIDTS": "rotated_ts_1"},
        )
        assert updated_ids == [acc1.id]
        acc2_cookies = load_cookies_from_auth_file(store.get_auth_path(acc2.id))
        assert acc2_cookies["__Secure-1PSIDTS"] == "orig_ts_2"
    finally:
        app.dependency_overrides.pop(get_account_service, None)
        runtime_state.account_service = orig_svc


def test_gateway_session_unused_import_clean():
    session = GatewaySession()
    assert session.active_context is None


@pytest.mark.asyncio
async def test_clearing_sibling_proxy_with_conflicting_rules_and_atomic_batch_import(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from aistudio_api.application.account_import_service import (
        AccountImportError,
        import_bundle_accounts,
    )
    from aistudio_api.infrastructure.config import invalidate_config_cache

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "account_proxy_rules:\n"
        "  u0@lax.example:\n"
        "    outbound_proxy: http://127.0.0.1:7895\n"
        "  u1@tokyo.example:\n"
        "    outbound_proxy: http://127.0.0.1:7896\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setattr(settings, "config_file", str(cfg_path))
    monkeypatch.setattr(settings, "proxy_url", None)
    invalidate_config_cache()

    try:
        # 1. [P2-15]: batch_import_accounts 预检冲突，零部分落盘
        store_batch = AccountStore(accounts_dir=tmp_path / "accounts_atomic_batch")
        svc_batch = AccountService(store_batch)
        shared_state: dict[str, object] = {
            "cookies": [
                {"name": "SID", "value": "sid_atomic"},
                {"name": "SAPISID", "value": "sap_atomic"},
            ]
        }
        with pytest.raises(ValueError, match="冲突的出站代理"):
            svc_batch.batch_import_accounts(
                probed_list=[
                    {"auth_user": "0", "email": "u0@lax.example", "tier": "Pro"},
                    {"auth_user": "1", "email": "u1@tokyo.example", "tier": "Free"},
                ],
                storage_state=shared_state,
                cookie_id="cid_atomic",
            )
        assert svc_batch.list_accounts() == []

        # 2. [P2-15]: import_bundle_accounts 预检冲突，零部分落盘
        with pytest.raises(AccountImportError) as bundle_err:
            await import_bundle_accounts(
                account_service=svc_batch,
                runtime_state=SimpleNamespace(rotator=None, client=None),
                accounts=[
                    {
                        "name": "Bundle u0",
                        "email": "u0@lax.example",
                        "auth_user": "0",
                        "tier": "Pro",
                        "cookies": "SID=sid_atomic; SAPISID=sap_atomic",
                    },
                    {
                        "name": "Bundle u1",
                        "email": "u1@tokyo.example",
                        "auth_user": "1",
                        "tier": "Free",
                        "cookies": "SID=sid_atomic; SAPISID=sap_atomic",
                    },
                ],
            )
        assert bundle_err.value.status_code == 400
        assert svc_batch.list_accounts() == []

        # 3. [P2-14]: 同锚点兄弟显式绑定统一代理后，清空 outbound_proxy="" 若命中冲突规则必须拒绝且零修改
        u0 = store_batch.save_account(
            name="Unified u0",
            email="u0@lax.example",
            storage_state=shared_state,
            auth_user="0",
            cookie_id="cid_unified",
            outbound_proxy="socks5://127.0.0.1:1080",
        )
        u1 = store_batch.save_account(
            name="Unified u1",
            email="u1@tokyo.example",
            storage_state=shared_state,
            auth_user="1",
            cookie_id="cid_unified",
            outbound_proxy="socks5://127.0.0.1:1080",
        )
        with pytest.raises(ValueError, match="不一致"):
            store_batch.update_account_proxy(u0.id, "", apply_to_siblings=True)

        re_u0 = store_batch.get_account(u0.id)
        re_u1 = store_batch.get_account(u1.id)
        assert re_u0 is not None and re_u0.outbound_proxy == "socks5://127.0.0.1:1080"
        assert re_u1 is not None and re_u1.outbound_proxy == "socks5://127.0.0.1:1080"
    finally:
        invalidate_config_cache()


@pytest.mark.asyncio
async def test_config_yaml_hot_reload_refreshes_active_proxy_and_clients_disable_trust_env(
    monkeypatch, tmp_path
):
    import asyncio

    from aistudio_api.infrastructure.config import invalidate_config_cache
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "account_proxy_rules:\n"
        "  hot@example.com:\n"
        "    outbound_proxy: http://127.0.0.1:7895\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setattr(settings, "config_file", str(cfg_path))
    monkeypatch.setattr(settings, "proxy_url", None)
    monkeypatch.setattr(settings, "web_password", None)
    invalidate_config_cache()

    store = AccountStore(accounts_dir=tmp_path / "accounts_hot")
    svc = AccountService(store)
    client = AIStudioClient()
    orig_svc = runtime_state.account_service
    orig_client = runtime_state.client
    runtime_state.account_service = svc
    runtime_state.client = client

    try:
        # 保存未显式写死 outbound_proxy、完全依赖 account_proxy_rules 的活跃账号
        acc = store.save_account(
            name="Hot Rule Account",
            email="hot@example.com",
            storage_state={"cookies": [{"name": "SID", "value": "sid_hot"}]},
            outbound_proxy="",
        )
        # 清空构造时自动落盘的代理以模拟纯规则解析账号
        store.update_account_proxy(acc.id, "", apply_to_siblings=True)
        await svc.activate_account(acc.id, client.session)
        assert client.session.active_context is not None
        assert client.session.active_context.proxy_url == "http://127.0.0.1:7895"

        model_discovery._last_fetched_at = 9999999999.0
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as api_cli:
            put_res = await api_cli.put(
                "/config/yaml",
                json={
                    "yaml_content": (
                        "account_proxy_rules:\n"
                        "  hot@example.com:\n"
                        "    outbound_proxy: http://127.0.0.1:7898\n"
                    )
                },
            )
            assert put_res.status_code == 200

        # [P2-10]: 热重载后活跃会话 proxy_url 立即刷新，且模型发现缓存已失效
        assert client.session.active_context is not None
        assert client.session.active_context.proxy_url == "http://127.0.0.1:7898"
        assert model_discovery._last_fetched_at == 0.0

        # [P2-9] & [P2-12]: HTTPStreamTransport 禁用 trust_env，且并发满池驱逐不重复建池或泄漏句柄
        tr = HTTPStreamTransport(proxy_url="direct", use_ipc=False)
        direct_cli = await tr._get_client(proxy_url="direct")
        assert direct_cli._trust_env is False
        for i in range(MAX_PROXY_POOLS):
            await tr._get_client(proxy_url=f"http://127.0.0.1:{10000 + i}")
        c_a, c_b = await asyncio.gather(
            tr._get_client(proxy_url="http://127.0.0.1:19999"),
            tr._get_client(proxy_url="http://127.0.0.1:19999"),
        )
        assert c_a is c_b
        await tr.close()

        # [P2-9] & [P2-13]: ModelDiscoveryService 禁用 trust_env，且满 32 驱逐的客户端在 close() 时被干净关闭
        md = ModelDiscoveryService()
        first_md_cli = md._get_http_client("direct")
        assert first_md_cli._trust_env is False
        for i in range(35):
            md._get_http_client(f"http://127.0.0.1:{20000 + i}")
        assert first_md_cli in md._retired_http_clients
        await md.close()
        assert first_md_cli.is_closed is True
    finally:
        await client.close()
        runtime_state.account_service = orig_svc
        runtime_state.client = orig_client
        invalidate_config_cache()
