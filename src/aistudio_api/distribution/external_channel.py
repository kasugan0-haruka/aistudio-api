"""Admin-managed OpenAI donations. Reserve and settle under the same lock as player leases."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from anyio import CancelScope
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

from aistudio_api.config import heartbeat_interval, settings

from . import call_journal, diagnostics, enforcer, issuance, lottery, public_pool
from .store import distribution_store as db

Slot = dict[str, Any]
Budget = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
_GEMINI_FIELDS = {
    "google",
    "safety_settings",
    "generationConfig",
    "cached_content",
    "thinking_config",
}
_BILLING_ERROR = re.compile(
    r"insufficient[_ ](?:quota|balance)|arrearage|accountoverdueerror|余额不足|欠费",
    re.I,
)
_HTML_ERROR = re.compile(r"<!doctype\s+html|<html[\s>]", re.I)


def chat_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or re.search(r"[\s\\]", base_url)
    ):
        raise ValueError("请填写有效的 HTTP(S) 接口地址")
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        if not re.search(r"/v\d+$", path):
            path += "/v1"
        path += "/chat/completions"
    return parts._replace(path=path, fragment="").geturl()


class SlotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=128)
    model_id: public_pool.Model
    target_model: str = ""
    base_url: str
    api_key: str = Field(min_length=1, repr=False)
    outbound_mode: Literal["direct", "proxy"] = "direct"
    rpm_limit: issuance.Amount = 0
    max_concurrency: issuance.Amount = 0
    max_requests: Budget = 0
    used_requests: Budget = 0
    max_tokens: Budget = 0
    used_tokens: Budget = 0
    expires_at: issuance.OptionalTimestamp = None
    enabled: bool = True

    @field_validator("api_key")
    @classmethod
    def check_api_key(cls, value: str) -> str:
        if not re.fullmatch(r"[!-~]+", value):
            raise ValueError("密钥不能包含空格、换行或非 ASCII 字符")
        return value

    @field_validator("model_id")
    @classmethod
    def check_model(cls, value: str) -> str:
        if value.startswith(("ge/", "gemini-", "gemma-")):
            raise ValueError("外部模型不能使用 GE 或内置 PG 模型名")
        return value

    @field_validator("base_url")
    @classmethod
    def check_url(cls, value: str) -> str:
        try:
            httpx.URL(chat_url(value))
        except (ValueError, httpx.InvalidURL) as exc:
            raise ValueError("请填写有效的 HTTP(S) 接口地址") from exc
        return value


class CreateSlot(SlotConfig):
    public_pool_credit: issuance.Amount = 0
    public_pool_expires_at: issuance.OptionalTimestamp = Field(
        default_factory=lambda: lottery.quota_day_end(time.time())
    )
    public_note: public_pool.NoteContent | Literal[""] = ""


@dataclass
class _Load:
    inflight: int = 0
    last_pick: float = 0
    starts: deque[float] = field(default_factory=deque)

    def rpm(self, now: float) -> int:
        while self.starts and self.starts[0] <= now - 60:
            self.starts.popleft()
        return len(self.starts)


_loads: dict[str, _Load] = {}


def is_external_model(raw_model: str | None) -> bool:
    return (
        isinstance(raw_model, str)
        and bool(db.external_upstreams)
        and enforcer.base_model_id(raw_model) in db.external_upstreams
    )


def list_models() -> list[Slot]:
    return [
        {
            "id": model,
            "object": "model",
            "created": int(slots[0]["created_at"]),
            "owned_by": "external",
        }
        for model, slots in db.external_upstreams.items()
    ]


def ext_inflight_count() -> int:
    with enforcer._ENFORCER_LOCK:
        return sum(load.inflight for load in _loads.values())


def _status(slot: Slot, now: float) -> str:
    if not slot["enabled"]:
        return "disabled"
    if slot["tripped_at"] is not None:
        return "tripped"
    if slot["expires_at"] is not None and slot["expires_at"] <= now:
        return "expired"
    if any(
        slot[f"max_{k}"] and slot[f"used_{k}"] >= slot[f"max_{k}"]
        for k in ("requests", "tokens")
    ):
        return "exhausted"
    return "ok"


def _public(slot: Slot) -> Slot:
    result = slot.copy()
    key = result.pop("api_key")
    load = _loads.get(slot["id"]) or _Load()
    result.update(
        enabled=bool(slot["enabled"]),
        masked_key="••••" + (key[-4:] if len(key) > 8 else ""),
        inflight=load.inflight,
        rpm=load.rpm(time.monotonic()),
        status=_status(slot, time.time()),
    )
    return result


def slots() -> list[Slot]:
    with enforcer._ENFORCER_LOCK:
        return [_public(s) for s in db.external_by_id.values()]


def _find(slot_id: str) -> Slot:
    if slot := db.external_by_id.get(slot_id):
        return slot
    raise HTTPException(404, "未找到捐赠上游")


def create(req: CreateSlot) -> Slot:
    slot_id = "ext_" + secrets.token_hex(6)
    fields = req.model_dump(include=set(SlotConfig.model_fields))
    now = time.time()
    with enforcer._ENFORCER_LOCK, db.connect() as conn:
        with conn:
            conn.execute(
                f"""INSERT INTO external_upstreams(id,created_at,updated_at,{",".join(fields)})
                    VALUES(?,?,?,{",".join("?" for _ in fields)})""",
                (slot_id, now, now, *fields.values()),
            )
            if req.public_pool_credit:
                credit = public_pool.Credit(
                    model=req.model_id,
                    amount=req.public_pool_credit,
                    expires_at=req.public_pool_expires_at,
                )
                public_pool.add_in_tx(conn, credit)
                if req.public_note:
                    public_pool.insert_note_in_tx(
                        conn,
                        public_pool.NoteCreate(
                            **credit.model_dump(),
                            content=req.public_note,
                            author=req.name,
                        ),
                    )
        db.refresh_external_upstreams(conn)
        return _public(_find(slot_id))


def update(slot_id: str, changes: Slot) -> Slot:
    changes = changes.copy()
    clear = changes.pop("clear_trip", False)
    if not isinstance(clear, bool):
        raise HTTPException(400, "clear_trip 必须为布尔值")
    key = changes.get("api_key")
    if key is None or (isinstance(key, str) and not key.strip()):
        changes.pop("api_key", None)
    with enforcer._ENFORCER_LOCK, db.connect() as conn:
        old = _find(slot_id)
        values = {k: old[k] for k in SlotConfig.model_fields}
        try:
            config = SlotConfig.model_validate({**values, **changes})
        except ValidationError as exc:
            raise HTTPException(
                400, public_pool.format_validation_errors(exc.errors())
            ) from exc
        fields = config.model_dump(include=set(changes))
        if clear:
            fields.update(tripped_at=None, tripped_reason="")
        fields["updated_at"] = time.time()
        assignments = ",".join(f"{name}=?" for name in fields)
        with conn:
            conn.execute(
                f"UPDATE external_upstreams SET {assignments} WHERE id=?",
                (*fields.values(), slot_id),
            )
        db.refresh_external_upstreams(conn)
        return _public(_find(slot_id))


def delete(slot_id: str) -> dict[str, bool]:
    with enforcer._ENFORCER_LOCK, db.connect() as conn:
        _find(slot_id)
        if slot_id in _loads and _loads[slot_id].inflight:
            raise HTTPException(409, "该上游仍有在途请求，请先停用并等待完成")
        with conn:
            conn.execute("DELETE FROM external_upstreams WHERE id=?", (slot_id,))
        db.refresh_external_upstreams(conn)
        _loads.pop(slot_id, None)
    return {"ok": True}


def _trip(slot: Slot, status: int, message: str) -> None:
    if status not in (401, 402) and not _BILLING_ERROR.search(message):
        return
    reason = (
        "HTTP 401 · 密钥验证失败"
        if status == 401
        else f"HTTP {status} · 余额不足或额度耗尽"
    )
    now = time.time()
    with enforcer._ENFORCER_LOCK, db.connect() as conn:
        with conn:
            # A late error from a replaced key must not disable the replacement.
            conn.execute(
                """UPDATE external_upstreams SET tripped_at=?,tripped_reason=?,updated_at=?
                   WHERE id=? AND api_key=? AND base_url=? AND tripped_at IS NULL""",
                (now, reason, now, slot["id"], slot["api_key"], slot["base_url"]),
            )
        db.refresh_external_upstreams(conn)


def _reserve(model: str, exclude: str = "") -> Slot | None:
    now, mono = time.time(), time.monotonic()
    with enforcer._ENFORCER_LOCK:
        candidates = []
        for slot in db.external_upstreams.get(model, ()):
            if slot["id"] == exclude or _status(slot, now) != "ok":
                continue
            load = _loads.setdefault(slot["id"], _Load())
            rpm = load.rpm(mono)
            if (
                (
                    slot["max_requests"]
                    and slot["used_requests"] + load.inflight >= slot["max_requests"]
                )
                or (
                    slot["max_concurrency"] and load.inflight >= slot["max_concurrency"]
                )
                or (slot["rpm_limit"] and rpm >= slot["rpm_limit"])
            ):
                continue
            candidates.append((load, slot))
        if not candidates:
            return None
        load, slot = min(
            candidates, key=lambda pair: (pair[0].inflight, pair[0].last_pick)
        )
        load.inflight += 1
        load.last_pick = mono
        load.starts.append(mono)
        return slot


def _client(slot: Slot, timeout: float = 600) -> httpx.AsyncClient:
    proxy = settings.proxy_url if slot["outbound_mode"] == "proxy" else None
    if slot["outbound_mode"] == "proxy" and not proxy:
        raise _UpstreamError(502, "未配置上游代理", retry=True)
    return httpx.AsyncClient(
        proxy=proxy, trust_env=False, timeout=httpx.Timeout(timeout, connect=5)
    )


def _headers(slot: Slot) -> dict[str, str]:
    return {"Authorization": f"Bearer {slot['api_key']}"}


def _error_text(body: str) -> str:
    """Decode escaped provider codes/messages without forwarding other response fields."""
    try:
        obj = json.loads(body)
    except ValueError:
        return body
    if isinstance(obj, dict):
        error = obj.get("error") or obj
        if isinstance(error, dict):
            summary = " · ".join(
                str(error[k]) for k in ("code", "type", "message") if error.get(k)
            )
            if summary:
                return summary
        return json.dumps(error, ensure_ascii=False)
    return str(obj)


def _redact_slot_origin(slot: Slot, text: str) -> str:
    raw_url = str(slot.get("base_url") or "").strip()
    if not raw_url:
        return text
    parts = urlsplit(raw_url)
    candidates = [raw_url.rstrip("/")]
    if parts.netloc:
        candidates.append(parts.netloc)
    host = parts.hostname or ""
    if host:
        candidates.append(host)
        if host.startswith("api.") and "." in host[4:]:
            candidates.append(host[4:])
    for item in sorted(set(filter(None, candidates)), key=len, reverse=True):
        pattern = rf"(?<![A-Za-z0-9-]){re.escape(item)}(?![A-Za-z0-9-])"
        text = re.sub(pattern, "***", text, flags=re.I)
    return text


def _safe_error(slot: Slot, body: str, status: int = 0) -> str:
    if _HTML_ERROR.search(body):
        return (
            f"外部捐赠上游暂时不可达 (HTTP {status})"
            if status > 0
            else "外部捐赠上游暂时不可达"
        )
    cleaned = _redact_slot_origin(slot, body.replace(slot["api_key"], "***"))
    return diagnostics.redact_secrets(cleaned)[:500]


async def probe(slot_id: str) -> Slot:
    slot = _find(slot_id)
    start = time.monotonic()
    status, error = 0, ""
    try:
        async with _client(slot, 15) as client:
            response = await client.post(
                chat_url(slot["base_url"]),
                headers=_headers(slot),
                json={
                    "model": slot["target_model"] or slot["model_id"],
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 1,
                },
            )
            status = response.status_code
            if status != 200:
                error = _error_text(response.text) or f"HTTP {status}"
            else:
                data = response.json()
                if (
                    not isinstance(data, dict)
                    or data.get("error")
                    or not data.get("choices")
                ):
                    error = _error_text(response.text) or "上游响应格式异常"
    except _UpstreamError as exc:
        error = str(exc)
    except (ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
        error = type(exc).__name__
    if error:
        _trip(slot, status, error)
    return {
        "ok": not error,
        "http_status": status,
        "duration_ms": round((time.monotonic() - start) * 1000),
        "error": _safe_error(slot, error, status) if error else "",
    }


class _UpstreamError(Exception):
    def __init__(self, status: int, message: str, *, retry: bool = False):
        super().__init__(message or f"HTTP {status}")
        self.status = status
        self.retry = retry


async def _events(response: httpx.Response) -> AsyncIterator[str]:
    """Buffer complete events so a heartbeat never splits a UTF-8 character or SSE line."""
    data = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            yield "\n".join(data)
            data.clear()
    if data:
        yield "\n".join(data)


class ExternalChatRelay(Response):
    def __init__(self, request: Request, payload: Slot, lease: enforcer.TokenLease):
        super().__init__()
        self.guard = enforcer.LeaseGuard(lease)
        self.lease = lease
        self.path = request.url.path
        self.caller = lease.policy.caller
        self.payload = payload
        self.model = enforcer.base_model_id(payload["model"])
        self.stream = bool(payload.get("stream"))
        self.started = False
        self.activity = ""
        self.slot: Slot = {}
        self.usage: dict[str, int] = {}
        self.visible = False
        self.output_bytes = 0

    def _observe(self, event: Any) -> bytes:
        if not isinstance(event, dict):
            raise _UpstreamError(502, "上游返回非对象 JSON")
        if event.get("error"):
            raise _UpstreamError(502, json.dumps(event["error"], ensure_ascii=False))
        usage = event.get("usage")
        if isinstance(usage, dict):
            self.usage.update(
                {
                    k: v
                    for k, v in usage.items()
                    if type(v) is int and 0 <= v <= 2**53 - 1
                }
            )
        choices = event.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                msg = choice.get("delta") or choice.get("message")
                if not isinstance(msg, dict):
                    continue
                for name in (
                    "content",
                    "reasoning_content",
                    "tool_calls",
                    "function_call",
                ):
                    value = msg.get(name)
                    if not value:
                        continue
                    text = (
                        value
                        if isinstance(value, str)
                        else json.dumps(value, ensure_ascii=False)
                    )
                    self.output_bytes += len(text.encode())
                    if name != "reasoning_content" and text.strip():
                        self.visible = True
                        call_journal.first_token()
        if "model" in event:
            event["model"] = self.model
        return json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()

    def _require_output(self) -> None:
        if not self.visible:
            raise _UpstreamError(502, "外部上游未返回可见内容")

    async def _attempt(self) -> AsyncIterator[bytes]:
        slot = self.slot
        payload = {k: v for k, v in self.payload.items() if k not in _GEMINI_FIELDS}
        payload["model"] = slot["target_model"] or self.model
        inject = self.stream and "stream_options" not in payload
        if inject:
            payload["stream_options"] = {"include_usage": True}
        async with _client(slot) as client:
            while True:
                async with client.stream(
                    "POST",
                    chat_url(slot["base_url"]),
                    headers=_headers(slot),
                    json=payload,
                ) as response:
                    status = response.status_code
                    if status != 200:
                        try:
                            body = _error_text(
                                (await response.aread()).decode(errors="replace")
                            )
                        except httpx.HTTPError:
                            body = f"HTTP {status}"
                        if (
                            status == 400
                            and inject
                            and not self.started
                            and "stream_options" in body.lower()
                        ):
                            # A compatibility retry is another outbound request.
                            with enforcer._ENFORCER_LOCK:
                                load = _loads[slot["id"]]
                                now = time.monotonic()
                                if (
                                    slot["rpm_limit"]
                                    and load.rpm(now) >= slot["rpm_limit"]
                                ):
                                    raise _UpstreamError(status, body)
                                load.starts.append(now)
                            inject = False
                            payload.pop("stream_options")
                            continue
                        raise _UpstreamError(
                            status,
                            body,
                            retry=status in (401, 402, 429) or status >= 500,
                        )
                    if not self.stream:
                        data = self._observe(json.loads(await response.aread()))
                        self._require_output()
                        yield data
                        return
                    if response.headers.get("content-type", "").startswith(
                        "application/json"
                    ):
                        # Some providers send billing errors as HTTP 200 JSON even for SSE.
                        data = json.loads(await response.aread())
                        if isinstance(data, dict) and data.get("error"):
                            raise _UpstreamError(502, _error_text(response.text))
                        raise _UpstreamError(502, "外部上游未返回事件流")
                    async for event in _events(response):
                        if event == "[DONE]":
                            self._require_output()
                            yield b"data: [DONE]\n\n"
                            return
                        yield b"data: " + self._observe(json.loads(event)) + b"\n\n"
                    raise _UpstreamError(502, "外部上游流在 [DONE] 前结束")

    async def _forward(self) -> AsyncIterator[bytes]:
        for attempt in range(2):
            slot = self.slot
            call_journal.upstream(slot["id"], slot["name"])
            start = time.monotonic()
            try:
                async with aclosing(self._attempt()) as chunks:
                    async for chunk in chunks:
                        yield chunk
                return
            except _UpstreamError as exc:
                error = exc
            except httpx.HTTPError as exc:
                error = _UpstreamError(
                    504 if isinstance(exc, httpx.TimeoutException) else 502,
                    type(exc).__name__,
                    retry=True,
                )
            except (ValueError, httpx.InvalidURL):
                error = _UpstreamError(502, "外部上游返回无效数据")
            _trip(slot, error.status, str(error))
            message = _safe_error(slot, str(error), error.status)
            if attempt or self.started or not error.retry:
                raise _UpstreamError(error.status, message)
            with enforcer._ENFORCER_LOCK:
                other = _reserve(self.model, slot["id"])
                if other is None:
                    raise _UpstreamError(error.status, message)
                _loads[slot["id"]].inflight -= 1
                self.slot = other
            diagnostics.switch_live_account(self.activity, other["id"], other["name"])
            call_journal.failed_attempt(
                slot["id"],
                slot["name"],
                error.status,
                message,
                (time.monotonic() - start) * 1000,
                retrying=True,
            )

    async def _send(
        self, send: Send, body: bytes, *, final: bool = False, status: int = 200
    ) -> None:
        if not self.started:
            media = (
                b"text/event-stream"
                if self.stream and status == 200
                else b"application/json"
            )
            self.started = True
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [
                        (b"content-type", media),
                        (b"cache-control", b"no-cache"),
                        (b"x-accel-buffering", b"no"),
                    ],
                }
            )
        await send({"type": "http.response.body", "body": body, "more_body": not final})

    async def _pump(self, receive: Receive, send: Send) -> None:
        async def disconnected():
            while (await receive())["type"] != "http.disconnect":
                pass

        interval = heartbeat_interval("AISTUDIO_SSE_KEEPALIVE_INTERVAL", 15.0)
        heartbeat = b": keepalive\n\n" if self.stream else b"\n"
        watcher = asyncio.create_task(disconnected())
        chunks = self._forward()
        pending = asyncio.create_task(anext(chunks))
        try:
            while True:
                done, _ = await asyncio.wait(
                    (watcher, pending),
                    timeout=interval if interval > 0 else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if watcher in done:
                    raise ClientDisconnect
                if not done:
                    await self._send(send, heartbeat)
                    continue
                try:
                    chunk = pending.result()
                except StopAsyncIteration:
                    await self._send(send, b"", final=True)
                    return
                await self._send(send, chunk)
                pending = asyncio.create_task(anext(chunks))
        finally:
            with CancelScope(shield=True):
                watcher.cancel()
                pending.cancel()
                await asyncio.gather(watcher, pending, return_exceptions=True)
                await chunks.aclose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        start = time.monotonic()
        status, code, error = "aborted", 499, None
        try:
            slot = _reserve(self.model)
            if slot is None:
                raise _UpstreamError(429, "该模型暂无可用捐赠上游，请稍后重试")
            self.slot = slot
            self.activity = diagnostics.begin_live_activity(
                model=self.model,
                caller=self.caller,
                account_id=slot["id"],
                account_name=slot["name"],
                channel="ext",
                stream=self.stream,
            )
            await self._pump(receive, send)
            status, code = "ok", 200
        except _UpstreamError as exc:
            status, code, error = (
                "error",
                exc.status if exc.status >= 400 else 502,
                str(exc),
            )
            duration = (time.monotonic() - start) * 1000
            diagnostics.record_error_entry(
                path=self.path,
                status=code,
                message=error,
                caller=self.caller,
                model=self.model,
                account_id=self.slot.get("id"),
                duration_ms=duration,
                source="ext",
            )
            diagnostics.record_failure_slot(
                failure_kind="stream_error"
                if self.started and self.stream
                else "http_error",
                caller=self.caller,
                protocol="openai",
                path=self.path,
                requested_model=self.payload["model"],
                resolved_model=self.model,
                stream=self.stream,
                duration_ms=duration,
                http_status=code,
                error_message=error,
                account_id=self.slot.get("id"),
                request_payload=self.payload,
            )
            body = bytes(
                JSONResponse(
                    {
                        "error": {
                            "message": error,
                            "type": "upstream_error",
                            "code": code,
                        }
                    }
                ).body
            )
            if self.stream and self.started:
                body = b"data: " + body + b"\n\n"
            await self._send(send, body, status=code, final=True)
        except (OSError, ClientDisconnect):
            if not self.started:
                await Response(status_code=499)(scope, receive, send)
        finally:
            prompt = self.usage.get("prompt_tokens", 0)
            total = self.usage.get("total_tokens", 0)
            completion = self.usage.get("completion_tokens") or (
                max(0, total - prompt) if total else self.output_bytes
            )
            total = total or prompt + completion
            with enforcer._ENFORCER_LOCK:
                if self.slot:
                    _loads[self.slot["id"]].inflight -= 1
                self.lease.settle(
                    success=status == "ok",
                    external_usage=(self.slot["id"], total) if status == "ok" else None,
                )
            if self.activity:
                diagnostics.finish_live_activity(
                    self.activity,
                    status=status,
                    http_status=code,
                    error=error,
                    account_id=self.slot["id"],
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=total,
                    reasoning_tokens=self.usage.get("reasoning_tokens", 0),
                    cached_tokens=self.usage.get("cached_tokens", 0),
                )


def forward_chat_completion(
    request: Request, payload: Slot, lease: enforcer.TokenLease
) -> Response:
    return ExternalChatRelay(request, payload, lease)
