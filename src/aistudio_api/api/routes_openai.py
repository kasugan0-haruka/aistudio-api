"""OpenAI model catalog and Chat Completions transport."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from aistudio_api.api.dependencies import (
    get_client,
    get_generation_client,
    get_runtime_state,
)
from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.routes_models import _to_gemini_model
from aistudio_api.api.sse import (
    RequestStreamingResponse,
    close_generation_task,
    format_sse_json,
)
from aistudio_api.api.state import RuntimeState
from aistudio_api.application.api_service_gemini import (
    _build_gemini_streaming_response,
    _do_generate_content,
)
from aistudio_api.application.error_classifier import (
    EMPTY_OUTPUT_TYPE,
    classify_gemini_error_payload,
    is_empty_output_error,
)
from aistudio_api.application.model_catalog import ModelCatalog
from aistudio_api.application.openai_compat import (
    ChatCompletion,
    extract_custom_error_meta,
    gemini_response_to_openai,
    openai_error,
    openai_request_to_gemini,
    parse_error_http_status,
    resolve_model_id,
)
from aistudio_api.distribution import (
    call_journal,
    diagnostics,
    enforcer,
    external_channel,
    ge_channel,
)
from aistudio_api.distribution.enforcer import TokenLease
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

router = APIRouter()
JSON_KEEPALIVE_INTERVAL = 10.0


def is_openai_route(request: Request) -> bool:
    path = request.url.path
    return path in (
        "/v1/chat/completions",
        "/chat/completions",
        "/models",
        "/v1/models",
    ) or (request.method == "GET" and path.startswith("/v1/models/"))


def _model(item: Mapping[str, Any]) -> dict[str, Any]:
    model = _to_gemini_model(item)
    return {
        "id": model.name.removeprefix("models/"),
        "object": "model",
        "owned_by": "google-aistudio",
        "created": 0,
        "context_length": model.inputTokenLimit,
        "max_output_tokens": model.outputTokenLimit,
    }


async def _resolve_pg_generation_client(request: Request) -> AIStudioClient:
    overrides = getattr(request.app, "dependency_overrides", {})
    if get_generation_client in overrides:
        res = overrides[get_generation_client]()
        return await res if inspect.isawaitable(res) else res
    if get_client in overrides:
        raw_cli = overrides[get_client]()
        cli = await raw_cli if inspect.isawaitable(raw_cli) else raw_cli
        return await get_generation_client(cli)
    return await get_generation_client(get_client())


@router.get("/models", include_in_schema=False)
@router.get("/v1/models")
async def list_models(
    request: Request, state: RuntimeState = Depends(get_runtime_state)
):
    discovered = await model_discovery.get_models(
        session=state.client.session if state.client else None
    )
    rows = [dict(r) for r in ModelCatalog(discovered)]
    filtered_pg_rows = enforcer.filter_model_items(request, rows)
    ge_items = enforcer.filter_model_items(request, await ge_channel.list_models())
    external_items = enforcer.filter_model_items(
        request, external_channel.list_models()
    )
    result: dict[str, Any] = {
        "object": "list",
        "data": [
            *[_model(row) for row in filtered_pg_rows],
            *ge_items,
            *external_items,
        ],
    }
    if request.url.path == "/models":
        result["models"] = [_to_gemini_model(row) for row in filtered_pg_rows]
    return result


@router.get("/v1/models/{model_id:path}")
async def get_model(
    model_id: str,
    request: Request,
    state: RuntimeState = Depends(get_runtime_state),
):
    if external_channel.is_external_model(model_id):
        target = enforcer.base_model_id(model_id)
        for item in enforcer.filter_model_items(
            request, external_channel.list_models()
        ):
            if item["id"] == target:
                return item
        raise HTTPException(404, "Model not found")
    if ge_channel.is_ge_model(model_id):
        ge_items = await ge_channel.list_models()
        bare_req = ge_channel.strip_ge_model(model_id)
        matched = next(
            (
                item
                for item in ge_items
                if ge_channel.strip_ge_model(str(item.get("id") or "")) == bare_req
            ),
            None,
        )
        if matched is None:
            raise HTTPException(404, "Model not found")
        enforcer.check_model_allowed(request, model_id)
        return matched

    rows = await model_discovery.get_models(
        session=state.client.session if state.client else None
    )
    row = ModelCatalog(rows).lookup(model_id)
    if not row:
        raise HTTPException(404, "Model not found")
    enforcer.check_model_allowed(request, model_id)
    return _model(row)


def _error(exc: Exception) -> JSONResponse:
    code, msg, _ = classify_gemini_error_payload(exc)
    custom_type, custom_code = extract_custom_error_meta(exc)
    return JSONResponse(
        openai_error(
            code,
            msg,
            empty_output=is_empty_output_error(exc),
            error_type=custom_type,
            error_code=custom_code,
        ),
        status_code=code,
        headers=getattr(exc, "headers", None),
    )


def _openai_chunk_has_visible(chunk: dict[str, Any]) -> bool:
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return False
    for ch in choices:
        if not isinstance(ch, dict):
            continue
        msg = ch.get("delta") or ch.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if (
            (isinstance(content, str) and content != "")
            or msg.get("tool_calls")
            or msg.get("function_call")
            or msg.get("audio")
        ):
            return True
    return False


def _openai_chunk_has_finish_reason(chunk: dict[str, Any]) -> bool:
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return False
    for ch in choices:
        if isinstance(ch, dict):
            fr = ch.get("finish_reason")
            if isinstance(fr, str) and fr.strip():
                return True
    return False


def _record_openai_failure(
    *,
    exc: Exception | None,
    error_event: dict[str, Any] | None,
    lease: TokenLease | None,
    path: str,
    model: str,
    stream: bool,
    started_mono: float,
    payload: dict[str, Any],
) -> None:
    if lease is None or lease.policy.is_anonymous:
        return
    dur_ms = (time.monotonic() - started_mono) * 1000.0
    if exc is not None:
        code, msg, _ = classify_gemini_error_payload(exc)
        _, custom_code = extract_custom_error_meta(exc)
        if custom_code in (
            "model_not_allowed",
            "token_quota_exhausted",
            "token_rate_limited",
            "calls_temporarily_paused",
        ):
            return
        empty = is_empty_output_error(exc)
        kind = (
            "empty_or_blocked"
            if empty
            else ("stream_error" if stream else "http_error")
        )
        diagnostics.record_failure_slot(
            failure_kind=kind,
            caller=lease.policy.caller,
            protocol="openai",
            path=path,
            requested_model=str(payload.get("model") or model),
            resolved_model=model,
            stream=stream,
            duration_ms=dur_ms,
            http_status=502 if empty else code,
            error_code=str(custom_code or code),
            error_message=msg,
            request_payload=payload,
        )
    elif error_event is not None:
        err_obj = error_event.get("error")
        err_dict = err_obj if isinstance(err_obj, dict) else {}
        empty = err_dict.get("type") == EMPTY_OUTPUT_TYPE
        code_val = parse_error_http_status(err_dict, default=502 if empty else 500)
        raw_code = err_dict.get("code")
        err_code_label = (
            raw_code.strip()
            if isinstance(raw_code, str)
            and raw_code.strip()
            and not raw_code.strip().isdigit()
            else str(err_dict.get("type") or code_val)
        )
        msg_val = str(err_dict.get("message") or "stream error")
        diagnostics.record_failure_slot(
            failure_kind="empty_or_blocked" if empty else "stream_error",
            caller=lease.policy.caller,
            protocol="openai",
            path=path,
            requested_model=str(payload.get("model") or model),
            resolved_model=model,
            stream=stream,
            duration_ms=dur_ms,
            http_status=code_val,
            error_code=err_code_label,
            error_message=msg_val,
            request_payload=payload,
        )


async def _stream(
    source: AsyncGenerator[str, None],
    model: str,
    include_usage: bool,
    *,
    lease: TokenLease | None = None,
    request_path: str = "/v1/chat/completions",
    raw_payload: dict[str, Any] | None = None,
    started_mono: float = 0.0,
) -> AsyncGenerator[str, None]:
    guard = enforcer.LeaseGuard(lease) if lease is not None else None
    converter = ChatCompletion(model, stream=True, include_usage=include_usage)
    saw_visible = False
    saw_terminal = False
    saw_error = False
    completed_cleanly = False
    # Both Gemini streaming modes already emit keepalives.
    try:
        async with aclosing(source) as frames:
            try:
                async for frame in frames:
                    if frame.startswith(":"):
                        yield frame
                        continue
                    event = json.loads(frame.removeprefix("data: "))
                    for chunk in converter.convert(event):
                        if "error" in chunk:
                            saw_error = True
                            _record_openai_failure(
                                exc=None,
                                error_event=chunk,
                                lease=lease,
                                path=request_path,
                                model=model,
                                stream=True,
                                started_mono=started_mono or time.monotonic(),
                                payload=raw_payload or {},
                            )
                        else:
                            if _openai_chunk_has_visible(chunk):
                                saw_visible = True
                            if _openai_chunk_has_finish_reason(chunk):
                                saw_terminal = True
                        yield "data: " + format_sse_json(chunk) + "\n\n"
                    err_meta = event.get("error")
                    if (
                        isinstance(err_meta, dict)
                        and err_meta.get("type") == EMPTY_OUTPUT_TYPE
                    ):
                        return
            except Exception as exc:
                saw_error = True
                _record_openai_failure(
                    exc=exc,
                    error_event=None,
                    lease=lease,
                    path=request_path,
                    model=model,
                    stream=True,
                    started_mono=started_mono or time.monotonic(),
                    payload=raw_payload or {},
                )
                code, msg, _ = classify_gemini_error_payload(exc)
                yield "data: " + format_sse_json(openai_error(code, msg)) + "\n\n"
        yield "data: [DONE]\n\n"
        completed_cleanly = not saw_error and saw_terminal
    finally:
        if lease is not None:
            lease.settle(success=bool(saw_visible and completed_cleanly))
        del guard


async def _keepalive(
    task: asyncio.Task[GeminiGenerateContentResponse],
    model: str,
    *,
    lease: TokenLease | None = None,
    request_path: str = "/v1/chat/completions",
    raw_payload: dict[str, Any] | None = None,
    started_mono: float = 0.0,
) -> AsyncGenerator[bytes, None]:
    guard = enforcer.LeaseGuard(lease) if lease is not None else None
    saw_visible = False
    completed_cleanly = False
    try:
        yield b"\n"
        while not task.done():
            await asyncio.wait([task], timeout=JSON_KEEPALIVE_INTERVAL)
            if not task.done():
                yield b"\n"
        converted = gemini_response_to_openai(task.result(), requested_model=model)
        saw_visible = _openai_chunk_has_visible(converted)
        yield format_sse_json(converted).encode()
        completed_cleanly = True
    except Exception as exc:
        _record_openai_failure(
            exc=exc,
            error_event=None,
            lease=lease,
            path=request_path,
            model=model,
            stream=False,
            started_mono=started_mono or time.monotonic(),
            payload=raw_payload or {},
        )
        yield bytes(_error(exc).body)
    finally:
        if lease is not None:
            lease.settle(success=bool(saw_visible and completed_cleanly))
        del guard
        await close_generation_task(task)


async def _disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


@router.post("/chat/completions", include_in_schema=False)
@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    payload: dict[str, Any],
) -> Response:
    lease: TokenLease | None = None
    started_mono = time.monotonic()
    resolved_model_name = ""
    try:
        raw_model = payload.get("model")
        raw_model_str = raw_model.strip() if isinstance(raw_model, str) else ""
        call_journal.bind(request, raw_model_str, payload, bool(payload.get("stream")))
        if not raw_model_str:
            resolve_model_id(None)

        lease = enforcer.acquire_token_lease(request, raw_model_str)

        if external_channel.is_external_model(raw_model_str):
            return external_channel.forward_chat_completion(request, payload, lease)
        if ge_channel.is_ge_model(raw_model_str):
            return ge_channel.forward_chat_completion(request, payload, lease)

        model = resolve_model_id(raw_model_str)
        resolved_model_name = model
        req = openai_request_to_gemini(payload, model)
        client = await _resolve_pg_generation_client(request)

        if payload.get("stream"):
            opts = payload.get("stream_options")
            usage = (
                not isinstance(opts, dict)
                or opts.get("include_usage", True) is not False
            )
            upstream = _build_gemini_streaming_response(
                client=client, req=req, model_path=model, preserve_finish_reason=True
            )
            source = cast(AsyncGenerator[str, None], upstream.body_iterator)
            return RequestStreamingResponse(
                _stream(
                    source,
                    model,
                    usage,
                    lease=lease,
                    request_path=request.url.path,
                    raw_payload=payload,
                    started_mono=started_mono,
                ),
                media_type="text/event-stream",
                lease=lease,
            )

        task = asyncio.create_task(
            _do_generate_content(model, req, client, preserve_finish_reason=True)
        )
        watcher = asyncio.create_task(_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                [task, watcher],
                timeout=JSON_KEEPALIVE_INTERVAL,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watcher in done:
                lease.settle(False)
                await close_generation_task(task)
                return Response(status_code=499)
            if task in done:
                result_payload = gemini_response_to_openai(
                    task.result(), requested_model=model
                )
                lease.settle(success=_openai_chunk_has_visible(result_payload))
                return JSONResponse(result_payload)
            return RequestStreamingResponse(
                _keepalive(
                    task,
                    model,
                    lease=lease,
                    request_path=request.url.path,
                    raw_payload=payload,
                    started_mono=started_mono,
                ),
                media_type="application/json",
                generation_task=task,
                lease=lease,
            )
        except BaseException:
            lease.settle(False)
            await close_generation_task(task)
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
    except Exception as exc:
        if lease is not None:
            lease.settle(False)
            _record_openai_failure(
                exc=exc,
                error_event=None,
                lease=lease,
                path=request.url.path,
                model=resolved_model_name or str(payload.get("model") or ""),
                stream=bool(payload.get("stream")),
                started_mono=started_mono,
                payload=payload,
            )
        return _error(exc)
    except BaseException:
        if lease is not None:
            lease.settle(False)
        raise
