"""Streaming workflow for chat completions with strict Wire framing and output continuation."""

from __future__ import annotations

import asyncio
import codecs
import math
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing

from aistudio_api.domain.errors import (
    EmptyOutputError,
    InterruptedStreamError,
    LocalWaaError,
    SessionExpiredError,
    TransportError,
    classify_error,
    is_html_payload,
    is_login_redirect_payload,
)
from aistudio_api.domain.models import BLOCKED_FINISH_CODES, ThoughtSignatureEvent
from aistudio_api.infrastructure.gateway.client import PreparedRequest
from aistudio_api.infrastructure.gateway.continuation import (
    OutputContinuation,
    merge_continuation_usage,
)
from aistudio_api.infrastructure.gateway.grounding_parser import GroundingMetadata
from aistudio_api.infrastructure.gateway.model_defaults import resolve_model_defaults
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.session import GatewaySession
from aistudio_api.infrastructure.gateway.stream_parser import (
    MAX_CHUNK_BYTES,
    IncrementalJSONStreamParser,
    InlineThought,
)
from aistudio_api.infrastructure.gateway.wire_parser import (
    WIRE_RESPONSE_ID_INDEX,
    is_terminal_wire_finish_reason,
    is_upstream_policy_block_text,
    parse_response_chunk,
)
from aistudio_api.infrastructure.gateway.wire_usage_parser import (
    merge_round_usage,
    parse_chunk_usage,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("streaming")


def _first_byte_timeout(model: str) -> float | None:
    info = model_discovery.get_cached_model_info(model)
    if info:
        codes = info.get("capabilityCodes")
        if isinstance(codes, list) and any(
            c in codes for c in (19, 20, 21, 22, 37, 53)
        ):
            return None
        if any(
            info.get(key)
            for key in ("is_image_model", "is_video_model", "is_audio_model")
        ):
            return None
    elif resolve_model_defaults(model).is_image_model or any(
        token in model.lower()
        for token in ("image", "veo", "video", "omni", "tts", "lyria", "audio")
    ):
        return None
    try:
        seconds = float(os.getenv("AISTUDIO_FIRST_BYTE_TIMEOUT", "900"))
    except ValueError:
        return 900.0
    if not math.isfinite(seconds) or seconds < 0:
        return 900.0
    return seconds or None


class StreamingGateway:
    def __init__(self, session: GatewaySession | None = None):
        self._session = session

    async def stream_chat(
        self,
        *,
        request: PreparedRequest,
        model: str,
    ) -> AsyncGenerator[tuple[str, object | None], None]:
        if not request:
            raise ValueError("prepared request is required")
        if self._session is None:
            raise RuntimeError("gateway session is required for streaming")
        request_body = request.body
        logger.debug("开始流式解析: model=%s, body_len=%d", model, len(request_body))
        continuation = OutputContinuation(model, request.max_tokens, request_body)
        cumulative_usage: dict[str, object] | None = None
        current_body = request_body
        grounding = GroundingMetadata()
        inline = InlineThought()
        timeout = _first_byte_timeout(model)
        while True:
            parser = IncrementalJSONStreamParser()
            utf8_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            latest_usage: dict[str, object] | None = None
            latest_finish_reason: int | None = None
            prompt_feedback: dict[str, object] | None = None
            blocked = False
            latest_continuation_token: str = ""
            latest_response_id: str | None = None
            raw_parts: list[str] = []
            error_bytes = 0
            head_sample: str = ""
            emitted_any_chunk = False
            has_received_chunks = False
            received_any_chunk = False
            status_code = 0
            response_headers: dict[str, str] = {}
            accumulated_text_parts: list[str] = []
            accumulated_text_len = 0
            policy_prefix_checked = False

            def emit_parsed_chunk(
                parsed_chunk: list[object],
                *,
                final: bool = False,
                _acc_parts: list[str] = accumulated_text_parts,
            ) -> list[tuple[str, object | None]]:
                nonlocal \
                    latest_usage, \
                    latest_finish_reason, \
                    prompt_feedback, \
                    blocked, \
                    latest_continuation_token, \
                    latest_response_id, \
                    accumulated_text_len, \
                    policy_prefix_checked
                events: list[tuple[str, object | None]] = []
                usage = parse_chunk_usage(parsed_chunk)
                if usage:
                    latest_usage = merge_round_usage(latest_usage, usage)
                if (
                    isinstance(parsed_chunk, list)
                    and len(parsed_chunk) > WIRE_RESPONSE_ID_INDEX
                    and isinstance(parsed_chunk[WIRE_RESPONSE_ID_INDEX], str)
                    and parsed_chunk[WIRE_RESPONSE_ID_INDEX]
                ):
                    latest_response_id = str(parsed_chunk[WIRE_RESPONSE_ID_INDEX])
                    events.append(("response_id", latest_response_id))
                candidate = parse_response_chunk(parsed_chunk, grounding=grounding)
                blocked = blocked or candidate.blocked
                if candidate.prompt_feedback:
                    prompt_feedback = candidate.prompt_feedback
                if candidate.continuation_token:
                    latest_continuation_token = candidate.continuation_token
                if (
                    candidate.raw_finish_reason
                    and latest_finish_reason not in BLOCKED_FINISH_CODES
                ):
                    latest_finish_reason = candidate.raw_finish_reason

                def _flush_batch(kind: str, items: list[object]) -> None:
                    if not items:
                        return
                    event_name = {
                        "function_call": "tool_calls",
                        "image": "images",
                        "reasoning_image": "reasoning_images",
                    }[kind]
                    events.append((event_name, list(items)))
                    items.clear()

                batch_kind = ""
                batch_items: list[object] = []
                parts = (
                    inline.flush()
                    if final
                    else [p for item in candidate.parts for p in inline.feed(item)]
                )
                for part in parts:
                    if part.kind in ("function_call", "image", "reasoning_image"):
                        item: object | None = (
                            part.payload if part.kind == "function_call" else part.image
                        )
                        if item is None:
                            continue
                        if batch_kind and batch_kind != part.kind:
                            _flush_batch(batch_kind, batch_items)
                        batch_kind = part.kind
                        batch_items.append(item)
                        continue
                    _flush_batch(batch_kind, batch_items)
                    batch_kind = ""
                    if part.kind == "thinking":
                        if part.thought_signature:
                            events.append(
                                (
                                    "thought_signature",
                                    ThoughtSignatureEvent(
                                        part.thought_signature,
                                        standalone=False,
                                        thought=True,
                                        end_of_chunk=part.end_of_chunk,
                                    ),
                                )
                            )
                        if part.text:
                            events.append(("thinking", part.text))
                    elif part.kind == "text":
                        if part.text and accumulated_text_len < 512:
                            _acc_parts.append(part.text)
                            accumulated_text_len += len(part.text)
                            policy_prefix_checked = False
                        if not policy_prefix_checked:
                            if is_upstream_policy_block_text("".join(_acc_parts)):
                                raise EmptyOutputError(
                                    "Upstream prompt blocked by Google policy"
                                )
                            if accumulated_text_len >= 512:
                                policy_prefix_checked = True
                        if part.thought_signature:
                            events.append(
                                (
                                    "thought_signature",
                                    ThoughtSignatureEvent(
                                        part.thought_signature,
                                        standalone=False,
                                        thought=False,
                                        empty_text_carrier=not part.text,
                                        end_of_chunk=part.end_of_chunk,
                                    ),
                                )
                            )
                        if part.text:
                            events.append(("body", part.text))
                    elif part.kind == "standalone_signature":
                        if part.thought_signature:
                            events.append(
                                (
                                    "thought_signature",
                                    ThoughtSignatureEvent(
                                        part.thought_signature,
                                        standalone=True,
                                        thought=part.thought,
                                        empty_text_carrier=part.has_text,
                                        end_of_chunk=part.end_of_chunk,
                                    ),
                                )
                            )
                    elif part.kind in (
                        "function_response",
                        "executable_code",
                        "code_execution_result",
                        "file_data",
                        "video_metadata",
                    ):
                        events.append(("candidate_part", part))
                _flush_batch(batch_kind, batch_items)
                return events

            async with aclosing(
                self._session.send_streaming_request(
                    body=current_body,
                    url=request.url,
                    headers=request.headers,
                    ctx=request.ctx,
                )
            ) as events:
                deadline = (
                    asyncio.get_running_loop().time() + timeout if timeout else None
                )
                while True:
                    try:
                        async with asyncio.timeout_at(deadline):
                            event_type, payload = await anext(events)
                    except StopAsyncIteration:
                        break
                    except TimeoutError as exc:
                        if blocked:
                            break
                        if received_any_chunk:
                            raise InterruptedStreamError(
                                "Upstream stream timeout"
                            ) from exc
                        raise TransportError(
                            "Upstream first byte timeout"
                            if deadline
                            else "Upstream stream timeout"
                        ) from exc
                    except (TransportError, OSError) as exc:
                        if blocked:
                            break
                        if received_any_chunk and not isinstance(exc, LocalWaaError):
                            raise InterruptedStreamError(str(exc)) from exc
                        raise
                    if event_type == "error":
                        if blocked:
                            break
                        err_msg = (
                            str(payload).strip()
                            if payload
                            else "unknown streaming transport error"
                        )
                        error = (
                            InterruptedStreamError
                            if received_any_chunk
                            else TransportError
                        )
                        raise error(f"Streaming request failed: {err_msg}")
                    if event_type == "status" and payload and not status_code:
                        status_code = int(str(payload))
                    elif event_type == "headers" and isinstance(payload, dict):
                        response_headers = {
                            str(k).lower(): str(v) for k, v in payload.items()
                        }
                    elif event_type == "chunk" and payload:
                        has_received_chunks = True
                        if isinstance(payload, bytes):
                            text_payload = utf8_decoder.decode(payload, final=False)
                        else:
                            text_payload = str(payload)
                        if not text_payload:
                            continue
                        if status_code != 200:
                            deadline = None
                            error_bytes += len(text_payload.encode("utf-8"))
                            if error_bytes > MAX_CHUNK_BYTES:
                                raise TransportError(
                                    "Upstream error body exceeds buffer limit"
                                )
                            raw_parts.append(text_payload)
                            continue
                        if text_payload.strip():
                            deadline = None
                        if len(head_sample) < 65536 and (
                            not head_sample
                            or is_html_payload(head_sample)
                            or len(head_sample) < 512
                        ):
                            head_sample += text_payload[: 65536 - len(head_sample)]
                        if is_html_payload(
                            head_sample, response_headers.get("content-type", "")
                        ):
                            continue
                        if text_payload.strip():
                            received_any_chunk = True
                        try:
                            for parsed_chunk in parser.feed(text_payload):
                                for event in emit_parsed_chunk(parsed_chunk):
                                    emitted_any_chunk = True
                                    yield event
                        except TransportError as exc:
                            if received_any_chunk and not isinstance(
                                exc, (InterruptedStreamError, EmptyOutputError)
                            ):
                                raise InterruptedStreamError(str(exc)) from exc
                            raise
            trailing_text = utf8_decoder.decode(b"", final=True)
            if trailing_text:
                if status_code != 200:
                    raw_parts.append(trailing_text)
                else:
                    if trailing_text.strip() and not is_html_payload(
                        head_sample, response_headers.get("content-type", "")
                    ):
                        received_any_chunk = True
                    try:
                        for parsed_chunk in parser.feed(trailing_text):
                            for event in emit_parsed_chunk(parsed_chunk):
                                emitted_any_chunk = True
                                yield event
                    except TransportError as exc:
                        if received_any_chunk and not isinstance(
                            exc, (InterruptedStreamError, EmptyOutputError)
                        ):
                            raise InterruptedStreamError(str(exc)) from exc
                        raise

            content_type = response_headers.get("content-type", "")
            if status_code == 200 and is_html_payload(head_sample, content_type):
                raise classify_error(
                    status_code, head_sample, content_type, headers=response_headers
                )
            try:
                parser.finish()
            except TransportError as exc:
                if received_any_chunk and not isinstance(
                    exc, (InterruptedStreamError, EmptyOutputError)
                ):
                    raise InterruptedStreamError(str(exc)) from exc
                raise
            logger.debug(
                "流式读取结束: model=%s, round=%d, 收到分块=%s",
                model,
                continuation.round,
                has_received_chunks,
            )
            raw_response = "".join(raw_parts)
            if status_code == 0:
                raise TransportError(
                    "stream ended before HTTP response status arrived (connection failed)"
                )
            if status_code != 200:
                raise classify_error(
                    status_code, raw_response, content_type, headers=response_headers
                )
            if not received_any_chunk:
                raise EmptyOutputError(
                    "stream ended before any data arrived (connection truncated)"
                )
            if not emitted_any_chunk and is_login_redirect_payload(head_sample):
                raise SessionExpiredError("登录态已失效: 被重定向至 Google 登录页")

            cumulative_usage = merge_continuation_usage(cumulative_usage, latest_usage)
            # A parsed refusal is terminal even if the outer array was cut short.
            if blocked:
                break
            if not parser.complete:
                raise InterruptedStreamError(
                    "Truncated or malformed Wire JSON envelope"
                )
            next_body = continuation.advance(
                latest_finish_reason, latest_continuation_token
            )
            if next_body is None:
                if not is_terminal_wire_finish_reason(latest_finish_reason):
                    raise EmptyOutputError(
                        "stream ended without a terminal finish_reason (incomplete response)"
                    )
                break
            current_body = next_body

        for event in emit_parsed_chunk([], final=True):
            yield event
        if blocked and not parser.complete:
            yield ("_blocked_truncation", None)
        if prompt_feedback:
            yield ("prompt_feedback", prompt_feedback)
        if metadata := grounding.render():
            yield ("grounding_metadata", metadata)
        yield ("finish_reason", latest_finish_reason)
        yield ("usage", cumulative_usage)
        yield ("done", None)
