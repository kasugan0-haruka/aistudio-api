"""Unicode code-point offsets into the same messages displayed by rpText.ts."""

from __future__ import annotations

import json
import unicodedata
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

from .schema import digest

OUTPUT_ANCHOR, ECHO_MATCH = 210, 211
K, W = 64, 192


@dataclass(frozen=True)
class Message:
    index: int
    role: str
    text: str


def thought(value: dict) -> bool:
    return bool(
        value.get("thought") or value.get("is_thought") or value.get("isThought")
    )


def leaves(value: object) -> Iterator[str]:
    if isinstance(value, str):
        if value:
            yield value
    elif isinstance(value, list):
        for item in value:
            yield from leaves(item)
    elif isinstance(value, dict):
        for key in sorted(value):
            yield from leaves(value[key])


def _invalid_constant(value: str) -> None:
    # JSON.parse rejects Python's non-standard NaN and Infinity literals.
    raise ValueError(value)


def _arguments(value: object) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            return value
    return "\n".join(leaves(value))


def _content(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, map(_content, value)))
    if not isinstance(value, dict) or thought(value):
        return ""
    unpack = _arguments if value.get("role") == "tool" else _content
    parts = [
        unpack(value.get("text")),
        unpack(value.get("content")),
        _content(value.get("parts")),
    ]
    calls = value.get("tool_calls")
    for item in calls if isinstance(calls, list) else ():
        if isinstance(item, dict) and not thought(item):
            fn = item.get("function")
            if isinstance(fn, dict) and not thought(fn):
                parts.append(_arguments(fn.get("arguments")))
    for key in (
        "functionCall",
        "function_call",
        "functionResponse",
        "function_response",
    ):
        obj = value.get(key)
        if isinstance(obj, dict) and not thought(obj):
            keys = (
                ("args", "arguments")
                if key in ("functionCall", "function_call")
                else ("response", "content", "output")
            )
            parts.append(
                _arguments(next((obj[k] for k in keys if obj.get(k) is not None), None))
            )
    return "\n".join(filter(None, parts))


def messages(payload: dict) -> list[Message]:
    result: list[Message] = []
    system = payload.get("systemInstruction")
    if system is None:
        system = payload.get("system_instruction")
    if system:
        result.append(Message(-1, "system", _content(system)))
    rows = payload.get("messages")
    if rows is None:
        rows = payload.get("contents", [])
    if isinstance(rows, list):
        for i, row in enumerate(rows):
            role = str(row.get("role", "user")) if isinstance(row, dict) else "user"
            result.append(
                Message(i, "assistant" if role == "model" else role, _content(row))
            )
    return result


def skeleton(text: str) -> tuple[str, list[int]]:
    chars, offsets = [], []
    for i, ch in enumerate(text):
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF:
            chars.append(ch)
            offsets.append(i)
        elif code < 128:
            if ch.isalnum():
                chars.append(ch.lower())
                offsets.append(i)
        else:
            for part in unicodedata.normalize("NFKC", ch).casefold():
                if part.isalnum():
                    chars.append(part)
                    offsets.append(i)
    return "".join(chars), offsets


def grams(word: str) -> Iterator[tuple[int, int]]:
    base, mask = 1000003, (1 << 64) - 1
    factor = pow(base, K, 1 << 64)
    key = 0
    for end, ch in enumerate(word):
        i = end - K + 1
        key = (key * base + ord(ch)) & mask
        if i < 0:
            continue
        if i:
            key = (key - ord(word[i - 1]) * factor) & mask
        yield i, key


def winnow(word: str) -> Iterator[tuple[int, bytes]]:
    """Emit the rightmost minimum position once per change of window winner."""
    if len(word) < K:
        return
    width = min(W, len(word) - K + 1)
    queue: deque[tuple[int, int]] = deque()
    emitted = -1
    for i, key in grams(word):
        while queue and queue[-1][1] >= key:
            queue.pop()
        queue.append((i, key))
        if queue[0][0] <= i - width:
            queue.popleft()
        pos = queue[0][0]
        if i + 1 >= width and pos != emitted:
            emitted = pos
            yield pos, digest(word[pos : pos + K])
