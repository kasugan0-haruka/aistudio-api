"""Diagnostics, activity snapshot, usage/error JSONL ledgers, failure slots, and analytics."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from aistudio_api.config import get_effective_data_dir, settings
from aistudio_api.infrastructure.config import get_configured_api_keys
from aistudio_api.infrastructure.utils.logger import get_logger

from .enforcer import current_request_caller
from .store import distribution_store

logger = get_logger("distribution.diagnostics")

_BJT = ZoneInfo("Asia/Shanghai")
MAX_SLOT_BYTES = 1_500_000

_DYNAMIC_KEY_RE = re.compile(r"\bsk-(?:kasu|daily|aistudio)-[A-Za-z0-9_-]{8,}\b")
_IMAGE_DATA_RE = re.compile(
    r"data:(image/[\w.+-]+)(?:;[^;,\s]+)*;base64,([A-Za-z0-9+/_=-]*)", re.IGNORECASE
)
_EMAIL_RE = re.compile(r"[\w.%+-]{1,128}@[\w.-]+\.[a-zA-Z]{2,}")
_SECRET_KEY_RE = re.compile(
    r"(?:api_?keys?|(?:x[-_]goog[-_]|x[-_])api[-_]key|authorization|cookie[s]?|set-cookie|(?:access_|refresh_|id_)?token|(?:aistudio_web_)?password|headers?)",
    re.IGNORECASE,
)
_CREDENTIAL_TEXT_RE = re.compile(
    r"""(?i)(?:\bBearer\s+|(?:api[_-]?key|authorization|token|password|cookie|__Secure-\w+|SID|HSID|SSID|APISID|SAPISID)["']?\s*[:=]\s*["']?)[^\r\n]+"""
)
_MODEL_SUFFIX_RE = re.compile(
    r"(?:-假?流式|-抗截断|:[a-zA-Z]+|（不支持工具调用）|\(不支持工具调用\))+$"
)
_LINEBREAK_RE = re.compile(r"[\r\n\x00]+")

_PRESET_MARKERS: dict[str, tuple[str, ...]] = {
    "双马尾": ("⟦U:",),
    "三红": ("<ta_rule_", "[TA_NATIVE_DELIVERY]"),
    "呼噜": ("[HULU_NATIVE_DELIVERY]",),
    "喵赛亚": ("<<<|catgodml|", "<run_tool_replacement>"),
    "泉此方": ("<konatan_planning~>",),
    "创世回廊": ("<latest_input>", "<now_plot>"),
}
_STANDARD_PAYLOAD_FIELDS = {
    "model",
    "messages",
    "tools",
    "functions",
    "function_call",
    "tool_choice",
    "response_format",
    "stream",
    "stream_options",
    "temperature",
    "top_p",
    "top_k",
    "max_tokens",
    "max_completion_tokens",
    "n",
    "stop",
    "logit_bias",
    "seed",
    "logprobs",
    "top_logprobs",
    "user",
    "presence_penalty",
    "frequency_penalty",
    "parallel_tool_calls",
    "reasoning_effort",
    "store",
    "metadata",
    "service_tier",
    "modalities",
    "audio",
    "prediction",
    "contents",
    "systemInstruction",
    "system_instruction",
    "generationConfig",
    "generation_config",
    "safetySettings",
    "safety_settings",
    "toolConfig",
    "tool_config",
    "cachedContent",
    "cached_content",
}


def _known_secrets() -> frozenset[str]:
    base = set(get_configured_api_keys()) | set(settings.api_keys)
    base.update(distribution_store.external_keys)
    if settings.web_password:
        base.add(settings.web_password)
    return frozenset(s for s in base if s)


def redact_secrets(text: str, blocked: frozenset[str] | None = None) -> str:
    if not text:
        return ""
    res = _DYNAMIC_KEY_RE.sub("sk-redacted-***", text)
    secrets_set = blocked if blocked is not None else _known_secrets()
    for sec in secrets_set:
        if sec and sec in res:
            res = res.replace(sec, "***")
    return res


def safe_caller_label(
    raw: object,
    fallback: str = "default",
    blocked: frozenset[str] | None = None,
) -> str:
    if not isinstance(raw, str):
        return fallback
    val = redact_secrets(_LINEBREAK_RE.sub(" ", raw).strip(), blocked)
    return val if val else fallback


def _append_secure_jsonl(path: Path, row: dict[str, Any], lock: threading.Lock) -> None:
    if not settings.persist_stats:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (
            json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            + "\n"
        ).encode("utf-8", errors="replace")
        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
        with lock:
            fd = os.open(path, flags, 0o600)
            with os.fdopen(fd, "ab") as fh:
                fh.write(line)
            if os.name == "posix":
                with contextlib.suppress(OSError):
                    if path.stat().st_mode & 0o077:
                        path.chmod(0o600)
    except Exception as exc:
        logger.warning("写入诊断账本 %s 失败: %s", path.name, exc)


_USAGE_LOCK = threading.Lock()
_ERROR_LOCK = threading.Lock()
_RECENT_ERRORS: deque[dict[str, Any]] = deque(maxlen=200)


def append_usage_record(
    *,
    channel: str,
    model: str,
    caller: str | None,
    account_id: str | None,
    protocol: str,
    stream: bool,
    status: str,
    http_status: int,
    duration_ms: float,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    reasoning_tokens: int = 0,
    cached_tokens: int = 0,
    total_tokens: int = 0,
    ts: float | None = None,
    account_name: str = "",
    error_message: str | None = None,
    ttft_ms: float | None = None,
) -> None:
    now = time.time() if ts is None else ts
    blocked = _known_secrets()
    clean_channel = (
        "ge"
        if account_id == "GE-VPS"
        else channel
        if channel in ("ge", "ext")
        else "pg"
    )
    clean_model = (
        redact_secrets(str(model or "unknown"), blocked)
        .removeprefix("models/")
        .removeprefix("ge/")
    )
    base_m = _MODEL_SUFFIX_RE.sub("", clean_model).strip() or "unknown"
    base_model = (
        f"ge/{base_m}"
        if clean_channel == "ge"
        else clean_model
        if clean_channel == "ext"
        else base_m
    )
    norm_status = (
        "ok"
        if status in ("ok", "success")
        else ("aborted" if status == "aborted" else "error")
    )
    pt = max(0, int(prompt_tokens or 0))
    rt = max(0, int(reasoning_tokens or 0))
    ct = max(0, int(completion_tokens or 0))
    disjoint_ct = max(0, ct - rt) if clean_channel == "pg" and ct >= rt else ct
    tt = max(0, int(total_tokens or (pt + disjoint_ct + rt)))
    row = {
        "channel": clean_channel,
        "model": clean_model,
        "base_model": base_model,
        "caller": safe_caller_label(caller, "default", blocked),
        "account_id": "GE-VPS"
        if clean_channel == "ge"
        else safe_caller_label(account_id, "unknown", blocked),
        "protocol": "openai" if protocol == "openai" else "gemini",
        "ts": round(now - max(0.0, duration_ms) / 1000.0, 3),
        "finished_at": round(now, 3),
        "stream": bool(stream),
        "status": norm_status,
        "http_status": int(http_status),
        "duration_ms": round(max(0.0, float(duration_ms)), 1),
        "prompt_tokens": pt,
        "completion_tokens": disjoint_ct,
        "reasoning_tokens": rt,
        "cached_tokens": max(0, int(cached_tokens or 0)),
        "total_tokens": tt,
    }
    from . import call_journal

    if clean_channel == "ext":
        row["account_name"] = safe_caller_label(account_name, "", blocked)
    call_journal.usage(
        row, row.get("account_name", account_name), error_message, ttft_ms
    )
    _append_secure_jsonl(get_effective_data_dir() / "usage.jsonl", row, _USAGE_LOCK)


def record_error_entry(
    *,
    path: str,
    status: int,
    message: str,
    code: str | None = None,
    model: str | None = None,
    caller: str | None = None,
    account_id: str | None = None,
    duration_ms: float | None = None,
    upstream_body: str | None = None,
    source: str = "http",
) -> dict[str, Any]:
    now = time.time()
    blocked = _known_secrets()
    resolved_caller = safe_caller_label(
        caller if caller is not None else current_request_caller(),
        "default",
        blocked,
    )
    err_id = f"err_{secrets.token_hex(6)}"
    record: dict[str, Any] = {
        "id": err_id,
        "ts": now,
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "path": redact_secrets(path, blocked),
        "status": int(status),
        "code": redact_secrets(str(code), blocked) if code else None,
        "source": source,
        "caller": resolved_caller,
        "model": redact_secrets(str(model), blocked) if model else None,
        "account_id": redact_secrets(str(account_id), blocked) if account_id else None,
        "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
        "message": redact_secrets(str(message or ""), blocked)[:1000],
        "upstream_body": redact_secrets(str(upstream_body), blocked)[:4000]
        if upstream_body
        else None,
    }
    with _ERROR_LOCK:
        _RECENT_ERRORS.append(record)
    _append_secure_jsonl(
        get_effective_data_dir() / "errors.jsonl",
        record,
        _ERROR_LOCK,
    )
    return record


# ─── Live Activity Tracking + CallHistory Snapshot (`/api/pool/activity`) ───

_ACTIVITY_LOCK = threading.Lock()
_ACTIVE_CALLS: dict[str, dict[str, Any]] = {}
_FINISHED_CALLS: deque[dict[str, Any]] = deque(maxlen=500)


def reset_diagnostics_state() -> None:
    with _ACTIVITY_LOCK:
        _ACTIVE_CALLS.clear()
        _FINISHED_CALLS.clear()
    with _ERROR_LOCK:
        _RECENT_ERRORS.clear()
    global _slot_store
    with _slot_store_lock:
        _slot_store = None


def begin_live_activity(
    *,
    model: str,
    caller: str | None = None,
    account_id: str = "",
    account_name: str = "",
    channel: str = "pg",
    protocol: str = "openai",
    stream: bool = False,
) -> str:
    blocked = _known_secrets()
    act_id = f"req_{secrets.token_hex(6)}"
    now = time.time()
    entry = {
        "id": act_id,
        "ts": now,
        "time": time.strftime("%H:%M:%S", time.localtime(now)),
        "caller": safe_caller_label(
            caller if caller is not None else current_request_caller(),
            "default",
            blocked,
        ),
        "protocol": protocol,
        "model": redact_secrets(model, blocked),
        "account_id": account_id or None,
        "account_name": safe_caller_label(account_name, "", blocked),
        "channel": "ge" if account_id == "GE-VPS" else channel,
        "stream": bool(stream),
        "status": "active",
        "http_status": None,
        "duration_ms": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "error": None,
    }
    with _ACTIVITY_LOCK:
        _ACTIVE_CALLS[act_id] = entry
    return act_id


def switch_live_account(act_id: str, account_id: str, name: str) -> None:
    label = redact_secrets(name)
    with _ACTIVITY_LOCK:
        if entry := _ACTIVE_CALLS.get(act_id):
            entry.update(account_id=account_id, account_name=label)


def finish_live_activity(
    act_id: str,
    *,
    status: str = "ok",
    http_status: int = 200,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    reasoning_tokens: int = 0,
    cached_tokens: int = 0,
    total_tokens: int = 0,
    error: str | None = None,
    account_id: str | None = None,
) -> None:
    now = time.time()
    blocked = _known_secrets()
    with _ACTIVITY_LOCK:
        entry = _ACTIVE_CALLS.pop(act_id, None)
        if entry is None:
            return
        dur = round(max(0.0, (now - float(entry["ts"])) * 1000.0), 1)
        entry["status"] = status
        entry["http_status"] = int(http_status)
        entry["duration_ms"] = dur
        entry["prompt_tokens"] = max(0, int(prompt_tokens or 0))
        entry["completion_tokens"] = max(0, int(completion_tokens or 0))
        entry["total_tokens"] = max(
            0, int(total_tokens or (prompt_tokens + completion_tokens))
        )
        entry["error"] = redact_secrets(error, blocked)[:500] if error else None
        if account_id:
            entry["account_id"] = account_id
        _FINISHED_CALLS.append(entry)

    append_usage_record(
        channel=entry["channel"],
        account_name=entry["account_name"],
        model=str(entry.get("model") or "unknown"),
        caller=str(entry.get("caller") or "default"),
        account_id=str(entry.get("account_id") or ""),
        protocol=str(entry.get("protocol") or "openai"),
        stream=bool(entry.get("stream")),
        status=status,
        http_status=http_status,
        duration_ms=dur,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
        cached_tokens=cached_tokens,
        total_tokens=total_tokens,
        ts=now,
        error_message=entry["error"],
    )


def get_pool_activity_snapshot(limit: int = 100) -> dict[str, Any]:
    """Return active count, totals, and recent items for `/api/pool/activity` & `Diag-Gateway.cmd`."""
    from aistudio_api.application.call_history import call_history_store
    from aistudio_api.application.cookie_keepalive import pg_inflight_count

    from .external_channel import ext_inflight_count
    from .ge_channel import ge_inflight_count

    safe_limit = max(1, min(500, int(limit or 100)))
    blocked = _known_secrets()

    with _ACTIVITY_LOCK:
        active_items = [dict(v) for v in _ACTIVE_CALLS.values()]
        finished_live = [dict(v) for v in _FINISHED_CALLS]

    history_query = call_history_store.query(limit=200, offset=0)
    raw_hist = history_query.get("items")
    hist_items: list[dict[str, Any]] = []
    if isinstance(raw_hist, list):
        for r in raw_hist:
            if not isinstance(r, dict):
                continue
            ts_val = 0.0
            raw_ts = r.get("timestamp")
            if isinstance(raw_ts, str) and raw_ts:
                with contextlib.suppress(ValueError):
                    ts_val = datetime.fromisoformat(raw_ts).timestamp()
            st_raw = str(r.get("status") or "success")
            mapped_status = "ok" if st_raw == "success" else "error"
            hist_items.append(
                {
                    "id": f"req_{r.get('id', '')}",
                    "ts": ts_val,
                    "caller": safe_caller_label(r.get("caller"), "default", blocked),
                    "status": mapped_status,
                    "http_status": int(r.get("http_status") or 200),
                    "model": redact_secrets(str(r.get("model") or ""), blocked),
                    "account_id": str(r.get("account_id") or "") or None,
                    "stream": bool(r.get("stream", False)),
                    "duration_ms": float(r.get("duration_ms") or 0.0),
                    "prompt_tokens": int(r.get("prompt_tokens") or 0),
                    "completion_tokens": int(r.get("completion_tokens") or 0),
                    "total_tokens": int(r.get("total_tokens") or 0),
                    "error": redact_secrets(str(r.get("error_message") or ""), blocked)
                    or None,
                }
            )

    merged = [*active_items, *finished_live, *hist_items]
    merged.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)

    ok_count = sum(1 for x in merged if x.get("status") == "ok")
    err_count = sum(1 for x in merged if x.get("status") not in ("ok", "active"))
    durations = [
        float(x["duration_ms"])
        for x in merged
        if isinstance(x.get("duration_ms"), (int, float))
        and float(x["duration_ms"]) > 0
    ]
    live_active = max(
        len(active_items),
        pg_inflight_count() + ge_inflight_count() + ext_inflight_count(),
    )

    return {
        "active": live_active,
        "capacity": 500,
        "totals": {
            "ok": ok_count,
            "error": err_count,
            "avg_ms": round(sum(durations) / len(durations), 1) if durations else 0.0,
        },
        "items": merged[:safe_limit],
    }


