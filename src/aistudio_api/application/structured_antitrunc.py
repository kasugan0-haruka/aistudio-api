"""Single-field structured text for the opt-in generation channel."""

import json
import re
from collections.abc import AsyncGenerator, Callable
from typing import Any

from pydantic.alias_generators import to_camel

from aistudio_api.api import schemas
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application import model_catalog
from aistudio_api.application.chat_service import NormalizedGeminiRequest
from aistudio_api.domain.models import CandidatePart
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.wire_spec import JspbArray, SchemaIndex
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent, AistudioPart

_CONTINUE = re.compile(
    r"\[Continue your last message|Continue (?:your last message|the story) seamlessly|Current generation type:\s*continue\b",
    re.I,
)
_USER_END = re.compile(r"gemini-4|neon|carbon|hydrogen|helium|argon|3\.8-flash", re.I)
_ACTIONS = {"functionCall", "functionResponse", "executableCode", "codeExecutionResult"}
_NON_TEXT = ("tool_calls", "images", "candidate_part", "grounding_metadata")
_DESC = "Complete response text preserving all required formatting and tags verbatim."
Events = AsyncGenerator[tuple[str, object | None], None]


def _conflict(reason: str) -> ValueError:
    return ValueError(f"{reason}，无法使用 -抗截断 渠道，请改选 -流式 / -假流式。")


def _bound(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            _bound(v) if to_camel(k) in ("functionCallingConfig", "mode") else bool(v)
            for k, v in value.items()
        )
    return bool(value) and str(value).lower() not in ("auto", "none")


def _fields(options: dict[str, Any]) -> dict[str, Any]:
    return {to_camel(k): v for k, v in options.items() if v is not None}


def _check_output(fields: dict[str, Any]) -> None:
    fmt = fields.get("responseFormat")
    if isinstance(fmt, dict):
        fmt = fmt.get("type")
    if (
        fmt in ("json_object", "json_schema")
        or {"responseSchema", "responseJsonSchema"} & fields.keys()
        or fields.get("responseMimeType") not in (None, "", "text/plain")
    ):
        raise _conflict("客户端已指定结构化输出")
    for key in ("modalities", "responseModalities"):
        modes = fields.get(key, [])
        if isinstance(modes, str):
            modes = [modes]
        if not isinstance(modes, list) or any(str(m).upper() != "TEXT" for m in modes):
            raise _conflict("当前请求包含非文本输出")
    if {"speechConfig", "imageConfig", "videoConfig"} & fields.keys():
        raise _conflict("当前请求包含非文本输出")
    for count in (fields.get("n"), fields.get("candidateCount")):
        if isinstance(count, str) and count.strip().isdecimal():
            count = int(count)
        if isinstance(count, int | float) and count > 1:
            raise _conflict("当前请求要求生成多个候选")


def validate_request(options: dict[str, Any], *, openai: bool = False) -> None:
    fields = _fields(options)
    turns = fields.get("messages" if openai else "contents")
    if not isinstance(turns, list):
        if openai:
            raise ValueError("请求参数 messages 必须是数组。")
        turns = []
    bindings = ("toolChoice", "functionCall", "toolConfig")
    if (
        fields.get("tools")
        or fields.get("functions")
        or "webSearchOptions" in fields
        or any(_bound(fields.get(k)) for k in bindings)
    ):
        raise _conflict("当前请求包含工具调用")
    for turn in [fields.get("systemInstruction"), *turns]:
        if not isinstance(turn, dict):
            continue
        if turn.get("role") in ("tool", "function") or turn.get("tool_calls"):
            raise _conflict("历史消息包含工具调用")
        parts = turn.get("content" if openai else "parts")
        for part in [turn, *(parts if isinstance(parts, list) else [])]:
            if isinstance(part, dict) and _ACTIONS.intersection(_fields(part)):
                raise _conflict("历史消息包含工具调用或代码执行")
    _check_output(fields)
    if isinstance(config := fields.get("generationConfig"), dict):
        _check_output(_fields(config))


def _text(turn: schemas.GeminiContent) -> str:
    return "".join(p.text or "" for p in turn.parts if not p.thought)


