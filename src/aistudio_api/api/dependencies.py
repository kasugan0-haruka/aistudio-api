"""Shared FastAPI dependencies."""

from __future__ import annotations

import asyncio
import secrets

from fastapi import Depends, HTTPException, Request
from starlette.requests import HTTPConnection

from aistudio_api.config import settings
from aistudio_api.distribution.enforcer import (
    authenticate_connection,
    extract_token,
    set_current_request_caller,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.logger import get_logger

from .state import runtime_state

logger = get_logger("auth")


def _extract_request_token(request: HTTPConnection) -> str | None:
    return extract_token(request)


def require_web_auth(request: Request) -> None:
    """保护管理控制台路由 (通过环境变量 AISTUDIO_WEB_PASSWORD 配置密码)。"""
    if not settings.auth_enabled:
        return

    token = _extract_request_token(request)
    if (
        token
        and settings.web_password
        and settings.web_password.strip()
        and secrets.compare_digest(token, settings.web_password)
    ):
        return
    client_ip = request.client.host if request.client else "unknown"
    logger.warning("管理控制台鉴权失败: 客户端=%s", client_ip)
    raise HTTPException(
        status_code=401,
        detail="管理控制台鉴权失败，请输入正确的管理密码",
        headers={"WWW-Authenticate": "Bearer"},
    )


def is_api_key_authorized(conn: HTTPConnection) -> bool:
    """校验 HTTP 或 WebSocket 连接是否携带有效 API Key（未配置任何 Key 且无托管令牌时免密放行）。"""
    try:
        authenticate_connection(conn)
        return True
    except HTTPException:
        return False


def require_api_key(request: Request) -> None:
    """保护对外 Gemini / OpenAI API 路由，解析并绑定令牌策略与调用方身份。"""
    try:
        policy = authenticate_connection(request)
    except HTTPException as exc:
        client_ip = request.client.host if request.client else "unknown"
        logger.warning("API 鉴权失败: 客户端=%s, status=%d", client_ip, exc.status_code)
        raise

    state = getattr(request, "state", None)
    caller = None if policy.is_anonymous else policy.caller
    if state is not None:
        state.token_policy = policy
        state.caller = caller
    set_current_request_caller(caller)


def get_client() -> AIStudioClient:
    if runtime_state.client is None:
        logger.error("客户端未初始化，无法处理请求")
        raise HTTPException(
            503,
            detail={"message": "Client not initialized", "type": "service_unavailable"},
        )
    return runtime_state.client


async def get_generation_client(
    client: AIStudioClient = Depends(get_client),
) -> AIStudioClient:
    """Disambiguate real model suffixes on cold start without delaying offline clients."""
    session = getattr(client, "session", None)
    if (
        getattr(session, "is_ready", False) is True
        and not model_discovery.cached_model_ids()
    ):
        try:
            async with asyncio.timeout(1):
                await model_discovery.get_models(session=session)
        except Exception as exc:
            logger.debug("模型发现暂不可用，按模型名解析: %s", exc)
    return client


def get_account_service():
    if runtime_state.account_service is None:
        logger.error("账号服务未初始化，无法处理请求")
        raise HTTPException(
            503,
            detail={
                "message": "Account service not initialized",
                "type": "service_unavailable",
            },
        )
    return runtime_state.account_service


def get_runtime_state():
    return runtime_state
