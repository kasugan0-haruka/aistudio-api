"""Gemini-compatible API routes (/v1beta and /v1 prefixes)."""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import AsyncGenerator
from typing import cast

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from aistudio_api.api.response_models import (
    GeminiCountTokensResponse,
    GeminiCreateDecisionResponse,
    GeminiGenerateContentResponse,
)
from aistudio_api.api.sse import RequestStreamingResponse
from aistudio_api.application.api_service_gemini import (
    handle_gemini_count_tokens,
    handle_gemini_decisions,
    handle_gemini_generate_content,
)
from aistudio_api.application.cached_contents import cached_content_store
from aistudio_api.application.error_classifier import (
    classify_gemini_error_payload,
    is_empty_output_error,
)
from aistudio_api.application.interactions_service import (
    create_interaction as run_create_interaction,
    interaction_store,
)
from aistudio_api.application.media_operations import (
    handle_gemini_predict,
    handle_gemini_predict_long_running,
    operation_store,
)
from aistudio_api.application.model_catalog import resolve_generation_target
from aistudio_api.application.structured_antitrunc import validate_request
from aistudio_api.distribution import (
    call_journal,
    diagnostics,
    enforcer,
    external_channel,
    ge_channel,
)
from aistudio_api.domain.errors import RequestError
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.utils.logger import get_logger

from .dependencies import get_client, get_generation_client
from .schemas import (
    GeminiCountTokensRequest,
    GeminiCreateDecisionRequest,
    GeminiGenerateContentRequest,
)

logger = get_logger("routes.gemini")
router = APIRouter()


async def _resolve_client_with_overrides(
    request: Request, *, generation: bool = True
) -> AIStudioClient:
    overrides = getattr(request.app, "dependency_overrides", {})
    if generation and get_generation_client in overrides:
        res = overrides[get_generation_client]()
        return await res if inspect.isawaitable(res) else res
    if get_client in overrides:
        raw_cli = overrides[get_client]()
        cli = await raw_cli if inspect.isawaitable(raw_cli) else raw_cli
        return await get_generation_client(cli) if generation else cli
    cli = get_client()
    return await get_generation_client(cli) if generation else cli


def _require_native_model(model: str) -> None:
    external = external_channel.is_external_model(model)
    if external or ge_channel.is_ge_model(model):
        label = "外部接入模型" if external else "ge/* 模型"
        raise HTTPException(
            400,
            detail={
                "message": f"{label}仅支持 OpenAI /v1/chat/completions 接口",
                "type": "invalid_request_error",
            },
        )


async def _generation_client(
    request: Request,
    model_path: str,
) -> AIStudioClient:
    if request.url.path.endswith((":generateContent", ":streamGenerateContent")):
        call_journal.bind(
            request,
            model_path,
            await request.json(),
            request.url.path.endswith(":streamGenerateContent"),
        )
    enforcer.check_model_allowed(request, model_path)
    _require_native_model(model_path)
    # Check compatibility fields before the native schema discards unknown keys.
    if resolve_generation_target(model_path).channel_mode == "anti_truncation":
        try:
            if isinstance(body := await request.json(), dict):
                validate_request(body)
        except ValueError as exc:
            raise HTTPException(400, detail={"message": str(exc)}) from exc
    return await _resolve_client_with_overrides(request, generation=True)


