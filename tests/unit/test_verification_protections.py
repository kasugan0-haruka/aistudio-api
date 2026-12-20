"""人工验证、严格探活和上游错误传递。"""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from aistudio_api.api.app import app
from aistudio_api.api.routes_accounts import rotate_account_cookies
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.account_service import AccountService
from aistudio_api.application.retry_executor import handle_attempt_exception
from aistudio_api.config import settings
from aistudio_api.domain.errors import (
    AccountVerificationRequiredError,
    LocalWaaError,
    RequestError,
    UsageLimitExceeded,
    classify_error,
    is_captcha_challenge_payload,
)
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.account.proxy_policy import mask_proxy_url
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.streaming import StreamingGateway
from aistudio_api.infrastructure.utils.logger import UnifiedFormatter


@pytest.mark.parametrize(
    "text",
    [
        "reCAPTCHA",
        "captcha",
        "Unusual traffic",
        "/sorry/index",
        "google.com/sorry",
        "challenge_required",
        "verify you are human",
        "验证您是真人",
        "验证您是人类",
        "扫描此二维码",
        "人机验证",
        "异常流量",
    ],
)
def test_captcha_precedes_quota_and_auth_classification(text):
    assert is_captcha_challenge_payload(text)
    for status in (200, 403, 429):
        assert isinstance(
            classify_error(status, f"<html>{text}</html>"),
            AccountVerificationRequiredError,
        )


@pytest.fixture
def account_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "persist_rotator", False)
    store = AccountStore(tmp_path / "accounts")
    account = store.save_account(
        "One", "one@example.test", {"cookies": []}, cookie_id="initial"
    )
    service = AccountService(store)
    rotator = AccountRotator(store)
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "client", None)
    return store, account, service, rotator


@pytest.mark.parametrize("prefix", ["/accounts", "/api/accounts"])
async def test_verification_requires_explicit_restore(account_pool, prefix, tmp_path):
    store, account, service, rotator = account_pool
    ctx = SessionContext(
        auth_file=str(store.get_auth_path(account.id)), cookie_id="initial"
    )
    switch = AsyncMock(return_value=True)
    rotator.record_rate_limited(account.id, "example")
    with pytest.raises(HTTPException) as error:
        await handle_attempt_exception(
            classify_error(429, "<html>/sorry/index</html>"),
            attempt=0,
            normalized_model="example",
            model_path="example",
            request_ctx=ctx,
            switch_account=switch,
        )
    assert error.value.status_code == 403
    switch.assert_not_awaited()
    stats = rotator.get_account_stats(account.id)
    assert stats and stats.auth_errors == 1
    assert stats.daily_models["example"].requests == 1
    root = tmp_path / "accounts"
    for path in (root / account.id / "meta.json", root / "registry.json"):
        doc = json.loads(path.read_text(encoding="utf-8"))
        meta = doc["accounts"][account.id] if "accounts" in doc else doc
        assert meta["needs_verification"] and meta["verification_reason"]
        assert not meta["enabled"]
    service.toggle_account_enabled(account.id, True)
    service.batch_toggle_group(account.group, True)
    assert not rotator.is_account_available(account.id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        listing = await client.get(prefix, headers={"Accept": "application/json"})
        assert listing.status_code == 200
        assert listing.json()[0]["needs_verification"]
        result = await client.post(f"{prefix}/{account.id}/verify")
        assert result.status_code == 200
        assert result.json()["enabled"] and not result.json()["needs_verification"]
        assert result.json()["verification_reason"] is None
        assert (await client.post(f"{prefix}/missing/verify")).status_code == 404
        service.toggle_account_enabled(account.id, False)
        assert not (await client.post(f"{prefix}/{account.id}/verify")).json()[
            "enabled"
        ]
    assert stats.auth_errors == 0 and stats.get_cooldown_remaining("example") > 0


def test_verification_save_failure_rolls_back_metadata(
    account_pool, tmp_path, monkeypatch
):
    from aistudio_api.infrastructure.account import account_store

    store, account, service, _ = account_pool
    original_write = account_store._atomic_write_json

    def failing_write(path, data):
        if path.name == "registry.json":
            raise OSError("test write error")
        original_write(path, data)

    monkeypatch.setattr(account_store, "_atomic_write_json", failing_write)
    with pytest.raises(OSError):
        service.mark_needs_verification(account.id, "manual")
    current = store.get_account(account.id)
    assert current is not None and current.enabled and not current.needs_verification
    meta = tmp_path / "accounts" / account.id / "meta.json"
    assert not json.loads(meta.read_text(encoding="utf-8"))["needs_verification"]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (503, "overload", 503),
        (None, "local IPC timeout", 502),
        (429, "limit", 429),
        (200, "<html>captcha</html>", 403),
    ],
)
async def test_media_errors_bound_to_dispatched_account(
    account_pool, monkeypatch, status, body, expected
):
    from aistudio_api.application import media_operations

    store, first, service, rotator = account_pool
    second = store.save_account("Two", "two@example.test", {"cookies": []})
    ctx = SessionContext(
        auth_file=str(store.get_auth_path(first.id)), cookie_id="initial"
    )
    monkeypatch.setattr(
        media_operations, "ensure_active_account", AsyncMock(return_value=ctx)
    )
    client = MagicMock()
    client.session.generate_snapshot = AsyncMock(return_value="test")

    async def respond(**options):
        assert options["ctx"] is ctx
        assert rotator._inflight_counts == {first.id: 1}
        service.set_active_account(second.id)
        if status is None:
            raise LocalWaaError(body)
        options["response_headers"]["retry-after"] = "17"
        return status, body.encode()

    client.session.send_request = respond
    with pytest.raises(RequestError) as error:
        await media_operations.handle_gemini_predict(
            "example", {"instances": [{"prompt": "example"}]}, client
        )
    assert error.value.status == expected
    st = rotator.get_account_stats(first.id)
    other = rotator.get_account_stats(second.id)
    assert st and other and not other.daily_models and not rotator._inflight_counts
    if status is None:
        assert st.network_faults == 0 and st.network_avoid_until == 0
        return
    assert st.daily_models["example"].requests == int(expected == 429)
    if expected == 429:
        assert st.daily_models["example"].last_limit_retry_after == 17
    if expected == 503:
        assert st.network_faults == 1
    if expected == 403:
        updated = store.get_account(first.id)
        assert updated and updated.needs_verification


