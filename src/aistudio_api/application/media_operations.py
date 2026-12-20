"""Imagen :predict and Omni video :predictLongRunning + /operations handlers."""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aistudio_api.distribution.enforcer import TokenLease

from aistudio_api.api.state import runtime_state
from aistudio_api.application.account_orchestrator import ensure_active_account
from aistudio_api.application.retry_context import (
    is_request_generation_current,
    record_request_rotator_event,
    track_inflight,
)
from aistudio_api.domain.errors import (
    AccountVerificationRequiredError,
    LocalWaaError,
    RequestError,
    SessionExpiredError,
    TransportError,
    UsageLimitExceeded,
    classify_error,
    is_html_payload,
    is_login_redirect_payload,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.interactions_rpc import (
    decode_base64_media_from_interaction_raw,
    send_upstream_interaction_stream,
)
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("media_ops")

GENERATE_IMAGE_URL = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GenerateImage"


@dataclass
class LongRunningOperation:
    name: str
    model: str
    done: bool = False
    created_at: float = field(default_factory=time.time)
    media_bytes: bytes = b""
    mime_type: str = "video/mp4"
    error_code: int | None = None
    error_message: str | None = None

    def to_dict(self, *, base_url: str = "") -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "done": self.done,
        }
        if self.done:
            if self.error_message:
                payload["error"] = {
                    "code": self.error_code or 500,
                    "message": self.error_message,
                }
            else:
                op_id = self.name.rsplit("/", 1)[-1]
                prefix = base_url.rstrip("/")
                uri = f"{prefix}/v1beta/operations/{op_id}/content"
                payload["response"] = {
                    "@type": "type.googleapis.com/google.ai.generativelanguage.v1beta.PredictLongRunningResponse",
                    "generateVideoResponse": {
                        "generatedSamples": [
                            {
                                "video": {
                                    "uri": uri,
                                    "mimeType": self.mime_type,
                                }
                            }
                        ]
                    },
                }
        return payload


