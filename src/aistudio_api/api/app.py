"""FastAPI application entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from aistudio_api.application import (
    account_rotator,
    account_service as account_service_mod,
)
from aistudio_api.application.background_tasks import auto_refresh_tiers
from aistudio_api.application.call_history import call_history_store
from aistudio_api.application.cookie_keepalive import keepalive_loop
from aistudio_api.application.error_classifier import (
    EMPTY_OUTPUT_TYPE,
    classify_gemini_error_payload,
    is_empty_output_error,
)
from aistudio_api.application.openai_compat import (
    extract_custom_error_meta,
    openai_error,
)
from aistudio_api.config import settings
from aistudio_api.distribution import call_journal, ge_channel, public_pool
from aistudio_api.distribution.lottery import lottery_scheduler_loop
from aistudio_api.distribution.store import distribution_store
from aistudio_api.infrastructure.account import account_store as account_store_mod
from aistudio_api.infrastructure.config import get_configured_logging_settings
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.logger import (
    get_log_level,
    get_logger,
    setup_logging,
)
from aistudio_api.infrastructure.waa import daemon as waa_daemon

from .dependencies import require_api_key, require_web_auth
from .middlewares import (
    extension_cors_middleware,
    logging_and_dump_middleware,
    safe_log_path,
    spa_navigation_middleware as _spa_navigation_middleware,
)
from .routes_accounts import router as accounts_router
from .routes_claim import router as claim_router, set_claim_error_cookies
from .routes_distribution import router as distribution_router
from .routes_evidence import public as evidence_public
from .routes_gemini import router as gemini_router
from .routes_live import router as live_router
from .routes_models import router as models_router
from .routes_openai import is_openai_route, router as openai_router
from .routes_system import (
    protected_router as system_protected_router,
    public_router as system_public_router,
)
from .state import runtime_state

_log_cfg = get_configured_logging_settings()
setup_logging(str(_log_cfg.get("level", "INFO")))
logger = get_logger("server")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Warm the external model/key snapshot before accepting traffic.
    with distribution_store.connect(create=False):
        pass
    await waa_daemon.ensure_signer_ready()

    client = AIStudioClient()
    runtime_state.client = client

    account_store = account_store_mod.AccountStore()
    account_service = account_service_mod.AccountService(account_store)
    runtime_state.account_service = account_service

    rotator = account_rotator.init_rotator(account_store)
    runtime_state.rotator = rotator

    active_auth_path = account_store.get_active_auth_path()
    if active_auth_path is not None:
        await client.switch_auth(str(active_auth_path))
    logger.info(
        "服务启动完成: port=%d, 账号数=%d",
        settings.port,
        len(account_store.list_accounts()),
    )
    logger.debug(
        "账号列表: %s",
        [
            f"{a.id}(u/{a.auth_user},tier={a.tier},enabled={a.enabled})"
            for a in account_store.list_accounts()
        ],
    )

    tier_task = asyncio.create_task(auto_refresh_tiers(account_store, client))
    rotate_task = asyncio.create_task(
        keepalive_loop(account_store=account_store, sleep_fn=asyncio.sleep)
    )
    lottery_task = asyncio.create_task(lottery_scheduler_loop())
    pool_task = asyncio.create_task(public_pool.public_pool_scheduler_loop())
    ge_channel.sync_keys_to_ge()

    yield
    logger.info("正在关闭服务")
    bg_tasks: list[asyncio.Task[object]] = [
        t
        for t in (tier_task, rotate_task, lottery_task, pool_task)
        if t and not t.done()
    ]
    for bg_task in bg_tasks:
        bg_task.cancel()
    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)
    for pending_save in (
        getattr(runtime_state, "_save_task", None),
        getattr(rotator, "_save_task", None),
        getattr(call_history_store, "_save_task", None),
    ):
        done_fn = getattr(pending_save, "done", None)
        cancel_fn = getattr(pending_save, "cancel", None)
        if callable(done_fn) and callable(cancel_fn) and not done_fn():
            cancel_fn()
            await asyncio.gather(pending_save, return_exceptions=True)  # type: ignore[arg-type]
    runtime_state.save_stats()
    if rotator is not None and callable(getattr(rotator, "save_state", None)):
        rotator.save_state()
    call_history_store._flush_sync()
    if client:
        try:
            await client.close()
        except Exception as e:
            logger.debug("关闭客户端异常: %s", e)
    with suppress(Exception):
        await model_discovery.close()
    await waa_daemon.stop_signer_daemon()
    runtime_state.client = None
    runtime_state.account_service = None
    runtime_state.rotator = None


app = FastAPI(title="AI Studio API", lifespan=lifespan)
app.include_router(system_public_router)
app.include_router(claim_router)
app.include_router(evidence_public)
app.include_router(system_protected_router, dependencies=[Depends(require_web_auth)])
app.include_router(distribution_router, dependencies=[Depends(require_web_auth)])
app.include_router(
    accounts_router, prefix="/api", dependencies=[Depends(require_web_auth)]
)
app.include_router(
    accounts_router, dependencies=[Depends(require_web_auth)], include_in_schema=False
)
app.include_router(gemini_router, dependencies=[Depends(require_api_key)])
app.include_router(models_router, dependencies=[Depends(require_api_key)])
app.include_router(openai_router, dependencies=[Depends(require_api_key)])
app.include_router(live_router)


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    code, msg, status_str = classify_gemini_error_payload(exc)
    if code >= 500:
        logger.error(
            "HTTP %d 异常: path=%s, message=%s",
            code,
            safe_log_path(_request.url.path),
            msg,
        )
    elif code in (401, 403, 429):
        logger.warning(
            "HTTP %d: path=%s, message=%s",
            code,
            safe_log_path(_request.url.path),
            msg,
        )
    else:
        logger.info(
            "HTTP %d: path=%s, message=%s",
            code,
            safe_log_path(_request.url.path),
            msg,
        )
    empty = is_empty_output_error(exc)
    custom_type, custom_code = extract_custom_error_meta(exc)
    response = JSONResponse(
        status_code=code,
        content=openai_error(
            code,
            msg,
            empty_output=empty,
            error_type=custom_type,
            error_code=custom_code,
        )
        if is_openai_route(_request)
        else {
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
                **(
                    {"type": custom_type}
                    if custom_type == "invalid_request_error"
                    else {}
                ),
                **({"type": EMPTY_OUTPUT_TYPE} if empty else {}),
                **(
                    {"reason": custom_code}
                    if isinstance(custom_code, str) and custom_code
                    else {}
                ),
            }
        },
        headers=getattr(exc, "headers", None),
    )
    set_claim_error_cookies(_request, response)
    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    code, msg, status_str = 400, str(exc), "INVALID_ARGUMENT"
    if _request.url.path.startswith(("/api/distribution/", "/claim/")):
        msg = public_pool.format_validation_errors(exc.errors())
    logger.warning(
        "请求参数校验失败: path=%s, error=%s", safe_log_path(_request.url.path), msg
    )
    response = JSONResponse(
        status_code=code,
        content=openai_error(code, msg)
        if is_openai_route(_request)
        else {
            "error": {
                "code": code,
                "message": msg,
                "status": status_str,
            }
        },
    )
    set_claim_error_cookies(_request, response)
    return response


app.middleware("http")(logging_and_dump_middleware)


static_dir = Path(__file__).resolve().parents[1] / "static"
index_html_path = static_dir / "index.html"

if static_dir.is_dir():
    assets_dir = static_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")


@app.get("/auth/check")
async def auth_check():
    """检查认证状态，用于前端判断是否需要登录。"""
    return {"auth_enabled": settings.auth_enabled}


@app.middleware("http")
async def spa_navigation_middleware(request: Request, call_next):
    return await _spa_navigation_middleware(
        request, call_next, index_html_path=index_html_path
    )


app.middleware("http")(extension_cors_middleware)
# Observe the real downstream send, outside BaseHTTPMiddleware's intermediate queues.
app.add_middleware(call_journal.JournalMiddleware)


@app.get("/")
async def root_index():
    """根路径默认响应。"""
    if index_html_path.is_file():
        response = FileResponse(index_html_path)
        response.headers["Vary"] = "Accept"
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    return JSONResponse({"message": "AI Studio API Web UI"})


def main():
    parser = argparse.ArgumentParser(description="AI Studio API Server")
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args()

    import uvicorn
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    # 门户和个人 Key 足迹必须依据原始连接对端判断转发头，不能先被 XFF 改写。
    forwarded = ProxyHeadersMiddleware(
        app,  # type: ignore[arg-type]  # Uvicorn 和 Starlette 对 ASGI scope 的类型声明不同。
        trusted_hosts=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1,::1"),
    )

    async def serve(scope, receive, send):
        if scope["type"] in ("http", "websocket") and (
            scope["path"] in ("/claim", "/models", "/chat/completions")
            or scope["path"].startswith(("/claim/", "/v1/", "/v1beta/", "/ws/"))
        ):
            await app(scope, receive, send)
        else:
            await forwarded(scope, receive, send)

    logger.info("启动服务: 监听端口=%d, 日志级别=%s", args.port, get_log_level())
    uvicorn.run(
        serve,
        proxy_headers=False,
        host="0.0.0.0",
        port=args.port,
        log_level=get_log_level().lower(),
        log_config=None,
        access_log=False,
    )
