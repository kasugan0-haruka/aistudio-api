"""Stable textual landmarks. Offsets are Unicode code points in the flattened message."""

from __future__ import annotations

import hashlib
import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

from .schema import digest, encode

MESSAGE, SHORT, PARAGRAPH, PAIR, TRIPLE, WINDOW = range(200, 206)
TAG = re.compile(r"</?[A-Za-z!?][^\r\n<>]{0,200}>|(?:```|~~~)[\w+-]*")
BREAK = re.compile(r"\r?\n+")
EXAMPLE = re.compile(r"<(?:START|mes_example|example)\b|\bmes_example\b", re.I)
K, W = 24, 105


@dataclass(frozen=True)
class Message:
    index: int
    role: str
    text: str

    def stamp(self) -> bytes:
        return hashlib.blake2b(
            (self.role + "\0" + self.text).encode(), digest_size=8
        ).digest()


@dataclass(frozen=True)
class Block:
    kind: int
    key: bytes
    index: int
    start: int
    end: int
    length: int

    def location(self) -> list[int]:
        return [self.index, self.start, self.end]


def _content(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_content(v) for v in value if isinstance(v, (str, dict)))
    if isinstance(value, dict) and not (
        value.get("thought") or value.get("is_thought") or value.get("isThought")
    ):
        for key in ("text", "content", "parts"):
            if value.get(key) is not None:
                return _content(value[key])
    return ""


def messages(payload: dict) -> list[Message]:
    result: list[Message] = []
    system = payload.get("systemInstruction", payload.get("system_instruction"))
    if system:
        result.append(Message(-1, "system", _content(system)))
    rows = payload.get("messages", payload.get("contents", []))
    if isinstance(rows, list):
        for i, row in enumerate(rows):
            if isinstance(row, dict):
                role = str(row.get("role", "user"))
                result.append(
                    Message(i, "assistant" if role == "model" else role, _content(row))
                )
    return result


def skeleton(text: str) -> tuple[str, list[int]]:
    indices: list[int] = []
    start = 0
    for match in TAG.finditer(text):
        indices.extend(i for i in range(start, match.start()) if text[i].isalnum())
        start = match.end()
    indices.extend(i for i in range(start, len(text)) if text[i].isalnum())
    return "".join(text[i] for i in indices), indices


def winnow(word: str) -> Iterator[tuple[int, bytes]]:
    """Rightmost minimum in each w-gram window, including a short final document."""
    if len(word) < 80:
        return
    width = min(W, len(word) - K + 1)
    queue: deque[tuple[int, int]] = deque()
    emitted = None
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
        while queue and queue[-1][1] >= key:
            queue.pop()
        queue.append((i, key))
        if queue[0][0] <= i - width:
            queue.popleft()
        if i + 1 >= width and emitted != queue[0][1]:
            emitted = queue[0][1]
            pos = queue[0][0]
            yield pos, digest(word[pos : pos + K])


def blocks(msg: Message, *, output: bool = False, windows: bool = True) -> list[Block]:
    word, offsets = skeleton(msg.text)
    if not word:
        return []
    result = []
    if not output:
        result.append(
            Block(
                MESSAGE if len(word) >= 32 else SHORT,
                digest(word),
                msg.index,
                offsets[0],
                offsets[-1] + 1,
                len(word),
            )
        )
    floor = 40 if output else 32
    start = 0
    for line in BREAK.split(msg.text):
        if len(line) >= floor:
            para, pos = skeleton(line)
            if len(para) >= floor:
                result.append(
                    Block(
                        PARAGRAPH,
                        digest(para),
                        msg.index,
                        start + pos[0],
                        start + pos[-1] + 1,
                        len(para),
                    )
                )
        start += len(line)
        while start < len(msg.text) and msg.text[start] in "\r\n":
            start += 1
    if output or not windows:
        return result
    for i, key in winnow(word):
        result.append(
            Block(WINDOW, key, msg.index, offsets[i], offsets[i + K - 1] + 1, K)
        )
    return result


def dialogue(rows: list[Message]) -> list[int]:
    """Only the live conversational suffix, never system material or scripted examples."""
    live: list[int] = []
    for i, m in enumerate(rows):
        if m.role not in {"user", "assistant"} or EXAMPLE.search(m.text):
            continue
        if m.text:
            live.append(i)
    return live


def sequence_key(roles: list[str], hashes: list[str]) -> bytes:
    return digest(encode(list(zip(roles, hashes, strict=True))))
