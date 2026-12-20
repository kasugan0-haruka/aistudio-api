"""Pool cookie keepalive, batch cookie import, and browser extension (`v2.2.0`) bridge routes."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from aistudio_api.api.dependencies import get_runtime_state
from aistudio_api.application import cookie_keepalive
from aistudio_api.infrastructure.account import (
    account_prober,
    cookie_codec,
    credential_cache,
    extension_bridge,
)
from aistudio_api.infrastructure.account.proxy_policy import (
    bind_rule_if_unset,
    probe_egress,
    validate_proxy_url,
)
from aistudio_api.infrastructure.config import (
    get_configured_cookie_keepalive,
    update_configured_cookie_keepalive,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

logger = get_logger("routes.pool")

router = APIRouter()


def _extract_json_blocks(text: str) -> list[str]:
    """从任意粘贴文本中扫描出所有顶层 JSON 块（字符串感知的括号配对）。"""
    blocks: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] not in "{[":
            i += 1
            continue
        start = i
        depth = 0
        in_str = False
        escaped = False
        while i < n:
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch in "{[":
                    depth += 1
                elif ch in "}]":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
            i += 1
        blocks.append(text[start:i])
    return blocks


def split_cookie_blocks(text: str) -> list[str]:
    """把多段粘贴文本拆分为若干独立的 Cookie 块。"""
    raw = (text or "").strip()
    if not raw:
        return []

    with contextlib.suppress(Exception):
        parsed = json.loads(raw)
        if (
            isinstance(parsed, list)
            and parsed
            and all(isinstance(x, dict) for x in parsed)
        ):
            if any("cookies" in x for x in parsed):
                blocks: list[str] = []
                for item in parsed:
                    cookie_val = item.get("cookies")
                    if isinstance(cookie_val, str) and cookie_val.strip():
                        blocks.append(cookie_val)
                    elif cookie_val is not None:
                        blocks.append(json.dumps(cookie_val, ensure_ascii=False))
                if blocks:
                    return blocks
            return [raw]
        if isinstance(parsed, dict):
            if isinstance(parsed.get("accounts"), list):
                blocks = []
                for item in parsed["accounts"]:
                    if not isinstance(item, dict):
                        continue
                    cookie_val = item.get("cookies")
                    if isinstance(cookie_val, str) and cookie_val.strip():
                        blocks.append(cookie_val)
                    elif cookie_val is not None:
                        blocks.append(json.dumps(cookie_val, ensure_ascii=False))
                if blocks:
                    return blocks
            return [raw]

    separated = re.split(r"\n\s*(?:#{3,}|={3,}|[-*]{3,})\s*\n", raw)
    chunks = [c.strip() for c in separated if c.strip()]
    if len(chunks) > 1:
        return chunks

    json_blocks = _extract_json_blocks(raw)
    if len(json_blocks) >= 2 and sum(len(b) for b in json_blocks) >= len(raw) * 0.8:
        expanded: list[str] = []
        for block in json_blocks:
            handled = False
            with contextlib.suppress(Exception):
                sub = json.loads(block)
                if (
                    isinstance(sub, list)
                    and sub
                    and all(isinstance(x, dict) for x in sub)
                    and any("cookies" in x for x in sub)
                ):
                    handled = True
                    for item in sub:
                        cookie_val = item.get("cookies")
                        if isinstance(cookie_val, str):
                            expanded.append(cookie_val)
                        elif cookie_val is not None:
                            expanded.append(json.dumps(cookie_val, ensure_ascii=False))
            if not handled:
                expanded.append(block)
        return expanded

    by_blank = [c.strip() for c in re.split(r"\n\s*\n", raw) if c.strip()]
    if len(by_blank) > 1:
        return by_blank
    return [raw]


class PoolImportRequest(BaseModel):
    content: str
    name_prefix: str = "Google Account"
    group: str = "default"
    verify: bool = True
    dedupe: bool = True
    outbound_proxy: str | None = None


class ExtensionSyncRequest(BaseModel):
    proxy_url: str | None = None
    cookies: list[dict[str, object]] | str | None = None
    content: str | None = None
    source_url: str | None = None
    reason: str = "extension"
    request_id: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionReportRequest(BaseModel):
    request_id: str | None = None
    ok: bool = False
    logged_in: bool = False
    message: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionImportAllRequest(BaseModel):
    proxy_url: str | None = None
    stores: list[list[dict[str, object]]] | None = None
    cookies: list[dict[str, object]] | str | None = None
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "import_all"
    request_id: str | None = None
    extension_version: str | None = None
    browser_hint: str | None = None
    instance_id: str | None = None
    browser_label: str | None = None


class ExtensionTriggerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    account_id: str | None = None
    instance_id: str | None = None
    force_tab: bool = True
    mode: str = "update_only"
    name_prefix: str = "Google Account"
    group: str = "default"
    reason: str = "manual_ui"
    timeout: float = 25.0


@router.get("/pool/cookies")
async def pool_cookies(
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """查询 Cookie 自动保活配置、上次续期统计以及每个账号的 Cookie 年龄。"""
    service = runtime_state.account_service
    accounts = service.list_accounts() if service is not None else []
    snap = cookie_keepalive.snapshot(accounts)
    return {"config": get_configured_cookie_keepalive(), **snap}


@router.put("/pool/cookies")
async def pool_cookies_update(
    payload: dict[str, object] = Body(default_factory=dict),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """修改 Cookie 自动保活与扩展同步参数（持久化至 config.yaml 并立即唤醒定时器与在线扩展）。"""
    try:
        cfg = update_configured_cookie_keepalive(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cookie_keepalive.notify_config_changed()
    extension_bridge.notify_config_changed()
    service = runtime_state.account_service
    accounts = service.list_accounts() if service is not None else []
    logger.info(
        "Cookie 保活参数已更新: enabled=%s, interval=%s 分钟, ext_interval=%s 分钟, refresh_on_expired=%s",
        cfg.get("enabled"),
        cfg.get("interval_minutes"),
        cfg.get("extension_interval_minutes"),
        cfg.get("refresh_on_expired"),
    )
    return {
        "ok": True,
        "config": cfg,
        "status": cookie_keepalive.snapshot(accounts),
    }


@router.post("/pool/cookies/refresh")
async def pool_cookies_refresh(
    payload: list[str] | dict[str, object] | None = Body(default=None),
) -> dict[str, object]:
    """立即对全部启用账号（或指定 account_ids）执行一次手动 Cookie 续期（绕过 2s 空闲等待）。"""
    account_ids: list[str] | None = None
    if isinstance(payload, list):
        account_ids = [str(x) for x in payload if str(x).strip()]
    elif isinstance(payload, dict):
        raw_ids = payload.get("account_ids")
        if isinstance(raw_ids, list):
            account_ids = [str(x) for x in raw_ids if str(x).strip()]

    return await cookie_keepalive.refresh_all(
        reason="manual",
        only_ids=account_ids or None,
        force=bool(account_ids),
    )


@router.post("/pool/import")
async def pool_import(
    req: PoolImportRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """号池批量 Cookie 导入别名：支持多段粘贴、同锚点增量合并与自动多登子账号探活。"""
    service = runtime_state.account_service
    if service is None:
        raise HTTPException(status_code=503, detail="账号服务未初始化")

    explicit_proxy: str | None = None
    if req.outbound_proxy is not None and str(req.outbound_proxy).strip():
        try:
            explicit_proxy = validate_proxy_url(req.outbound_proxy)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    blocks = split_cookie_blocks(req.content)
    if not blocks:
        raise HTTPException(status_code=400, detail="未解析到任何 Cookie 内容")

    prefix = (req.name_prefix or "Google Account").strip() or "Google Account"
    group = (req.group or "default").strip() or "default"
    created: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []
    had_active = service.get_active_account() is not None

    for index, block in enumerate(blocks, start=1):
        storage_state = cookie_codec.parse_cookie_string(block)
        cookie_list = storage_state.get("cookies")
        if not isinstance(cookie_list, list) or not cookie_list:
            failed.append({"index": index, "reason": "未解析到有效 cookie 字段"})
            continue
        cookie_dict = {
            str(item.get("name") or ""): str(item.get("value") or "")
            for item in cookie_list
            if isinstance(item, dict) and item.get("name")
        }

        if req.dedupe and cookie_dict:
            anchor = cookie_codec.compute_session_anchor(cookie_dict)
            if anchor:
                matched_existing = [
                    existing
                    for existing in service.list_accounts()
                    if (
                        (path := service.get_account_auth_path(existing.id)) is not None
                        and cookie_codec.compute_session_anchor(
                            credential_cache.load_cookies_from_auth_file(path)
                        )
                        == anchor
                    )
                ]
                if matched_existing:
                    target_acc = next(
                        (a for a in matched_existing if a.enabled), matched_existing[0]
                    )
                    synced_ids = service.update_account_cookies(
                        account_id=target_acc.id,
                        new_cookies=cookie_dict,
                        rotated_at=time.time(),
                    )
                    all_group_ids = {a.id for a in matched_existing} | set(synced_ids)
                    if runtime_state.rotator is not None:
                        for sid in all_group_ids:
                            runtime_state.rotator.clear_session_expired(sid)
                            cookie_keepalive.record_account(
                                sid,
                                ok=True,
                                changed=sid in set(synced_ids),
                                status=200,
                                note="批量导入增量同步",
                            )
                    created.append(
                        {
                            "id": target_acc.id,
                            "name": target_acc.name,
                            "index": index,
                            "verdict": "updated",
                            "verdict_note": f"同一登录会话，已同步更新 {len(all_group_ids)} 个账号 Cookie",
                        }
                    )
                    continue

            probe_proxy = (
                explicit_proxy
                if explicit_proxy is not None
                else probe_egress(service, cookie_dict)
            )
            try:
                probed = await account_prober.probe_google_accounts_infinite(
                    cookie_dict, proxy_url=probe_proxy
                )
            except Exception:
                probed = []
            if probed:
                cid = f"cookie_{secrets.token_hex(4)}"
                try:
                    metas = service.batch_import_accounts(
                        probed_list=probed,
                        storage_state=storage_state,
                        prefix=prefix,
                        cookie_id=cid,
                        outbound_proxy=explicit_proxy,
                    )
                except ValueError as exc:
                    failed.append({"index": index, "reason": str(exc)})
                    continue
                for meta in metas:
                    if group and meta.group != group:
                        service.update_account_group(meta.id, group)
                    bind_rule_if_unset(service, meta)
                    if runtime_state.rotator is not None:
                        runtime_state.rotator.add_account(meta.id)
                        runtime_state.rotator.clear_session_expired(meta.id)
                    cookie_keepalive.record_account(
                        meta.id, ok=True, changed=True, status=200, note="批量导入新增"
                    )
                    created.append(
                        {
                            "id": meta.id,
                            "name": meta.name,
                            "index": index,
                            "verdict": "alive",
                            "verdict_note": f"自动识别 u/{meta.auth_user} ({meta.email or '未知邮箱'}, {meta.tier})",
                        }
                    )
                continue

        check = cookie_codec.check_login_cookies(cookie_dict)
        if not check.get("ok"):
            missing_raw = check.get("missing")
            missing_items = (
                [str(x) for x in missing_raw] if isinstance(missing_raw, list) else []
            )
            warnings.append(
                {
                    "index": index,
                    "missing": missing_items,
                    "recommended": check.get("recommended") or [],
                    "message": "缺少核心登录 Cookie: " + "、".join(missing_items),
                }
            )

        verdict = "unknown"
        verdict_note: str | None = None
        if req.verify and cookie_dict:
            probe_proxy = (
                explicit_proxy
                if explicit_proxy is not None
                else probe_egress(service, cookie_dict)
            )
            try:
                alive, note = await account_prober.probe_aistudio_session(
                    cookie_dict, proxy_url=probe_proxy
                )
                verdict = "alive" if alive else "dead"
                verdict_note = note
            except Exception as exc:
                verdict_note = str(exc)

        try:
            account = service.save_account_from_cookies(
                name=f"{prefix} #{index}",
                email=None,
                storage_state=storage_state,
                auth_user="0",
                cookie_id=f"cookie_{secrets.token_hex(4)}",
                tier="Free",
                group=group,
                outbound_proxy=explicit_proxy,
            )
        except Exception as exc:
            failed.append({"index": index, "reason": str(exc)})
            continue

        if runtime_state.rotator is not None:
            runtime_state.rotator.add_account(account.id)
            runtime_state.rotator.clear_session_expired(account.id)
        created.append(
            {
                "id": account.id,
                "name": account.name,
                "index": index,
                "verdict": verdict,
                "verdict_note": verdict_note,
            }
        )

    client = runtime_state.client
    if created and not had_active and client is not None and client.session is not None:
        with contextlib.suppress(Exception):
            await service.activate_account(str(created[0]["id"]), client.session)

    if created:
        model_discovery.invalidate_cache()

    return {
        "ok": True,
        "imported_count": len(created),
        "failed_count": len(failed),
        "accounts": created,
        "failed": failed,
        "warnings": warnings,
        "warning_count": len(warnings),
        "total_blocks": len(blocks),
    }


@router.post("/pool/extension/sync")
async def pool_extension_sync(
    req: ExtensionSyncRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, Any]:
    """接收浏览器扩展推送的 Google PG Cookie，严格仅更新号池已有账号。"""
    payload: object = req.cookies if req.cookies is not None else (req.content or "")
    return await extension_bridge.sync_pool_cookies_only(
        payload,
        proxy_url=req.proxy_url,
        runtime_state=runtime_state,
        reason=req.reason,
        request_id=req.request_id,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@router.post("/pool/extension/import-all")
async def pool_extension_import_all(
    req: ExtensionImportAllRequest,
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, Any]:
    """接收扩展采集的全部 Cookie，自动探活并一键导入/更新全部 Google 账号。"""
    payload: object = req.stores if req.stores is not None else (req.cookies or [])
    return await extension_bridge.import_all_from_extension(
        payload,
        proxy_url=req.proxy_url,
        runtime_state=runtime_state,
        name_prefix=req.name_prefix,
        group=req.group,
        reason=req.reason,
        request_id=req.request_id,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@router.get("/pool/extension/wait")
async def pool_extension_wait(
    timeout: float = 25.0,
    version: str | None = None,
    browser: str | None = None,
    instance_id: str | None = None,
    browser_label: str | None = None,
) -> dict[str, Any]:
    """扩展后台长轮询等待刷新/导入或配置更新指令。"""
    return await extension_bridge.wait_for_command(
        timeout=timeout,
        version=version,
        browser_hint=browser,
        instance_id=instance_id,
        browser_label=browser_label,
    )


@router.post("/pool/extension/report")
async def pool_extension_report(req: ExtensionReportRequest) -> dict[str, Any]:
    """扩展回报无法获取登录态或刷新异常。"""
    return extension_bridge.report_from_extension(
        request_id=req.request_id,
        ok=req.ok,
        logged_in=req.logged_in,
        message=req.message,
        version=req.extension_version,
        browser_hint=req.browser_hint,
        instance_id=req.instance_id,
        browser_label=req.browser_label,
    )


@router.get("/pool/extension/status")
async def pool_extension_status() -> dict[str, Any]:
    """查询浏览器扩展在线实例与最近一次同步摘要。"""
    return extension_bridge.get_status()


@router.post("/pool/extension/trigger")
async def pool_extension_trigger(
    req: ExtensionTriggerRequest = Body(default_factory=ExtensionTriggerRequest),
) -> dict[str, Any]:
    """通过长轮询向已连接扩展实例下发无感知刷新或全量导入指令（不执行任何本地进程拉起）。"""
    clamped_timeout = max(1.0, min(55.0, float(req.timeout or 25.0)))
    return await extension_bridge.request_refresh(
        account_id=req.account_id,
        instance_id=req.instance_id,
        force_tab=req.force_tab,
        mode=req.mode,
        name_prefix=req.name_prefix,
        group=req.group,
        reason=req.reason,
        timeout=clamped_timeout,
    )


@router.get("/pool/activity")
@router.get("/api/pool/activity")
async def pool_activity(limit: int = 100) -> dict[str, Any]:
    """查询实时并发调用与最近脱敏调用活动快照（兼容 Diag-Gateway.cmd）。"""
    from aistudio_api.distribution import diagnostics

    return diagnostics.get_pool_activity_snapshot(limit=limit)


@router.get("/pool/failure-slots")
@router.get("/api/pool/failure-slots")
async def pool_failure_slots() -> dict[str, Any]:
    """按调用方分组列出最近失败槽摘要（每调用方最多保留 5 条，不含请求体）。"""
    from aistudio_api.distribution import diagnostics

    return diagnostics.get_failure_slot_store().summaries()


@router.get("/pool/failure-slots/{slot_id}")
@router.get("/api/pool/failure-slots/{slot_id}")
async def pool_failure_slot_detail(slot_id: str) -> dict[str, Any]:
    """查询单个失败槽完整脱敏详情。"""
    from aistudio_api.distribution import diagnostics

    detail = diagnostics.get_failure_slot_store().detail(slot_id)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"未找到失败槽 '{slot_id}'")
    return detail


@router.delete("/pool/failure-slots")
@router.delete("/api/pool/failure-slots")
async def pool_clear_failure_slots(caller: str | None = None) -> dict[str, Any]:
    """清空指定调用方或全部失败槽记录。"""
    from aistudio_api.distribution import diagnostics

    cleared = diagnostics.get_failure_slot_store().clear(caller=caller)
    return {"ok": True, "cleared": cleared}


__all__ = [
    "router",
    "split_cookie_blocks",
]
