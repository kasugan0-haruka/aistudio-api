"""配额周期、并发结算和故障隔离的回归测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from aistudio_api.api.routes_rotation import get_rotation_status
from aistudio_api.api.state import runtime_state
from aistudio_api.application import rotator_stats
from aistudio_api.application.account_rotator import AccountRotator
from aistudio_api.application.retry_executor import handle_attempt_exception
from aistudio_api.application.rotator_stats import AccountStats, quota_window
from aistudio_api.config import settings
from aistudio_api.domain.errors import (
    InterruptedStreamError,
    QuotaErrorInfo,
    RequestError,
    TransportError,
)
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.account_store import AccountStore
from aistudio_api.infrastructure.config import get_configured_rotator_settings
from aistudio_api.infrastructure.config.config_validator import validate_config_sections


@pytest.fixture
def clock(monkeypatch):
    ts = datetime(2026, 2, 1, 19, 0, tzinfo=UTC).timestamp()
    fake = SimpleNamespace(now=ts)
    monkeypatch.setattr(rotator_stats, "time", SimpleNamespace(time=lambda: fake.now))
    cfg = get_configured_rotator_settings()
    monkeypatch.setitem(
        cfg, "quota_reset", {"timezone": "Asia/Shanghai", "hour": 4, "minute": 30}
    )
    return fake


@pytest.fixture
def family(monkeypatch):
    monkeypatch.setattr(
        AccountStats,
        "_quota_siblings",
        lambda self, model: (
            ("first", "second") if model in {"first", "second"} else (model,)
        ),
    )


def test_only_success_and_quota_responses_spend_model_requests():
    st = AccountStats("one")
    model = "example"
    st.record_auth_error(model)
    st.record_session_expired(model)
    st.record_error(model)
    st.record_network_fault(model)
    daily = st.daily_models[model]
    assert daily.requests == 0 and daily.errors == 4 and st.total_requests == 4
    st.record_success(model, {"total_tokens": 42})
    st.record_rate_limited(model)
    assert daily.requests == 2 and daily.success == 1 and daily.total_tokens == 42


def test_concurrent_burst_sibling_daily_lock_and_custom_rollover(clock, family):
    st = AccountStats("one")
    dispatch = clock.now - 3
    st.record_rate_limited("first", started_at=dispatch)
    assert st.get_cooldown_remaining("second") == 60
    assert st.daily_models["second"].requests == 0
    clock.now += 1
    st.record_rate_limited("second", started_at=dispatch)
    assert st.get_cooldown_remaining("first") == 60
    st.record_success("second", {"total_tokens": 21}, started_at=dispatch)
    assert st.daily_models["second"].total_tokens == 21
    assert st.get_cooldown_remaining("first") == 60
    clock.now += 65
    st.record_rate_limited("first", started_at=dispatch)
    st = AccountStats.from_dict(st.to_dict())
    assert st.get_cooldown_remaining("second") == 60
    clock.now += 61
    st.record_success("first", started_at=dispatch)
    assert st.daily_models["second"].rate_limited == 3
    st.record_rate_limited("second", started_at=clock.now)
    assert st.get_cooldown_remaining("first") == 5400 - 127
    assert st.get_cooldown_remaining("second") == 5400 - 127
    assert st.is_available("unrelated")
    assert st.daily_date_la == "2026-02-01"
    clock.now += 5400 - 127
    assert st.is_available("first")
    assert st.daily_date_la == "2026-02-02"
    assert not st.daily_models


def test_new_success_and_expiry_reset_different_state(clock, family):
    st = AccountStats("one")
    st.record_rate_limited("first")
    st.record_session_expired("first")
    before = st.daily_models["first"].to_dict()
    st.clear_session_expired()
    assert (
        not st.session_expired and st.auth_errors == 0 and st.last_session_expired == 0
    )
    assert st.daily_models["first"].to_dict() == before
    clock.now += 61
    st.record_success("second", started_at=clock.now)
    for model in ("first", "second"):
        assert st.daily_models[model].rate_limited == 0
        assert st.daily_models[model].last_short_cooldown_until == 0
    st.record_rate_limited("first")
    assert st.get_cooldown_remaining("first") == 60


@pytest.mark.parametrize(
    ("info", "seconds"),
    [
        (QuotaErrorInfo(unit="minute"), 60),
        (QuotaErrorInfo(unit="minute", retry_after_seconds=5), 5.5),
        (QuotaErrorInfo(retry_after_seconds=120), 120),
        (QuotaErrorInfo(retry_after_seconds=7), 7.5),
        (QuotaErrorInfo(unit="zero"), 5400),
        (QuotaErrorInfo(unit="day"), 5400),
        (QuotaErrorInfo(is_daily=True, retry_after_seconds=30), 30),
        (QuotaErrorInfo(retry_after_seconds=121), 121),
    ],
)
def test_explicit_429_and_rpm(clock, info, seconds):
    st = AccountStats("one")
    st.record_rate_limited("first", quota_info=info)
    assert st.get_cooldown_remaining("first") == seconds
    if not info.is_daily and seconds <= 120:
        clock.now += seconds + 1
        st.record_rate_limited("first", quota_info=info)
        assert st.get_cooldown_remaining("first") == seconds


def test_global_scope_and_monotonic_cooldown(clock, family):
    st = AccountStats("one")
    st.record_rate_limited("first", quota_info=QuotaErrorInfo(is_global=True))
    assert set(st.daily_models) == {"general"}
    assert st.get_cooldown_remaining("unrelated") == 60
    st.record_rate_limited("first", quota_info=QuotaErrorInfo(retry_after_seconds=7200))
    clock.now += 1
    st.record_rate_limited(
        "second", quota_info=QuotaErrorInfo(unit="minute", retry_after_seconds=3)
    )
    assert st.get_cooldown_remaining("first") == 7199
    clock.now += 5400
    assert st.get_cooldown_remaining("second") == 1799
    assert st.is_available("unrelated")


def test_legacy_policy_still_escalates(clock, monkeypatch):
    monkeypatch.setitem(
        get_configured_rotator_settings(), "repeat_429_daily_lock", False
    )
    st = AccountStats("one")
    for seconds in (60, 300, 900, 1800):
        st.record_rate_limited("first", quota_info=QuotaErrorInfo())
        assert st.get_cooldown_remaining("first") == seconds


@pytest.mark.parametrize(
    ("day", "hours"),
    [
        (datetime(2026, 3, 8, 8, tzinfo=UTC), 23),
        (datetime(2026, 11, 1, 7, tzinfo=UTC), 25),
    ],
)
def test_reset_respects_dst(day, hours, monkeypatch):
    monkeypatch.setattr(
        rotator_stats,
        "get_configured_rotator_settings",
        lambda: {
            "quota_reset": {
                "timezone": "America/Los_Angeles",
                "hour": 0,
                "minute": 0,
            }
        },
    )
    key, deadline = quota_window(day.timestamp())
    assert key == day.date().isoformat()
    assert deadline - day.timestamp() == hours * 3600


def test_default_reset_is_fixed_bjt_16():
    # 2026-06-01 08:00 UTC == 2026-06-01 16:00 Asia/Shanghai even during US DST
    ts = datetime(2026, 6, 1, 8, 0, tzinfo=UTC).timestamp()
    key, deadline = quota_window(ts)
    assert key == "2026-06-01"
    assert deadline - ts == 24 * 3600


async def test_rotation_api_uses_same_quota_clock(clock, monkeypatch):
    monkeypatch.setattr("aistudio_api.api.routes_rotation.time", rotator_stats.time)
    monkeypatch.setattr(runtime_state, "rotator", MagicMock())
    status = await get_rotation_status(runtime_state)
    assert status["next_reset_at"] == clock.now + 5400
    assert status["seconds_until_reset"] == 5400


@pytest.mark.parametrize(
    "bad",
    [
        {"quota_reset": {"timezone": "Missing/Zone"}},
        {"quota_reset": {"hour": 24}},
        {"quota_reset": {"minute": -1}},
        {"quota_reset": {"minute": True}},
        {"repeat_429_daily_lock": 1},
        {"enforce_tier_quotas": "yes"},
        {"network": {"same_account_retries": 0.5}},
        {"network": {"avoid_seconds": float("inf")}},
        {"network": {"rotate_after": 0}},
    ],
)
def test_rejects_invalid_rotator_values(bad):
    with pytest.raises(ValueError, match="rotator"):
        validate_config_sections({"rotator": bad})


def pool(monkeypatch, size):
    monkeypatch.setattr(settings, "persist_rotator", False)
    accounts = {str(i): AccountMeta(str(i), str(i), None, "") for i in range(size)}
    store = MagicMock(spec=AccountStore)
    store.list_accounts.return_value = list(accounts.values())
    store.get_account.side_effect = accounts.get
    return AccountRotator(store)


@pytest.mark.parametrize("kind", ["request", "token"])
async def test_hard_cap_aggregates_siblings_even_on_fast_path(
    monkeypatch, family, kind
):
    from aistudio_api.infrastructure.config.tier_quota_resolver import TierQuotaLimits

    monkeypatch.setattr(
        rotator_stats,
        "resolve_tier_quota_limits",
        lambda tier, model: TierQuotaLimits(2, 10),
    )
    monkeypatch.setitem(get_configured_rotator_settings(), "enforce_tier_quotas", False)
    rotator = pool(monkeypatch, 1)
    rotator.record_success(
        "0", "second", usage={"total_tokens": 10 if kind == "token" else 1}
    )
    if kind == "request":
        rotator.record_success("0", "second")
    assert rotator.is_account_available("0", "first")
    assert await rotator.get_next_account("first", current_account_id="0")
    monkeypatch.setitem(get_configured_rotator_settings(), "enforce_tier_quotas", True)
    assert not rotator.is_account_available("0", "first")
    assert await rotator.get_next_account("first", current_account_id="0") is None
    assert await rotator.get_next_account("first") is None
    assert rotator.is_account_available("0", "unrelated")


async def test_network_avoidance_only_when_alternative_exists(clock, monkeypatch):
    monkeypatch.setattr(
        "aistudio_api.application.account_rotator.time", rotator_stats.time
    )
    monkeypatch.setattr(
        "aistudio_api.application.rotator_scoring.time", rotator_stats.time
    )
    rotator = pool(monkeypatch, 2)
    rotator.record_network_fault("0", "example")
    st = rotator.get_account_stats("0")
    assert st is not None and st.network_avoid_until - st.last_network_fault == 75
    assert st.is_network_avoided(st.last_network_fault + 74)
    assert not st.is_network_avoided(st.last_network_fault + 75)
    st.record_success("example", started_at=st.last_network_fault - 1)
    assert st.network_faults == 1
    selected = await rotator.get_next_account("example", current_account_id="0")
    assert selected is not None and selected.id == "1"
    rotator.record_session_expired("1")
    selected = await rotator.get_next_account("example", current_account_id="0")
    assert selected is not None and selected.id == "0"
    # 规避窗口尚未结束前，不应提前消除规避标记
    st.record_success("example", started_at=st.last_network_fault + 1)
    assert st.is_network_avoided(clock.now) and st.network_faults == 1
    # 规避窗口到期后，迟到的故障前旧请求依然不得清零 network_faults ([P2-3])
    clock.now += 75
    st.record_success("example", started_at=st.last_network_fault - 1)
    assert st.network_faults == 1
    # 真正的故障后新请求在规避窗口到期后成功，正常清零
    st.record_success("example", started_at=st.last_network_fault + 1)
    assert not st.network_avoid_until and st.network_faults == 0


@pytest.mark.parametrize(
    "error",
    [
        TransportError("connection lost"),
        RequestError(500),
        RequestError(502),
        RequestError(503),
        RequestError(504),
    ],
)
@pytest.mark.parametrize(
    ("elapsed", "visible", "retry"),
    [(44999, False, True), (45000, False, False), (1, True, False)],
)
async def test_network_fault_replay_boundary(
    error, elapsed, visible, retry, monkeypatch
):
    rotator = pool(monkeypatch, 2)
    service = MagicMock()
    service.get_active_account.return_value = AccountMeta("0", "test", None, "")
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    switch = AsyncMock(return_value=True)

    async def do_switch(**kwargs):
        await switch(**kwargs)
        service.get_active_account.return_value = AccountMeta("1", "test", None, "")
        return True

    operation = handle_attempt_exception(
        error,
        attempt=0,
        model_path="example",
        normalized_model="example",
        has_yielded_data=visible,
        duration_ms=elapsed,
        switch_account=do_switch,
    )
    if retry:
        assert await operation
    else:
        with pytest.raises(HTTPException):
            await operation
    assert switch.await_count == int(retry)
    st = rotator.get_account_stats("0")
    assert st and st.network_faults == 1 and st.daily_models["example"].requests == 0


async def test_503_cannot_replay_on_same_account(monkeypatch):
    rotator = pool(monkeypatch, 1)
    service = MagicMock()
    service.get_active_account.return_value = AccountMeta("0", "only", None, "")
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    with pytest.raises(HTTPException) as error:
        await handle_attempt_exception(
            RequestError(503, "overloaded"),
            attempt=0,
            model_path="example",
            normalized_model="example",
            switch_account=AsyncMock(return_value=True),
            duration_ms=42,
        )
    assert error.value.status_code == 503


async def test_no_retry_after_unparsed_upstream_chunk():
    switch = AsyncMock(return_value=True)
    with pytest.raises(HTTPException):
        await handle_attempt_exception(
            InterruptedStreamError("truncated"),
            attempt=0,
            model_path="example",
            normalized_model="example",
            stream=True,
            duration_ms=1,
            switch_account=switch,
        )
    switch.assert_not_awaited()


def test_concurrent_minute_and_ambiguous_429_no_false_daily_lock(clock, family):
    st = AccountStats("one")
    t0 = clock.now
    # 1. 显式 RPM (unit="minute") 限流绝不递增 ambiguous_429_streak
    st.record_rate_limited(
        "first", started_at=t0 - 1, quota_info=QuotaErrorInfo(unit="minute")
    )
    assert st.daily_models["first"].ambiguous_429_streak == 0
    assert st.get_cooldown_remaining("second") == 60

    # 2. 紧随其后的并发未分类/歧义 429 仅启动 burst #1 (60s 短冷却)，绝不误锁全天 ([P1-1])
    clock.now += 2
    st.record_rate_limited("second", started_at=t0 - 1)
    assert st.daily_models["first"].ambiguous_429_streak == 1
    assert st.daily_models["second"].ambiguous_429_streak == 1
    assert not st.daily_models["first"].drip_mode
    assert st.get_cooldown_remaining("first") == 60

    # 3. 冷却到期后再次命中显式短 Retry-After (<=120s)，同样不升级全天锁
    clock.now += 65
    st.record_rate_limited(
        "first",
        started_at=clock.now,
        quota_info=QuotaErrorInfo(retry_after_seconds=30),
    )
    assert st.daily_models["first"].ambiguous_429_streak == 1
    assert not st.daily_models["first"].drip_mode
    assert st.get_cooldown_remaining("second") == 30.5

    # 4. 冷却到期后无成功恢复，新派发请求再次命中歧义 429 -> 升级锁定至配额重置
    clock.now += 35
    st.record_rate_limited("second", started_at=clock.now)
    assert st.daily_models["first"].ambiguous_429_streak == 2
    assert st.daily_models["first"].drip_mode is True
    assert st.get_cooldown_remaining("first") == 5400 - 102


def test_post_cooldown_429_not_exempted_by_straggler(clock, family):
    st = AccountStats("one")
    t0 = clock.now
    # Burst #1 starts at t0 -> burst_cooldown_until = t0 + 60
    st.record_rate_limited("first", started_at=t0 - 1)
    assert st.daily_models["first"].burst_cooldown_until == t0 + 60

    # 61s 后 burst #1 已到期，新请求 post_req 在 t0 + 61 派发；
    # 在 post_req 返回前，早于 burst_started_at 的滞后旧请求 straggler 在 t0 + 62 才返回 429
    post_dispatch = t0 + 61
    clock.now = t0 + 62
    st.record_rate_limited("first", started_at=t0 - 5)
    assert st.daily_models["first"].ambiguous_429_streak == 1
    assert not st.daily_models["first"].drip_mode
    # 滞后旧请求绝不推迟 burst_cooldown_until ([P2-1])
    assert st.daily_models["first"].burst_cooldown_until == t0 + 60

    # t0 + 63 时，真正冷却后新派发的 post_req 触发第二次歧义 429 -> 必须升级全天锁
    clock.now = t0 + 63
    st.record_rate_limited("second", started_at=post_dispatch)
    assert st.daily_models["first"].ambiguous_429_streak == 2
    assert st.daily_models["first"].drip_mode is True
    assert st.get_cooldown_remaining("first") == 5400 - 63


def test_explicit_retry_after_crosses_daily_reset_without_cap(clock):
    # 距离每日配额重置仅剩 10 秒时收到显式 Retry-After: 90 ([P2-2])
    clock.now += 5390
    st = AccountStats("one")
    st.record_rate_limited("first", quota_info=QuotaErrorInfo(retry_after_seconds=90))
    assert st.get_cooldown_remaining("first") == 90.5
    # 跨过每日配额重置边界 (+15s) 后，未到期的显式 Retry-After 冷却完整保留
    clock.now += 15
    assert st.daily_date_la == "2026-02-01"
    assert st.get_cooldown_remaining("first") == 75.5
    assert st.daily_date_la == "2026-02-02"
    assert not st.is_available("first")


async def test_single_account_5xx_respects_same_account_retries_and_orchestrator_soft_avoidance(
    tmp_path, monkeypatch
):
    from aistudio_api.application import account_orchestrator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.gateway.client import AIStudioClient
    from aistudio_api.infrastructure.gateway.session import SessionContext

    rotator = pool(monkeypatch, 1)
    only_acc = AccountMeta("0", "only", None, "")
    service = MagicMock()
    service.get_active_account.return_value = only_acc
    service.get_account.return_value = only_acc
    service.is_cookie_generation_current.return_value = True
    monkeypatch.setattr(runtime_state, "account_service", service)
    monkeypatch.setattr(runtime_state, "rotator", rotator)

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr(
        "aistudio_api.application.retry_executor.asyncio.sleep", fake_sleep
    )
    req_ctx = SessionContext(account_id="0")

    # attempt=0 (< same_account_retries=1) 退避重试一次 ([P2-4])
    assert await handle_attempt_exception(
        RequestError(502, "bad gateway"),
        attempt=0,
        model_path="example",
        normalized_model="example",
        request_ctx=req_ctx,
        duration_ms=10,
        switch_account=AsyncMock(return_value=True),
    )
    assert sleeps == [0.6]

    # attempt=1 (>= same_account_retries=1) 单账号池立即停止无退避连刷并抛出 502
    with pytest.raises(HTTPException) as exc_info:
        await handle_attempt_exception(
            RequestError(502, "bad gateway"),
            attempt=1,
            model_path="example",
            normalized_model="example",
            request_ctx=req_ctx,
            duration_ms=10,
            switch_account=AsyncMock(return_value=True),
        )
    assert exc_info.value.status_code == 502
    assert len(sleeps) == 1

    # [P2-7]: 并发切号时若当前 active_acc 处于 network_avoided 且存在健康候选，不得短路复用
    store = AccountStore(accounts_dir=tmp_path / "orch_avoid")
    a0 = store.save_account(
        "A0", "a0@test.com", {"cookies": [{"name": "SID", "value": "s0"}]}
    )
    a1 = store.save_account(
        "A1", "a1@test.com", {"cookies": [{"name": "SID", "value": "s1"}]}
    )
    a2 = store.save_account(
        "A2", "a2@test.com", {"cookies": [{"name": "SID", "value": "s2"}]}
    )
    svc = AccountService(store)
    rot = AccountRotator(store)
    cli = AIStudioClient()
    monkeypatch.setattr(runtime_state, "account_service", svc)
    monkeypatch.setattr(runtime_state, "rotator", rot)
    monkeypatch.setattr(runtime_state, "client", cli)

    await svc.activate_account(a1.id, cli.session)
    account_orchestrator._last_switch_time = rotator_stats.time.time() + 10
    rot.record_network_fault(a1.id, "gemini-2.5-flash")
    assert await account_orchestrator.try_switch_account(
        model="gemini-2.5-flash", failed_account_id=a0.id
    )
    active_after = svc.get_active_account()
    assert active_after is not None and active_after.id == a2.id


async def test_streaming_malformed_wire_chunk_after_first_bytes_raises_interrupted():
    from aistudio_api.infrastructure.gateway.client import PreparedRequest
    from aistudio_api.infrastructure.gateway.streaming import StreamingGateway

    async def bad_wire_stream(**_kwargs):
        yield ("status", 200)
        yield ("chunk", b")]}'\n[[[{bad_json}]]]")

    gw = StreamingGateway(MagicMock(send_streaming_request=bad_wire_stream))
    prep = PreparedRequest(url="https://example.test", headers={}, body="[]")
    with pytest.raises(InterruptedStreamError):
        async for _ in gw.stream_chat(request=prep, model="gemini-2.5-flash"):
            pass


def test_prepared_403_replay_invalidates_when_rotator_unavailable(
    monkeypatch, tmp_path
):
    from aistudio_api.application.auth_retry import Auth403RetryManager
    from aistudio_api.application.retry_context import is_prepared_binding_current
    from aistudio_api.infrastructure.gateway.client import (
        AIStudioClient,
        PreparedRequest,
    )
    from aistudio_api.infrastructure.gateway.session import SessionContext

    acc = AccountMeta("acc_q", "Quota Acc", None, "", cookie_id="cid_q", tier="Free")
    svc = MagicMock()
    svc.get_account.return_value = acc
    svc.is_cookie_generation_current.return_value = True
    monkeypatch.setattr(settings, "persist_rotator", False)
    store = MagicMock(spec=AccountStore)
    store.get_account.side_effect = lambda aid: acc if aid == "acc_q" else None
    store.list_accounts.return_value = [acc]
    rotator = AccountRotator(store)

    monkeypatch.setattr(runtime_state, "account_service", svc)
    monkeypatch.setattr(runtime_state, "rotator", rotator)

    ctx = SessionContext(
        auth_file=str(tmp_path / "acc_q" / "auth.json"),
        account_id="acc_q",
        cookie_id="cid_q",
        tier="Free",
        cookies={"SID": "s"},
    )
    prep = PreparedRequest(
        url="https://example.test",
        headers={},
        body="[]",
        model="models/gemini-2.5-flash",
        ctx=ctx,
    )
    mgr = Auth403RetryManager()
    mgr.pinned_ctx = ctx
    mgr.current_prepared = prep
    client = MagicMock(spec=AIStudioClient)
    client.session = None

    assert is_prepared_binding_current(prep) is True
    assert mgr.resolve_pinned_context(client, model="gemini-2.5-flash") is ctx

    rotator.record_rate_limited("acc_q", "gemini-2.5-flash")
    assert is_prepared_binding_current(prep) is False
    assert mgr.resolve_pinned_context(client, model="gemini-2.5-flash") is None
    assert mgr.current_prepared is None


async def test_401_probe_uses_account_effective_proxy(monkeypatch, tmp_path):
    from aistudio_api.domain.errors import SessionExpiredError
    from aistudio_api.infrastructure.account import account_prober, credential_cache
    from aistudio_api.infrastructure.gateway.session import SessionContext

    auth_file = tmp_path / "acc_px" / "auth.json"
    acc = AccountMeta(
        "acc_px",
        "Proxy Acc",
        "px@example.com",
        "",
        cookie_id="cid_px",
        outbound_proxy="http://127.0.0.1:7895",
    )
    svc = MagicMock()
    svc.get_account.return_value = acc
    svc.get_account_auth_path.return_value = auth_file
    svc.is_cookie_generation_current.return_value = True
    svc.rotate_account_cookies = AsyncMock(
        return_value={
            "ok": True,
            "status": 200,
            "updated": ["__Secure-1PSIDTS"],
            "cookies": {"SID": "s", "__Secure-1PSIDTS": "ts_new"},
        }
    )
    monkeypatch.setattr(runtime_state, "account_service", svc)
    monkeypatch.setattr(
        credential_cache,
        "load_cookies_from_auth_file",
        lambda _p: {"SID": "s", "__Secure-1PSIDTS": "ts_old"},
    )
    probed_proxies: list[object] = []

    async def fake_probe(_cdict, *, proxy_url=None, **_kw):
        probed_proxies.append(proxy_url)
        return True, "ok"

    monkeypatch.setattr(account_prober, "probe_aistudio_session", fake_probe)
    ctx = SessionContext(
        auth_file=str(auth_file),
        account_id="acc_px",
        cookie_id="cid_px",
    )
    assert await handle_attempt_exception(
        SessionExpiredError("401"),
        attempt=0,
        model_path="gemini-2.5-flash",
        normalized_model="gemini-2.5-flash",
        request_ctx=ctx,
    )
    assert probed_proxies == ["http://127.0.0.1:7895"]


def test_stats_endpoint_reflects_enforce_tier_quotas(monkeypatch):
    from aistudio_api.api.routes_metrics import stats_response
    from aistudio_api.api.state import ModelStatsItem
    from aistudio_api.infrastructure.config.tier_quota_resolver import TierQuotaLimits

    monkeypatch.setattr(
        rotator_stats,
        "resolve_tier_quota_limits",
        lambda tier, model: TierQuotaLimits(1, 1000),
    )
    monkeypatch.setattr(
        "aistudio_api.application.rotator_scoring.resolve_tier_quota_limits",
        lambda tier, model: TierQuotaLimits(1, 1000),
    )
    rotator = pool(monkeypatch, 1)
    svc = MagicMock()
    svc.list_accounts.return_value = rotator._store.list_accounts()
    monkeypatch.setattr(runtime_state, "rotator", rotator)
    monkeypatch.setattr(runtime_state, "account_service", svc)
    monkeypatch.setattr(
        runtime_state,
        "model_stats",
        {"models/gemini-2.5-flash": ModelStatsItem(requests=1, success=1)},
    )
    rotator.record_success("0", "gemini-2.5-flash", usage={"total_tokens": 10})

    monkeypatch.setitem(get_configured_rotator_settings(), "enforce_tier_quotas", False)
    resp_soft = stats_response()
    assert (
        resp_soft.models["models/gemini-2.5-flash"].account_breakdown[0].is_available
        is True
    )

    monkeypatch.setitem(get_configured_rotator_settings(), "enforce_tier_quotas", True)
    resp_hard = stats_response()
    assert (
        resp_hard.models["models/gemini-2.5-flash"].account_breakdown[0].is_available
        is False
    )
