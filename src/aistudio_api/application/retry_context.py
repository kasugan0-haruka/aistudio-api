"""Request-scoped account context, generation checks, and call history helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from aistudio_api.api.state import runtime_state
from aistudio_api.application import account_orchestrator
from aistudio_api.application.account_orchestrator import (
    MAX_RETRIES,
    get_max_retries,
)
from aistudio_api.application.call_history import call_history_store
from aistudio_api.application.chat_service import NormalizedGeminiRequest
from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.account import benefit_tier
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.gateway.client import (
    AIStudioClient,
    PreparedRequest,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.utils.logger import (
    get_logger,
    set_current_request_account,
)

logger = get_logger("api.gemini")

SwitchAccountFn = Callable[..., Awaitable[bool]]
RecordEventFn = Callable[..., None]


def effective_max_retries() -> int:
    if MAX_RETRIES != 5:
        return max(1, int(MAX_RETRIES))
    return get_max_retries()


def request_context_snapshot(client: AIStudioClient) -> SessionContext:
    """在签名前绑定本次账号，未知来源用空上下文阻止回退到新活跃账号。"""
    session = getattr(client, "session", None)
    context = getattr(session, "active_context", None) if session is not None else None
    return context if isinstance(context, SessionContext) else SessionContext()


def request_account(
    request_ctx: SessionContext | None,
) -> tuple[AccountMeta | None, str | None]:
    """按本次请求凭据定位账号，显式未知来源不能落到新的全局账号。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return None, None
    if request_ctx is not None:
        if request_ctx.auth_file:
            path_acc_id = Path(request_ctx.auth_file).parent.name
            if request_ctx.account_id and request_ctx.account_id != path_acc_id:
                return None, None
            account_id = path_acc_id
        elif request_ctx.account_id:
            account_id = request_ctx.account_id
        else:
            return None, None
        acc = account_svc.get_account(account_id)
        set_current_request_account(
            account_id,
            getattr(acc, "auth_user", None) if acc else request_ctx.auth_user,
        )
        return acc, account_id
    account = account_svc.get_active_account()
    if account is not None:
        set_current_request_account(
            getattr(account, "id", None), getattr(account, "auth_user", "0")
        )
    return account, getattr(account, "id", None) if account else None


def track_inflight(
    request_ctx: SessionContext, previous_id: str | None = None
) -> str | None:
    """准备请求和实际发送的快照可能不同，在途计数只归属当前快照。"""
    from aistudio_api.distribution import call_journal

    acc, account_id = request_account(request_ctx)
    call_journal.upstream(account_id, getattr(acc, "name", ""))
    rotator = runtime_state.rotator
    if rotator and previous_id != account_id:
        if previous_id:
            rotator.release_inflight(previous_id)
        if account_id:
            rotator.acquire_inflight(account_id)
    return account_id


def is_request_generation_current(request_ctx: SessionContext | None) -> bool:
    """认证结果只能影响生成该请求时使用的 Cookie 代际与代理版本。"""
    account_svc = runtime_state.account_service
    if (
        request_ctx is None
        or (not request_ctx.auth_file and not request_ctx.account_id)
        or account_svc is None
    ):
        return True
    if request_ctx.auth_file:
        acc_id = Path(request_ctx.auth_file).parent.name
        if request_ctx.account_id and request_ctx.account_id != acc_id:
            return False
    else:
        acc_id = request_ctx.account_id
    if not account_svc.is_cookie_generation_current(acc_id, request_ctx.cookie_id):
        return False
    acc = account_svc.get_account(acc_id)
    return not (
        isinstance(acc, AccountMeta) and acc.proxy_version != request_ctx.proxy_version
    )


def record_call_history(
    *,
    endpoint: str,
    model: str,
    status: Literal["success", "rate_limited", "error"],
    http_status: int,
    request_ctx: SessionContext | None,
    stream: bool = False,
    duration_ms: float = 0.0,
    ttft_ms: float | None = None,
    usage: dict[str, object] | None = None,
    finish_reason: str | None = None,
    error_message: str = "",
    cooldown_seconds: int | None = None,
    limit_unit: str = "",
    limit_value: int | None = None,
    dimension: str = "",
) -> None:
    acc, acc_id = request_account(request_ctx)
    acc_name = ""
    auth_user = request_ctx.auth_user if request_ctx is not None else ""
    tier = request_ctx.tier if request_ctx is not None else ""
    if acc is not None:
        acc_name = (
            getattr(acc, "email", None)
            or getattr(acc, "name", None)
            or str(getattr(acc, "id", "") or "")
        )
        auth_user = str(getattr(acc, "auth_user", None) or auth_user or "")
        tier = str(getattr(acc, "tier", None) or tier or "")
    call_history_store.record(
        endpoint=endpoint,
        model=model,
        status=status,
        http_status=http_status,
        stream=stream,
        duration_ms=duration_ms,
        ttft_ms=ttft_ms,
        account_id=acc_id or "",
        account_name=acc_name,
        auth_user=auth_user,
        tier=tier,
        usage=usage,
        finish_reason=finish_reason,
        error_message=error_message,
        cooldown_seconds=cooldown_seconds,
        limit_unit=limit_unit,
        limit_value=limit_value,
        dimension=dimension,
    )


