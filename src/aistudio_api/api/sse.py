"""Gemini SSE event formatting, keepalive wrapper, and ASGI streaming response."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Mapping
from typing import TYPE_CHECKING, Literal, TypeVar

from anyio import CancelScope
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.types import Receive, Scope, Send

from aistudio_api.api.responses import to_gemini_parts, to_gemini_usage_metadata
from aistudio_api.application.error_classifier import (
    EMPTY_OUTPUT_TYPE,
    classify_gemini_error_payload,
    is_empty_output_error,
)
from aistudio_api.domain.models import CandidatePart, GeneratedImage

if TYPE_CHECKING:
    from aistudio_api.api.response_models import GeminiGenerateContentResponse
    from aistudio_api.distribution.enforcer import TokenLease

SSE_KEEPALIVE_INTERVAL = 15.0


def format_sse_json(payload: object) -> str:
    """Keep JSON on one physical line, including for Unicode splitlines clients."""
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace("\u0085", "\\u0085")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


async def close_generation_task(
    task: asyncio.Task[GeminiGenerateContentResponse],
) -> None:
    """Cancel and await a background generation task safely on response teardown."""
    with CancelScope(shield=True):
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RequestStreamingResponse(StreamingResponse):
    """在真实 ASGI 生命周期结束时关闭迭代器、释放并发租约并清理非流式生成任务。"""

    def __init__(
        self,
        content: AsyncGenerator[str | bytes, None],
        *,
        media_type: str,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        generation_task: asyncio.Task[GeminiGenerateContentResponse] | None = None,
        lease: TokenLease | None = None,
        background: BackgroundTask | None = None,
    ) -> None:
        merged_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        if headers:
            merged_headers.update(headers)
        effective_bg = background
        if effective_bg is None and lease is not None:
            effective_bg = BackgroundTask(lease.release)
        super().__init__(
            content,
            status_code=status_code,
            media_type=media_type,
            headers=merged_headers,
            background=effective_bg,
        )
        self._iterator = content
        self._generation_task = generation_task
        self._lease = lease

    async def stream_response(self, send: Send) -> None:
        # Starlette normally sends 200 before it even requests the first event.
        # Prefetch inside the disconnect-aware ASGI lifecycle, including heartbeats.
        if self.media_type == "text/event-stream":
            first = await anext(self._iterator, None)
            if isinstance(first, str) and first.startswith('data: {"error":'):
                payload = json.loads(first.removeprefix("data: "))
                if payload["error"].get("type") == EMPTY_OUTPUT_TYPE:
                    response = JSONResponse(payload, status_code=502)
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 502,
                            "headers": response.raw_headers,
                        }
                    )
                    await send({"type": "http.response.body", "body": response.body})
                    return

            async def frames() -> AsyncGenerator[str | bytes, None]:
                if first is not None:
                    yield first
                async for chunk in self._iterator:
                    yield chunk

            self.body_iterator = frames()
        await super().stream_response(send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self._iterator.aclose()
                finally:
                    try:
                        if self._generation_task is not None:
                            await close_generation_task(self._generation_task)
                    finally:
                        if self._lease is not None:
                            self._lease.release()


def format_sse_event(
    event_type: str,
    text: object,
    *,
    model_version: str | None = None,
    response_id: str | None = None,
    thought_signature: str | None = None,
    function_name_map: dict[str, str] | None = None,
) -> str | None:
    if not text:
        return None

    candidate_parts: list[CandidatePart] = []
    if event_type == "grounding_metadata":
        payload = {"candidates": [{"index": 0, "groundingMetadata": text}]}
        if model_version:
            payload["modelVersion"] = model_version
        if response_id:
            payload["responseId"] = response_id
        return "data: " + format_sse_json(payload) + "\n\n"
    if event_type == "body":
        candidate_parts.append(
            CandidatePart(
                kind="text",
                text=str(text),
                has_text=True,
                thought_signature=thought_signature or "",
            )
        )
    elif event_type == "thinking":
        candidate_parts.append(
            CandidatePart(
                kind="thinking",
                text=str(text),
                has_text=True,
                thought=True,
                thought_signature=thought_signature or "",
            )
        )
    elif event_type == "tool_calls":
        fc_list = text if isinstance(text, list) else []
        for fc in fc_list:
            if isinstance(fc, dict):
                candidate_parts.append(CandidatePart(kind="function_call", payload=fc))
    elif event_type == "images":
        img_list = text if isinstance(text, list) else []
        for img in img_list:
            if isinstance(img, GeneratedImage):
                candidate_parts.append(CandidatePart(kind="image", image=img))
    elif event_type == "reasoning_images":
        r_img_list = text if isinstance(text, list) else []
        for img in r_img_list:
            if isinstance(img, GeneratedImage):
                candidate_parts.append(
                    CandidatePart(kind="reasoning_image", thought=True, image=img)
                )
    elif event_type == "candidate_part" and isinstance(text, CandidatePart):
        candidate_parts.append(text)
    elif event_type == "thought_signature":
        sig_thought = bool(getattr(text, "thought", False))
        sig_empty_text = bool(getattr(text, "empty_text_carrier", False))
        candidate_parts.append(
            CandidatePart(
                kind="standalone_signature",
                has_text=sig_empty_text,
                thought=sig_thought,
                thought_signature=str(text),
            )
        )
    else:
        return None

    parts = [
        part.model_dump(mode="json", exclude_none=True)
        for part in to_gemini_parts(
            candidate_parts,
            allow_empty_fallback=False,
            function_name_map=function_name_map,
        )
    ]
    if not parts:
        return None
    if thought_signature and event_type in (
        "tool_calls",
        "images",
        "reasoning_images",
        "candidate_part",
    ):
        existing_signature = parts[0].get("thoughtSignature")
        if not existing_signature:
            parts[0]["thoughtSignature"] = thought_signature
        elif existing_signature != thought_signature:
            parts.insert(0, {"thoughtSignature": thought_signature})
    payload: dict[str, object] = {
        "candidates": [{"content": {"role": "model", "parts": parts}, "index": 0}]
    }
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + format_sse_json(payload) + "\n\n"


def format_sse_usage(
    final_usage: dict[str, object] | None,
    *,
    finish_reason: str = "STOP",
    prompt_feedback: dict[str, object] | None = None,
    model_version: str | None = None,
    response_id: str | None = None,
) -> str:
    """Format final completion usage metadata into SSE chunk string."""
    effective_usage = final_usage or {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    usage_dict = to_gemini_usage_metadata(effective_usage).model_dump(
        mode="json", exclude_none=True
    )
    payload: dict[str, object] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": []},
                "finishReason": finish_reason,
                "index": 0,
            }
        ],
        "usageMetadata": usage_dict,
    }
    if prompt_feedback:
        payload["promptFeedback"] = prompt_feedback
    if model_version:
        payload["modelVersion"] = model_version
    if response_id:
        payload["responseId"] = response_id
    return "data: " + format_sse_json(payload) + "\n\n"


def format_sse_error(exc: Exception) -> str:
    """Format exception into standard Gemini SSE error chunk."""
    code, msg, status_str = classify_gemini_error_payload(exc)
    error: dict[str, object] = {"code": code, "message": msg, "status": status_str}
    if is_empty_output_error(exc):
        error["type"] = EMPTY_OUTPUT_TYPE
    return "data: " + format_sse_json({"error": error}) + "\n\n"


_Event = TypeVar("_Event")


async def iter_events_with_keepalive(
    events: AsyncGenerator[_Event, None],
    *,
    interval: float = SSE_KEEPALIVE_INTERVAL,
) -> AsyncGenerator[_Event | tuple[Literal["_keepalive"], None], None]:
    """Yield keepalive ticks, keeping exactly one upstream read in flight."""

    async def read() -> _Event:
        return await anext(events)

    next_task: asyncio.Task[_Event] | None = None
    try:
        while True:
            if next_task is None:
                next_task = asyncio.create_task(read())
            done, _ = await asyncio.wait([next_task], timeout=interval)
            if not done:
                yield ("_keepalive", None)
                continue
            try:
                item = next_task.result()
            except StopAsyncIteration:
                break
            next_task = None
            yield item
    finally:
        with CancelScope(shield=True):
            if next_task is not None:
                next_task.cancel()
                await asyncio.gather(next_task, return_exceptions=True)
            if hasattr(events, "aclose"):
                await events.aclose()
