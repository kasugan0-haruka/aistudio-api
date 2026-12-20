"""不干扰生成的空闲门控 Cookie 自动保活核心。

三大硬约束：
1. 生成绝对优先：生成路径从不等待保活锁，保活写回同锚点增量合并、不旋转 `cookie_id`，绝不引发 `503`；
2. 真实 2.0 秒连续空闲门控：所有定时保活 (`reason == "scheduled"`) 均核验目标账号及同 `cookie_id`/同会话锚点兄弟组
   `inflight == 0` 且距离最近一次生成归零连续满 `2.0 秒`（手动刷新、启动自检与 401 恢复免等待立即执行）；
3. 严格 HTTP-200 探活解冻：服务端 `RotateCookies` 仅在 `probe_aistudio_session` 返回 `(True, "ok")` 时调
   `rotator.clear_session_expired` 解冻登录失效标记，绝不误清 `429` 模型配额冷却锁。
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import httpx

from aistudio_api.infrastructure.account import (
    account_prober,
    cookie_codec,
    credential_cache,
    extension_bridge,
)
from aistudio_api.infrastructure.account.proxy_policy import resolve_effective_proxy
from aistudio_api.infrastructure.config import get_configured_cookie_keepalive
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_models import AccountMeta

logger = get_logger("cookie.keepalive")

_MAX_ERRORS = 20
_PG_QUIET_SECONDS = 2.0
_BROWSER_COOLDOWN = 60.0
_SCHEDULED_REASONS = frozenset({"scheduled", "keepalive", "silent_keepalive"})

_LAST_BROWSER: dict[str, float] = {}
_state: dict[str, Any] = {
    "running": False,
    "running_since": None,
    "last_run": None,
    "last_run_text": None,
    "last_duration_ms": None,
    "ok": 0,
    "failed": 0,
    "changed": 0,
    "errors": [],
    "accounts": {},
}
_lock = threading.Lock()
_keepalive_wake_pair: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None

# 兼容直接通过 pg_generation() 上下文登记的生成任务（与 rotator inflight 双轨取并集）
_pg_tasks: set[asyncio.Task[Any]] = set()
_pg_owner: ContextVar[asyncio.Task[Any] | None] = ContextVar("pg_owner", default=None)
_pg_waiters: set[asyncio.Event] = set()
_pg_idle_since_mono: float | None = None


def is_scheduled_reason(reason: str | None) -> bool:
    """判断是否为后台定时保活（需遵守 2.0 秒连续空闲门控）。"""
    clean = (reason or "").strip().lower()
    return clean in _SCHEDULED_REASONS or clean.startswith("keepalive_scheduled")


def reset_keepalive_state() -> None:
    """重置保活统计、冷却计时与空闲追踪状态（供测试隔离使用）。"""
    global _keepalive_wake_pair, _pg_idle_since_mono
    with _lock:
        _state.update(
            {
                "running": False,
                "running_since": None,
                "last_run": None,
                "last_run_text": None,
                "last_duration_ms": None,
                "ok": 0,
                "failed": 0,
                "changed": 0,
                "errors": [],
                "accounts": {},
            }
        )
    _LAST_BROWSER.clear()
    _pg_tasks.clear()
    _pg_idle_since_mono = None
    _keepalive_wake_pair = None
    _wake_local_waiters()


def _wake_local_waiters() -> None:
    for waiter in tuple(_pg_waiters):
        waiter.set()


def pg_inflight_count(account_id: str | None = None) -> int:
    from aistudio_api.api.state import runtime_state

    rot_count = (
        runtime_state.rotator.get_group_idle_state(account_id)[0]
        if runtime_state.rotator is not None
        else 0
    )
    return rot_count + len(_pg_tasks)


@asynccontextmanager
async def pg_generation(account_id: str | None = None) -> AsyncIterator[None]:
    """显式生成任务登记上下文（与 rotator.acquire_inflight/release_inflight 协同）。"""
    global _pg_idle_since_mono
    from aistudio_api.api.state import runtime_state

    rotator = runtime_state.rotator
    if account_id and rotator is not None:
        rotator.acquire_inflight(account_id)
        try:
            yield
        finally:
            cur_rot = runtime_state.rotator or rotator
            cur_rot.release_inflight(account_id)
        return

    task = asyncio.current_task()
    if task is None or _pg_owner.get() in _pg_tasks:
        yield
        return
    token = _pg_owner.set(task)
    _pg_tasks.add(task)
    if len(_pg_tasks) == 1:
        _wake_local_waiters()
    try:
        yield
    finally:
        _pg_owner.reset(token)
        _pg_tasks.discard(task)
        if not _pg_tasks:
            _pg_idle_since_mono = time.monotonic()
            _wake_local_waiters()


def _get_keepalive_wake() -> asyncio.Event:
    global _keepalive_wake_pair
    loop = asyncio.get_running_loop()
    if _keepalive_wake_pair is None or _keepalive_wake_pair[0] is not loop:
        _keepalive_wake_pair = (loop, asyncio.Event())
    return _keepalive_wake_pair[1]


def notify_config_changed() -> None:
    """配置热更新时立即唤醒后台保活定时器与空闲等待协程，按新配置重新计时。"""
    global _keepalive_wake_pair
    pair = _keepalive_wake_pair
    _keepalive_wake_pair = None
    if pair is not None:
        loop, ev = pair
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            ev.set()
        elif not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(ev.set)
    _wake_local_waiters()


def _current_idle_snapshot(
    account_id: str | None = None,
) -> tuple[int, float | None]:
    """聚合 rotator 在途生成数与本地 _pg_tasks 的 (inflight, latest_idle_mono)。"""
    from aistudio_api.api.state import runtime_state

    rotator = runtime_state.rotator
    rot_inflight = 0
    rot_idle_mono: float | None = None
    if rotator is not None and callable(getattr(rotator, "get_group_idle_state", None)):
        raw_state = rotator.get_group_idle_state(account_id)
        if (
            isinstance(raw_state, tuple)
            and len(raw_state) == 2
            and isinstance(raw_state[0], int)
        ):
            rot_inflight = raw_state[0]
            rot_idle_mono = (
                float(raw_state[1])
                if isinstance(raw_state[1], (int, float))
                else None
            )
    total_inflight = rot_inflight + len(_pg_tasks)
    candidates = [
        ts for ts in (rot_idle_mono, _pg_idle_since_mono) if ts is not None
    ]
    latest_idle_mono = max(candidates) if candidates else None
    return total_inflight, latest_idle_mono


async def wait_for_idle_gate(
    account_id: str | None = None,
    *,
    quiet_seconds: float = _PG_QUIET_SECONDS,
    max_wait_seconds: float = 30.0,
) -> bool:
    """等待目标账号（及其同 cookie_id / 同会话锚点兄弟组）连续静默满 `quiet_seconds`（默认 2.0s）。

    - 修复 `not _pg_tasks` 直接放行导致跳过归零后 2.0s 静默窗口的缺陷：即便进入本函数时
      `inflight == 0`，只要距离最近一次生成归零不足 `quiet_seconds`，仍须异步等待满连续静默期；
    - 等待途中若有新生成开始，自动重置静默计时；若超过 `max_wait_seconds` 仍未静默或配置已变更，
      返回 `False` 将本轮定时续期安全顺延至下一周期。
    """
    from aistudio_api.api.state import runtime_state

    inflight, last_idle = _current_idle_snapshot(account_id)
    now_mono = time.monotonic()
    if inflight == 0 and (
        last_idle is None or (now_mono - last_idle) >= quiet_seconds
    ):
        return True

    if max_wait_seconds <= 0:
        return False

    hard_deadline_mono = now_mono + max_wait_seconds
    config_wake = _get_keepalive_wake()
    changed = asyncio.Event()
    _pg_waiters.add(changed)
    rotator = runtime_state.rotator
    if rotator is not None:
        rotator.register_idle_waiter(changed)

    try:
        while not config_wake.is_set():
            changed.clear()
            cur_rotator = runtime_state.rotator
            if cur_rotator is not None and cur_rotator is not rotator:
                if rotator is not None:
                    rotator.unregister_idle_waiter(changed)
                rotator = cur_rotator
                rotator.register_idle_waiter(changed)

            inflight, last_idle = _current_idle_snapshot(account_id)
            now_mono = time.monotonic()
            if inflight == 0 and (
                last_idle is None or (now_mono - last_idle) >= quiet_seconds
            ):
                return True

            remaining_budget = hard_deadline_mono - now_mono
            if remaining_budget <= 0:
                return False

            if inflight > 0:
                wait_timeout = remaining_budget
            else:
                assert last_idle is not None
                quiet_remaining = (last_idle + quiet_seconds) - now_mono
                if quiet_remaining <= 0:
                    return True
                if quiet_remaining > remaining_budget:
                    return False
                wait_timeout = quiet_remaining

            config_task = asyncio.create_task(config_wake.wait())
            changed_task = asyncio.create_task(changed.wait())
            try:
                done, _ = await asyncio.wait(
                    {config_task, changed_task},
                    timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if config_task in done:
                    return False
            finally:
                for t in (config_task, changed_task):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(config_task, changed_task, return_exceptions=True)
        return False
    finally:
        _pg_waiters.discard(changed)
        if rotator is not None:
            rotator.unregister_idle_waiter(changed)


async def wait_for_pg_idle(
    *,
    quiet_seconds: float = _PG_QUIET_SECONDS,
    max_wait_seconds: float = 30.0,
) -> bool:
    """全局生成连续空闲门控。"""
    return await wait_for_idle_gate(
        None, quiet_seconds=quiet_seconds, max_wait_seconds=max_wait_seconds
    )


async def _wait_interval(
    seconds: float,
    *,
    sleep_fn: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> bool:
    """等待定时间隔；正常到期返回 True，配置热重载唤醒返回 False。"""
    wake_ev = _get_keepalive_wake()
    if wake_ev.is_set():
        return False
    sleep_task: asyncio.Task[object] = asyncio.create_task(
        sleep_fn(max(0.05, seconds))  # type: ignore[arg-type]
    )
    wake_task: asyncio.Task[bool] = asyncio.create_task(wake_ev.wait())
    try:
        done, _ = await asyncio.wait(
            {sleep_task, wake_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        return sleep_task in done and not wake_ev.is_set()
    finally:
        for t in (sleep_task, wake_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(sleep_task, wake_task, return_exceptions=True)


def _now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def allow_browser_attempt(account_id: str) -> bool:
    """同一账号通过扩展无感知刷新的最小冷却（60s）。"""
    now = time.monotonic()
    last = _LAST_BROWSER.get(account_id)
    if last is not None and (now - last) < _BROWSER_COOLDOWN:
        return False
    _LAST_BROWSER[account_id] = now
    return True


def record_account(
    account_id: str,
    *,
    ok: bool,
    changed: bool = False,
    status: int | None = None,
    error: str | None = None,
    note: str | None = None,
) -> None:
    """记录单个账号最近一次保活或同步结果（供 `/pool/cookies` 与 Web UI 展示）。"""
    now_ts = time.time()
    now_str = _now_text()
    with _lock:
        entry = _state["accounts"].setdefault(account_id, {})
        entry.update(
            {
                "ok": ok,
                "changed": changed,
                "status": status,
                "error": error,
                "note": note,
                "checked_at": now_ts,
                "checked_at_text": now_str,
            }
        )
        if ok:
            entry["last_ok_at"] = now_ts
            entry["last_ok_text"] = now_str
            entry["error"] = None
        else:
            entry["error_at"] = now_ts
            entry["error_at_text"] = now_str
            _state["errors"].append(
                {
                    "account_id": account_id,
                    "time": now_str,
                    "error": error or "未知错误",
                }
            )
            del _state["errors"][:-_MAX_ERRORS]


def snapshot(accounts: list[Any] | None = None) -> dict[str, Any]:
    """返回全局保活汇总快照与每个账号的 Cookie 年龄。"""
    now = time.time()
    with _lock:
        state: dict[str, Any] = {
            "running": _state["running"],
            "last_run": _state["last_run"],
            "last_run_text": _state["last_run_text"],
            "last_duration_ms": _state["last_duration_ms"],
            "ok": _state["ok"],
            "failed": _state["failed"],
            "changed": _state["changed"],
            "errors": list(_state["errors"]),
            "accounts": {k: dict(v) for k, v in _state["accounts"].items()},
        }
    rows: list[dict[str, Any]] = []
    for acc in accounts or []:
        info = state["accounts"].get(acc.id, {})
        last_rot = getattr(acc, "last_rotated_at", None)
        rows.append(
            {
                "id": acc.id,
                "name": getattr(acc, "name", None),
                "email": getattr(acc, "email", None),
                "auth_user": getattr(acc, "auth_user", "0"),
                "enabled": getattr(acc, "enabled", True),
                "needs_verification": bool(getattr(acc, "needs_verification", False)),
                "rotated_at": last_rot,
                "age_minutes": round((now - last_rot) / 60, 1) if last_rot else None,
                **info,
            }
        )
    state["rows"] = rows
    return state


def _resolve_account_meta(
    account_id: str, account_service: Any, account_store: Any
) -> AccountMeta | None:
    if account_service is not None and callable(
        getattr(account_service, "get_account", None)
    ):
        cand = account_service.get_account(account_id)
        if cand is not None and isinstance(getattr(cand, "id", None), str):
            return cand
    if account_store is not None:
        if callable(getattr(account_store, "get_account", None)):
            cand = account_store.get_account(account_id)
            if cand is not None and isinstance(getattr(cand, "id", None), str):
                return cand
        if callable(getattr(account_store, "list_accounts", None)):
            all_accs = account_store.list_accounts()
            if isinstance(all_accs, list):
                return next(
                    (a for a in all_accs if getattr(a, "id", None) == account_id),
                    None,
                )
    return None


def _capture_account_snapshot(acc: AccountMeta) -> tuple[str, int, str | None]:
    return (
        getattr(acc, "cookie_id", None) or "",
        int(getattr(acc, "proxy_version", 0) or 0),
        resolve_effective_proxy(acc),
    )


def _is_account_snapshot_current(
    account_id: str,
    expected: tuple[str, int, str | None],
    account_service: Any,
    account_store: Any,
) -> bool:
    exp_cid, exp_pver, exp_proxy = expected
    if account_service is not None:
        chk_cid = getattr(account_service, "is_cookie_generation_current", None)
        if callable(chk_cid) and chk_cid(account_id, exp_cid) is False:
            return False
        chk_pver = getattr(account_service, "is_proxy_version_current", None)
        if callable(chk_pver) and chk_pver(account_id, exp_pver) is False:
            return False
    cur = _resolve_account_meta(account_id, account_service, account_store)
    if cur is None:
        return False
    return _capture_account_snapshot(cur) == (exp_cid, exp_pver, exp_proxy)


async def refresh_account(
    account_id: str,
    *,
    reason: str = "scheduled",
    force: bool = False,
    client: httpx.AsyncClient | None = None,
    idle_max_wait_seconds: float = 30.0,
    account_store: Any = None,
    expected_snapshot: tuple[str, int, str | None] | None = None,
) -> dict[str, Any]:
    """续期单个账号（及其同源同代理兄弟组）：空闲门控 → RotateCookies → 严格 HTTP-200 探活解冻 → 可选扩展回退。"""
    from aistudio_api.api.state import runtime_state

    account_service = runtime_state.account_service
    if account_service is None:
        return {"ok": False, "error": "账号服务未初始化"}

    account = _resolve_account_meta(account_id, account_service, account_store)
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    if expected_snapshot is not None and not _is_account_snapshot_current(
        account_id, expected_snapshot, account_service, account_store
    ):
        return {"ok": False, "stale": True}
    if account.needs_verification and not force:
        record_account(account_id, ok=False, error="账号需要身份验证，请先完成验证")
        return {"ok": False, "error": "账号需要身份验证"}

    scheduled = is_scheduled_reason(reason)
    if scheduled and not await wait_for_idle_gate(
        account_id, max_wait_seconds=idle_max_wait_seconds
    ):
        return {
            "ok": True,
            "skipped": "busy",
            "changed": False,
            "status": 0,
            "note": "生成任务繁忙，顺延至下一轮保活",
            "error": None,
        }

    # 空闲等待后复核账号快照，防止等待期间发生重导、代理切换或规则热重载后复用错误代理连接池
    account = _resolve_account_meta(account_id, account_service, account_store)
    if account is None:
        return {"ok": False, "error": "账号不存在"}
    if expected_snapshot is not None and not _is_account_snapshot_current(
        account_id, expected_snapshot, account_service, account_store
    ):
        return {"ok": False, "stale": True}
    if account.needs_verification and not force:
        record_account(account_id, ok=False, error="账号需要身份验证，请先完成验证")
        return {"ok": False, "error": "账号需要身份验证"}

    auth_path = (
        account_store.get_auth_path(account_id)
        if account_store is not None
        else account_service.get_account_auth_path(account_id)
    )
    if auth_path is None:
        record_account(account_id, ok=False, error="缺少 auth.json")
        return {"ok": False, "error": "缺少 auth.json"}

    expected_cookie_id, expected_proxy_ver, eff_proxy = _capture_account_snapshot(
        account
    )
    before_cookies = credential_cache.load_cookies_from_auth_file(auth_path)
    if not before_cookies:
        record_account(account_id, ok=False, error="Cookie 为空")
        return {"ok": False, "error": "Cookie 为空"}

    before_psidts = before_cookies.get("__Secure-1PSIDTS", "")
    anchor = cookie_codec.compute_session_anchor(before_cookies)

    # 识别共享同一 (anchor, cookie_id, eff_proxy) 的兄弟账号并捕获各自快照，解冻/写回前逐一复核
    pool_accounts = (
        account_store.list_accounts()
        if account_store is not None
        else account_service.list_accounts()
    )
    sibling_ids: list[str] = [account_id]
    sibling_snapshots: dict[str, tuple[str, int, str | None]] = {
        account_id: (expected_cookie_id, expected_proxy_ver, eff_proxy)
    }
    if anchor:
        for other in pool_accounts:
            if (
                other.id == account_id
                or (getattr(other, "cookie_id", None) or "") != expected_cookie_id
                or resolve_effective_proxy(other) != eff_proxy
            ):
                continue
            other_path = (
                account_store.get_auth_path(other.id)
                if account_store is not None
                else account_service.get_account_auth_path(other.id)
            )
            if (
                other_path is not None
                and cookie_codec.compute_session_anchor(
                    credential_cache.load_cookies_from_auth_file(other_path)
                )
                == anchor
            ):
                sibling_ids.append(other.id)
                sibling_snapshots[other.id] = _capture_account_snapshot(other)

    rotator = runtime_state.rotator
    any_was_expired = bool(
        rotator is not None
        and any(
            (st := rotator.get_account_stats(sid)) is not None and st.session_expired
            for sid in sibling_ids
        )
    )

    session = runtime_state.client.session if runtime_state.client else None
    rot_res = await account_service.rotate_account_cookies(
        account_id,
        session,
        client=client,
        respect_backoff=(reason != "manual" and not force),
    )
    if rot_res.get("stale") is True or not _is_account_snapshot_current(
        account_id,
        sibling_snapshots[account_id],
        account_service,
        account_store,
    ):
        return {"ok": False, "stale": True}

    status = int(str(rot_res.get("status") or 0))
    updated_raw = rot_res.get("updated")
    updated_keys = list(updated_raw) if isinstance(updated_raw, list) else []
    changed = bool(updated_keys)
    ok = bool(rot_res.get("ok"))

    if status == 429 or rot_res.get("skipped") == "rate_limit_backoff":
        note_429 = "RotateCookies 触发频控退避，稍后重试"
        return {
            "ok": True,
            "skipped": "rate_limit_backoff",
            "status": 429,
            "changed": False,
            "updated": [],
            "note": note_429,
            "error": None,
        }

    after_cookies = (
        rot_res.get("cookies")
        if isinstance(rot_res.get("cookies"), dict)
        else (credential_cache.load_cookies_from_auth_file(auth_path) or before_cookies)
    )
    assert isinstance(after_cookies, dict)
    after_psidts = str(after_cookies.get("__Secure-1PSIDTS") or "")
    psidts_rotated = bool(after_psidts and after_psidts != before_psidts)

    probe_confirmed_200 = False
    probe_signed_out = False
    note: str | None = None

    need_probe = (
        any_was_expired
        or status == 401
        or (status == 200 and bool(before_psidts) and not psidts_rotated)
        or (reason == "manual" and not ok)
    )
    if need_probe:
        alive, probe_reason = await account_prober.probe_aistudio_session(
            after_cookies, client=client, proxy_url=eff_proxy
        )
        if not _is_account_snapshot_current(
            account_id,
            sibling_snapshots[account_id],
            account_service,
            account_store,
        ):
            return {"ok": False, "stale": True}

        if alive is True and probe_reason == "ok":
            probe_confirmed_200 = True
            if not ok:
                ok = True
                status = 200
                note = (
                    f"轮换跳过({rot_res.get('skipped') or status})，"
                    "但 AI Studio 页面探活正常 (HTTP 200)"
                )
        elif alive is False:
            probe_signed_out = True
            ok = False
            note = f"会话已登出失效 ({probe_reason})"
        else:
            # 网络抖动或 HTTP 5xx (如 probe_error:... / http_503)：绝不能将已失效账号误判解冻！
            if not ok or any_was_expired:
                ok = False
                note = f"探活未确认 HTTP 200 ({probe_reason})"

    cfg = get_configured_cookie_keepalive()
    refresh_on_expired = bool(cfg.get("refresh_on_expired", True))
    want_ext_refresh = extension_bridge.is_connected() and (
        ((not ok or any_was_expired) and (refresh_on_expired or reason == "manual" or force))
        or (
            not psidts_rotated
            and extension_bridge.has_online_instance_for_account(account_id)
        )
    )
    if want_ext_refresh and (
        reason == "manual" or force or allow_browser_attempt(account_id)
    ):
        ext_gate_ok = True
        if scheduled:
            ext_gate_ok = await wait_for_idle_gate(
                account_id, max_wait_seconds=idle_max_wait_seconds
            )
        if ext_gate_ok:
            br = await extension_bridge.request_refresh(
                account_id=account_id,
                force_tab=(reason == "manual" or force),
                reason=f"keepalive_{reason}",
                timeout=25.0,
            )
            matched_ids = {
                str(m.get("id"))
                for m in (br.get("matched_accounts") or [])
                if isinstance(m, dict) and m.get("id")
            }
            if (
                br.get("ok")
                and not br.get("needs_login")
                and bool(matched_ids & set(sibling_ids))
            ):
                ok = True
                probe_signed_out = False
                changed = changed or bool(
                    br.get("changed_count") or br.get("changed")
                )
                status = 200
                note = (
                    f"浏览器扩展无感知刷新成功，同步 {br.get('updated_count', 0)} 个账号"
                )
            elif not ok:
                if br.get("needs_login"):
                    note = "浏览器扩展内同样未登录，请在浏览器打开 AI Studio 重新登录"
                elif br.get("error"):
                    note = f"{note or '会话失效'}；扩展刷新未成功：{br.get('error')}"

    if not _is_account_snapshot_current(
        account_id,
        sibling_snapshots[account_id],
        account_service,
        account_store,
    ):
        return {"ok": False, "stale": True}

    valid_sibling_ids = [
        sid
        for sid in sibling_ids
        if _is_account_snapshot_current(
            sid, sibling_snapshots[sid], account_service, account_store
        )
    ]

    if probe_signed_out and not ok and rotator is not None:
        for sid in valid_sibling_ids:
            rotator.record_session_expired(sid)

    if ok and rotator is not None:
        if any_was_expired:
            # 严格 HTTP-200 解冻（或扩展已直接通过 sync_pool_cookies_only 验证并解冻）
            if probe_confirmed_200:
                for sid in valid_sibling_ids:
                    rotator.clear_session_expired(sid)
        else:
            for sid in valid_sibling_ids:
                rotator.clear_auth_errors(sid)

    if ok:
        account_service.update_account_cookies(
            account_id=account_id,
            new_cookies={},
            expected_cookie_id=expected_cookie_id,
            expected_proxy_version=expected_proxy_ver,
            expected_anchor=anchor or None,
            rotated_at=time.time(),
        )

    err_msg = None if ok else str(rot_res.get("error") or note or "Cookie 续期失败")
    for sid in valid_sibling_ids:
        record_account(
            sid,
            ok=ok,
            changed=changed,
            status=status,
            error=err_msg,
            note=note,
        )
    logger.info(
        "Cookie 续期%s: account=%s (siblings=%d), reason=%s, status=%s, changed=%s%s",
        "成功" if ok else "失败",
        account_id,
        len(valid_sibling_ids),
        reason,
        status,
        changed,
        f", {note}" if note else "",
    )
    return {
        "ok": ok,
        "status": status,
        "changed": changed,
        "updated": updated_keys,
        "siblings": valid_sibling_ids,
        "note": note,
        "error": err_msg,
    }


async def refresh_all(
    *,
    reason: str = "scheduled",
    only_ids: list[str] | None = None,
    force: bool = False,
    idle_max_wait_seconds: float = 30.0,
    account_store: Any = None,
) -> dict[str, Any]:
    """按出站代理分组并按 `(session_anchor, cookie_id, effective_proxy)` 去重批量续期所有目标账号。"""
    from aistudio_api.api.state import runtime_state

    service = runtime_state.account_service
    rotator = runtime_state.rotator
    started = time.perf_counter()

    with _lock:
        if _state["running"]:
            started_at = _state.get("running_since")
            if isinstance(started_at, (int, float)) and (time.time() - started_at) < 600:
                return {"ok": False, "error": "上一轮 Cookie 续期仍在进行中，请稍候"}
            logger.warning("上一轮 Cookie 续期超过 10 分钟未结束，强制接管")
        _state["running"] = True
        _state["running_since"] = time.time()

    results: dict[str, dict[str, Any]] = {}
    try:
        cfg = get_configured_cookie_keepalive()
        refresh_on_expired = bool(cfg.get("refresh_on_expired", True))
        accounts = (
            account_store.list_accounts()
            if account_store is not None
            else (service.list_accounts() if service is not None else [])
        )
        only_set = set(only_ids) if only_ids else None

        targets: list[AccountMeta] = []
        for acc in accounts:
            if only_set is not None:
                if acc.id not in only_set:
                    continue
            elif not acc.enabled:
                continue
            if not force and not only_set and acc.needs_verification:
                continue
            if (
                is_scheduled_reason(reason)
                and not force
                and only_set is None
                and rotator is not None
            ):
                st = rotator.get_account_stats(acc.id)
                if st is not None and st.session_expired:
                    if not refresh_on_expired:
                        continue
                    if extension_bridge.is_account_browser_offline(acc.id):
                        continue
            targets.append(acc)

        proxy_groups: dict[str | None, list[AccountMeta]] = {}
        group_snapshots: dict[str, tuple[str, int, str | None]] = {}
        for acc in targets:
            snap = _capture_account_snapshot(acc)
            group_snapshots[acc.id] = snap
            proxy_groups.setdefault(snap[2], []).append(acc)

        seen_sessions: set[tuple[str, str, str | None]] = set()
        for eff_proxy, group_accounts in proxy_groups.items():
            async with httpx.AsyncClient(
                timeout=15.0,
                proxy=eff_proxy,
                follow_redirects=False,
                trust_env=False,
            ) as rot_client:
                for acc in group_accounts:
                    expected_snap = group_snapshots[acc.id]
                    if not _is_account_snapshot_current(
                        acc.id, expected_snap, service, account_store
                    ):
                        results[acc.id] = {
                            "ok": False,
                            "stale": True,
                            "skipped": "stale",
                            "changed": False,
                        }
                        continue
                    apath = (
                        account_store.get_auth_path(acc.id)
                        if account_store is not None
                        else (
                            service.get_account_auth_path(acc.id)
                            if service is not None
                            else None
                        )
                    )
                    cdict = (
                        credential_cache.load_cookies_from_auth_file(apath)
                        if apath is not None
                        else {}
                    )
                    anchor = cookie_codec.compute_session_anchor(cdict) if cdict else ""
                    if anchor:
                        dedupe_key = (
                            anchor,
                            expected_snap[0],
                            eff_proxy,
                        )
                        if dedupe_key in seen_sessions:
                            continue
                        seen_sessions.add(dedupe_key)

                    try:
                        res = await refresh_account(
                            acc.id,
                            reason=reason,
                            force=(force or only_set is not None),
                            client=rot_client,
                            idle_max_wait_seconds=idle_max_wait_seconds,
                            account_store=account_store,
                            expected_snapshot=expected_snap,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        res = {"ok": False, "error": str(exc), "changed": False}
                        record_account(acc.id, ok=False, error=str(exc))

                    results[acc.id] = res
                    for sib_id in res.get("siblings") or []:
                        if (
                            sib_id in group_snapshots
                            and any(t.id == sib_id for t in group_accounts)
                            and _is_account_snapshot_current(
                                sib_id, group_snapshots[sib_id], service, account_store
                            )
                        ):
                            results.setdefault(sib_id, res)

        ok_cnt = sum(
            1
            for r in results.values()
            if r.get("ok") and not r.get("skipped")
        )
        fail_cnt = sum(1 for r in results.values() if not r.get("ok"))
        chg_cnt = sum(1 for r in results.values() if r.get("changed"))
        dur_ms = round((time.perf_counter() - started) * 1000, 1)
        now_ts = time.time()
        now_str = _now_text()
        with _lock:
            _state["ok"] = ok_cnt
            _state["failed"] = fail_cnt
            _state["changed"] = chg_cnt
            _state["last_run"] = now_ts
            _state["last_run_text"] = now_str
            _state["last_duration_ms"] = dur_ms

        logger.info(
            "Cookie 批量保活完成(%s): 成功=%d, 失败=%d, 变更=%d, 耗时=%.0fms",
            reason,
            ok_cnt,
            fail_cnt,
            chg_cnt,
            dur_ms,
        )
        return {
            "ok": True,
            "results": results,
            "ok_count": ok_cnt,
            "failed_count": fail_cnt,
            "changed_count": chg_cnt,
            "summary": now_str,
        }
    finally:
        with _lock:
            _state["running"] = False
            _state["running_since"] = None


async def bootstrap_cookies_on_startup(*, account_store: Any = None) -> dict[str, Any]:
    """启动时轻量自检（不等待 2s 静默门控）：若扩展在线则拉取最新 Cookie，随后按去重会话自检一次。"""
    synced_from_browser = 0
    if extension_bridge.is_connected():
        ext_res = await extension_bridge.request_refresh(
            force_tab=False,
            reason="startup",
            timeout=25.0,
        )
        synced_from_browser = int(ext_res.get("updated_count") or 0)

    res = await refresh_all(reason="startup", account_store=account_store)
    return {
        "ok": True,
        "synced_from_browser": synced_from_browser,
        "refresh_result": res,
    }


async def keepalive_loop(
    *,
    account_store: Any = None,
    startup_delay: float = 5.0,
    sleep_fn: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    """统一后台 Cookie 保活循环：动态响应 `config.yaml` / `PUT /pool/cookies` 热更新。"""
    cfg = get_configured_cookie_keepalive()
    if cfg.get("enabled", True):
        interval_min = max(1.0, float(str(cfg.get("interval_minutes") or 7)))
        logger.info("Cookie 自动保活已启动: 每 %.1f 分钟巡检续期一次", interval_min)
        if startup_delay > 0:
            await sleep_fn(startup_delay)
        try:
            await bootstrap_cookies_on_startup(account_store=account_store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("启动 Cookie 自检异常: %s", exc)
    else:
        logger.info("Cookie 自动保活当前处于关闭状态（可在控制台随时开启）")

    while True:
        cfg = get_configured_cookie_keepalive()
        enabled = bool(cfg.get("enabled", True))
        interval_sec = max(60.0, float(str(cfg.get("interval_minutes") or 7)) * 60.0)
        if not await _wait_interval(
            interval_sec if enabled else 120.0, sleep_fn=sleep_fn
        ):
            # 配置热更新唤醒：立即按新间隔重新计时，不额外误触发刷新
            continue
        cfg = get_configured_cookie_keepalive()
        if not cfg.get("enabled", True):
            continue
        try:
            await refresh_all(reason="scheduled", account_store=account_store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Cookie 自动保活循环异常: %s", exc)


__all__ = [
    "_BROWSER_COOLDOWN",
    "_PG_QUIET_SECONDS",
    "allow_browser_attempt",
    "bootstrap_cookies_on_startup",
    "is_scheduled_reason",
    "keepalive_loop",
    "notify_config_changed",
    "pg_generation",
    "pg_inflight_count",
    "record_account",
    "refresh_account",
    "refresh_all",
    "reset_keepalive_state",
    "snapshot",
    "wait_for_idle_gate",
    "wait_for_pg_idle",
]