def test_legacy_metadata_and_sanitized_verification_reason(account_pool):
    _, account, service, _ = account_pool
    legacy = AccountMeta.from_dict({"id": "old"})
    assert not legacy.needs_verification and legacy.verification_reason is None
    url = "socks5://user:p%40ssword@localhost:3128"
    current = service.mark_needs_verification(account.id, url + "x" * 520)
    assert (
        current
        and current.verification_reason
        and len(current.verification_reason) == 500
    )
    assert "p%40ssword" not in current.verification_reason
    assert mask_proxy_url(url) == "socks5://user:***@localhost:3128"
    assert (
        mask_proxy_url("http://:private@localhost:3128") == "http://***@localhost:3128"
    )
    record = logging.LogRecord(
        "test", logging.WARNING, "file", 1, "proxy=%s", (url,), None
    )
    assert "p%40ssword" not in UnifiedFormatter().format(record)


@pytest.mark.parametrize(
    ("valid", "reason", "unfreeze"),
    [
        (True, "ok", True),
        (False, "ok", False),
        (True, "probe_error:timeout", False),
        (True, "http_503", False),
        (True, "redirect", False),
    ],
)
async def test_manual_rotation_only_unfreezes_on_confirmed_session(
    account_pool, monkeypatch, valid, reason, unfreeze
):
    _, account, service, rotator = account_pool
    rotator.record_rate_limited(account.id, "model")
    rotator.record_session_expired(account.id, "model")
    monkeypatch.setattr(
        service,
        "rotate_account_cookies",
        AsyncMock(return_value={"ok": True, "status": 200, "cookies": {}}),
    )
    probe = AsyncMock(return_value=(valid, reason))
    monkeypatch.setattr(
        "aistudio_api.api.routes_accounts.probe_aistudio_session", probe
    )
    await rotate_account_cookies(account.id, service, runtime_state)
    probe.assert_awaited_once()
    stats = rotator.get_account_stats(account.id)
    assert stats and stats.session_expired is not unfreeze
    assert stats.daily_models["model"].rate_limited == 1


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (429, "too many requests", UsageLimitExceeded),
        (429, "<html>unusual traffic</html>", AccountVerificationRequiredError),
        (
            200,
            "<html>" + "x" * 1024 + "/sorry/index</html>",
            AccountVerificationRequiredError,
        ),
    ],
)
async def test_gateway_preserves_response_metadata(stream, status, body, kind):
    client = AIStudioClient()
    session = client.session
    request = PreparedRequest(
        url="https://example.test/", headers={}, body="[]", ctx=SessionContext()
    )

    def respond(_request):
        return httpx.Response(status, text=body, headers={"Retry-After": "17"})

    transport = session._transport
    transport._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(kind) as error:
            if stream:
                async for _ in StreamingGateway(session=session).stream_chat(
                    request=request, model="model"
                ):
                    pytest.fail("unexpected output")
            else:
                await client.generate_content(prepared=request)
        if isinstance(error.value, UsageLimitExceeded):
            assert (
                error.value.quota_info
                and error.value.quota_info.retry_after_seconds == 17
            )
    finally:
        await transport.close()
