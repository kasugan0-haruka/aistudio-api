"""浏览器扩展桥接与多浏览器/多配置文件实例同步（纯 HTTP 长轮询，零无头浏览器依赖、零本地拉起进程）。

核心职责：
1. 按持久化 `instance_id` 独立追踪多个 Chrome / Edge 配置文件实例（落盘 `data/browser_instances.json`）；
2. 接收桌面扩展 (`v2.2.0`) 推送的 Google PG Cookie：
   - `/pool/extension/sync`：严格只更新号池已有账号（同锚点仅增量合并变化键，不旋转 `cookie_id`，仅清 `session_expired` / `auth_errors` 而保留 429 冷却）；
   - `/pool/extension/import-all`：按 `probe_egress` 探活 `u/0..u/N`，校验同锚点单出口一致性，已有更新、未入池新建并自动绑定 `account_proxy_rules`；
3. 按 `(instance_id, request_id)` 精准配对下发刷新/导入指令，单实例部分超时绝不丢弃其他已成功实例的结果。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.account_prober import (
    probe_account_emails_map,
    probe_google_accounts_infinite,
)
from aistudio_api.infrastructure.account.cookie_codec import (
    check_login_cookies,
    compute_session_anchor,
    parse_cookie_string,
)
from aistudio_api.infrastructure.account.credential_cache import (
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.account.proxy_policy import (
    bind_rule_if_unset,
    probe_egress,
    recommendation,
    resolve_effective_proxy,
)
from aistudio_api.infrastructure.config import get_configured_account_proxy_rules
from aistudio_api.infrastructure.utils.common import atomic_write_json
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

logger = get_logger("account.extension_bridge")

EXTENSION_ID = "pofkahaefknkpngnlamncaghpekkdola"
PG_URL = "https://aistudio.google.com/prompts/new_chat"
_INSTANCES_FILENAME = "browser_instances.json"

_state: dict[str, Any] = {
    "last_seen_at": None,
    "extension_version": None,
    "browser_hint": None,
    "last_sync_at": None,
    "last_sync_result": None,
}
_instances: dict[str, dict[str, Any]] = {}
_pending_futures: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}


def reset_runtime_state() -> None:
    """重置内存中的扩展连接与挂起指令状态（供测试隔离使用）。"""
    _state.update(
        {
            "last_seen_at": None,
            "extension_version": None,
            "browser_hint": None,
            "last_sync_at": None,
            "last_sync_result": None,
        }
    )
    _instances.clear()
    for fut in list(_pending_futures.values()):
        if not fut.done():
            fut.cancel()
    _pending_futures.clear()


def _instances_path() -> Path:
    from aistudio_api.config import settings

    return Path(settings.data_dir) / _INSTANCES_FILENAME


def _load_instance_records() -> dict[str, dict[str, Any]]:
    path = _instances_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_instance_records(records: dict[str, dict[str, Any]]) -> None:
    path = _instances_path()
    atomic_write_json(path, records, compact=False)


def _normalize_iid(instance_id: str | None) -> str:
    return (instance_id or "default").strip() or "default"


def _get_instance_wait_event(inst: dict[str, Any]) -> asyncio.Event:
    loop = asyncio.get_running_loop()
    cached = inst.get("wait_event_pair")
    if (
        isinstance(cached, tuple)
        and len(cached) == 2
        and cached[0] is loop
        and isinstance(cached[1], asyncio.Event)
    ):
        return cached[1]
    ev = asyncio.Event()
    inst["wait_event_pair"] = (loop, ev)
    return ev


def _signal_instance_wait_event(inst: dict[str, Any]) -> None:
    cached = inst.get("wait_event_pair")
    if (
        isinstance(cached, tuple)
        and len(cached) == 2
        and isinstance(cached[1], asyncio.Event)
    ):
        loop, ev = cached
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            ev.set()
        elif isinstance(loop, asyncio.AbstractEventLoop) and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(ev.set)


def _record_instance_binding(
    *,
    instance_id: str | None,
    browser_hint: str | None,
    browser_label: str | None,
    cookie_ids: set[str],
    account_ids: list[str],
    anchor: str,
) -> None:
    iid = _normalize_iid(instance_id)
    records = _load_instance_records()
    cur = dict(records.get(iid) or {})
    prev_cids = set(cur.get("cookie_ids") or [])
    prev_aids = set(cur.get("account_ids") or [])
    prev_anchors = set(cur.get("anchors") or [])
    if cookie_ids:
        prev_cids.update(c for c in cookie_ids if c)
    if account_ids:
        prev_aids.update(a for a in account_ids if a)
    if anchor:
        prev_anchors.add(anchor)
    cur.update(
        {
            "instance_id": iid,
            "browser_hint": browser_hint or cur.get("browser_hint") or "edge",
            "browser_label": browser_label or cur.get("browser_label") or "浏览器",
            "cookie_ids": sorted(prev_cids),
            "account_ids": sorted(prev_aids),
            "anchors": sorted(prev_anchors),
            "last_sync_at": time.time(),
        }
    )
    records[iid] = cur
    if iid != "default" and isinstance(records.get("default"), dict):
        legacy = records["default"]
        rem_cids = [c for c in (legacy.get("cookie_ids") or []) if c not in prev_cids]
        rem_aids = [a for a in (legacy.get("account_ids") or []) if a not in prev_aids]
        rem_ancs = [x for x in (legacy.get("anchors") or []) if x not in prev_anchors]
        if rem_cids or rem_aids:
            legacy["cookie_ids"] = rem_cids
            legacy["account_ids"] = rem_aids
            legacy["anchors"] = rem_ancs
        else:
            records.pop("default", None)
    with contextlib.suppress(Exception):
        _save_instance_records(records)


def _ensure_instance(
    instance_id: str | None = None,
    *,
    version: str | None = None,
    browser_hint: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    iid = _normalize_iid(instance_id)
    inst = _instances.get(iid)
    if inst is None:
        inst = {
            "instance_id": iid,
            "last_seen_at": None,
            "extension_version": None,
            "browser_hint": None,
            "browser_label": None,
            "pending_command": None,
            "config_updated": False,
            "wait_event_pair": None,
        }
        _instances[iid] = inst
    inst["last_seen_at"] = time.time()
    if version:
        inst["extension_version"] = version
    if browser_hint:
        inst["browser_hint"] = browser_hint
    if browser_label:
        inst["browser_label"] = browser_label
    return inst


def mark_extension_seen(
    *,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> None:
    _state["last_seen_at"] = time.time()
    if version:
        _state["extension_version"] = version
    if browser_hint:
        _state["browser_hint"] = browser_hint
    _ensure_instance(
        instance_id,
        version=version,
        browser_hint=browser_hint,
        browser_label=browser_label,
    )


def notify_config_changed() -> None:
    """通知所有已连接扩展实例在长轮询中返回 `config_updated: True` 立即重建定时器。"""
    for inst in _instances.values():
        inst["config_updated"] = True
        _signal_instance_wait_event(inst)


def has_online_instance_for_account(
    account_id: str, *, max_age_seconds: float = 90.0
) -> bool:
    """检查目标账号是否绑定了当前在线的浏览器扩展实例。"""
    records = _load_instance_records()
    matched_iids = {
        iid
        for iid, rec in records.items()
        if account_id in (rec.get("account_ids") or [])
    }
    if not matched_iids:
        return False
    now = time.time()
    for iid in matched_iids:
        inst = _instances.get(iid)
        ts = inst.get("last_seen_at") if isinstance(inst, dict) else None
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            return True
    return False


def is_account_browser_offline(
    account_id: str, *, max_age_seconds: float = 90.0
) -> bool:
    """检查已绑定特定浏览器扩展实例的账号当前是否全部处于扩展离线状态。"""
    records = _load_instance_records()
    matched_iids = {
        iid
        for iid, rec in records.items()
        if account_id in (rec.get("account_ids") or [])
    }
    if not matched_iids:
        return False
    now = time.time()
    for iid in matched_iids:
        inst = _instances.get(iid)
        ts = inst.get("last_seen_at") if isinstance(inst, dict) else None
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            return False
    return True


def is_connected(*, max_age_seconds: float = 90.0) -> bool:
    now = time.time()
    for inst in _instances.values():
        ts = inst.get("last_seen_at")
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            return True
    last_seen = _state.get("last_seen_at")
    if isinstance(last_seen, (int, float)):
        return (now - float(last_seen)) <= max_age_seconds
    return False


def get_connected_instances(*, max_age_seconds: float = 90.0) -> list[dict[str, Any]]:
    now = time.time()
    rows: list[dict[str, Any]] = []
    for iid, inst in _instances.items():
        ts = inst.get("last_seen_at")
        if isinstance(ts, (int, float)) and (now - float(ts)) <= max_age_seconds:
            rows.append(
                {
                    "instance_id": iid,
                    "browser_hint": inst.get("browser_hint"),
                    "browser_label": inst.get("browser_label"),
                    "extension_version": inst.get("extension_version"),
                    "last_seen_age_seconds": round(now - float(ts), 1),
                }
            )
    return rows


def get_status() -> dict[str, Any]:
    last_seen = _state.get("last_seen_at")
    connected_list = get_connected_instances()
    return {
        "connected": is_connected(),
        "connected_count": len(connected_list),
        "connected_instances": connected_list,
        "last_seen_at": last_seen,
        "last_seen_age_seconds": (
            round(time.time() - float(last_seen), 1)
            if isinstance(last_seen, (int, float))
            else None
        ),
        "extension_id": EXTENSION_ID,
        "extension_version": _state.get("extension_version"),
        "browser_hint": _state.get("browser_hint"),
        "last_sync_at": _state.get("last_sync_at"),
        "last_sync_result": _state.get("last_sync_result"),
        "pg_url": PG_URL,
    }


async def wait_for_command(
    *,
    timeout: float = 25.0,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """扩展后台长轮询接口：按 instance_id 分发刷新/导入或配置更新指令。"""
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    inst = _ensure_instance(
        instance_id,
        version=version,
        browser_hint=browser_hint,
        browser_label=browser_label,
    )

    def _pop_payload() -> dict[str, Any] | None:
        cfg_flag = bool(inst.get("config_updated"))
        pending = inst.get("pending_command")
        if isinstance(pending, dict):
            inst["pending_command"] = None
            inst["config_updated"] = False
            return {"refresh_requested": True, "config_updated": cfg_flag, **pending}
        if cfg_flag:
            inst["config_updated"] = False
            return {"refresh_requested": False, "config_updated": True}
        return None

    immediate = _pop_payload()
    if immediate is not None:
        return immediate

    ev = _get_instance_wait_event(inst)
    ev.clear()
    clamped = max(1.0, min(55.0, float(timeout)))
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(ev.wait(), timeout=clamped)

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    woken = _pop_payload()
    if woken is not None:
        return woken
    return {"refresh_requested": False, "config_updated": False}


def _resolve_pending(
    request_id: str | None, result: dict[str, Any], *, instance_id: str | None = None
) -> None:
    """按 (instance_id, request_id) 严格配对唤醒等待中的指令 Future。"""
    if not request_id:
        if instance_id or len(_pending_futures) != 1 or not result.get("ok"):
            return
        only_key = next(iter(_pending_futures))
        if only_key[0] != "default":
            return
        fut = _pending_futures.pop(only_key, None)
        if fut is not None and not fut.done():
            fut.set_result(result)
        return

    norm_iid = _normalize_iid(instance_id)
    fut = _pending_futures.pop((norm_iid, request_id), None)
    if fut is not None and not fut.done():
        fut.set_result(result)


def report_from_extension(
    *,
    request_id: str | None = None,
    ok: bool = False,
    logged_in: bool = False,
    message: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    payload: dict[str, Any] = {
        "ok": ok,
        "via": "extension",
        "needs_login": not logged_in,
        "logged_in": logged_in,
        "error": message
        or ("当前浏览器未登录 Google AI Studio" if not logged_in else None),
        "updated_count": 0,
    }
    _state["last_sync_at"] = time.time()
    _state["last_sync_result"] = payload
    _resolve_pending(request_id, payload, instance_id=instance_id)
    return payload


async def sync_pool_cookies_only(
    cookies_payload: object,
    *,
    runtime_state: RuntimeState,
    reason: str = "extension",
    request_id: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    proxy_url: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """将浏览器扩展推送的 Cookie 严格仅用于更新账号池中已有的账号（绝不自动新建账号）。"""
    from aistudio_api.application import cookie_keepalive

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    service = runtime_state.account_service
    if service is None:
        res_uninit: dict[str, Any] = {
            "ok": False,
            "error": "账号服务未初始化",
            "updated_count": 0,
        }
        _resolve_pending(request_id, res_uninit, instance_id=instance_id)
        return res_uninit

    storage_state = parse_cookie_string(cookies_payload)
    cookie_list = storage_state.get("cookies")
    if not isinstance(cookie_list, list) or not cookie_list:
        res_empty: dict[str, Any] = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "update_only": True,
            "updated_count": 0,
            "error": "未解析到有效 Google PG Cookie",
        }
        _resolve_pending(request_id, res_empty, instance_id=instance_id)
        return res_empty

    cookie_dict = {
        str(item.get("name") or ""): str(item.get("value") or "")
        for item in cookie_list
        if isinstance(item, dict) and item.get("name") and item.get("value")
    }
    check = check_login_cookies(cookie_dict)
    if not check.get("ok"):
        missing_list = check.get("missing")
        missing_str = (
            "、".join(str(x) for x in missing_list)
            if isinstance(missing_list, list)
            else ""
        )
        res_missing: dict[str, Any] = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "update_only": True,
            "updated_count": 0,
            "error": f"缺少核心登录 Cookie: {missing_str}",
        }
        _resolve_pending(request_id, res_missing, instance_id=instance_id)
        return res_missing

    existing_accounts = service.list_accounts()
    if not existing_accounts:
        res_pool_empty: dict[str, Any] = {
            "ok": True,
            "logged_in": True,
            "needs_login": False,
            "update_only": True,
            "updated_count": 0,
            "changed_count": 0,
            **recommendation([]),
            "matched_accounts": [],
            "skipped_unmatched": True,
            "message": "号池当前为空，扩展同步遵循「只更新号池已有账号」，未自动建号",
        }
        _state["last_sync_at"] = time.time()
        _state["last_sync_result"] = res_pool_empty
        _resolve_pending(request_id, res_pool_empty, instance_id=instance_id)
        return res_pool_empty

    before_gens: dict[str, tuple[str | None, int]] = {
        acc.id: (acc.cookie_id, acc.proxy_version) for acc in existing_accounts
    }
    anchor = compute_session_anchor(cookie_dict)
    matched_accounts: list[AccountMeta] = []
    used_email_fallback = False
    if anchor:
        for acc in existing_accounts:
            apath = service.get_account_auth_path(acc.id)
            if (
                apath is not None
                and compute_session_anchor(load_cookies_from_auth_file(apath)) == anchor
            ):
                matched_accounts.append(acc)

    if not matched_accounts and any(acc.email for acc in existing_accounts):
        used_email_fallback = True
        exit_url = probe_egress(service, cookie_dict, proxy_url)
        try:
            emails_map = await probe_account_emails_map(
                cookie_dict, auth_user="0", proxy_url=exit_url
            )
        except Exception:
            emails_map = {}
        email_to_auth_user = {
            em.strip().lower(): str(u_idx)
            for u_idx, em in emails_map.items()
            if em and "@" in em
        }
        if email_to_auth_user:
            latest_after_probe = {a.id: a for a in service.list_accounts()}
            for acc in existing_accounts:
                cur_acc = latest_after_probe.get(acc.id)
                if cur_acc is None:
                    continue
                if (
                    cur_acc.cookie_id,
                    cur_acc.proxy_version,
                ) != before_gens.get(acc.id):
                    continue
                acc_email = (cur_acc.email or "").strip().lower()
                if acc_email and acc_email in email_to_auth_user:
                    matched_accounts.append(cur_acc)
            existing_accounts = [
                cur
                for cur in latest_after_probe.values()
                if (cur.cookie_id, cur.proxy_version) == before_gens.get(cur.id)
            ]

    if not matched_accounts:
        res_unmatched: dict[str, Any] = {
            "ok": True,
            "logged_in": True,
            "needs_login": False,
            "update_only": True,
            "updated_count": 0,
            "changed_count": 0,
            **recommendation([]),
            "matched_accounts": [],
            "skipped_unmatched": True,
            "message": "该浏览器登录账号不在号池中，未自动新增（点「一键导入全部」可加入）",
        }
        _state["last_sync_at"] = time.time()
        _state["last_sync_result"] = res_unmatched
        _resolve_pending(request_id, res_unmatched, instance_id=instance_id)
        return res_unmatched

    # 扩展同组兄弟（共享 cookie_id 且生效代理一致），确保未变化时 updated_count 也稳定覆盖全部同源兄弟
    seed_cids = {acc.cookie_id for acc in matched_accounts if acc.cookie_id}
    seed_proxies = {resolve_effective_proxy(acc) for acc in matched_accounts}
    matched_id_set = {acc.id for acc in matched_accounts}
    for acc in existing_accounts:
        if (
            acc.id not in matched_id_set
            and acc.cookie_id
            and acc.cookie_id in seed_cids
            and resolve_effective_proxy(acc) in seed_proxies
        ):
            matched_accounts.append(acc)
            matched_id_set.add(acc.id)

    now_ts = time.time()
    all_synced_ids: list[str] = []
    changed_id_set: set[str] = set()
    processed_groups: set[tuple[str, str, str | None]] = set()
    matched_cookie_ids: set[str] = set()

    for acc in matched_accounts:
        cur_before_bind = service.get_account(acc.id)
        if cur_before_bind is None:
            continue
        if used_email_fallback and (
            cur_before_bind.cookie_id,
            cur_before_bind.proxy_version,
        ) != before_gens.get(acc.id):
            continue
        bind_rule_if_unset(service, cur_before_bind)
        refreshed_acc = service.get_account(acc.id) or cur_before_bind
        if refreshed_acc.cookie_id:
            matched_cookie_ids.add(refreshed_acc.cookie_id)
        if refreshed_acc.id not in all_synced_ids:
            all_synced_ids.append(refreshed_acc.id)

        eff_p = resolve_effective_proxy(refreshed_acc)
        group_key = (
            anchor or refreshed_acc.id,
            refreshed_acc.cookie_id or "",
            eff_p,
        )
        if group_key in processed_groups:
            continue
        processed_groups.add(group_key)

        update_kwargs: dict[str, Any] = {
            "account_id": refreshed_acc.id,
            "new_cookies": cookie_dict,
            "rotated_at": now_ts,
        }
        if used_email_fallback:
            update_kwargs["expected_cookie_id"] = refreshed_acc.cookie_id or ""
            update_kwargs["expected_proxy_version"] = refreshed_acc.proxy_version
        changed = service.update_account_cookies(**update_kwargs)
        for cid in changed:
            changed_id_set.add(cid)
            if cid not in all_synced_ids:
                all_synced_ids.append(cid)

    client = runtime_state.client
    if (
        client is not None
        and client.session is not None
        and client.session.active_context is not None
    ):
        active_ctx = client.session.active_context
        active_file = str(active_ctx.auth_file or "")
        active_acc_id = (
            Path(active_file).parent.name if active_file else active_ctx.account_id
        )
        if active_acc_id in set(all_synced_ids):
            for k, v in cookie_dict.items():
                if v and active_ctx.cookies.get(k) != v:
                    active_ctx.cookies[k] = v

    # 扩展同步仅解除登录态失效与 403 认证惩罚，绝不清除 429 模型配额冷却锁！
    if runtime_state.rotator is not None:
        for aid in all_synced_ids:
            runtime_state.rotator.clear_session_expired(aid)

    for aid in all_synced_ids:
        cookie_keepalive.record_account(
            aid,
            ok=True,
            changed=aid in changed_id_set,
            status=200,
            note=f"扩展同步 ({browser_label or browser_hint or 'browser'} · {reason})",
        )

    _record_instance_binding(
        instance_id=instance_id,
        browser_hint=browser_hint,
        browser_label=browser_label,
        cookie_ids=matched_cookie_ids,
        account_ids=all_synced_ids,
        anchor=anchor,
    )

    latest_accounts = service.list_accounts()
    synced_set = set(all_synced_ids)
    refreshed_matched = [a for a in latest_accounts if a.id in synced_set]
    matched_rows = [
        {"id": acc.id, "name": acc.name, "email": acc.email}
        for acc in refreshed_matched
    ]
    res: dict[str, Any] = {
        "ok": True,
        "via": "extension",
        "logged_in": True,
        "needs_login": False,
        "update_only": True,
        "updated_count": len(all_synced_ids),
        "changed": len(changed_id_set),
        "changed_count": len(changed_id_set),
        "matched_accounts": matched_rows,
        **recommendation(refreshed_matched),
        "skipped_unmatched": False,
        "message": (
            f"已通过 {browser_label or browser_hint or '浏览器'} 扩展同步更新 "
            f"{len(all_synced_ids)} 个号池账号"
        ),
    }
    _state["last_sync_at"] = now_ts
    _state["last_sync_result"] = res
    if changed_id_set or reason not in ("alarm", "cookie-changed", "pg-tab-loaded"):
        logger.info(
            "浏览器扩展同步完成(%s / %s): 匹配号池=%d, 实际变更=%d",
            browser_label or browser_hint or "browser",
            reason,
            len(all_synced_ids),
            len(changed_id_set),
        )
    _resolve_pending(request_id, res, instance_id=instance_id)
    return res


async def import_all_from_extension(
    stores_payload: object,
    *,
    runtime_state: RuntimeState,
    name_prefix: str = "Google Account",
    group: str = "default",
    reason: str = "import_all",
    request_id: str | None = None,
    version: str | None = None,
    browser_hint: str | None = None,
    instance_id: str | None = None,
    proxy_url: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """一键导入当前真实浏览器中全部已登录的 Google PG Cookie（支持 u/0..u/N 多登自动识别与单出口一致性校验）。"""
    from aistudio_api.application import cookie_keepalive
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    mark_extension_seen(
        version=version,
        browser_hint=browser_hint,
        instance_id=instance_id,
        browser_label=browser_label,
    )
    service = runtime_state.account_service
    if service is None:
        res_uninit: dict[str, Any] = {
            "ok": False,
            "error": "账号服务未初始化",
            "imported_count": 0,
            "updated_count": 0,
        }
        _resolve_pending(request_id, res_uninit, instance_id=instance_id)
        return res_uninit

    raw_stores: list[object]
    if (
        isinstance(stores_payload, list)
        and stores_payload
        and isinstance(stores_payload[0], list)
    ):
        raw_stores = list(stores_payload)
    else:
        raw_stores = [stores_payload]

    prefix = (name_prefix or "Google Account").strip() or "Google Account"
    target_group = (group or "default").strip() or "default"
    had_active = service.get_active_account() is not None

    imported_rows: list[dict[str, object]] = []
    updated_ids: set[str] = set()
    imported_ids: set[str] = set()
    seen_anchors: set[str] = set()
    used_cookie_ids: set[str] = set()
    last_anchor = ""

    for store_idx, block in enumerate(raw_stores, start=1):
        storage_state = parse_cookie_string(block)
        cookie_list = storage_state.get("cookies")
        if not isinstance(cookie_list, list) or not cookie_list:
            continue
        cookie_dict = {
            str(item.get("name") or ""): str(item.get("value") or "")
            for item in cookie_list
            if isinstance(item, dict) and item.get("name") and item.get("value")
        }
        if not check_login_cookies(cookie_dict).get("ok"):
            continue
        anchor = compute_session_anchor(cookie_dict)
        if anchor and anchor in seen_anchors:
            continue
        if anchor:
            seen_anchors.add(anchor)
            last_anchor = anchor

        existing_accounts = service.list_accounts()
        anchor_map: dict[str, list[AccountMeta]] = {}
        email_map: dict[tuple[str, str], AccountMeta] = {}
        for acc in existing_accounts:
            apath = service.get_account_auth_path(acc.id)
            if apath is not None:
                acc_anchor = compute_session_anchor(load_cookies_from_auth_file(apath))
                if acc_anchor:
                    anchor_map.setdefault(acc_anchor, []).append(acc)
            if acc.email:
                email_map[(acc.email.strip().lower(), str(acc.auth_user or "0"))] = acc

        exit_url = probe_egress(service, cookie_dict, proxy_url)
        before_all = {
            a.id: (a.cookie_id, a.proxy_version) for a in existing_accounts
        }
        pre_anchor_ids = (
            {a.id for a in anchor_map.get(anchor, [])} if anchor else set()
        )
        try:
            probed = await probe_google_accounts_infinite(
                cookie_dict, max_fails_in_a_row=3, proxy_url=exit_url
            )
        except Exception:
            probed = []

        latest_accounts = service.list_accounts()
        latest_by_id = {a.id: a for a in latest_accounts}
        latest_anchor_map: dict[str, list[AccountMeta]] = {}
        latest_email_map: dict[tuple[str, str], AccountMeta] = {}
        for acc in latest_accounts:
            apath = service.get_account_auth_path(acc.id)
            if apath is not None:
                acc_anchor = compute_session_anchor(load_cookies_from_auth_file(apath))
                if acc_anchor:
                    latest_anchor_map.setdefault(acc_anchor, []).append(acc)
            if acc.email:
                latest_email_map[
                    (acc.email.strip().lower(), str(acc.auth_user or "0"))
                ] = acc

        probed_keys = {
            (
                str(item.get("email") or "").strip().lower(),
                str(item.get("auth_user") or "0"),
            )
            for item in probed
            if str(item.get("email") or "").strip()
        }
        relevant_before_ids = set(pre_anchor_ids) | {
            email_map[k].id for k in probed_keys if k in email_map
        }
        relevant_after_ids = (
            {a.id for a in latest_anchor_map.get(anchor, [])} if anchor else set()
        ) | {latest_email_map[k].id for k in probed_keys if k in latest_email_map}
        scoped_before = {
            aid: before_all[aid] for aid in relevant_before_ids if aid in before_all
        }
        scoped_current = {
            aid: (latest_by_id[aid].cookie_id, latest_by_id[aid].proxy_version)
            for aid in (relevant_before_ids | relevant_after_ids)
            if aid in latest_by_id
        }
        if scoped_before != scoped_current:
            race_res: dict[str, Any] = {
                "ok": False,
                "error": "探活期间号池发生变化，请重试",
                "imported_count": 0,
                "updated_count": 0,
            }
            _resolve_pending(request_id, race_res, instance_id=instance_id)
            return race_res

        anchor_map = latest_anchor_map
        email_map = latest_email_map
        anchored = anchor_map.get(anchor, [])
        if (
            not anchored
            and exit_url
            and (not probed or any(not p.get("email") for p in probed))
        ):
            err_res: dict[str, Any] = {
                "ok": False,
                "error": "专线未能确认邮箱，请稍后重试",
                "updated_count": 0,
                "imported_count": 0,
            }
            _resolve_pending(request_id, err_res, instance_id=instance_id)
            return err_res

        rules = get_configured_account_proxy_rules()
        exits: set[str | None] = {
            resolve_effective_proxy(a, rules=rules) for a in anchored
        }
        explicit_proxies: set[str] = {
            (a.outbound_proxy or "").strip()
            for a in anchored
            if (a.outbound_proxy or "").strip()
        }
        for item in probed:
            address = str(item.get("email") or "").strip().lower()
            u_idx = str(item.get("auth_user") or "0")
            owner = email_map.get((address, u_idx)) or next(
                (a for a in anchored if str(a.auth_user or "0") == u_idx), None
            )
            if owner is not None and not address:
                address = (owner.email or "").strip().lower()
            owner_proxy = (owner.outbound_proxy or "").strip() if owner else ""
            rule_proxy = str(rules.get(address, {}).get("outbound_proxy") or "").strip()
            chosen_proxy = owner_proxy or rule_proxy
            if chosen_proxy:
                explicit_proxies.add(chosen_proxy)
            cand_meta = AccountMeta(
                id=owner.id if owner else "",
                name="",
                email=address or None,
                created_at="",
                auth_user=u_idx,
                outbound_proxy=chosen_proxy,
            )
            exits.add(resolve_effective_proxy(cand_meta, rules=rules))

        if len(exits) > 1:
            conflict_res: dict[str, Any] = {
                "ok": False,
                "error": "同一登录态命中多个冲突的出站代理，请分开使用浏览器配置",
                "imported_count": 0,
                "updated_count": 0,
            }
            _resolve_pending(request_id, conflict_res, instance_id=instance_id)
            return conflict_res

        for account in anchored:
            bind_rule_if_unset(service, account)

        existing_cid: str | None = None
        if anchor and anchor in anchor_map:
            existing_cid = next(
                (a.cookie_id for a in anchor_map[anchor] if a.cookie_id), None
            )
        if existing_cid is None and probed:
            for item in probed:
                em = str(item.get("email") or "").strip().lower()
                u_i = str(item.get("auth_user") or "0")
                m_acc = email_map.get((em, u_i))
                if m_acc is not None and m_acc.cookie_id:
                    existing_cid = m_acc.cookie_id
                    break
        cid = existing_cid or f"cookie_{secrets.token_hex(4)}"
        used_cookie_ids.add(cid)

        shared_outbound_proxy = (
            next(iter(explicit_proxies)) if len(explicit_proxies) == 1 else None
        )

        try:
            if probed:
                now_ts = time.time()
                for item in probed:
                    u_idx = str(item.get("auth_user") or "0")
                    email = str(item.get("email") or "").strip().lower() or None
                    raw_tier = item.get("tier")
                    tier = str(raw_tier) if raw_tier is not None else "Free"
                    tier_probed = bool(item.get("tier_probed") or raw_tier is not None)

                    matched: AccountMeta | None = None
                    if email and (email, u_idx) in email_map:
                        matched = email_map[(email, u_idx)]
                    elif anchor and anchor in anchor_map:
                        matched = next(
                            (
                                a
                                for a in anchor_map[anchor]
                                if str(a.auth_user or "0") == u_idx
                            ),
                            None,
                        )

                    if matched is not None:
                        if matched.cookie_id:
                            used_cookie_ids.add(matched.cookie_id)
                        changed = service.update_account_cookies(
                            account_id=matched.id,
                            new_cookies=cookie_dict,
                            rotated_at=now_ts,
                        )
                        if email and not matched.email:
                            service.update_account_email(matched.id, email)
                        refreshed_m = service.get_account(matched.id) or matched
                        bind_rule_if_unset(service, refreshed_m)
                        if (
                            shared_outbound_proxy
                            and not (
                                (service.get_account(matched.id) or refreshed_m)
                                .outbound_proxy
                                or ""
                            ).strip()
                        ):
                            service.update_account_proxy(
                                matched.id, shared_outbound_proxy, apply_to_siblings=True
                            )
                        if (
                            tier
                            and (not refreshed_m.tier or refreshed_m.tier == "Free")
                            and tier != "Free"
                        ):
                            service.update_account_tier(
                                matched.id, tier, checked_at=now_ts
                            )
                        if runtime_state.rotator is not None:
                            runtime_state.rotator.clear_session_expired(matched.id)
                        cookie_keepalive.record_account(
                            matched.id,
                            ok=True,
                            changed=matched.id in set(changed),
                            status=200,
                            note="一键导入同步",
                        )
                        updated_ids.add(matched.id)
                        final_m = service.get_account(matched.id) or refreshed_m
                        imported_rows.append(
                            {
                                "id": final_m.id,
                                "name": final_m.name,
                                "email": final_m.email,
                                "verdict": "updated",
                            }
                        )
                    else:
                        acc_name = (
                            f"{prefix} (u/{u_idx})"
                            if len(probed) > 1 or u_idx != "0"
                            else prefix
                        )
                        meta = service.save_account_from_cookies(
                            name=acc_name,
                            email=email,
                            storage_state=storage_state,
                            auth_user=u_idx,
                            cookie_id=cid,
                            tier=tier,
                            tier_checked_at=now_ts if tier_probed else None,
                            group=target_group,
                            outbound_proxy=shared_outbound_proxy,
                        )
                        bind_rule_if_unset(service, meta)
                        if runtime_state.rotator is not None:
                            runtime_state.rotator.add_account(meta.id)
                            runtime_state.rotator.clear_session_expired(meta.id)
                        cookie_keepalive.record_account(
                            meta.id,
                            ok=True,
                            changed=True,
                            status=200,
                            note="一键导入新增",
                        )
                        imported_ids.add(meta.id)
                        final_meta = service.get_account(meta.id) or meta
                        imported_rows.append(
                            {
                                "id": final_meta.id,
                                "name": final_meta.name,
                                "email": final_meta.email,
                                "verdict": "imported",
                            }
                        )
            elif anchor and anchor in anchor_map:
                target_acc = anchor_map[anchor][0]
                if target_acc.cookie_id:
                    used_cookie_ids.add(target_acc.cookie_id)
                synced = service.update_account_cookies(
                    account_id=target_acc.id,
                    new_cookies=cookie_dict,
                    rotated_at=time.time(),
                )
                for aid in {target_acc.id, *synced}:
                    updated_ids.add(aid)
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.clear_session_expired(aid)
                    cookie_keepalive.record_account(
                        aid,
                        ok=True,
                        changed=aid in set(synced),
                        status=200,
                        note="一键导入同步",
                    )
                imported_rows.append(
                    {
                        "id": target_acc.id,
                        "name": target_acc.name,
                        "email": target_acc.email,
                        "verdict": "updated",
                    }
                )
            else:
                meta = service.save_account_from_cookies(
                    name=f"{prefix} #{store_idx}",
                    email=None,
                    storage_state=storage_state,
                    auth_user="0",
                    cookie_id=cid,
                    tier="Free",
                    group=target_group,
                )
                if runtime_state.rotator is not None:
                    runtime_state.rotator.add_account(meta.id)
                    runtime_state.rotator.clear_session_expired(meta.id)
                cookie_keepalive.record_account(
                    meta.id, ok=True, changed=True, status=200, note="一键导入新增"
                )
                imported_ids.add(meta.id)
                imported_rows.append(
                    {
                        "id": meta.id,
                        "name": meta.name,
                        "email": None,
                        "verdict": "imported",
                    }
                )
        except ValueError as exc:
            val_err_res: dict[str, Any] = {
                "ok": False,
                "error": str(exc),
                "imported_count": 0,
                "updated_count": 0,
            }
            _resolve_pending(request_id, val_err_res, instance_id=instance_id)
            return val_err_res

    client = runtime_state.client
    if (
        imported_rows
        and not had_active
        and client is not None
        and client.session is not None
    ):
        with contextlib.suppress(Exception):
            await service.activate_account(str(imported_rows[0]["id"]), client.session)

    if not imported_rows:
        res_none: dict[str, Any] = {
            "ok": False,
            "logged_in": False,
            "needs_login": True,
            "imported_count": 0,
            "updated_count": 0,
            "accounts": [],
            "error": "浏览器当前没有可用的 Google PG 登录 Cookie，请先在浏览器中登录 aistudio.google.com",
        }
        _resolve_pending(request_id, res_none, instance_id=instance_id)
        return res_none

    model_discovery.invalidate_cache()
    _record_instance_binding(
        instance_id=instance_id,
        browser_hint=browser_hint,
        browser_label=browser_label,
        cookie_ids=used_cookie_ids,
        account_ids=list(imported_ids | updated_ids),
        anchor=last_anchor,
    )

    affected_accounts = [
        a for a in service.list_accounts() if a.id in (imported_ids | updated_ids)
    ]
    res_ok: dict[str, Any] = {
        "ok": True,
        "via": "extension",
        "logged_in": True,
        "imported_count": len(imported_ids),
        "updated_count": len(updated_ids),
        "total_count": len(imported_ids) + len(updated_ids),
        "accounts": imported_rows,
        **recommendation(affected_accounts),
        "message": (
            f"{browser_label or browser_hint or '浏览器'} 一键导入完成："
            f"新增 {len(imported_ids)} 个账号，更新 {len(updated_ids)} 个已有账号"
        ),
    }
    _state["last_sync_at"] = time.time()
    _state["last_sync_result"] = res_ok
    logger.info(
        "扩展一键导入全部 Cookie 完成(%s / %s): 新增=%d, 更新=%d",
        browser_label or browser_hint or "browser",
        reason,
        len(imported_ids),
        len(updated_ids),
    )
    _resolve_pending(request_id, res_ok, instance_id=instance_id)
    return res_ok


async def request_refresh(
    *,
    account_id: str | None = None,
    instance_id: str | None = None,
    force_tab: bool = False,
    mode: str = "update_only",
    name_prefix: str = "Google Account",
    group: str = "default",
    reason: str = "manual",
    timeout: float = 25.0,
    idle_max_wait_seconds: float = 30.0,
) -> dict[str, Any]:
    """向已连接的浏览器扩展下发刷新或一键导入指令（支持多实例并发收集与部分超时容错）。"""
    from aistudio_api.application import cookie_keepalive

    if cookie_keepalive.is_scheduled_reason(
        reason
    ) and not await cookie_keepalive.wait_for_idle_gate(
        account_id, max_wait_seconds=idle_max_wait_seconds
    ):
        return {
            "ok": False,
            "skipped": "busy",
            "via": "idle_gate",
            "needs_login": False,
            "error": "生成请求繁忙，顺延定时扩展刷新",
        }

    now = time.time()
    active_instances = [
        inst
        for inst in _instances.values()
        if isinstance(inst.get("last_seen_at"), (int, float))
        and (now - float(inst["last_seen_at"])) <= 90.0
    ]
    if not active_instances:
        return {
            "ok": False,
            "via": "extension_offline",
            "needs_login": False,
            "error": "未检测到已连接的浏览器扩展，请确认已在 Chrome/Edge 中启用「AI Studio PG · Cookie 同步」扩展",
        }

    target_instances = active_instances
    if instance_id:
        clean_iid = _normalize_iid(instance_id)
        subset = [i for i in active_instances if i["instance_id"] == clean_iid]
        if not subset:
            return {
                "ok": False,
                "via": "extension_offline",
                "needs_login": False,
                "error": "指定浏览器配置文件当前未连接扩展，请先打开该浏览器或刷新扩展后重试",
            }
        target_instances = subset
    elif account_id:
        records = _load_instance_records()
        matched_iids = {
            iid
            for iid, rec in records.items()
            if account_id in (rec.get("account_ids") or [])
        }
        if matched_iids:
            subset = [i for i in active_instances if i["instance_id"] in matched_iids]
            if not subset:
                return {
                    "ok": False,
                    "via": "extension_offline",
                    "needs_login": False,
                    "error": "该账号所属浏览器配置文件当前未连接扩展",
                }
            target_instances = subset

    loop = asyncio.get_running_loop()
    futs: list[asyncio.Future[dict[str, Any]]] = []
    commands: list[tuple[dict[str, Any], str]] = []
    try:
        for inst in target_instances:
            iid = str(inst["instance_id"])
            rid = f"ext_{uuid.uuid4().hex[:10]}"
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            previous = inst.get("pending_command")
            if isinstance(previous, dict) and previous.get("request_id"):
                _resolve_pending(
                    str(previous["request_id"]),
                    {"ok": False, "error": "superseded", "via": "superseded"},
                    instance_id=iid,
                )
            commands.append((inst, rid))
            _pending_futures[(iid, rid)] = fut
            futs.append(fut)
            inst["pending_command"] = {
                "request_id": rid,
                "account_id": account_id,
                "force_tab": force_tab,
                "mode": mode,
                "name_prefix": name_prefix,
                "group": group,
                "reason": reason,
                "created_at": time.time(),
            }
            _signal_instance_wait_event(inst)

        done, pending = await asyncio.wait(futs, timeout=timeout)
        ok_results: list[dict[str, Any]] = []
        valid_results: list[dict[str, Any]] = []
        failed_instances: list[dict[str, Any]] = []
        timed_out_instances: list[dict[str, Any]] = []
        for (inst, _rid), fut in zip(commands, futs, strict=False):
            inst_label = str(
                inst.get("browser_label")
                or inst.get("browser_hint")
                or inst.get("instance_id")
                or "浏览器"
            )
            if fut in done and not fut.cancelled():
                res_item = fut.result()
                valid_results.append(res_item)
                if res_item.get("ok"):
                    ok_results.append(res_item)
                else:
                    failed_instances.append(
                        {
                            "instance_id": str(inst["instance_id"]),
                            "browser_label": inst_label,
                            "error": str(
                                res_item.get("error") or "浏览器扩展未返回有效凭据"
                            ),
                            "needs_login": bool(res_item.get("needs_login")),
                        }
                    )
            else:
                timed_out_instances.append(
                    {
                        "instance_id": str(inst["instance_id"]),
                        "browser_label": inst_label,
                        "error": "等待扩展回传超时",
                        "timed_out": True,
                    }
                )
    finally:
        for inst, rid in commands:
            _pending_futures.pop((str(inst["instance_id"]), rid), None)
            if (inst.get("pending_command") or {}).get("request_id") == rid:
                inst["pending_command"] = None
        for fut in futs:
            if not fut.done():
                fut.cancel()

    failures = [*failed_instances, *timed_out_instances]
    total_failed_count = len(failures)
    error_summary = (
        "；".join(f"{item['browser_label']}: {item['error']}" for item in failures)
        if failures
        else None
    )

    if pending and not valid_results:
        return {
            "ok": False,
            "via": "extension_timeout",
            "needs_login": False,
            "failed_count": total_failed_count,
            "timed_out_count": len(pending),
            "failures": failures,
            "error_summary": error_summary,
            "error": "等待浏览器扩展回传 Cookie 超时（请确认 Chrome/Edge 正在运行且扩展已开启）",
        }

    if not ok_results:
        first_err = valid_results[0] if valid_results else {}
        return {
            "ok": False,
            "via": first_err.get("via", "extension"),
            "needs_login": any(bool(r.get("needs_login")) for r in valid_results),
            "failed_count": total_failed_count,
            "timed_out_count": len(pending),
            "failures": failures,
            "error_summary": error_summary,
            "error": (
                error_summary
                if len(failures) > 1 and error_summary
                else (first_err.get("error") or "浏览器扩展未返回有效凭据")
            ),
        }

    failure_suffix = (
        f"（另有 {total_failed_count} 个实例失败：{error_summary}）"
        if total_failed_count > 0 and error_summary
        else ""
    )

    if mode == "import_all":
        total_imp = sum(int(r.get("imported_count") or 0) for r in ok_results)
        total_upd = sum(int(r.get("updated_count") or 0) for r in ok_results)
        all_rows: list[Any] = []
        for r in ok_results:
            all_rows.extend(r.get("accounts") or [])
        return {
            "ok": True,
            "via": "extension",
            "imported_count": total_imp,
            "updated_count": total_upd,
            "accounts": all_rows,
            "failed_count": total_failed_count,
            "failures": failures,
            "error_summary": error_summary,
            "partial_timeout": bool(pending),
            "timed_out_count": len(pending),
            "message": (
                f"已完成 {len(ok_results)} 个浏览器的全量导入："
                f"新增 {total_imp} 个，更新 {total_upd} 个{failure_suffix}"
            ),
        }

    total_upd = sum(int(r.get("updated_count") or 0) for r in ok_results)
    total_chg = sum(
        int(r.get("changed_count") or r.get("changed") or 0) for r in ok_results
    )
    matched_all: list[Any] = []
    for r in ok_results:
        matched_all.extend(r.get("matched_accounts") or [])
    return {
        "ok": True,
        "via": "extension",
        "updated_count": total_upd,
        "changed": total_chg,
        "changed_count": total_chg,
        "matched_accounts": matched_all,
        "failed_count": total_failed_count,
        "failures": failures,
        "error_summary": error_summary,
        "partial_timeout": bool(pending),
        "timed_out_count": len(pending),
        "message": (
            f"已通过 {len(ok_results)} 个浏览器同步更新 {total_upd} 个号池账号{failure_suffix}"
        ),
    }


__all__ = [
    "EXTENSION_ID",
    "PG_URL",
    "get_connected_instances",
    "get_status",
    "has_online_instance_for_account",
    "import_all_from_extension",
    "is_account_browser_offline",
    "is_connected",
    "mark_extension_seen",
    "notify_config_changed",
    "report_from_extension",
    "request_refresh",
    "reset_runtime_state",
    "sync_pool_cookies_only",
    "wait_for_command",
]