class OperationStore:
    def __init__(self, max_items: int = 64) -> None:
        self._ops: dict[str, LongRunningOperation] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._max_items = max_items

    def create(self, model: str) -> LongRunningOperation:
        if len(self._ops) >= self._max_items:
            oldest = min(self._ops.values(), key=lambda x: x.created_at)
            self._ops.pop(oldest.name, None)
        op_id = secrets.token_hex(12)
        op = LongRunningOperation(name=f"operations/{op_id}", model=model)
        self._ops[op.name] = op
        return op

    def get(self, op_id: str) -> LongRunningOperation | None:
        clean = op_id.strip().lstrip("/")
        if not clean.startswith("operations/"):
            clean = f"operations/{clean}"
        return self._ops.get(clean)

    def track_task(self, task: asyncio.Task[None]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


operation_store = OperationStore()


def _extract_imagen_predictions(raw_text: str) -> list[dict[str, object]]:
    clean = raw_text.strip()
    if clean.startswith(")]}'"):
        clean = clean[4:].lstrip()
    try:
        parsed = json.loads(clean)
    except Exception as exc:
        raise TransportError(f"Invalid GenerateImage response: {exc}") from exc

    predictions: list[dict[str, object]] = []

    def _walk(node: object) -> None:
        if isinstance(node, list):
            if (
                len(node) >= 2
                and isinstance(node[0], str)
                and node[0].startswith("image/")
                and isinstance(node[1], str)
                and len(node[1]) > 32
            ):
                predictions.append({"mimeType": node[0], "bytesBase64Encoded": node[1]})
                return
            for item in node:
                _walk(item)

    _walk(parsed)
    return predictions


@contextmanager
def _media_attempt(ctx: SessionContext, model: str) -> Iterator[None]:
    """媒体 RPC 只结算实际发送的账号。出错时不自动重发媒体生成任务。"""
    started_at = time.time()
    rotator = runtime_state.rotator
    inflight_id = track_inflight(ctx)
    try:
        yield
    except UsageLimitExceeded as exc:
        record_request_rotator_event(
            "rate_limited",
            model=model,
            request_ctx=ctx,
            started_at=started_at,
            quota_info=exc.quota_info,
        )
        raise RequestError(429, str(exc)) from exc
    except AccountVerificationRequiredError as exc:
        record_request_rotator_event("auth_error", model=model, request_ctx=ctx)
        service = runtime_state.account_service
        if service and inflight_id and is_request_generation_current(ctx):
            service.mark_needs_verification(inflight_id, str(exc))
        raise RequestError(403, str(exc)) from exc
    except (TransportError, OSError, RequestError) as exc:
        status = exc.status if isinstance(exc, RequestError) else 502
        if status in (500, 502, 503, 504) and not isinstance(exc, LocalWaaError):
            record_request_rotator_event("network_fault", model=model, request_ctx=ctx)
        if isinstance(exc, RequestError):
            raise
        raise RequestError(status, str(exc)) from exc
    else:
        record_request_rotator_event(
            "success", model=model, request_ctx=ctx, started_at=started_at
        )
    finally:
        cur_rotator = runtime_state.rotator or rotator
        if inflight_id and cur_rotator:
            cur_rotator.release_inflight(inflight_id)


def _check_media_response(status: int, raw: str, headers: dict[str, str]) -> None:
    content_type = headers.get("content-type", "")
    if (
        status == 200
        and not is_html_payload(raw, content_type)
        and not is_login_redirect_payload(raw)
    ):
        return
    error = classify_error(status or 502, raw, content_type, headers=headers)
    if isinstance(
        error,
        (
            AccountVerificationRequiredError,
            UsageLimitExceeded,
            TransportError,
            RequestError,
        ),
    ):
        raise error
    raise RequestError(
        401 if isinstance(error, SessionExpiredError) else status or 502, str(error)
    ) from error


async def handle_gemini_predict(
    model_path: str,
    body: dict[str, object],
    client: AIStudioClient,
) -> dict[str, object]:
    """Handle POST /v1beta/{model}:predict (Imagen GenerateImage RPC)."""
    norm_model = (
        model_path if model_path.startswith("models/") else f"models/{model_path}"
    )
    instances = body.get("instances")
    if not isinstance(instances, list) or not instances:
        raise ValueError("instances is required")
    first = instances[0] if isinstance(instances[0], dict) else {}
    prompt = str(first.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("instances[0].prompt is required")
    raw_params = body.get("parameters")
    params: dict[str, object] = raw_params if isinstance(raw_params, dict) else {}
    sample_count = int(str(params.get("sampleCount") or 1))
    aspect_ratio = str(params.get("aspectRatio") or "1:1")
    raw_output_opts = params.get("outputOptions")
    output_opts: dict[str, object] = (
        raw_output_opts if isinstance(raw_output_opts, dict) else {}
    )
    mime_type = str(output_opts.get("mimeType") or "image/png")

    ensured_ctx = await ensure_active_account(0, model=norm_model)
    ctx = (
        ensured_ctx
        if isinstance(ensured_ctx, SessionContext)
        else await client.session.ensure_ready()
    )
    with _media_attempt(ctx, norm_model):
        digest_contents = [
            AistudioContent(role="user", parts=[AistudioPart(text=prompt)])
        ]
        snapshot = await client.session.generate_snapshot(
            digest_contents, ctx=ctx, model=norm_model
        )
        # MakerSuiteService/GenerateImage: [model, [prompt, sampleCount, aspectRatio, mimeType], snapshot]
        wire_body = json.dumps(
            [
                norm_model,
                [prompt, max(1, min(sample_count, 4)), aspect_ratio, mime_type],
                snapshot,
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        headers = client._build_upstream_headers(ctx)
        response_headers: dict[str, str] = {}
        status, raw = await client.session.send_request(
            response_headers=response_headers,
            body=wire_body,
            url=GENERATE_IMAGE_URL,
            headers=headers,
            ctx=ctx,
        )
        raw_text = raw.decode("utf-8", errors="replace")
        _check_media_response(status, raw_text, response_headers)
        preds = _extract_imagen_predictions(raw_text)
    return {"predictions": preds}


async def handle_gemini_predict_long_running(
    model_path: str,
    body: dict[str, object],
    client: AIStudioClient,
    *,
    base_url: str = "",
    lease: TokenLease | None = None,
) -> dict[str, object]:
    """Handle POST /v1beta/{model}:predictLongRunning (Omni video generation)."""
    norm_model = (
        model_path if model_path.startswith("models/") else f"models/{model_path}"
    )
    instances = body.get("instances")
    if not isinstance(instances, list) or not instances:
        raise ValueError("instances is required")
    first = instances[0] if isinstance(instances[0], dict) else {}
    prompt = str(first.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("instances[0].prompt is required")
    raw_params = body.get("parameters")
    params: dict[str, object] = raw_params if isinstance(raw_params, dict) else {}
    video_cfg: dict[str, object] = {
        "aspectRatio": str(params.get("aspectRatio") or "16:9"),
        "resolution": str(params.get("resolution") or "720p"),
        "durationSeconds": int(str(params.get("durationSeconds") or 4)),
    }

    ensured_ctx = await ensure_active_account(0, model=norm_model)
    ctx = (
        ensured_ctx
        if isinstance(ensured_ctx, SessionContext)
        else await client.session.ensure_ready()
    )
    op = operation_store.create(norm_model)

    async def _run_video_task() -> None:
        try:
            with _media_attempt(ctx, norm_model):
                chunks: list[bytes] = []
                status_code = 0
                response_headers: dict[str, str] = {}
                async for tag, payload in send_upstream_interaction_stream(
                    client,
                    model=norm_model,
                    prompt=prompt,
                    ctx=ctx,
                    video_config=video_cfg,
                ):
                    if tag == "status":
                        status_code = int(str(payload))
                    elif tag == "headers" and isinstance(payload, dict):
                        response_headers = {
                            str(k).lower(): str(v) for k, v in payload.items()
                        }
                    elif tag == "chunk" and isinstance(payload, bytes):
                        chunks.append(payload)
                    elif tag == "error":
                        raise TransportError(str(payload))
                raw_text = b"".join(chunks).decode("utf-8", errors="replace")
                _check_media_response(status_code, raw_text, response_headers)
            extracted = decode_base64_media_from_interaction_raw(raw_text)
            if extracted is not None:
                op.media_bytes, op.mime_type = extracted
            else:
                # Fallback: try regular generateContent with VIDEO modality
                from aistudio_api.api.schemas import GeminiGenerateContentRequest
                from aistudio_api.application.api_service_gemini import (
                    handle_gemini_generate_content,
                )

                gem_req = GeminiGenerateContentRequest.model_validate(
                    {
                        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "responseModalities": ["VIDEO"],
                            "videoConfig": {
                                "aspectRatio": video_cfg["aspectRatio"],
                                "resolution": video_cfg["resolution"],
                                "duration": f"{video_cfg['durationSeconds']}s",
                            },
                        },
                    }
                )
                resp = await handle_gemini_generate_content(
                    norm_model, gem_req, client, stream=False
                )
                dumped = resp.model_dump(mode="json", exclude_none=True)  # type: ignore[union-attr]
                cands = dumped.get("candidates") or []
                found = False
                if cands and isinstance(cands[0], dict):
                    for p in cands[0].get("content", {}).get("parts", []):
                        inline = p.get("inlineData")
                        if isinstance(inline, dict) and inline.get("data"):
                            op.media_bytes = base64.b64decode(str(inline["data"]))
                            op.mime_type = str(inline.get("mimeType") or "video/mp4")
                            found = True
                            break
                if not found:
                    op.error_code = 502
                    op.error_message = "No video content returned by upstream"
        except Exception as exc:
            logger.warning("Video operation %s failed: %s", op.name, exc)
            op.error_code = exc.status if isinstance(exc, RequestError) else 502
            op.error_message = str(exc)
        finally:
            op.done = True
            if lease is not None:
                lease.settle(success=bool(op.media_bytes and not op.error_message))

    task = asyncio.create_task(_run_video_task())
    if lease is not None:
        task.add_done_callback(lambda _t: lease.settle(False))
    operation_store.track_task(task)
    return op.to_dict(base_url=base_url)
