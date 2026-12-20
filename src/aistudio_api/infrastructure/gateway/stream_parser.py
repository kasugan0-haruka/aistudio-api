"""Strict incremental decoder for the XSSI-prefixed Wire array envelope."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from io import StringIO

from aistudio_api.domain.errors import TransportError
from aistudio_api.domain.models import CandidatePart

XSSI_PREFIX = ")]}'"
MAX_CHUNK_BYTES = 16 * 1024 * 1024
_STRING_SPECIAL = re.compile(r'["\\]')
_ARRAY_SPECIAL = re.compile(r'["\[\]]')


class IncrementalJSONStreamParser:
    """Decode complete depth-three arrays only. EOF preserves the framing state."""

    def __init__(self) -> None:
        self.opened = False
        self.closed = False
        self.malformed = False
        self.depth = 0
        self.in_string = False
        self.escape = False
        self.chunk_start: int | None = None
        self._prefix = ""
        self._null_tail = ""
        self._need_comma = False
        self._after_comma = False
        self._buffer = StringIO()
        self._size = 0
        self._finished = False

    @property
    def complete(self) -> bool:
        return (
            self.opened
            and self.closed
            and not self.malformed
            and self.depth == 0
            and self.chunk_start is None
            and not self.in_string
            and not self._null_tail
        )

    def _append(self, data: str) -> None:
        if len(data) > MAX_CHUNK_BYTES - self._size:
            raise TransportError("Wire chunk exceeds 16 MiB buffer limit")
        self._size += len(data.encode("utf-8"))
        if self._size > MAX_CHUNK_BYTES:
            raise TransportError("Wire chunk exceeds 16 MiB buffer limit")
        self._buffer.write(data)

    def _envelope(self, ch: str) -> None:
        if self._null_tail:
            if ch != self._null_tail[0]:
                self.malformed = True
            self._null_tail = self._null_tail[1:]
            return
        if ch in " \r\t\n":
            return
        if self.closed:
            self.malformed = True
        elif (
            not self.opened
            and ch == XSSI_PREFIX[len(self._prefix) : len(self._prefix) + 1]
        ):
            self._prefix += ch
        elif not self.opened and self._prefix not in ("", XSSI_PREFIX):
            self.malformed = True
        elif ch == "]" and self.depth and not self._after_comma:
            self.depth -= 1
            self.closed = self.depth == 0
            self._need_comma = True
        elif self._need_comma:
            self.malformed = ch != ","
            self._need_comma = False
            self._after_comma = True
        elif ch == "[":
            self.opened = True
            self.depth += 1
            self._after_comma = False
        elif ch == "n" and self.depth == 1:
            self._null_tail = "ull"
            self._need_comma = True
            self._after_comma = False
        else:
            self.malformed = True

    def feed(self, data: str) -> Iterator[list[object]]:
        if self._finished:
            raise TransportError("Wire stream already finished")
        pos = 0
        while pos < len(data) and not self.malformed:
            if self.depth < 3:
                self._envelope(data[pos])
                if self.depth == 3:
                    self.chunk_start = pos
                pos += 1
                continue
            if self.escape:
                self.escape = False
                pos += 1
                continue
            pattern = _STRING_SPECIAL if self.in_string else _ARRAY_SPECIAL
            match = pattern.search(data, pos)
            if not match:
                break
            pos = match.end()
            ch = match[0]
            if ch == '"':
                self.in_string = not self.in_string
            elif ch == "\\":
                self.escape = True
            elif ch == "[":
                self.depth += 1
            else:
                self.depth -= 1
                if self.depth == 2:
                    self._append(data[self.chunk_start : pos])
                    try:
                        chunk = json.loads(self._buffer.getvalue())
                    except (ValueError, RecursionError) as exc:
                        self.malformed = True
                        raise TransportError("Malformed Wire JSON chunk") from exc
                    self._buffer = StringIO()
                    self._size = 0
                    self.chunk_start = None
                    self._need_comma = True
                    yield chunk

        if self.chunk_start is not None:
            self._append(data[self.chunk_start :])
            self.chunk_start = 0

    def finish(self) -> Iterator[list[object]]:
        self._finished = True
        return iter(())


class InlineThought:
    """Split an initial inline thought, keeping each signature with its carrier."""

    _pairs = (
        ("[:thought", ":]"),
        ("[_thought", "]_"),
        ("⌊thought", "⌋"),
        ("<thought>", "</thought>"),
        ("【_thought", "_】"),
        ("【thought", "】"),
    )

    def __init__(self) -> None:
        self.started = False
        self.pending: list[CandidatePart] = []
        self.size = 0
        self.closing = ""
        self.tail = ""

    def feed(self, part: CandidatePart) -> list[CandidatePart]:
        if self.started or part.kind != "text":
            return [*self.flush(), part] if self.pending else [part]
        self.pending.append(part)
        self.size += len(part.text.encode("utf-8", errors="surrogatepass"))
        if self.size > MAX_CHUNK_BYTES:
            raise TransportError("Inline thought exceeds 16 MiB buffer limit")
        if not self.closing:
            prefix = "".join(p.text for p in self.pending).lstrip().lower()
            for opening, closing in self._pairs:
                if opening.startswith(prefix):
                    return []
                if prefix.startswith(opening):
                    if opening != "<thought>" and prefix[len(opening)].isalnum():
                        break
                    self.closing = closing
                    break
            if not self.closing:
                return self.flush()
        window = self.tail + part.text
        if self.closing in window:
            return self.flush()
        self.tail = window[-len(self.closing) :]
        return []

    def flush(self) -> list[CandidatePart]:
        self.started = True
        parts, self.pending = self.pending, []
        if not self.closing or not parts:
            return parts
        text = "".join(p.text for p in parts).lstrip()
        opening = next(o for o, c in self._pairs if c == self.closing)
        thought, sep, body = text[len(opening) :].partition(self.closing)
        if not sep:
            return parts
        thought = thought.strip()
        body = body.lstrip("\r\n ")
        # Only the frame containing the body can sign it.
        carriers = parts[:-1] if body else parts
        signatures = [p.thought_signature for p in carriers if p.thought_signature]
        result = [
            CandidatePart(
                kind="standalone_signature", thought=True, thought_signature=sig
            )
            for sig in (signatures[:-1] if thought else signatures)
        ]
        if thought:
            result.append(
                CandidatePart(
                    kind="thinking",
                    thought=True,
                    text=thought,
                    thought_signature=signatures[-1] if signatures else "",
                )
            )
        if body:
            result.append(
                CandidatePart(
                    kind="text",
                    text=body,
                    thought_signature=parts[-1].thought_signature,
                )
            )
        return result
