"""Shared output_continuation helpers for unary and streaming gateways."""

from __future__ import annotations

import json

from aistudio_api.domain.errors import TransportError
from aistudio_api.domain.models import ModelOutput
from aistudio_api.infrastructure.gateway.builtin_tools import (
    supports_long_output_capability,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.wire_spec import (
    WIRE_FINISH_REASON_CONTINUING,
    GenerationConfigIndex,
    TopLevelIndex,
)

CONTINUATION_ROUND_TOKENS = 32768
MAX_CONTINUATION_ROUNDS = 64


def total_output_limit(model: str, requested: int | None) -> int:
    info = model_discovery.get_cached_model_info(model) or {}
    for key in ("continuedOutputTokenLimit", "outputTokenLimit"):
        limit = info.get(key)
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            return min(limit, requested) if requested is not None else limit
    return requested if requested is not None else 1_048_576


class OutputContinuation:
    """One request's checkpoints and cumulative Wire output ceiling."""

    def __init__(self, model: str, requested: int | None, body: str) -> None:
        self.supported = supports_long_output_capability(model)
        self.limit = total_output_limit(model, requested)
        self.original_body = body
        self.round = 0
        self._sent: set[tuple[str, int]] = set()

    def advance(self, reason: int | None, token: str) -> str | None:
        if reason == WIRE_FINISH_REASON_CONTINUING:
            if not token:
                raise TransportError("CONTINUING (22) without continuation token")
            if not self.supported:
                raise TransportError("CONTINUING (22) on unsupported model")
        elif not (
            self.supported
            and reason == 2
            and token
            and (self.round + 1) * CONTINUATION_ROUND_TOKENS < self.limit
        ):
            return None
        if self.round + 1 >= MAX_CONTINUATION_ROUNDS:
            raise TransportError("Maximum continuation rounds exceeded")
        next_limit = min(self.limit, (self.round + 2) * CONTINUATION_ROUND_TOKENS)
        checkpoint = (token, next_limit)
        if checkpoint in self._sent:
            raise TransportError("Repeated continuation checkpoint")
        self._sent.add(checkpoint)
        self.round += 1
        return build_continuation_body(self.original_body, token, next_limit)


def build_continuation_body(
    original_body: str,
    continuation_token: str,
    next_limit: int,
) -> str:
    arr = json.loads(original_body)
    if not isinstance(arr, list):
        raise TransportError("Invalid continuation request body")
    while len(arr) <= TopLevelIndex.CONTINUATION_TOKEN:
        arr.append(None)
    arr[TopLevelIndex.CONTINUATION_TOKEN] = continuation_token
    if len(arr) > TopLevelIndex.REQUEST_FLAG:
        arr[TopLevelIndex.REQUEST_FLAG] = None
    gc = arr[TopLevelIndex.GENERATION_CONFIG]
    if not isinstance(gc, list):
        gc = []
        arr[TopLevelIndex.GENERATION_CONFIG] = gc
    while len(gc) <= GenerationConfigIndex.LONG_OUTPUT_CAPABILITY_FLAG:
        gc.append(None)
    gc[GenerationConfigIndex.LONG_OUTPUT_CAPABILITY_FLAG] = 1
    gc[GenerationConfigIndex.MAX_TOKENS] = next_limit
    return json.dumps(arr, separators=(",", ":"), ensure_ascii=False)


def merge_continuation_usage(
    prev: dict[str, object] | None, current: dict[str, object] | None
) -> dict[str, object] | None:
    if prev is None:
        return current
    if current is None:
        return prev
    merged = dict(prev)

    def counts(usage: dict[str, object]) -> tuple[int, int]:
        details = usage.get("completion_tokens_details")
        if isinstance(details, dict):
            return int(details.get("visible_tokens") or 0), int(
                details.get("reasoning_tokens") or 0
            )
        return int(str(usage.get("completion_tokens") or 0)), 0

    visible, reasoning = counts(prev)
    add_visible, add_reasoning = counts(current)
    visible += add_visible
    reasoning += add_reasoning
    tool = sum(int(str(u.get("tool_use_prompt_tokens") or 0)) for u in (prev, current))
    merged["completion_tokens"] = visible + reasoning
    merged["completion_tokens_details"] = {
        "visible_tokens": visible,
        "reasoning_tokens": reasoning,
    }
    merged["tool_use_prompt_tokens"] = tool
    merged["total_tokens"] = (
        int(str(prev.get("prompt_tokens") or 0)) + visible + reasoning + tool
    )
    return merged


def merge_candidate_output(
    merged_output: ModelOutput | None, output: ModelOutput
) -> ModelOutput:
    if merged_output is None:
        return output
    if output.candidates and merged_output.candidates:
        mc = merged_output.candidates[0]
        nc = output.candidates[0]
        mc.text += nc.text
        mc.thinking += nc.thinking
        mc.parts.extend(nc.parts)
        mc.images.extend(nc.images)
        mc.reasoning_images.extend(nc.reasoning_images)
        mc.function_calls.extend(nc.function_calls)
        mc.function_responses.extend(nc.function_responses)
        mc.raw_finish_reason = nc.raw_finish_reason
        mc.finish_reason = nc.finish_reason
        mc.blocked_truncation = nc.blocked_truncation
        mc.prompt_feedback = nc.prompt_feedback
        mc.finish_message = nc.finish_message
        mc.grounding_metadata = nc.grounding_metadata
        mc.continuation_token = nc.continuation_token
        merged_output.continuation_token = output.continuation_token
        merged_usage = merge_continuation_usage(
            merged_output.usage or None, output.usage or None
        )
        if merged_usage:
            merged_output.usage = merged_usage
    return merged_output