def record_request_rotator_event(
    event: Literal["auth_error", "rate_limited", "error", "network_fault", "success"],
    *,
    model: str,
    request_ctx: SessionContext | None,
    usage: dict[str, object] | None = None,
    daily: bool = False,
    quota_info: QuotaErrorInfo | None = None,
    started_at: float | None = None,
    record_event: RecordEventFn | None = None,
) -> None:
    """只记录本次请求的当前代际账号，未知或已删除来源不影响新活跃账号。"""
    emit_event = record_event or account_orchestrator.record_rotator_event
    if request_ctx is None:
        emit_event(
            event,
            model=model,
            usage=usage,
            daily=daily,
            quota_info=quota_info,
            started_at=started_at,
        )
        return
    if not request_ctx.auth_file and not request_ctx.account_id:
        return
    account, account_id = request_account(request_ctx)
    rotator = runtime_state.rotator
    if (
        account is None
        or account_id is None
        or rotator is None
        or not is_request_generation_current(request_ctx)
    ):
        return
    if daily or quota_info is not None:
        emit_event(
            event,
            model=model,
            usage=usage,
            account_id=account_id,
            daily=daily,
            quota_info=quota_info,
            started_at=started_at,
        )
    else:
        emit_event(
            event,
            model=model,
            usage=usage,
            account_id=account_id,
            started_at=started_at,
        )


def is_prepared_binding_current(
    prepared: PreparedRequest, *, model: str | None = None
) -> bool:
    """重放缓存签名时核对绑定账户的启用状态、代际、代理版本、登录索引、订阅权益与当前调度可用性。"""
    account_svc = runtime_state.account_service
    if account_svc is None:
        return True
    ctx = prepared.ctx
    if ctx is None or (not ctx.auth_file and not ctx.account_id):
        return False
    acc_id = Path(ctx.auth_file).parent.name if ctx.auth_file else ctx.account_id
    account = account_svc.get_account(acc_id)
    if (
        account is None
        or not account.enabled
        or not is_request_generation_current(ctx)
        or ctx.auth_user != account.auth_user
    ):
        return False
    if isinstance(account, AccountMeta) and ctx.proxy_version != account.proxy_version:
        return False
    if benefit_tier.normalize_benefit_tier(
        ctx.tier
    ) != benefit_tier.normalize_benefit_tier(account.tier):
        return False
    effective_model = model or prepared.model or None
    rotator = runtime_state.rotator
    return not (
        rotator is not None
        and effective_model
        and callable(getattr(rotator, "is_account_available", None))
        and rotator.is_account_available(account.id, effective_model) is False
    )


async def prepare_content_request(
    client: AIStudioClient,
    normalized: NormalizedGeminiRequest,
    prepared: PreparedRequest | None,
    *,
    force_recreate_signer: bool = False,
    ctx: SessionContext | None = None,
) -> PreparedRequest:
    """显式持有本次签名快照，普通与流式请求共用相同的上下文绑定。"""
    if prepared is not None and not force_recreate_signer:
        if is_prepared_binding_current(prepared, model=normalized.model):
            return prepared
        logger.info("缓存签名的账户绑定已变化，重新准备请求")
    if isinstance(ctx, SessionContext):
        return await client.prepare_request(
            model=normalized.model,
            contents=normalized.contents,
            system_instruction_content=normalized.system_instruction,
            tools=normalized.tools,
            tool_config=normalized.tool_config,
            safety_settings=normalized.safety_settings,
            temperature=normalized.temperature,
            top_p=normalized.top_p,
            top_k=normalized.top_k,
            max_tokens=normalized.max_tokens,
            generation_config_overrides=normalized.generation_config_overrides,
            force_recreate_signer=force_recreate_signer,
            ctx=ctx,
        )
    return await client.prepare_request(
        model=normalized.model,
        contents=normalized.contents,
        system_instruction_content=normalized.system_instruction,
        tools=normalized.tools,
        tool_config=normalized.tool_config,
        safety_settings=normalized.safety_settings,
        temperature=normalized.temperature,
        top_p=normalized.top_p,
        top_k=normalized.top_k,
        max_tokens=normalized.max_tokens,
        generation_config_overrides=normalized.generation_config_overrides,
        force_recreate_signer=force_recreate_signer,
    )


__all__ = [
    "RecordEventFn",
    "SwitchAccountFn",
    "effective_max_retries",
    "is_prepared_binding_current",
    "is_request_generation_current",
    "prepare_content_request",
    "record_call_history",
    "record_request_rotator_event",
    "request_account",
    "request_context_snapshot",
    "track_inflight",
]