# ─── Bounded Failure Slots (`data/failure_slots/`) ───


def failure_slot_capacity() -> int:
    raw = os.getenv("AISTUDIO_FAILURE_SLOTS_PER_CALLER", "5")
    try:
        val = int(raw)
    except ValueError:
        val = 5
    return max(1, min(20, val))


def _clip(text: str, limit: int = 200) -> str:
    return (
        text
        if len(text) <= limit
        else f"{text[:limit]}…[已截断，原长 {len(text)} 字符]"
    )


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_dict_list(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


class PayloadSanitizer:
    def __init__(self, *, full_text: bool = False) -> None:
        self.full_text = full_text
        self.secrets = _known_secrets()
        self.images = 0
        self.markers: set[str] = set()

    def _omit_b64(self, mime: str, b64_len: int) -> str:
        if mime.lower().startswith("image/"):
            self.images += 1
        return f"<base64 omitted: mime={mime}, approx_bytes={b64_len * 3 // 4}>"

    def scrub_text(self, value: str) -> str:
        res = value
        if "data:" in res.lower():
            res = _IMAGE_DATA_RE.sub(
                lambda m: self._omit_b64(m[1], m.end(2) - m.start(2)), res
            )
        res = redact_secrets(res, self.secrets)
        if self.full_text:
            return re.sub(
                r"(?i)(?:\bBearer\s+|\b(?:api[_-]?key|authorization|(?:access_|refresh_|id_)?token|password|cookie|__Secure-\w+|SID|HSID|SSID|APISID|SAPISID)\s*[:=]\s*(?:Bearer\s+)?)[^\s,;]+",
                "***",
                res,
            )
        if "@" in res:
            res = _EMAIL_RE.sub(lambda m: m[0][0] + "***@" + m[0].split("@")[1], res)
        return _CREDENTIAL_TEXT_RE.sub("***", res)

    def clean(self, value: Any, *, inline: bool = False, depth: int = 0) -> Any:
        if depth > 64 and not self.full_text:
            return "[已截断过深的嵌套]"
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                safe_k = self.scrub_text(key_str)
                if _SECRET_KEY_RE.fullmatch(key_str):
                    out[safe_k] = "***"
                elif inline and key_str == "data" and isinstance(v, str):
                    mime = str(
                        value.get("mimeType") or value.get("mime_type") or "unknown"
                    )
                    out[safe_k] = self._omit_b64(
                        _clip(self.scrub_text(mime), 100), len(v)
                    )
                else:
                    out[safe_k] = self.clean(
                        v,
                        inline=key_str in ("inlineData", "inline_data"),
                        depth=depth + 1,
                    )
            return out
        if isinstance(value, list):
            return [self.clean(v, depth=depth + 1) for v in value]
        if isinstance(value, str):
            text = self.scrub_text(value)
            for marker_name, tags in _PRESET_MARKERS.items():
                if any(tag in text for tag in tags):
                    self.markers.add(marker_name)
            return text
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        return value


def _msg_chars(msg: dict[str, Any]) -> int:
    parts = msg.get("content", msg.get("parts"))
    if isinstance(parts, str):
        return len(parts)
    return sum(
        len(p["text"]) for p in _as_dict_list(parts) if isinstance(p.get("text"), str)
    )


def _brief(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
        return value if len(text) < 256 else _clip(text, 256)
    return _clip(value) if isinstance(value, str) else value


def inspect_request_payload(
    body: dict[str, Any],
    *,
    requested_model: str,
    resolved_model: str | None,
    stream: bool,
    fake_stream: bool = False,
    anti_truncation: bool = False,
    cleaner: PayloadSanitizer,
) -> dict[str, Any]:
    gc = _as_dict(body.get("generationConfig") or body.get("generation_config"))
    params: dict[str, Any] = {
        "dropped_penalties": False,
        "extra_fields": [
            _clip(str(k), 80) for k in body if k not in _STANDARD_PAYLOAD_FIELDS
        ][:40],
    }
    for canonical, camel in (
        ("temperature", "temperature"),
        ("top_p", "topP"),
        ("top_k", "topK"),
        ("max_tokens", "maxOutputTokens"),
        ("max_completion_tokens", "max_completion_tokens"),
        ("presence_penalty", "presencePenalty"),
        ("frequency_penalty", "frequencyPenalty"),
        ("reasoning_effort", "reasoningEffort"),
        ("thinking", "thinkingConfig"),
    ):
        for src in (body, gc):
            if canonical in src or camel in src:
                params[canonical] = _brief(src.get(canonical, src.get(camel)))
                break

    tool_names: list[str] = []
    tool_count = 0
    for tool in _as_dict_list(body.get("tools") or body.get("functions")):
        decls = _as_dict_list(
            tool.get("functionDeclarations") or tool.get("function_declarations")
        )
        for fn in decls or [_as_dict(tool.get("function")) or tool]:
            tool_count += 1
            if len(tool_names) < 20 and fn.get("name"):
                tool_names.append(_clip(str(fn["name"]), 120))

    rf = body.get("response_format")
    schema = _as_dict(
        _as_dict(rf).get("json_schema")
        or gc.get("responseSchema")
        or gc.get("response_schema")
        or gc.get("responseJsonSchema")
    )
    messages = _as_dict_list(body.get("messages") or body.get("contents"))
    system = body.get("systemInstruction") or body.get("system_instruction")
    roles = ["system"] if system else []
    for m in messages:
        role = _clip(str(m.get("role") or "user"), 20)
        if not roles or role != roles[-1]:
            roles.append(role)
    if len(roles) > 24:
        roles = [*roles[:4], "…", *roles[-19:]]
    sys_chars = len(system) if isinstance(system, str) else _msg_chars(_as_dict(system))

    return {
        "requested_model": _clip(
            cleaner.scrub_text(requested_model or str(body.get("model") or ""))
        ),
        "resolved_model": _clip(cleaner.scrub_text(resolved_model))
        if resolved_model
        else None,
        "gateway_flags": {
            "stream": stream,
            "fake_stream": fake_stream,
            "anti_truncation": anti_truncation,
            "auto_yield_reason": None,
        },
        "client_params": params,
        "tools_and_schema": {
            "tool_count": tool_count,
            "tool_names": tool_names,
            "tool_choice": _brief(
                body.get("tool_choice")
                or body.get("toolConfig")
                or body.get("tool_config")
            ),
            "response_format_type": _brief(
                (rf if isinstance(rf, str) else _as_dict(rf).get("type"))
                or gc.get("responseMimeType")
                or gc.get("response_mime_type")
            ),
            "json_schema_name": _brief(schema.get("name") or schema.get("title")),
        },
        "message_topology": {
            "message_count": len(messages),
            "role_preview": roles,
            "text_chars": sys_chars + sum(_msg_chars(m) for m in messages),
            "image_count": cleaner.images,
            "detected_markers": sorted(cleaner.markers),
        },
    }


def _shrink_value(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return _clip(value, limit)
    if isinstance(value, list):
        return [_shrink_value(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: _shrink_value(v, limit) for k, v in value.items()}
    return value


def _encode_bounded_slot(record: dict[str, Any]) -> bytes:
    def _dump(obj_val: dict[str, Any]) -> bytes:
        return json.dumps(obj_val, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8", errors="replace"
        )

    data = _dump(record)
    if len(data) <= MAX_SLOT_BYTES:
        return data

    body = dict(_as_dict(record.get("request_payload")))
    note = {"original_bytes": len(data), "omitted_messages": 0}
    record["truncation"] = note
    hist_key = "messages" if "messages" in body else "contents"
    history = body.get(hist_key)
    if isinstance(history, list) and len(history) > 5:
        note["omitted_messages"] = len(history) - 4
        body[hist_key] = [
            history[0],
            {"_omitted_history": note["omitted_messages"]},
            *history[-3:],
        ]
        record["request_payload"] = body
        data = _dump(record)
        if len(data) <= MAX_SLOT_BYTES:
            return data

    for lim in (50_000, 10_000, 1_500):
        record["request_payload"] = _shrink_value(body, lim)
        data = _dump(record)
        if len(data) <= MAX_SLOT_BYTES:
            return data

    record["request_payload"] = {
        "_truncated": "结构超出单槽上限，已省略请求体",
        **note,
    }
    return _dump(record)


class FailureSlotStore:
    """Bounded per-caller failure snapshots on disk (`data/failure_slots/`)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.RLock()
        self._index: dict[str, dict[str, Any]] = {}
        self._loaded = False

    def _remove(self, slot_id: str) -> None:
        (self.root / f"{slot_id}.json").unlink(missing_ok=True)
        self._index.pop(slot_id, None)

    def _trim(self) -> None:
        counts: dict[str, int] = {}
        cap = failure_slot_capacity()
        ordered = sorted(
            self._index.values(), key=lambda r: float(r.get("ts") or 0.0), reverse=True
        )
        for row in ordered:
            caller = str(row.get("caller") or "default")
            counts[caller] = counts.get(caller, 0) + 1
            if counts[caller] > cap:
                self._remove(str(row["slot_id"]))

    def load(self) -> None:
        with self._lock:
            if self._loaded:
                return
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name == "posix":
                with contextlib.suppress(OSError):
                    self.root.chmod(0o700)
            for path in self.root.glob("slot_*.json"):
                try:
                    if path.is_symlink() or path.stat().st_size > MAX_SLOT_BYTES:
                        continue
                    if os.name == "posix":
                        path.chmod(0o600)
                    row = json.loads(path.read_bytes())
                    if (
                        not isinstance(row, dict)
                        or row.get("slot_id") != path.stem
                        or not isinstance(row.get("caller"), str)
                        or not isinstance(row.get("ts"), (int, float))
                    ):
                        continue
                    row.pop("request_payload", None)
                    self._index[path.stem] = row
                except Exception:
                    logger.warning("跳过损坏的失败快照: %s", path.name)
            self._trim()
            self._loaded = True

    def save(self, row: dict[str, Any]) -> str:
        slot_id = f"slot_{secrets.token_hex(12)}"
        full_row = dict(row, slot_id=slot_id)
        raw_bytes = _encode_bounded_slot(full_row)
        summary_row = {k: v for k, v in full_row.items() if k != "request_payload"}
        with self._lock:
            self.load()
            fd, tmp_name = tempfile.mkstemp(dir=self.root)
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw_bytes)
                    fh.flush()
                    os.fsync(fh.fileno())
                if os.name == "posix":
                    tmp_path.chmod(0o600)
                tmp_path.replace(self.root / f"{slot_id}.json")
            finally:
                tmp_path.unlink(missing_ok=True)
            self._index[slot_id] = summary_row
            self._trim()
        return slot_id

    def summaries(self) -> dict[str, Any]:
        with self._lock:
            self.load()
            groups: dict[str, list[dict[str, Any]]] = {}
            for row in sorted(
                self._index.values(),
                key=lambda r: float(r.get("ts") or 0.0),
                reverse=True,
            ):
                groups.setdefault(str(row["caller"]), []).append(dict(row))
            return {
                "capacity": failure_slot_capacity(),
                "groups": [
                    {"caller": caller, "items": items}
                    for caller, items in groups.items()
                ],
            }

    def detail(self, slot_id: str) -> dict[str, Any] | None:
        clean_id = (slot_id or "").strip()
        if not re.fullmatch(r"slot_[0-9a-f]{24}", clean_id):
            return None
        with self._lock:
            self.load()
            if clean_id not in self._index:
                return None
            target = self.root / f"{clean_id}.json"
            if not target.is_file() or target.is_symlink():
                return None
            return json.loads(target.read_bytes())

    def clear(self, caller: str | None = None) -> int:
        with self._lock:
            self.load()
            target_ids = [
                sid
                for sid, row in self._index.items()
                if caller is None or row.get("caller") == caller
            ]
            for sid in target_ids:
                self._remove(sid)
            return len(target_ids)


_slot_store: FailureSlotStore | None = None
_slot_store_lock = threading.Lock()


def get_failure_slot_store() -> FailureSlotStore:
    global _slot_store
    root = get_effective_data_dir() / "failure_slots"
    with _slot_store_lock:
        if _slot_store is None or _slot_store.root != root:
            _slot_store = FailureSlotStore(root)
        return _slot_store


def record_failure_slot(
    *,
    failure_kind: str,
    caller: str | None,
    protocol: str,
    path: str,
    requested_model: str,
    resolved_model: str | None = None,
    stream: bool = False,
    duration_ms: float = 0.0,
    http_status: int = 500,
    error_code: str | None = None,
    error_message: str | None = None,
    finish_reason: str | None = None,
    account_id: str | None = None,
    request_payload: dict[str, Any] | None = None,
    upstream_body: str | None = None,
) -> str | None:
    """Persist a sanitized failure slot snapshot (max 5 per caller)."""
    if failure_kind not in {
        "http_error",
        "stream_error",
        "empty_or_blocked",
        "aborted_timeout",
        "aborted_partial",
    }:
        failure_kind = "http_error"

    cleaner = PayloadSanitizer()
    cleaned_payload = _as_dict(cleaner.clean(request_payload or {}))
    clean_model = requested_model or str(cleaned_payload.get("model") or "")
    anti = "抗截断" in clean_model
    fake = "假流式" in clean_model or (stream and anti)
    inspection = inspect_request_payload(
        cleaned_payload,
        requested_model=clean_model,
        resolved_model=resolved_model or clean_model,
        stream=stream,
        fake_stream=fake,
        anti_truncation=anti,
        cleaner=cleaner,
    )
    now = time.time()
    safe_caller = safe_caller_label(
        caller if caller is not None else current_request_caller(),
        "default",
        cleaner.secrets,
    )
    row = {
        "ts": now,
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "caller": safe_caller,
        "protocol": protocol,
        "path": _clip(cleaner.scrub_text(path), 512),
        "failure_kind": failure_kind,
        "duration_ms": round(max(0.0, float(duration_ms)), 1),
        "inspection": inspection,
        "request_payload": cleaned_payload,
        "error_context": {
            "http_status": int(http_status),
            "error_code": _clip(cleaner.scrub_text(str(error_code)), 120)
            if error_code
            else None,
            "error_message": _clip(cleaner.scrub_text(str(error_message)), 600)
            if error_message
            else None,
            "finish_reason": _clip(cleaner.scrub_text(str(finish_reason)), 80)
            if finish_reason
            else None,
            "account_id": _clip(cleaner.scrub_text(str(account_id)), 120)
            if account_id
            else None,
            "upstream_body": _clip(cleaner.scrub_text(str(upstream_body)), 2048)
            if upstream_body
            else None,
        },
    }
    try:
        from . import call_journal

        slot_id = get_failure_slot_store().save(row)
        call_journal.failure(
            slot_id, row["error_context"]["error_message"], http_status
        )
        return slot_id
    except Exception as exc:
        logger.warning("保存失败槽快照异常: %s", exc)
        return None


# ─── Usage Analytics Summary (`GET /api/distribution/analytics?days=7`) ───


def get_usage_analytics(days: int = 7) -> dict[str, Any]:
    safe_days = max(1, min(90, int(days or 7)))
    now = time.time()
    cutoff = now - safe_days * 86400.0
    usage_path = get_effective_data_dir() / "usage.jsonl"

    rows: list[dict[str, Any]] = []
    if usage_path.is_file():
        try:
            for line in usage_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                text = line.strip()
                if not text:
                    continue
                with contextlib.suppress(ValueError):
                    parsed = json.loads(text)
                    if (
                        isinstance(parsed, dict)
                        and float(parsed.get("ts") or 0) >= cutoff
                    ):
                        rows.append(parsed)
        except OSError:
            pass

    if not rows:
        from aistudio_api.application.call_history import call_history_store

        q = call_history_store.query(limit=200, offset=0)
        raw_items = q.get("items")
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                ts_val = now
                raw_ts = item.get("timestamp")
                if isinstance(raw_ts, str) and raw_ts:
                    with contextlib.suppress(ValueError):
                        ts_val = datetime.fromisoformat(raw_ts).timestamp()
                if ts_val < cutoff:
                    continue
                m = str(item.get("model") or "unknown")
                is_ge = m.startswith("ge/") or item.get("account_id") == "GE-VPS"
                rows.append(
                    {
                        "channel": "ge" if is_ge else "pg",
                        "caller": safe_caller_label(item.get("caller"), "default"),
                        "model": m,
                        "base_model": m,
                        "ts": ts_val,
                        "status": "ok" if item.get("status") == "success" else "error",
                        "prompt_tokens": int(item.get("prompt_tokens") or 0),
                        "completion_tokens": int(item.get("completion_tokens") or 0),
                        "reasoning_tokens": int(item.get("reasoning_tokens") or 0),
                        "total_tokens": int(item.get("total_tokens") or 0),
                    }
                )

    totals = {
        "requests": 0,
        "ok": 0,
        "error": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }
    by_channel: dict[str, dict[str, int]] = {
        "pg": {"requests": 0, "ok": 0, "error": 0, "total_tokens": 0},
        "ge": {"requests": 0, "ok": 0, "error": 0, "total_tokens": 0},
        "ext": {"requests": 0, "ok": 0, "error": 0, "total_tokens": 0},
    }
    by_caller_map: dict[str, dict[str, Any]] = {}
    by_model_map: dict[tuple[str, str], dict[str, Any]] = {}
    daily_map: dict[str, dict[str, Any]] = {}

    for r in rows:
        ch = r["channel"] if r.get("channel") in by_channel else "pg"
        st_ok = r.get("status") == "ok"
        pt = int(r.get("prompt_tokens") or 0)
        ct = int(r.get("completion_tokens") or 0)
        rt = int(r.get("reasoning_tokens") or 0)
        tt = int(r.get("total_tokens") or (pt + ct + rt))
        caller_name = str(r.get("caller") or "default")
        model_name = str(r.get("base_model") or r.get("model") or "unknown")
        ts_val = float(r.get("ts") or now)
        day_str = datetime.fromtimestamp(ts_val, _BJT).date().isoformat()

        totals["requests"] += 1
        totals["ok" if st_ok else "error"] += 1
        totals["prompt_tokens"] += pt
        totals["completion_tokens"] += ct
        totals["reasoning_tokens"] += rt
        totals["total_tokens"] += tt

        c_bucket = by_channel[ch]
        c_bucket["requests"] += 1
        c_bucket["ok" if st_ok else "error"] += 1
        c_bucket["total_tokens"] += tt

        caller_agg = by_caller_map.setdefault(
            caller_name,
            {
                "caller": caller_name,
                "requests": 0,
                "ok": 0,
                "error": 0,
                "total_tokens": 0,
            },
        )
        caller_agg["requests"] += 1
        caller_agg["ok" if st_ok else "error"] += 1
        caller_agg["total_tokens"] += tt

        m_agg = by_model_map.setdefault(
            (ch, model_name),
            {
                "channel": ch,
                "model": model_name,
                "requests": 0,
                "ok": 0,
                "error": 0,
                "total_tokens": 0,
            },
        )
        m_agg["requests"] += 1
        m_agg["ok" if st_ok else "error"] += 1
        m_agg["total_tokens"] += tt

        d_agg = daily_map.setdefault(
            day_str,
            {
                "date": day_str,
                "pg_requests": 0,
                "ge_requests": 0,
                "ext_requests": 0,
                "total_tokens": 0,
            },
        )
        d_agg[f"{ch}_requests"] += 1
        d_agg["total_tokens"] += tt

    return {
        "days": safe_days,
        "generated_at": datetime.now(UTC).isoformat(),
        "totals": totals,
        "by_channel": by_channel,
        "by_caller": sorted(
            by_caller_map.values(), key=lambda x: x["requests"], reverse=True
        ),
        "by_model": sorted(
            by_model_map.values(), key=lambda x: x["requests"], reverse=True
        ),
        "daily_series": sorted(daily_map.values(), key=lambda x: x["date"]),
    }
