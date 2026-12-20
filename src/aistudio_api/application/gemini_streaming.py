"""Gemini streaming SSE response builder and thought-signature buffering."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterator
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.api.sse import (
    SSE_KEEPALIVE_INTERVAL,
    RequestStreamingResponse,
    close_generation_task,
    format_sse_error,
    format_sse_event,
    format_sse_json,
    format_sse_usage,
    iter_events_with_keepalive,
)
from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import (
    ensure_active_account,
    record_rotator_event,
    try_switch_account,
)
from aistudio_api.application.auth_retry import (
    AUTH_403_MAX_RETRIES,
    Auth403RetryManager,
)
from aistudio_api.application.chat_service import (
    NormalizedGeminiRequest,
    normalize_gemini_request,
)
from aistudio_api.application.error_classifier import (
    BLOCKED_REASONS,
    to_gemini_finish_reason,
    visible_finish_reason,
)
from aistudio_api.application.retry_context import (
    RecordEventFn,
    SwitchAccountFn,
    effective_max_retries,
    prepare_content_request,
    record_call_history,
    record_request_rotator_event,
    request_context_snapshot,
    track_inflight,
)
from aistudio_api.application.retry_executor import handle_attempt_exception
from aistudio_api.application.structured_antitrunc import (
    normalize_generation,
    unwrap_events,
)
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    AuthError,
    EmptyOutputError,
    SessionExpiredError,
    TransportError,
)
from aistudio_api.domain.models import (
    CandidatePart,
    GeneratedImage,
    ThoughtSignatureEvent,
    valid_function_call,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_parser import (
    is_terminal_wire_finish_reason,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("api.gemini")


class _ThoughtSignatureBuffer:
    """Stateful accumulator preserving standalone thought-signature affinity."""

    def __init__(self) -> None:
        self.value: ThoughtSignatureEvent | str | None = None

    def replace(
        self,
        raw_sig: object,
        *,
        model_version: str,
        response_id: str | None,
    ) -> str | None:
        flushed = self.flush(model_version=model_version, response_id=response_id)
        self.value = (
            raw_sig if isinstance(raw_sig, ThoughtSignatureEvent) else str(raw_sig)
        )
        return flushed

    def prepare_for_event(
        self,
        event_type: str,
        *,
        model_version: str,
        response_id: str | None,
    ) -> tuple[str | None, str | None]:
        """Return ``(pre_flush_chunk, attach_sig)`` for the next content event."""
        if not self.value:
            return None, None
        attach_sig = str(self.value)
        if isinstance(self.value, ThoughtSignatureEvent):
            is_thinking_target = event_type in ("thinking", "reasoning_images")
            incompatible_affinity = self.value.thought != is_thinking_target or (
                self.value.empty_text_carrier
                and event_type in ("tool_calls", "candidate_part")
            )
            if incompatible_affinity or (
                self.value.standalone and event_type == "body"
            ):
                sig_chunk = self.flush(
                    model_version=model_version, response_id=response_id
                )
                return sig_chunk, None
        return None, attach_sig

    def consume(self) -> None:
        self.value = None

    def flush(
        self,
        *,
        model_version: str,
        response_id: str | None,
    ) -> str | None:
        if not self.value:
            return None
        pending = self.value
        self.value = None
        return format_sse_event(
            "thought_signature",
            pending,
            model_version=model_version,
            response_id=response_id,
        )


@dataclass
class _StreamAttemptState:
    has_yielded_data: bool = False
    has_visible_output: bool = False
    blocked_truncation: bool = False
    prompt_feedback: dict[str, object] | None = None
    final_usage: dict[str, object] | None = None
    final_finish_reason: str = ""
    latest_response_id: str | None = None
    saw_terminal_finish_reason: bool = False
    ttft_ms: float | None = None
    sig_buffer: _ThoughtSignatureBuffer = field(default_factory=_ThoughtSignatureBuffer)


async def _iter_single_stream_attempt(
    *,
    events: AsyncGenerator[tuple[str, object | None], None],
    normalized: NormalizedGeminiRequest,
    state: _StreamAttemptState,
    stream_start_time: float,
) -> AsyncGenerator[str, None]:
    if normalized.structured_content:
        events = unwrap_events(events)
    pending_carriers: list[str] = []
    async for event_type, text in events:
        if event_type == "_keepalive":
            yield ": keepalive\n\n"
            continue
        if event_type == "_blocked_truncation":
            state.blocked_truncation = True
            continue
        if event_type == "prompt_feedback" and isinstance(text, dict):
            state.prompt_feedback = text
            if text.get("blockReason") and not state.has_visible_output:
                raise EmptyOutputError(
                    f"Upstream returned no visible output (blockReason={text['blockReason']})"
                )
            continue
        if not normalized.include_thoughts and (
            event_type in ("thinking", "reasoning_images")
            or (isinstance(text, ThoughtSignatureEvent) and text.thought)
            or (isinstance(text, CandidatePart) and text.is_thought)
        ):
            continue
        if event_type == "usage":
            state.final_usage = text if isinstance(text, dict) else None
            continue
        if event_type == "finish_reason":
            if (
                state.final_finish_reason not in BLOCKED_REASONS
                and is_terminal_wire_finish_reason(text)
            ):
                state.saw_terminal_finish_reason = True
                state.final_finish_reason = to_gemini_finish_reason(str(text))
                if (
                    state.final_finish_reason in BLOCKED_REASONS
                    and not state.has_visible_output
                ):
                    raise EmptyOutputError(
                        f"Upstream returned no visible output (finishReason={state.final_finish_reason})"
                    )
            continue
        if event_type == "response_id":
            state.latest_response_id = str(text)
            continue
        if event_type == "thought_signature":
            if (
                not state.has_yielded_data
                and isinstance(text, ThoughtSignatureEvent)
                and text.empty_text_carrier
            ):
                carrier = format_sse_event(
                    event_type,
                    text,
                    model_version=normalized.model,
                    response_id=state.latest_response_id,
                )
                if carrier:
                    pending_carriers.append(carrier)
                continue
            flushed = state.sig_buffer.replace(
                text,
                model_version=normalized.model,
                response_id=state.latest_response_id,
            )
            if flushed:
                state.has_yielded_data = True
                yield flushed
            continue
        if event_type == "grounding_metadata":
            metadata = format_sse_event(
                event_type,
                text,
                model_version=normalized.model,
                response_id=state.latest_response_id,
            )
            if metadata:
                state.has_yielded_data = True
                yield metadata
            continue
        if event_type == "done":
            continue

        sig_chunk, attach_sig = state.sig_buffer.prepare_for_event(
            event_type,
            model_version=normalized.model,
            response_id=state.latest_response_id,
        )
        if sig_chunk:
            state.has_yielded_data = True
            yield sig_chunk
        chunk = format_sse_event(
            event_type,
            text,
            model_version=normalized.model,
            response_id=state.latest_response_id,
            thought_signature=attach_sig,
            function_name_map=normalized.function_name_map,
        )
        if chunk:
            state.sig_buffer.consume()
            if (
                event_type == "body"
                and not state.has_visible_output
                and not str(text).strip()
            ):
                pending_carriers.append(chunk)
                continue
            if (
                event_type == "body"
                or (
                    event_type == "tool_calls"
                    and isinstance(text, list)
                    and any(valid_function_call(call) for call in text)
                )
                or (
                    event_type == "images"
                    and isinstance(text, list)
                    and any(
                        isinstance(img, GeneratedImage) and img.data for img in text
                    )
                )
                or (
                    event_type == "candidate_part"
                    and isinstance(text, CandidatePart)
                    and text.visible
                )
            ):
                state.has_visible_output = True
            if not state.has_yielded_data:
                from aistudio_api.distribution import call_journal

                call_journal.first_token()
                state.ttft_ms = (time.perf_counter() - stream_start_time) * 1000
                logger.info(
                    "流式首包到达: model=%s, ttft=%.1fms",
                    normalized.model,
                    state.ttft_ms,
                )
            state.has_yielded_data = True
            for carrier in pending_carriers:
                yield carrier
            pending_carriers.clear()
            yield chunk

    trailing = state.sig_buffer.flush(
        model_version=normalized.model,
        response_id=state.latest_response_id,
    )
    if trailing:
        state.has_yielded_data = True
        yield trailing


def _record_stream_success(
    *,
    normalized: NormalizedGeminiRequest | None,
    model_path: str,
    request_ctx: SessionContext | None,
    started_at: float,
    state: _StreamAttemptState,
    stream_start_time: float,
    record_event: RecordEventFn,
) -> str:
    target_model = normalized.model if normalized else model_path
    record_request_rotator_event(
        "success",
        model=target_model,
        request_ctx=request_ctx,
        usage=state.final_usage,
        started_at=started_at,
        record_event=record_event,
    )
    elapsed_total_ms = (time.perf_counter() - stream_start_time) * 1000
    if normalized is not None:
        runtime_state.record(
            normalized.model,
            "success",
            usage=state.final_usage,
            finish_reason=str(
                (state.prompt_feedback or {}).get("blockReason")
                or state.final_finish_reason
            ),
        )
        record_call_history(
            endpoint="streamGenerateContent",
            model=normalized.model,
            status="success",
            http_status=200,
            request_ctx=request_ctx,
            stream=True,
            duration_ms=elapsed_total_ms,
            ttft_ms=state.ttft_ms,
            usage=state.final_usage,
            finish_reason=str(
                (state.prompt_feedback or {}).get("blockReason")
                or state.final_finish_reason
            ),
        )
    pt = state.final_usage.get("prompt_tokens") if state.final_usage else 0
    ct = state.final_usage.get("completion_tokens") if state.final_usage else 0
    logger.info(
        "流式完成: model=%s, 耗时=%.1fms, finish=%s, in=%s, out=%s",
        target_model,
        elapsed_total_ms,
        state.final_finish_reason,
        pt,
        ct,
    )
    return target_model


def _replay_chunks(response: GeminiGenerateContentResponse) -> Iterator[str]:
    """Split only textual parts. Keep signatures on the last slice of their carrier."""
    payload = response.model_dump(mode="json", exclude_none=True)
    candidate = payload["candidates"][0]
    parts = candidate["content"].pop("parts")
    header = {
        key: payload[key] for key in ("modelVersion", "responseId") if key in payload
    }
    step = 24
    for part in parts:
        text = part.get("text") or ""
        for start in range(0, max(1, len(text)), step):
            delta = part.copy()
            if text:
                delta["text"] = text[start : start + step]
                if start + step < len(text):
                    delta.pop("thoughtSignature", None)
            event = {
                **header,
                "candidates": [
                    {"index": 0, "content": {"role": "model", "parts": [delta]}}
                ],
            }
            yield "data: " + format_sse_json(event) + "\n\n"
    candidate["content"]["parts"] = []
    yield "data: " + format_sse_json(payload) + "\n\n"


GenerateFn = Callable[
    [NormalizedGeminiRequest, AIStudioClient, bool],
    Coroutine[Any, Any, GeminiGenerateContentResponse],
]


async def _fake_stream(
    generate_fn: GenerateFn,
    normalized: NormalizedGeminiRequest,
    client: AIStudioClient,
    preserve_finish_reason: bool,
) -> AsyncGenerator[str, None]:
    task = asyncio.create_task(generate_fn(normalized, client, preserve_finish_reason))
    try:
        yield ": keepalive\n\n"
        while not task.done():
            await asyncio.wait([task], timeout=SSE_KEEPALIVE_INTERVAL)
            if not task.done():
                yield ": keepalive\n\n"
        for frame in _replay_chunks(task.result()):
            yield frame
    except Exception as exc:
        yield format_sse_error(exc)
    finally:
        await close_generation_task(task)


def build_gemini_streaming_response(
    *,
    client: AIStudioClient,
    req: GeminiGenerateContentRequest,
    model_path: str,
    generate_fn: GenerateFn,
    preserve_finish_reason: bool = False,
    ensure_account_fn: Callable[..., object] | None = None,
    switch_account_fn: SwitchAccountFn | None = None,
    record_event_fn: RecordEventFn | None = None,
    normalize_request_fn: Callable[
        [GeminiGenerateContentRequest, str], NormalizedGeminiRequest
    ]
    | None = None,
    handle_exception_fn: Callable[..., object] | None = None,
) -> StreamingResponse:
    ensure_fn = ensure_account_fn or ensure_active_account
    switch_fn = switch_account_fn or try_switch_account
    record_fn = record_event_fn or record_rotator_event
    normalize_fn = normalize_request_fn or normalize_gemini_request
    handle_exc_fn = handle_exception_fn or handle_attempt_exception

    try:
        normalized = normalize_generation(req, model_path, normalize_fn)
    except ValueError as exc:
        raise HTTPException(400, detail={"message": str(exc)}) from exc

    model_path = normalized.model.removeprefix("models/")
    if normalized.channel_mode == "fake_stream":
        return RequestStreamingResponse(
            _fake_stream(generate_fn, normalized, client, preserve_finish_reason),
            media_type="text/event-stream",
        )
    anti = normalized.channel_mode == "anti_truncation"

    async def stream_with_retries() -> AsyncGenerator[str, None]:
        request_ctx: SessionContext | None = None
        stream_start_time = time.perf_counter()
        try:
            logger.info("流式请求: model=%s, 轮数=%d", model_path, len(req.contents))
            state = _StreamAttemptState()
            stream_completed = False
            final_reason = ""
            last_stream_error: Exception | None = None
            auth_manager = Auth403RetryManager()
            max_retries = effective_max_retries()
            total_attempts = max_retries + AUTH_403_MAX_RETRIES
            started_at = time.time()
            ordinary_attempt = 0

            for stream_attempt in range(total_attempts):
                if ordinary_attempt >= max_retries:
                    break
                state = _StreamAttemptState()
                request_ctx = None
                last_stream_error = None
                started_at = 0.0
                attempt_start = time.perf_counter()
                inflight_acc_id: str | None = None
                try:
                    ensured_ctx = await ensure_fn(stream_attempt, model=model_path)  # type: ignore[misc]
                    effective_ctx = auth_manager.resolve_pinned_context(
                        client, model=normalized.model
                    ) or (
                        ensured_ctx
                        if isinstance(ensured_ctx, SessionContext)
                        else request_context_snapshot(client)
                    )
                    request_ctx = effective_ctx
                    started_at = time.time()
                    attempt_start = time.perf_counter()
                    inflight_acc_id = track_inflight(request_ctx)
                    force_recreate = auth_manager.force_recreate_signer
                    auth_manager.force_recreate_signer = False
                    prepared = await prepare_content_request(
                        client,
                        normalized,
                        auth_manager.current_prepared,
                        force_recreate_signer=force_recreate,
                        ctx=effective_ctx,
                    )
                    request_ctx = prepared.ctx or effective_ctx
                    if request_ctx is not effective_ctx:
                        inflight_acc_id = track_inflight(request_ctx, inflight_acc_id)
                    auth_manager.current_prepared = prepared
                    source = client.stream_generate_content(
                        model=normalized.model, prepared=prepared
                    )
                    async with (
                        aclosing(
                            iter_events_with_keepalive(
                                source, interval=SSE_KEEPALIVE_INTERVAL
                            )
                        ) as events,
                        aclosing(
                            _iter_single_stream_attempt(
                                events=events,
                                normalized=normalized,
                                state=state,
                                stream_start_time=stream_start_time,
                            )
                        ) as chunks,
                    ):
                        async for chunk in chunks:
                            yield chunk
                    final_reason = visible_finish_reason(
                        state.has_visible_output,
                        state.final_finish_reason,
                        state.prompt_feedback,
                        blocked_truncation=state.blocked_truncation,
                    )
                    if not state.saw_terminal_finish_reason and not (
                        state.prompt_feedback or {}
                    ).get("blockReason"):
                        raise TransportError(
                            "Stream ended without a terminal finish_reason (incomplete response)"
                        )
                    auth_manager.current_prepared = None
                    stream_completed = True
                    break
                except Exception as exc:
                    if not isinstance(exc, EmptyOutputError) and (
                        (state.prompt_feedback or {}).get("blockReason")
                        or state.final_finish_reason in BLOCKED_REASONS
                    ):
                        raise
                    last_stream_error = exc
                    if (
                        isinstance(exc, AuthError)
                        and not isinstance(
                            exc,
                            (
                                SessionExpiredError,
                                AccountVerificationRequiredError,
                                AccountRestrictedError,
                            ),
                        )
                        and not state.has_yielded_data
                    ):
                        if await auth_manager.handle_403(
                            exc,
                            model=normalized.model,
                            client=client,
                            request_ctx=request_ctx,
                            has_yielded_data=state.has_yielded_data,
                            switch_account=switch_fn,
                            record_event=record_fn,
                        ):
                            continue
                        raise
                    if (
                        await handle_exc_fn(  # type: ignore[misc]
                            exc,
                            attempt=ordinary_attempt,
                            started_at=started_at,
                            model_path=model_path,
                            normalized_model=normalized.model,
                            request_ctx=request_ctx,
                            has_yielded_data=state.has_yielded_data,
                            endpoint="streamGenerateContent",
                            stream=True,
                            duration_ms=(time.perf_counter() - attempt_start) * 1000,
                        )
                        and not state.has_yielded_data
                    ):
                        ordinary_attempt += 1
                        auth_manager.current_prepared = None
                        auth_manager.pinned_ctx = None
                        continue
                    raise
                finally:
                    if inflight_acc_id and runtime_state.rotator is not None:
                        runtime_state.rotator.release_inflight(inflight_acc_id)

            if not stream_completed:
                raise last_stream_error or TransportError(
                    "Request retry budget exhausted."
                )
            target_model = _record_stream_success(
                normalized=normalized,
                model_path=model_path,
                request_ctx=request_ctx,
                started_at=started_at,
                state=state,
                stream_start_time=stream_start_time,
                record_event=record_fn,
            )
            yield format_sse_usage(
                state.final_usage,
                finish_reason=state.final_finish_reason
                if preserve_finish_reason
                and not anti
                and not state.blocked_truncation
                and state.final_finish_reason
                else final_reason,
                prompt_feedback=state.prompt_feedback
                if not anti
                and (
                    preserve_finish_reason
                    or not (state.prompt_feedback or {}).get("blockReason")
                )
                else None,
                model_version=target_model,
                response_id=state.latest_response_id,
            )
        except Exception as exc:
            logger.warning("流式生成异常: model=%s, error=%s", model_path, exc)
            yield format_sse_error(exc)

    return RequestStreamingResponse(
        stream_with_retries(),
        media_type="text/event-stream",
    )


__all__ = ["build_gemini_streaming_response"]