def _expand_cached_request(
    req: GeminiGenerateContentRequest,
) -> tuple[GeminiGenerateContentRequest, int | None]:
    try:
        expanded, tokens = cached_content_store.expand_into_request(req)
        if req.cachedContent or tokens is not None:
            call_journal.bind_expanded_input(
                expanded.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        return expanded, tokens
    except LookupError as exc:
        raise HTTPException(
            404, detail={"message": str(exc), "type": "not_found"}
        ) from exc


def _interaction_delta_has_visible_output(delta: object) -> bool:
    if not isinstance(delta, dict) or delta.get("type") == "thought":
        return False
    text = delta.get("text")
    if isinstance(text, str) and text != "":
        return True
    if delta.get("type") == "function_call":
        return bool(delta.get("name"))
    return bool(delta.get("data"))


def _interaction_result_has_visible_output(res: object) -> bool:
    if not isinstance(res, dict):
        return False
    if res.get("status") != "completed" or res.get("error"):
        return False
    outputs = res.get("outputs")
    if not isinstance(outputs, list):
        return False
    return any(_interaction_delta_has_visible_output(item) for item in outputs)


def _has_valid_image_predictions(res: object) -> bool:
    if not isinstance(res, dict) or res.get("error"):
        return False
    preds = res.get("predictions")
    if not isinstance(preds, list) or not preds:
        return False
    return any(
        isinstance(item, dict)
        and bool(
            item.get("bytesBase64Encoded")
            or item.get("gcsUri")
            or item.get("image")
            or item.get("data")
        )
        for item in preds
    )


@router.post(
    "/v1beta/{model_path:path}:generateContent",
    response_model_exclude_none=True,
    response_model=GeminiGenerateContentResponse,
)
@router.post(
    "/v1/{model_path:path}:generateContent",
    response_model_exclude_none=True,
    response_model=GeminiGenerateContentResponse,
)
async def generate_content(
    request: Request,
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient = Depends(_generation_client),
):
    logger.debug("收到 generateContent 请求: model=%s", model_path)
    lease = enforcer.acquire_token_lease(request, model_path)
    started_mono = time.monotonic()
    try:
        expanded_req, cached_tokens = _expand_cached_request(req)
        res = await handle_gemini_generate_content(
            model_path, expanded_req, client, stream=False, request=request
        )
        if isinstance(res, RequestStreamingResponse):
            orig_iter = cast(AsyncGenerator[str | bytes, None], res.body_iterator)
            return RequestStreamingResponse(
                enforcer.wrap_gemini_keepalive_json_with_lease(orig_iter, lease),
                media_type=res.media_type or "application/json",
                generation_task=res._generation_task,
                lease=lease,
            )
        if isinstance(res, StreamingResponse):
            orig_iter = cast(AsyncGenerator[str | bytes, None], res.body_iterator)
            return RequestStreamingResponse(
                enforcer.wrap_gemini_keepalive_json_with_lease(orig_iter, lease),
                media_type=res.media_type or "application/json",
                status_code=res.status_code,
                headers=dict(res.headers),
                lease=lease,
            )
        if isinstance(res, Response) and res.status_code >= 400:
            lease.settle(False)
            return res
        if (
            cached_tokens is not None
            and isinstance(res, GeminiGenerateContentResponse)
            and res.usageMetadata is not None
            and res.usageMetadata.cachedContentTokenCount is None
        ):
            res.usageMetadata.cachedContentTokenCount = cached_tokens
        if isinstance(res, GeminiGenerateContentResponse):
            has_visible = enforcer.gemini_event_has_visible_output(
                res.model_dump(mode="json", exclude_none=True)
            )
            lease.settle(success=has_visible)
        else:
            lease.settle(True)
        return res
    except Exception as exc:
        lease.settle(False)
        if not lease.policy.is_anonymous:
            code, msg, _ = classify_gemini_error_payload(exc)
            empty = is_empty_output_error(exc)
            diagnostics.record_failure_slot(
                failure_kind="empty_or_blocked" if empty else "http_error",
                caller=lease.policy.caller,
                protocol="gemini",
                path=request.url.path,
                requested_model=model_path,
                resolved_model=model_path,
                stream=False,
                duration_ms=(time.monotonic() - started_mono) * 1000.0,
                http_status=502 if empty else code,
                error_code=str(code),
                error_message=msg,
                request_payload=req.model_dump(mode="json", exclude_none=True),
            )
        raise
    except BaseException:
        lease.settle(False)
        raise


@router.post("/v1beta/{model_path:path}:streamGenerateContent")
@router.post("/v1/{model_path:path}:streamGenerateContent")
async def stream_generate_content(
    request: Request,
    model_path: str,
    req: GeminiGenerateContentRequest,
    client: AIStudioClient = Depends(_generation_client),
):
    logger.debug("收到 streamGenerateContent 请求: model=%s", model_path)
    lease = enforcer.acquire_token_lease(request, model_path)
    try:
        expanded_req, _ = _expand_cached_request(req)
        res = await handle_gemini_generate_content(
            model_path, expanded_req, client, stream=True
        )
        if isinstance(res, RequestStreamingResponse):
            orig_iter = cast(AsyncGenerator[str | bytes, None], res.body_iterator)
            return RequestStreamingResponse(
                enforcer.wrap_gemini_sse_with_lease(orig_iter, lease),
                media_type=res.media_type or "text/event-stream",
                generation_task=res._generation_task,
                lease=lease,
            )
        if isinstance(res, StreamingResponse):
            orig_iter = cast(AsyncGenerator[str | bytes, None], res.body_iterator)
            return RequestStreamingResponse(
                enforcer.wrap_gemini_sse_with_lease(orig_iter, lease),
                media_type=res.media_type or "text/event-stream",
                status_code=res.status_code,
                headers=dict(res.headers),
                lease=lease,
            )
        if isinstance(res, Response) and res.status_code >= 400:
            lease.settle(False)
            return res
        lease.settle(True)
        return res
    except BaseException:
        lease.settle(False)
        raise


@router.post(
    "/v1beta/{model_path:path}:countTokens",
    response_model_exclude_none=True,
    response_model=GeminiCountTokensResponse,
)
@router.post(
    "/v1/{model_path:path}:countTokens",
    response_model_exclude_none=True,
    response_model=GeminiCountTokensResponse,
)
async def count_tokens(
    request: Request,
    model_path: str,
    req: GeminiCountTokensRequest,
):
    enforcer.check_model_allowed(request, model_path)
    _require_native_model(model_path)
    client = await _resolve_client_with_overrides(request, generation=False)
    logger.debug("收到 countTokens 请求: model=%s", model_path)
    cached_tokens: int | None = None
    if req.cachedContent:
        base_req = GeminiGenerateContentRequest(
            contents=req.contents or [],
            systemInstruction=req.systemInstruction,
            tools=req.tools,
            cachedContent=req.cachedContent,
        )
        expanded, cached_tokens = _expand_cached_request(base_req)
        req = GeminiCountTokensRequest(generateContentRequest=expanded)
    elif (
        req.generateContentRequest is not None
        and req.generateContentRequest.cachedContent
    ):
        expanded, cached_tokens = _expand_cached_request(req.generateContentRequest)
        req = GeminiCountTokensRequest(generateContentRequest=expanded)
    res = await handle_gemini_count_tokens(model_path, req, client)
    if cached_tokens is not None and res.cachedContentTokenCount is None:
        res.cachedContentTokenCount = cached_tokens
    return res


@router.post(
    "/v1beta/decisions",
    response_model_exclude_none=True,
    response_model=GeminiCreateDecisionResponse,
)
@router.post(
    "/v1/decisions",
    response_model_exclude_none=True,
    response_model=GeminiCreateDecisionResponse,
)
async def create_decision(
    request: Request,
    req: GeminiCreateDecisionRequest,
):
    _require_native_model(req.model)
    lease = enforcer.acquire_token_lease(request, req.model)
    try:
        client = await _resolve_client_with_overrides(request, generation=False)
        logger.debug("收到 decisions 请求: model=%s", req.model)
        res = await handle_gemini_decisions(req, client)
        lease.settle(True)
        return res
    except BaseException:
        lease.settle(False)
        raise


# ─── Interactions API (/v1beta/interactions & /v1/interactions) ───


@router.post("/v1beta/interactions")
@router.post("/v1/interactions")
async def create_interaction(
    request: Request,
    body: dict[str, object],
):
    raw_model = str(
        body.get("model") or body.get("agent") or "gemini-3.7-flash"
    ).strip()
    _require_native_model(raw_model)
    lease = enforcer.acquire_token_lease(request, raw_model)
    try:
        client = await _resolve_client_with_overrides(request, generation=False)
        result = await run_create_interaction(body, client)
    except ValueError as exc:
        lease.settle(False)
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    except LookupError as exc:
        lease.settle(False)
        raise HTTPException(
            404, detail={"message": str(exc), "type": "not_found"}
        ) from exc
    except BaseException:
        lease.settle(False)
        raise

    if isinstance(result, AsyncGenerator):

        async def _iter_interaction() -> AsyncGenerator[str | bytes, None]:
            guard = enforcer.LeaseGuard(lease)
            saw_output = False
            saw_error = False
            completed_cleanly = False
            try:
                async for item in result:
                    text = (
                        item.decode("utf-8", errors="replace")
                        if isinstance(item, bytes)
                        else item
                    )
                    for line in text.splitlines():
                        if not line.startswith("data:"):
                            continue
                        raw_json = line[5:].strip()
                        if not raw_json:
                            continue
                        try:
                            parsed = json.loads(raw_json)
                        except ValueError:
                            saw_error = True
                            continue
                        if not isinstance(parsed, dict):
                            continue
                        ev_type = str(parsed.get("event_type") or "")
                        if ev_type == "error" or "error" in parsed:
                            saw_error = True
                        elif ev_type in (
                            "content.delta",
                            "output.delta",
                            "tool.delta",
                        ) and _interaction_delta_has_visible_output(
                            parsed.get("delta")
                        ):
                            saw_output = True
                    yield item
                completed_cleanly = not saw_error
            finally:
                try:
                    with CancelScope(shield=True):
                        await result.aclose()
                finally:
                    lease.settle(success=bool(saw_output and completed_cleanly))
                del guard

        return RequestStreamingResponse(
            _iter_interaction(),
            media_type="text/event-stream",
            lease=lease,
        )
    lease.settle(success=_interaction_result_has_visible_output(result))
    return result


@router.get("/v1beta/interactions/{interaction_id}")
@router.get("/v1/interactions/{interaction_id}")
async def get_interaction(interaction_id: str):
    rec = interaction_store.get(interaction_id)
    if rec is None:
        raise HTTPException(
            404, detail={"message": f"Interaction '{interaction_id}' not found"}
        )
    return rec.to_dict()


@router.post("/v1beta/interactions/{interaction_id}/cancel")
@router.post("/v1/interactions/{interaction_id}/cancel")
async def cancel_interaction(interaction_id: str):
    rec = interaction_store.get(interaction_id)
    if rec is None:
        raise HTTPException(
            404, detail={"message": f"Interaction '{interaction_id}' not found"}
        )
    if rec.status == "in_progress":
        rec.status = "cancelled"
    return rec.to_dict()


@router.delete("/v1beta/interactions/{interaction_id}")
@router.delete("/v1/interactions/{interaction_id}")
async def delete_interaction(interaction_id: str):
    if not interaction_store.delete(interaction_id):
        raise HTTPException(
            404, detail={"message": f"Interaction '{interaction_id}' not found"}
        )
    return {}


# ─── CachedContents API (/v1beta/cachedContents & /v1/cachedContents) ───


@router.post("/v1beta/cachedContents")
@router.post("/v1/cachedContents")
async def create_cached_content(
    request: Request,
    body: dict[str, object],
):
    model = str(body.get("model") or "").strip()
    if not model:
        raise HTTPException(
            400, detail={"message": "model is required", "type": "bad_request"}
        )
    enforcer.check_model_allowed(request, model)
    _require_native_model(model)
    client = await _resolve_client_with_overrides(request, generation=False)
    raw_contents = body.get("contents")
    contents_list: list[dict[str, object]] = (
        [c for c in raw_contents if isinstance(c, dict)]
        if isinstance(raw_contents, list)
        else []
    )
    sys_inst = body.get("systemInstruction") or body.get("system_instruction")
    sys_dict = sys_inst if isinstance(sys_inst, dict) else None
    raw_tools = body.get("tools")
    tools_list = (
        [t for t in raw_tools if isinstance(t, dict)]
        if isinstance(raw_tools, list)
        else None
    )
    tool_cfg = body.get("toolConfig") or body.get("tool_config")
    tool_cfg_dict = tool_cfg if isinstance(tool_cfg, dict) else None
    display_name = str(body.get("displayName") or body.get("display_name") or "")
    ttl = str(body.get("ttl")) if body.get("ttl") is not None else None
    expire_time = (
        str(body.get("expireTime") or body.get("expire_time"))
        if (body.get("expireTime") or body.get("expire_time")) is not None
        else None
    )
    token_count = 0
    try:
        if contents_list:
            count_req = GeminiCountTokensRequest.model_validate(
                {
                    "contents": contents_list,
                    "systemInstruction": sys_dict,
                    "tools": tools_list,
                }
            )
            counted = await handle_gemini_count_tokens(model, count_req, client)
            token_count = counted.totalTokens
    except Exception:
        pass
    try:
        entry = cached_content_store.create(
            model=model,
            contents=contents_list,
            system_instruction=sys_dict,
            tools=tools_list,
            tool_config=tool_cfg_dict,
            display_name=display_name,
            ttl=ttl,
            expire_time=expire_time,
            token_count=token_count,
        )
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    return entry.to_metadata()


@router.get("/v1beta/cachedContents")
@router.get("/v1/cachedContents")
async def list_cached_contents():
    return {
        "cachedContents": [e.to_metadata() for e in cached_content_store.list_all()]
    }


@router.get("/v1beta/cachedContents/{cache_id:path}")
@router.get("/v1/cachedContents/{cache_id:path}")
async def get_cached_content(cache_id: str):
    entry = cached_content_store.get(cache_id)
    if entry is None:
        raise HTTPException(
            404, detail={"message": f"CachedContent '{cache_id}' not found"}
        )
    return entry.to_metadata()


@router.patch("/v1beta/cachedContents/{cache_id:path}")
@router.patch("/v1/cachedContents/{cache_id:path}")
async def update_cached_content(cache_id: str, body: dict[str, object]):
    ttl = str(body.get("ttl")) if body.get("ttl") is not None else None
    expire_time = (
        str(body.get("expireTime") or body.get("expire_time"))
        if (body.get("expireTime") or body.get("expire_time")) is not None
        else None
    )
    try:
        entry = cached_content_store.update(cache_id, ttl=ttl, expire_time=expire_time)
    except ValueError as exc:
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    if entry is None:
        raise HTTPException(
            404, detail={"message": f"CachedContent '{cache_id}' not found"}
        )
    return entry.to_metadata()


@router.delete("/v1beta/cachedContents/{cache_id:path}")
@router.delete("/v1/cachedContents/{cache_id:path}")
async def delete_cached_content(cache_id: str):
    if not cached_content_store.delete(cache_id):
        raise HTTPException(
            404, detail={"message": f"CachedContent '{cache_id}' not found"}
        )
    return {}


# ─── Imagen :predict & Omni :predictLongRunning + /operations ───


@router.post("/v1beta/{model_path:path}:predict")
@router.post("/v1/{model_path:path}:predict")
async def predict_imagen(
    request: Request,
    model_path: str,
    body: dict[str, object],
):
    _require_native_model(model_path)
    lease = enforcer.acquire_token_lease(request, model_path)
    try:
        client = await _resolve_client_with_overrides(request, generation=False)
        res = await handle_gemini_predict(model_path, body, client)
        lease.settle(success=_has_valid_image_predictions(res))
        return res
    except ValueError as exc:
        lease.settle(False)
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    except RequestError as exc:
        lease.settle(False)
        raise HTTPException(exc.status or 502, detail={"message": str(exc)}) from exc
    except BaseException:
        lease.settle(False)
        raise


@router.post("/v1beta/{model_path:path}:predictLongRunning")
@router.post("/v1/{model_path:path}:predictLongRunning")
async def predict_long_running(
    model_path: str,
    body: dict[str, object],
    request: Request,
):
    _require_native_model(model_path)
    lease = enforcer.acquire_token_lease(request, model_path)
    try:
        client = await _resolve_client_with_overrides(request, generation=False)
        return await handle_gemini_predict_long_running(
            model_path,
            body,
            client,
            base_url=str(request.base_url),
            lease=lease,
        )
    except ValueError as exc:
        lease.settle(False)
        raise HTTPException(
            400, detail={"message": str(exc), "type": "bad_request"}
        ) from exc
    except BaseException:
        lease.settle(False)
        raise


@router.get("/v1beta/operations/{operation_id}/content")
@router.get("/v1/operations/{operation_id}/content")
async def download_operation_content(operation_id: str):
    op = operation_store.get(operation_id)
    if op is None or not op.done or not op.media_bytes:
        raise HTTPException(
            404, detail={"message": f"Operation '{operation_id}' media not ready"}
        )
    return Response(content=op.media_bytes, media_type=op.mime_type)


@router.get("/v1beta/operations/{operation_id:path}")
@router.get("/v1/operations/{operation_id:path}")
async def get_operation(operation_id: str, request: Request):
    op = operation_store.get(operation_id)
    if op is None:
        raise HTTPException(
            404, detail={"message": f"Operation '{operation_id}' not found"}
        )
    return op.to_dict(base_url=str(request.base_url))