def normalize_generation(
    req: GeminiGenerateContentRequest,
    model: str,
    normalize: Callable[[GeminiGenerateContentRequest, str], NormalizedGeminiRequest],
) -> NormalizedGeminiRequest:
    target = model_catalog.resolve_generation_target(model)
    if target.channel_mode != "anti_truncation":
        return normalize(req, model)
    base = target.base_model
    info = model_discovery.get_cached_model_info(base) or {}
    if not model_catalog.supports_structured_output(info, base):
        raise _conflict("当前模型不支持结构化输出抗截断")
    validate_request(req.model_dump(exclude_none=True))
    req = req.model_copy(deep=True)
    req.tools, req.toolConfig = None, None
    req.generationConfig = req.generationConfig or schemas.GeminiGenerationConfig()
    config = req.generationConfig
    config.maxOutputTokens = config.responseMimeType = None
    turns = req.contents
    role = (turns[-1].role or "") if turns else ""
    model_tail = role.strip().lower() in ("model", "assistant")
    tail = _text(turns[-1]) if model_tail else ""
    recent = [req.systemInstruction, *turns[-2:]]
    continuation = (
        str(req.type).strip().lower() == "continue"
        or any(_CONTINUE.search(_text(t)) for t in recent if t)
        or len(tail) > 160
        or bool(re.search(r"</(?:thinking|think|cot)>\s*\S", tail, re.I))
    )
    followup = ""
    if continuation:
        if model_tail and _USER_END.search(base):
            followup = "请紧接上文末尾字符无缝继续输出，不要重复已输出的内容。"
    else:
        if model_tail:
            turns.pop()
            if tail:
                followup = f"请将本轮完整回复填入 JSON 的 content 字符串字段中，且 content 必须以如下前缀原样开头并无缝继续完成全文：\n{tail}"
        config.responseMimeType = "application/json"
        config.responseSchema = {
            "type": "object",
            "properties": {"content": {"type": "string", "description": _DESC}},
            "required": ["content"],
            "additionalProperties": False,
        }
    if not turns:
        part = schemas.GeminiPart(text=followup or "请根据系统指令回复。")
        turns.append(schemas.GeminiContent(role="user", parts=[part]))
        followup = ""
    result = normalize(req, model)
    # Append after coalescing so the prefix instruction stays in its own turn.
    if followup:
        parts = [AistudioPart(text=followup)]
        result.contents.append(AistudioContent(role="user", parts=parts))
    result.tools = result.tool_config = result.max_tokens = None
    overrides = result.generation_config_overrides or {}
    overrides["max_tokens"] = None
    schema = overrides.get("response_schema")
    if not continuation and isinstance(schema, list):
        # JSPB has no additionalProperties slot. The sole property is required.
        wire = JspbArray(schema)
        wire[SchemaIndex.MAX_PROPERTIES] = 1
        overrides["response_schema"] = wire
    result.generation_config_overrides = overrides
    result.structured_content = not continuation
    return result


def _repair_surrogates(text: str) -> str:
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


_TOKEN = re.compile(r'[^"\\]+|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')
_END = re.compile(r'"\s*(?:\}|,\s*"(?:[^"\\]|\\.)*"\s*:)')
_PENDING = re.compile(r'"\s*(?:,\s*(?:"(?:[^"\\]|\\.)*(?:\\|"\s*)?)?)?')


class ContentDecoder:
    """Consume the fixed object prefix, then only complete JSON string tokens."""

    def __init__(self) -> None:
        self.header = ["{", '"content"', ":", '"']
        self.pending = self.high = ""
        self.closed = False

    def feed(self, chunk: str, *, final: bool = False) -> str:
        if self.closed:
            return ""
        data, self.pending = self.pending + chunk, ""
        while self.header:
            data = data.lstrip(" \t\r\n")
            if self.header[0] == "{" and data.startswith("`"):
                self.header.insert(0, "```json")
            token = self.header[0]
            if len(data) < len(token) and token.startswith(data):
                self.pending = data
                return ""
            if not data.startswith(token):
                self.closed = True
                return ""
            data = data[len(self.header.pop(0)) :]

        pieces, pos = [self.high], 0
        while pos < len(data):
            if match := _TOKEN.match(data, pos):
                raw = match[0]
                pieces.append(json.loads(f'"{raw}"') if raw.startswith("\\") else raw)
                pos = match.end()
            elif _END.match(data, pos) or (data[pos] == "\\" and len(data) - pos >= 6):
                self.closed = True
                break
            elif data[pos] == "\\" or _PENDING.fullmatch(data, pos):
                self.pending = data[pos:]
                break
            else:
                pieces.append('"')
                pos += 1
        text, self.high = "".join(pieces), ""
        if not (final or self.closed) and text and "\ud800" <= text[-1] <= "\udbff":
            text, self.high = text[:-1], text[-1]
        return _repair_surrogates(text)


def unwrap_candidate(parts: list[CandidatePart]) -> list[CandidatePart]:
    raw = "".join(p.text for p in parts if p.kind == "text" and not p.is_thought)
    try:
        obj = json.loads(raw)
        value = obj.get("content") if isinstance(obj, dict) else None
        text = _repair_surrogates(value) if isinstance(value, str) else ""
    except json.JSONDecodeError:
        text = ContentDecoder().feed(raw, final=True)
    body = CandidatePart("text", text=text, has_text=True)
    return [p for p in parts if p.is_thought] + [body]


async def unwrap_events(events: Events) -> Events:
    decoder = ContentDecoder()
    async for kind, data in events:
        if kind == "body":
            if text := decoder.feed(str(data)):
                yield "body", text
        elif kind not in _NON_TEXT:
            if kind in ("finish_reason", "prompt_feedback", "done") and decoder.high:
                yield "body", decoder.feed("", final=True)
            yield kind, data
    if decoder.high:
        yield "body", decoder.feed("", final=True)
