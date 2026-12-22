"""Read only successfully forwarded ASGI body frames, after all protocol conversions."""

from __future__ import annotations

import json

LIMIT = 256 * 1024
MAX_FRAME = 4 * 1024 * 1024


def _visible(frame: dict) -> str:
    if frame.get("error"):
        return ""
    if choices := frame.get("choices"):
        choice = choices[0]
        message = choice.get("delta") or choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            return content
        parts = content or []
    else:
        candidates = frame.get("candidates") or [{}]
        parts = (candidates[0].get("content") or {}).get("parts", [])
    return "".join(
        p["text"]
        for p in parts
        if isinstance(p, dict)
        and isinstance(p.get("text"), str)
        and not (p.get("thought") or p.get("is_thought") or p.get("isThought"))
    )


class Delivered:
    def __init__(self) -> None:
        self.pending = bytearray()
        self.body = bytearray()
        self.flags = 0
        self.skip = False
        self.array: bool | None = None
        self.depth = 0
        self.quoted = False
        self.escape = False

    @property
    def text(self) -> str:
        return self.body.decode(errors="ignore")

    def _frame(self, data: bytes, event: dict) -> None:
        try:
            part = _visible(json.loads(data))
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            RecursionError,
        ):
            return
        if not part or self.flags:
            return
        raw = part.encode(errors="replace")
        if event["channel"] == "ge":
            from ..ge_channel import _GE_ERROR_MARKERS

            tail = self.body[-64:] + raw
            for marker in _GE_ERROR_MARKERS:
                pos = tail.find(marker.encode())
                if pos >= 0:
                    if pos < len(tail) - len(raw):
                        del self.body[pos - len(tail) + len(raw) :]
                    self.flags |= 2
                    return
        if len(raw) + len(self.body) >= LIMIT:
            self.flags |= 1
        self.body.extend(raw[: LIMIT - len(self.body)])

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
