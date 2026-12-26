"""Read only successfully forwarded ASGI body frames, after all protocol conversions."""

from __future__ import annotations

import json
from collections.abc import Iterator

from .text import leaves, thought

LIMIT = 256 * 1024
MAX_FRAME = 4 * 1024 * 1024


def _strings(raw: str) -> Iterator[str]:
    try:
        yield from leaves(json.loads(raw))
        return
    except (ValueError, RecursionError):
        pass
    # The delivery cap may cut off a value or its closing braces. Skip object keys.
    decoder = json.JSONDecoder()
    i = 0
    while (start := raw.find('"', i)) >= 0:
        try:
            value, i = decoder.raw_decode(raw, start)
        except ValueError:
            # A trailing backslash or incomplete unicode escape needs clipping too.
            for cut in range(6):
                try:
                    value = json.loads(raw[start : len(raw) - cut] + '"')
                except ValueError:
                    continue
                if value:
                    yield value
                break
            return
        while i < len(raw) and raw[i].isspace():
            i += 1
        if value and (i == len(raw) or raw[i] != ":"):
            yield value


def _parts(frame: dict) -> Iterator[tuple[int, str, str, object]]:
    for n, choice in enumerate(frame.get("choices") or []):
        idx = int(choice.get("index", n))
        message = choice.get("delta") or choice.get("message") or {}
        if thought(message):
            continue
        content = message.get("content")
        if isinstance(content, str):
            yield idx, "text", "", content
        elif isinstance(content, list):
            for j, part in enumerate(content):
                if isinstance(part, str):
                    yield idx, "text", str(j), part
                elif isinstance(part, dict) and not thought(part):
                    yield idx, "text", str(part.get("index", j)), part.get("text")
        for j, call in enumerate(message.get("tool_calls") or []):
            fn = call.get("function") or {}
            if not thought(call) and not thought(fn):
                yield idx, "tool", str(call.get("index", j)), fn.get("arguments")
        if (fn := message.get("function_call")) and not thought(fn):
            yield idx, "tool", "legacy", fn.get("arguments")
    for n, candidate in enumerate(frame.get("candidates") or []):
        idx = int(candidate.get("index", n))
        content = candidate.get("content") or {}
        if thought(content):
            continue
        for j, part in enumerate(content.get("parts") or []):
            if thought(part):
                continue
            key = str(part.get("index", j))
            yield idx, "text", key, part.get("text")
            fn = part.get("functionCall") or part.get("function_call")
            if fn and not thought(fn):
                yield (
                    idx,
                    "tool",
                    "part:" + str(fn.get("id") or key),
                    fn.get("args", fn.get("arguments")),
                )


class Delivered:
    def __init__(self) -> None:
        self.pending = bytearray()
        self.buckets: dict[tuple[int, str, str], bytearray] = {}
        self.size = 0
        self.flags = 0
        self.skip = False
        self.array: bool | None = None
        self.depth = 0
        self.quoted = False
        self.escape = False

    @property
    def text(self) -> str:
        parts = []

        # Numeric OpenAI indexes determine order. Gemini call IDs are opaque,
        # so preserve first appearance within each candidate instead of sorting IDs.
        def order(key: tuple[int, str, str]) -> tuple[int, str, int]:
            idx, kind, slot = key
            return idx, kind, int(slot) if slot.isdecimal() and len(slot) < 16 else 0

        for key in sorted(self.buckets, key=order):
            buf = self.buckets[key]
            raw = buf.decode(errors="ignore")
            if key[1] == "tool":
                parts.extend(_strings(raw))
            elif raw:
                parts.append(raw)
        raw = "\n".join(parts).encode(errors="replace")
        if len(raw) > LIMIT:
            self.flags |= 1
        return raw[:LIMIT].decode(errors="ignore")

    def _frame(self, data: bytes, event: dict) -> None:
        try:
            frame = json.loads(data)
            if frame.get("error"):
                return
            for idx, kind, key, value in _parts(frame):
                if self.flags:
                    break
                snapshot = kind == "tool" and isinstance(value, (dict, list))
                if snapshot:
                    value = json.dumps(
                        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    )
                if not isinstance(value, str) or not value:
                    continue
                buf = self.buckets.setdefault((idx, kind, key), bytearray())
                raw = value.encode(errors="replace")
                if snapshot and buf.endswith(raw):
                    continue
                if event.get("channel") == "ge":
                    from ..ge_channel import _GE_ERROR_MARKERS

                    tail = buf[-64:] + raw
                    for marker in _GE_ERROR_MARKERS:
                        pos = tail.find(marker.encode())
                        if pos >= 0:
                            self.flags |= 2
                            stop = pos - (len(tail) - len(raw))
                            if stop < 0:
                                del buf[stop:]
                            raw = raw[: max(0, stop)]
                            break
                if self.size + len(raw) >= LIMIT:
                    self.flags |= 1
                raw = raw[: LIMIT - self.size]
                buf.extend(raw)
                self.size += len(raw)
        except (
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            AttributeError,
            RecursionError,
        ):
            return

    def _array(self, data: bytes, event: dict) -> None:
        # Gemini sends a JSON array whose objects may span chunks and lines.
        for ch in data:
            if self.flags:
                break
            if not self.depth and ch != 123:
                continue
            if not self.skip:
                if len(self.pending) >= MAX_FRAME:
                    self.pending.clear()
                    self.skip = True
                else:
                    self.pending.append(ch)
            if self.escape:
                self.escape = False
            elif self.quoted and ch == 92:
                self.escape = True
            elif ch == 34:
                self.quoted = not self.quoted
            elif not self.quoted:
                if ch == 123:
                    self.depth += 1
                elif ch == 125:
                    self.depth -= 1
                    if not self.depth:
                        if not self.skip:
                            self._frame(bytes(self.pending), event)
                        self.pending.clear()
                        self.skip = False

    def accept(self, data: bytes, more: bool, event: dict) -> None:
        if self.flags:
            return
        if self.array is None and (start := data.lstrip()):
            self.array = start.startswith(b"[")
        if self.array:
            self._array(data, event)
            return
        stream = event.get("stream")
        pos = 0
        while not self.flags:
            nl = data.find(b"\n", pos) if stream else -1
            end = len(data) if nl < 0 else nl
            if len(self.pending) + end - pos > MAX_FRAME:
                self.pending.clear()
                self.skip = True
            if not self.skip:
                self.pending.extend(data[pos:end])
            if nl < 0 and more:
                break
            line = bytes(self.pending).strip()
            self.pending.clear()
            self.skip = False
            if line.startswith(b"data:"):
                self._frame(line[5:], event)
            elif not stream:
                self._frame(line, event)
            if nl < 0:
                break
            pos = nl + 1
