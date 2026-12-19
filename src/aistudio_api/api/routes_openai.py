"""OpenAI model catalog and Chat Completions transport."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from aistudio_api.api.dependencies import get_client, get_runtime_state
from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.routes_models import _to_gemini_model
from aistudio_api.api.sse import (
    SSE_KEEPALIVE_INTERVAL,
    RequestStreamingResponse,
    close_generation_task,
    format_sse_json,
)
from aistudio_api.api.state import RuntimeState
from aistudio_api.application.api_service_gemini import (
    _build_gemini_streaming_response,
    _do_generate_content,
)
from aistudio_api.application.error_classifier import classify_gemini_error_payload
from aistudio_api.application.openai_compat import (
    ChatCompletion,
    gemini_response_to_openai,
    openai_error,
    openai_request_to_gemini,
    resolve_model_id,
)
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


def _supports_chat(item: Mapping[str, Any]) -> bool:
    methods = item.get("supportedGenerationMethods")
    return not item.get("interactions_only") and (
        not methods or "generateContent" in methods
    )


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


@router.get("/models", include_in_schema=False)
@router.get("/v1/models")
async def list_models(
    request: Request, state: RuntimeState = Depends(get_runtime_state)
):
    rows = await model_discovery.get_models(
        session=state.client.session if state.client else None
    )
    result: dict[str, Any] = {
        "object": "list",
        "data": [_model(row) for row in rows if _supports_chat(row)],
    }
    if request.url.path == "/models":
        result["models"] = [_to_gemini_model(row) for row in rows]
    return result


@router.get("/v1/models/{model_id:path}")
async def get_model(model_id: str, state: RuntimeState = Depends(get_runtime_state)):
    row = await model_discovery.get_model_by_id(
        model_id, session=state.client.session if state.client else None
    )
    if not row or not _supports_chat(row):
        raise HTTPException(404, "Model not found")
    return _model(row)


def _error(exc: Exception) -> JSONResponse:
    code, msg, _ = classify_gemini_error_payload(exc)
    return JSONResponse(
        openai_error(code, msg), status_code=code, headers=getattr(exc, "headers", None)
    )


async def _stream(
    source: AsyncGenerator[str, None], model: str, include_usage: bool
) -> AsyncGenerator[str, None]:
    converter = ChatCompletion(model, stream=True, include_usage=include_usage)
    # The internal Gemini formatter yields one complete SSE frame at a time.
    async with aclosing(source):
        pending: asyncio.Task[str] | None = None
        try:
            while True:
                if pending is None:
                    pending = asyncio.create_task(anext(source))
                ready, _ = await asyncio.wait([pending], timeout=SSE_KEEPALIVE_INTERVAL)
                if not ready:
                    yield ": keepalive\n\n"
                    continue
                try:
                    frame = pending.result()
                except StopAsyncIteration:
                    break
                pending = None
                if frame.startswith(":"):
                    yield frame
                    continue
                event = json.loads(frame.removeprefix("data: "))
                for chunk in converter.convert(event):
                    yield "data: " + format_sse_json(chunk) + "\n\n"
        except Exception as exc:
            code, msg, _ = classify_gemini_error_payload(exc)
            yield "data: " + format_sse_json(openai_error(code, msg)) + "\n\n"
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
    yield "data: [DONE]\n\n"


async def _keepalive(
    task: asyncio.Task[GeminiGenerateContentResponse], model: str
) -> AsyncGenerator[bytes, None]:
    try:
        yield b"\n"
        while not task.done():
            await asyncio.wait([task], timeout=JSON_KEEPALIVE_INTERVAL)
            if not task.done():
                yield b"\n"
        yield format_sse_json(
            gemini_response_to_openai(task.result(), requested_model=model)
        ).encode()
    except Exception as exc:
        yield bytes(_error(exc).body)
    finally:
        await close_generation_task(task)


async def _disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


@router.post("/chat/completions", include_in_schema=False)
@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    payload: dict[str, Any],
    client: AIStudioClient = Depends(get_client),
) -> Response:
    try:
        model = resolve_model_id(payload.get("model"))
        req = openai_request_to_gemini(payload, model)
        if payload.get("stream"):
            opts = payload.get("stream_options")
            usage = (
                not isinstance(opts, dict)
                or opts.get("include_usage", True) is not False
            )
            upstream = _build_gemini_streaming_response(
                client=client, req=req, model_path=model
            )
            source = cast(AsyncGenerator[str, None], upstream.body_iterator)
            return RequestStreamingResponse(
                _stream(source, model, usage), media_type="text/event-stream"
            )

        task = asyncio.create_task(_do_generate_content(model, req, client))
        watcher = asyncio.create_task(_disconnect(request))
        try:
            done, _ = await asyncio.wait(
                [task, watcher],
                timeout=JSON_KEEPALIVE_INTERVAL,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watcher in done:
                await close_generation_task(task)
                return Response(status_code=499)
            if task in done:
                return JSONResponse(
                    gemini_response_to_openai(task.result(), requested_model=model)
                )
            return RequestStreamingResponse(
                _keepalive(task, model),
                media_type="application/json",
                generation_task=task,
            )
        except asyncio.CancelledError:
            await close_generation_task(task)
            raise
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
    except Exception as exc:
        return _error(exc)
