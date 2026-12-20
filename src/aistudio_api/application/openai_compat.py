"""Stateless Chat Completions translation over the Gemini protocol."""

from __future__ import annotations

import base64
import contextlib
import json
import time
import uuid
from collections.abc import Mapping
from typing import Any

from aistudio_api.api.response_models import GeminiGenerateContentResponse
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application.chat_content_normalizer import _is_youtube_url
from aistudio_api.application.error_classifier import (
    BLOCKED_FINISH_REASONS,
    BLOCKED_REASONS,
    EMPTY_OUTPUT_TYPE,
)
from aistudio_api.application.model_catalog import resolve_generation_target
from aistudio_api.application.structured_antitrunc import validate_request
from aistudio_api.infrastructure.gateway.wire_types import (
    MISSING_SIGNATURE,
    decode_wire_base64_bytes,
)

Obj = dict[str, Any]


def _object(value: object) -> Obj:
    return value if isinstance(value, dict) else {}


def _items(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def resolve_model_id(raw_model: str | None) -> str:
    model = (
        raw_model.strip().removeprefix("models/") if isinstance(raw_model, str) else ""
    )
    if not model:
        raise ValueError("model is required")
    return model


def _content_parts(content: object) -> list[Obj]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts: list[Obj] = []
    for item in _items(content):
        part = _object(item)
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            if part.get("text"):
                parts.append({"text": part["text"]})
        elif kind in ("image_url", "input_image"):
            source = part.get("image_url", part.get("input_image"))
            url = source if isinstance(source, str) else _object(source).get("url", "")
            if not isinstance(url, str):
                raise ValueError("Expected image_url string")
            if _is_youtube_url(url):
                parts.append({"fileData": {"fileUri": url, "mimeType": "video/mp4"}})
            else:
                header, sep, data = url.partition(",")
                if not (
                    sep and header.startswith("data:") and header.endswith(";base64")
                ):
                    raise ValueError("Expected a base64 data URL or YouTube URL")
                parts.append({"inlineData": {"mimeType": header[5:-7], "data": data}})
        elif kind == "input_audio":
            audio = _object(part.get("input_audio"))
            fmt = audio.get("format", "wav")
            parts.append(
                {
                    "inlineData": {
                        "mimeType": "audio/mpeg" if fmt == "mp3" else f"audio/{fmt}",
                        "data": audio.get("data"),
                    }
                }
            )
        else:
            raise ValueError(f"Unsupported content type: {kind}")
    return parts


def _decode_tool_call_id(value: str) -> tuple[str, str | None]:
    raw, sep, encoded = value.rpartition("--sig-")
    if sep and raw and encoded:
        try:
            sig = decode_wire_base64_bytes(encoded).decode("utf-8")
        except ValueError:
            pass
        else:
            return raw, sig
    return value, None


def _history_call(call: Obj, names: dict[str, str]) -> Obj:
    fn = _object(call.get("function"))
    name = fn.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Missing tool call name")
    args = fn.get("arguments") or {}
    if isinstance(args, str):
        args = json.loads(args)
    call_id, embedded = _decode_tool_call_id(str(call.get("id") or ""))
    google = _object(_object(call.get("extra_content")).get("google"))
    sig = (
        google.get("thought_signature")
        or call.get("thought_signature")
        or call.get("thoughtSignature")
        or embedded
    )
    if call_id:
        names[call_id] = name
    return {
        "functionCall": {"name": name, "id": call_id or None, "args": args},
        "thoughtSignature": sig,
    }


def _history(payload: Obj, *, preserve_roles: bool = False) -> Obj:
    instructions: list[list[Obj]] = []
    turns: list[Obj] = []
    names: dict[str, str] = {}
    for item in _items(payload.get("messages")):
        msg = _object(item)
        role = msg.get("role")
        if preserve_roles and role == "model":
            role = "assistant"
        if role not in ("system", "developer", "user", "assistant", "tool", "function"):
            raise ValueError(f"Unsupported message role: {role}")
        result = role in ("tool", "function")
        if result:
            call_id, _ = _decode_tool_call_id(str(msg.get("tool_call_id") or ""))
            name = names.get(call_id) or msg.get("name")
            if not name:
                raise ValueError("Tool result has no matching function")
            content = msg.get("content")
            if isinstance(content, str):
                with contextlib.suppress(ValueError):
                    content = json.loads(content)
            response = content if isinstance(content, dict) else {"result": content}
            parts = [
                {
                    "functionResponse": {
                        "name": name,
                        "id": call_id or None,
                        "response": response,
                    }
                }
            ]
        else:
            parts = _content_parts(msg.get("content"))
            if role == "assistant":
                calls = _items(msg.get("tool_calls"))
                if not calls and msg.get("function_call"):
                    calls = [{"function": msg["function_call"]}]
                parts.extend(_history_call(_object(call), names) for call in calls)
        if not parts:
            continue
        if not turns and role in ("system", "developer"):
            instructions.append(parts)
            continue
        target = "model" if role == "assistant" else "user"
        if preserve_roles:
            # Keep the final prefill distinct until request normalization.
            turns.append({"role": role, "parts": parts})
            continue
        # Only coalesce like turns. Tool responses need a dedicated user turn.
        if (
            turns
            and turns[-1]["role"] == target
            and ("functionResponse" in turns[-1]["parts"][0]) == result
        ):
            turns[-1]["parts"].extend(parts)
        else:
            turns.append({"role": target, "parts": parts})
    if not turns and instructions and not preserve_roles:
        turns.append({"role": "user", "parts": instructions.pop()})
    if not turns and not preserve_roles:
        raise ValueError("messages must contain at least one non-empty message")
    request: Obj = {"contents": turns}
    if instructions:
        request["systemInstruction"] = {
            "role": "user",
            "parts": [p for group in instructions for p in group],
        }
    return request


def _tools(payload: Obj) -> Obj:
    choice = payload.get("tool_choice", payload.get("function_call"))
    result: Obj = {}
    name = None
    if choice is not None:
        if isinstance(choice, dict):
            if "tool_choice" in payload:
                if choice.get("type") != "function":
                    raise ValueError("Invalid tool_choice type")
                name = _object(choice.get("function")).get("name")
            else:
                name = choice.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("tool_choice requires a function name")
            config = {"mode": "ANY", "allowedFunctionNames": [name]}
        else:
            mode = str(choice).upper()
            if mode not in ("AUTO", "REQUIRED", "ANY", "NONE"):
                raise ValueError("Invalid tool_choice")
            config = {"mode": "ANY" if mode == "REQUIRED" else mode}
        result["toolConfig"] = {"functionCallingConfig": config}
        if config["mode"] == "NONE":
            return {**result, "tools": []}
    declarations = list(_items(payload.get("functions")))
    search = payload.get("web_search_options") is not None
    for tool in _items(payload.get("tools")):
        if _object(tool).get("type") in ("web_search", "web_search_preview"):
            search = True
        elif _object(tool).get("function"):
            declarations.append(tool["function"])
        else:
            raise ValueError("Unsupported tool declaration")
    if name is not None and not any(
        _object(fn).get("name") == name for fn in declarations
    ):
        raise ValueError("tool_choice names an undeclared function")
    tools: list[Obj] = []
    if declarations:
        if any(not _object(fn).get("name") for fn in declarations):
            raise ValueError("Function name is required")
        tools.append({"functionDeclarations": declarations})
    if search:
        tools.append({"googleSearch": {}})
    if (
        tools
        or payload.get("tools") is not None
        or payload.get("functions") is not None
    ):
        result["tools"] = tools
    return result


def _thinking(options: Obj, generation: Obj) -> Obj | list[Any] | None:
    config: Obj = {}
    effort = options.get("reasoning_effort", options.get("reasoningEffort"))
    disabled = False
    for key in ("reasoning", "thinking"):
        value = options.get(key)
        obj = _object(value)
        disabled |= (
            value is False
            or obj.get("enabled") is False
            or obj.get("type") == "disabled"
        )
        if isinstance(value, str):
            effort = value
        for field in ("effort", "level", "thinking_level", "thinkingLevel"):
            if obj.get(field) is not None:
                effort = obj[field]
        for field in (
            "max_tokens",
            "budget_tokens",
            "budget",
            "thinking_budget",
            "thinkingBudget",
        ):
            if obj.get(field) is not None:
                config["thinkingBudget"] = obj[field]
        if obj.get("exclude") is True or obj.get("include_thoughts") is False:
            config["includeThoughts"] = False
    if isinstance(effort, str) and effort.lower() not in ("auto", "dynamic", "enabled"):
        low_effort = effort.strip().lower()
        if low_effort == "max":
            config["thinkingLevel"] = "HIGH"
        elif low_effort == "min":
            config["thinkingLevel"] = "MINIMAL"
        else:
            config["thinkingLevel"] = low_effort.upper()
    for src in (generation, options):
        explicit = src.get("thinkingConfig", src.get("thinking_config"))
        if isinstance(explicit, list):
            if not disabled and options.get("include_thoughts") is not False:
                return explicit
            explicit = dict(
                zip(
                    ("mode", "thinkingBudget", "unused", "thinkingLevel"),
                    explicit,
                    strict=False,
                )
            )
        for source in (src, _object(explicit)):
            for snake, camel in (
                ("thinking_level", "thinkingLevel"),
                ("thinking_budget", "thinkingBudget"),
                ("include_thoughts", "includeThoughts"),
            ):
                if (param := source.get(camel, source.get(snake))) is not None:
                    config[camel] = param
        for field in ("mode", "budget", "level"):
            if field in _object(explicit):
                config[field] = _object(explicit)[field]
    if disabled:
        config = {"thinkingLevel": "NONE", "includeThoughts": False}
    if options.get("include_thoughts") is False:
        config["includeThoughts"] = False
    return config or None


def openai_request_to_gemini(
    payload: Obj, model_id: str
) -> GeminiGenerateContentRequest:
    resolve_model_id(model_id)
    extra = _object(payload.get("extra_body"))
    options = {
        **extra,
        **_object(extra.get("google")),
        **_object(payload.get("google")),
        **payload,
    }
    anti = resolve_generation_target(model_id).channel_mode == "anti_truncation"
    if anti:
        validate_request(options, openai=True)
    generation = _object(
        options.get("generationConfig", options.get("generation_config"))
    ).copy()
    for dead_key in (
        "responseLogprobs",
        "response_logprobs",
        "logprobs",
        "presencePenalty",
        "presence_penalty",
        "frequencyPenalty",
        "frequency_penalty",
    ):
        generation.pop(dead_key, None)
    for source, target in (
        ("temperature", "temperature"),
        ("top_p", "topP"),
        ("top_k", "topK"),
        ("seed", "seed"),
        ("max_tokens", "maxOutputTokens"),
        ("max_completion_tokens", "maxOutputTokens"),
        ("modalities", "responseModalities"),
    ):
        val = options.get(source)
        if val is None:
            continue
        if target in ("topK", "maxOutputTokens") and isinstance(val, int | float) and not isinstance(val, bool) and val <= 0:
            continue
        generation[target] = val
    raw_top_k = generation.get("topK", generation.get("top_k"))
    if isinstance(raw_top_k, int | float) and not isinstance(raw_top_k, bool) and raw_top_k <= 0:
        generation.pop("topK", None)
        generation.pop("top_k", None)
    raw_max_out = generation.get("maxOutputTokens", generation.get("max_output_tokens"))
    if isinstance(raw_max_out, int | float) and not isinstance(raw_max_out, bool) and raw_max_out <= 0:
        generation.pop("maxOutputTokens", None)
        generation.pop("max_output_tokens", None)
    raw_seed = generation.get("seed")
    if isinstance(raw_seed, int) and not isinstance(raw_seed, bool):
        if raw_seed < 0:
            generation.pop("seed", None)
        elif raw_seed > 0x7FFFFFFF:
            generation["seed"] = raw_seed & 0x7FFFFFFF
    stop = options.get("stop")
    if stop is not None:
        raw_stops = [stop] if isinstance(stop, str) else stop
        if isinstance(raw_stops, list):
            clean_stops = [s for s in raw_stops if isinstance(s, str) and s]
            if clean_stops:
                generation["stopSequences"] = clean_stops
            else:
                generation.pop("stopSequences", None)
                generation.pop("stop_sequences", None)
        else:
            generation["stopSequences"] = raw_stops
    fmt = options.get("response_format")
    if fmt is not None:
        kind = fmt if isinstance(fmt, str) else _object(fmt).get("type")
        if kind not in ("text", "json_object", "json_schema"):
            raise ValueError("Invalid response_format")
        generation["responseMimeType"] = (
            "text/plain" if kind == "text" else "application/json"
        )
        generation.pop("responseSchema", None)
        generation.pop("response_schema", None)
        if kind == "json_schema":
            schema = _object(_object(fmt).get("json_schema")).get("schema")
            if not isinstance(schema, dict):
                raise ValueError("response_format.json_schema.schema is required")
            generation["responseSchema"] = schema
    if thinking := _thinking(options, generation):
        generation["thinkingConfig"] = thinking
    return GeminiGenerateContentRequest.model_validate(
        {
            **_history(payload, preserve_roles=anti),
            **({"type": options.get("type")} if anti else {}),
            **({} if anti else _tools(options)),
            "generationConfig": generation or None,
            "safetySettings": options.get(
                "safetySettings", options.get("safety_settings")
            ),
        }
    )


def extract_custom_error_meta(
    exc: Exception,
) -> tuple[str | None, str | int | None]:
    detail = getattr(exc, "detail", None)
    if not isinstance(detail, dict):
        return None, None
    raw_type = detail.get("type")
    raw_code = detail.get("code")
    err_type = str(raw_type) if isinstance(raw_type, str) and raw_type else None
    err_code: str | int | None = (
        raw_code
        if isinstance(raw_code, (str, int)) and not isinstance(raw_code, bool)
        else None
    )
    return err_type, err_code


_ERROR_STATUS_BY_LABEL: dict[str, int] = {
    "invalid_argument": 400,
    "invalid_request": 400,
    "invalid_request_error": 400,
    "bad_request": 400,
    "unauthenticated": 401,
    "invalid_api_key": 401,
    "authentication_error": 401,
    "permission_denied": 403,
    "permission_error": 403,
    "model_not_allowed": 403,
    "not_found": 404,
    "model_not_found": 404,
    "resource_exhausted": 429,
    "rate_limit_exceeded": 429,
    "rate_limit_error": 429,
    "token_quota_exhausted": 429,
    "token_rate_limited": 429,
    "internal": 500,
    "server_error": 500,
    "upstream_error": 500,
    "unavailable": 502,
    EMPTY_OUTPUT_TYPE: 502,
    "deadline_exceeded": 504,
}


def parse_error_http_status(error: Mapping[str, Any], *, default: int = 500) -> int:
    """Safely extract an HTTP status code from an OpenAI or Gemini error payload without raising ValueError."""
    for field_name in ("code", "http_status", "status"):
        raw = error.get(field_name)
        if isinstance(raw, int) and not isinstance(raw, bool) and 100 <= raw <= 599:
            return raw
        if isinstance(raw, str):
            clean = raw.strip()
            if clean.isdigit():
                parsed = int(clean)
                if 100 <= parsed <= 599:
                    return parsed
    for field_name in ("status", "code", "type"):
        raw = error.get(field_name)
        if isinstance(raw, str):
            mapped = _ERROR_STATUS_BY_LABEL.get(raw.strip().lower())
            if mapped is not None:
                return mapped
    return default


def openai_error(
    status: int,
    message: str,
    *,
    empty_output: bool = False,
    error_type: str | None = None,
    error_code: str | int | None = None,
) -> Obj:
    if empty_output:
        return {"error": {"message": message, "type": EMPTY_OUTPUT_TYPE, "code": 502}}
    kind, code = {
        401: ("authentication_error", "invalid_api_key"),
        403: ("permission_error", "permission_denied"),
        404: ("invalid_request_error", "model_not_found"),
        429: ("rate_limit_error", "rate_limit_exceeded"),
    }.get(
        status,
        ("server_error", "upstream_error")
        if status >= 500
        else ("invalid_request_error", "invalid_request"),
    )
    return {
        "error": {
            "message": message,
            "type": error_type or kind,
            "param": None,
            "code": error_code if error_code is not None else code,
        }
    }


def openai_annotations(metadata: Obj, parts: list[Obj]) -> list[Obj]:
    """Gemini segments use per-part UTF-8 byte offsets. Chat uses code points."""
    chunks = _items(metadata.get("groundingChunks"))
    visible: dict[int, tuple[bytes, int]] = {}
    offset = 0
    for i, part in enumerate(parts):
        text = part.get("text")
        if isinstance(text, str) and not part.get("thought"):
            visible[i] = (text.encode(), offset)
            offset += len(text)
    full_visible = (b"".join(data for data, _ in visible.values()), 0)
    annotations: list[Obj] = []
    seen: set[tuple[str, str, int, int]] = set()
    for raw in _items(metadata.get("groundingSupports")):
        support = _object(raw)
        segment = _object(support.get("segment"))
        index = segment.get("partIndex", 0)
        start = segment.get("startIndex", 0)
        end = segment.get("endIndex")
        if (
            not isinstance(index, int)
            or not isinstance(start, int)
            or not isinstance(end, int)
        ):
            continue
        target = visible.get(index)
        expected = segment.get("text")
        targets = [target] if target else []
        # Frame-local offsets can refer to the full answer after signature frames.
        if full_visible[0] and (
            expected or (index == 0 and not (target and target[0]))
        ):
            targets.append(full_visible)
        for data, base in targets:
            if not 0 <= start < end <= len(data):
                continue
            try:
                fragment = data[start:end].decode()
                lower = base + len(data[:start].decode())
            except UnicodeDecodeError:
                continue
            if not expected or expected == fragment:
                break
        else:
            continue
        upper = lower + len(fragment)
        for slot in _items(support.get("groundingChunkIndices")):
            if not isinstance(slot, int) or not 0 <= slot < len(chunks):
                continue
            web = _object(_object(chunks[slot]).get("web"))
            url = web.get("uri")
            title = str(web.get("title") or "")
            if (
                not isinstance(url, str)
                or not url
                or (url, title, lower, upper) in seen
            ):
                continue
            seen.add((url, title, lower, upper))
            annotations.append(
                {
                    "type": "url_citation",
                    "url_citation": {
                        "url": url,
                        "title": title,
                        "start_index": lower,
                        "end_index": upper,
                    },
                }
            )
    return annotations


def _tool_call(fn: Obj, sig: str | None) -> Obj:
    call_id = fn.get("id") or f"call_{uuid.uuid4().hex}"
    call: Obj = {
        "id": call_id,
        "type": "function",
        "function": {
            "name": fn["name"],
            "arguments": json.dumps(
                fn.get("args") or {}, ensure_ascii=False, separators=(",", ":")
            ),
        },
    }
    if sig and sig != MISSING_SIGNATURE:
        encoded = base64.urlsafe_b64encode(sig.encode()).decode().rstrip("=")
        call["id"] = f"{call_id}--sig-{encoded}"
        call["extra_content"] = {"google": {"thought_signature": sig}}
    return call


def _usage(metadata: Obj) -> Obj:
    return {
        "prompt_tokens": metadata.get("promptTokenCount", 0),
        "completion_tokens": metadata.get("candidatesTokenCount", 0)
        + metadata.get("thoughtsTokenCount", 0),
        "total_tokens": metadata.get("totalTokenCount", 0),
        "completion_tokens_details": {
            "reasoning_tokens": metadata.get("thoughtsTokenCount", 0)
        },
        "prompt_tokens_details": {
            "cached_tokens": metadata.get("cachedContentTokenCount", 0)
        },
    }


def _finish(reason: str, calls: int, feedback: Obj) -> str:
    if reason in BLOCKED_FINISH_REASONS or feedback.get("blockReason"):
        return "stop"
    if reason in BLOCKED_REASONS:
        return "content_filter"
    if reason == "MAX_TOKENS":
        return "length"
    if reason == "STOP":
        return "tool_calls" if calls else "stop"
    return reason.lower()


class ChatCompletion:
    """One response's ID, incremental tool indices and citation text."""

    def __init__(self, model: str, *, stream: bool, include_usage: bool = True):
        self.header: Obj = {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion.chunk" if stream else "chat.completion",
            "created": int(time.time()),
            "model": model,
        }
        self.stream = stream
        self.include_usage = include_usage
        self.calls = 0
        self.parts: list[Obj] = []
        self.grounding: Obj = {}
        self.sent_role = False

    def _message(self, parts: list[Obj]) -> Obj:
        message: Obj = {}
        for part in parts:
            thought = part.get("thought")
            text = part.get("text") or ""
            media = part.get("inlineData")
            if media:
                mime = str(media.get("mimeType") or "")
                if mime.lower().startswith("audio/"):
                    fmt = mime.split("/", 1)[1].split(";", 1)[0].strip().lower()
                    fmt = {"mpeg": "mp3", "x-wav": "wav"}.get(fmt, fmt)
                    message["audio"] = {"data": media["data"], "format": fmt}
                    if not self.stream:
                        message["audio"]["id"] = f"audio_{uuid.uuid4().hex[:12]}"
                else:
                    text += f"![media](data:{mime};base64,{media['data']})"
            if file := part.get("fileData"):
                text += file["fileUri"]
            if text:
                key = "reasoning_content" if thought else "content"
                message[key] = message.get(key, "") + text
            if fn := part.get("functionCall"):
                call = _tool_call(fn, part.get("thoughtSignature"))
                if self.stream:
                    call["index"] = self.calls
                self.calls += 1
                message.setdefault("tool_calls", []).append(call)
            if self.stream:
                self.parts.append(
                    {
                        "thought": thought,
                        "text": None if thought else part.get("text") or None,
                        "signed": bool(part.get("thoughtSignature")),
                    }
                )
        return message

    def _citation_parts(self) -> list[Obj]:
        """Reassemble text deltas at the same boundaries as the Wire parser."""
        # Keep empty slots for raw partIndex, without merging signature carriers into text.
        result: list[Obj] = []
        texts: list[str] = []
        previous = None
        for part in self.parts:
            if (
                previous is None
                or previous["signed"]
                or previous["thought"] != part["thought"]
                or (
                    not part["thought"]
                    and (previous["text"] is None or part["text"] is None)
                )
            ):
                if texts:
                    result[-1]["text"] = "".join(texts)
                    texts.clear()
                result.append({"thought": part["thought"]})
            if part["text"] is not None:
                texts.append(part["text"])
            previous = part
        if texts:
            result[-1]["text"] = "".join(texts)
        return result

    def convert(self, event: Obj) -> list[Obj]:
        if error := event.get("error"):
            err_obj = _object(error)
            empty = err_obj.get("type") == EMPTY_OUTPUT_TYPE
            status_int = parse_error_http_status(
                err_obj, default=502 if empty else 500
            )
            raw_code = err_obj.get("code")
            custom_code: str | None = (
                raw_code.strip()
                if isinstance(raw_code, str)
                and raw_code.strip()
                and not raw_code.strip().isdigit()
                else None
            )
            raw_type = err_obj.get("type")
            custom_type = (
                raw_type.strip()
                if isinstance(raw_type, str) and raw_type.strip()
                else None
            )
            return [
                openai_error(
                    status_int,
                    str(err_obj.get("message") or "stream error"),
                    empty_output=empty,
                    error_type=custom_type,
                    error_code=custom_code,
                )
            ]
        candidate = event["candidates"][0]
        parts = _object(candidate.get("content")).get("parts", [])
        message = self._message(parts)
        self.grounding = candidate.get("groundingMetadata") or self.grounding
        reason = candidate.get("finishReason")
        finish = None
        if reason:
            finish = _finish(reason, self.calls, _object(event.get("promptFeedback")))
            if self.grounding:
                refs = openai_annotations(
                    self.grounding, self._citation_parts() if self.stream else parts
                )
                if refs:
                    message["annotations"] = refs
        if not self.stream:
            message.setdefault("content", None)
        if not message and not finish:
            return []
        if not self.sent_role:
            message["role"] = "assistant"
            self.sent_role = True
        choice = {
            "index": 0,
            "delta" if self.stream else "message": message,
            "finish_reason": finish,
        }
        output: Obj = {**self.header, "choices": [choice]}
        if reason and self.include_usage:
            usage = _usage(_object(event.get("usageMetadata")))
            if self.stream:
                return [output, {**self.header, "choices": [], "usage": usage}]
            output["usage"] = usage
        return [output]


def gemini_response_to_openai(
    resp: GeminiGenerateContentResponse,
    *,
    requested_model: str,
    include_usage: bool = True,
) -> Obj:
    converter = ChatCompletion(
        requested_model, stream=False, include_usage=include_usage
    )
    return converter.convert(resp.model_dump(mode="json", exclude_none=True))[0]
