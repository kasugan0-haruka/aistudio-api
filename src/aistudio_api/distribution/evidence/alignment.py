"""Linear-space LCS for admin comparison. Offsets refer to the returned sanitized text."""

from __future__ import annotations

import json
import sqlite3
import time
import zlib
from collections.abc import Iterator

from fastapi import HTTPException

from . import rules, schema as s, text as t
from .index import Index
from .query import _pair, barrier


def _lengths(a: list[str], b: list[str]) -> list[int]:
    row = [0] * (len(b) + 1)
    for x in a:
        prev = 0
        for i, y in enumerate(b, 1):
            old = row[i]
            row[i] = prev + 1 if x == y else max(old, row[i - 1])
            prev = old
    return row


def _lcs(
    a: list[str], b: list[str], i: int = 0, j: int = 0
) -> Iterator[tuple[int, int]]:
    if not a or not b:
        return
    if len(a) == 1:
        if a[0] in b:
            yield i, j + b.index(a[0])
        return
    mid = len(a) // 2
    left, right = _lengths(a[:mid], b), _lengths(a[mid:][::-1], b[::-1])
    width = max(range(len(b) + 1), key=lambda k: left[k] + right[len(b) - k])
    yield from _lcs(a[:mid], b[:width], i, j)
    yield from _lcs(a[mid:], b[width:], i + mid, j + width)


def _load(
    c: sqlite3.Connection, p: rules.Player, request: str | None, sample: str | None
) -> dict:
    if not request and not sample:
        raise HTTPException(422, "必须选择样本或请求")
    row = c.execute(
        """SELECT * FROM rp_payload WHERE subject_id=? AND (? IS NULL OR request_id=?)
        AND (? IS NULL OR sample_id=?)""",
        (p.sid, request, request, sample, sample),
    ).fetchone()
    if not row:
        raise HTTPException(404, "未找到该账号样本")
    now = time.time()
    pinned = c.execute(
        """SELECT 1 FROM ev_pin WHERE (request_a=? OR request_b=?) AND released_at IS NULL AND expires_at>?""",
        (row["request_id"], row["request_id"], now),
    ).fetchone()
    output = row["out_z"] if pinned or row["created_at"] >= now - 30 * s.DAY else None
    if not row["body_z"] and not output:
        raise HTTPException(410, "样本原文已过保留期")
    return {
        "player_id": p.uid,
        "request_id": row["request_id"],
        "sample_id": row["sample_id"],
        "request_payload": json.loads(zlib.decompress(row["body_z"]))
        if row["body_z"]
        else None,
        "out_text": zlib.decompress(output).decode() if output else "",
        "out_flags": row["out_flags"],
    }


def _messages(sample: dict) -> list[t.Message]:
    msgs = t.messages(sample["request_payload"] or {})
    if sample["out_text"]:
        msgs.append(t.Message(-2, "assistant", sample["out_text"]))
    return msgs


def _align(
    a: list[t.Message],
    b: list[t.Message],
    highlights: dict[tuple[int, int], str],
    left: dict,
    right: dict,
) -> list[dict]:
    # Echo rows have priority even if an ordinary input is an exact LCS match.
    left_hits = {i for i, j in highlights if j == -2}
    right_hits = {j for i, j in highlights if i == -2}
    if right_hits:
        a = [m for m in a if m.index != -2]
    if left_hits:
        b = [m for m in b if m.index != -2]

    def keys(
        rows: list[t.Message], words: dict, reserved: set[int], side: str
    ) -> list[str]:
        return [
            side
            if m.index in reserved or m.index == -2
            else s.digest(words[m.index][0]).hex()
            for m in rows
        ]

    result = []
    x, y = 0, 0
    matches = _lcs(
        keys(a, left, left_hits, "left"), keys(b, right, right_hits, "right")
    )
    for i, j in [*matches, (len(a), len(b))]:
        while x < i or y < j:
            lhs = a[x].index if x < i else None
            rhs = b[y].index if y < j else None
            if lhs in left_hits:
                rhs = -2
                x += 1
            elif rhs in right_hits:
                lhs = -2
                y += 1
            else:
                x += int(x < i)
                y += int(y < j)
            tag = "single_side" if lhs is None or rhs is None else "modified"
            result.append(
                {
                    "left": lhs,
                    "right": rhs,
                    "classification": highlights.get((lhs, rhs), tag)
                    if lhs is not None and rhs is not None
                    else tag,
                }
            )
        if i < len(a):
            result.append(
                {
                    "left": a[i].index,
                    "right": b[j].index,
                    "classification": "static_overlap",
                }
            )
        x, y = i + 1, j + 1
    return result


def _echoes(
    source: dict,
    target: dict,
    origin: dict,
    turn: dict,
    receiver: rules.Player,
    facts: rules.Facts,
) -> Iterator[tuple[str, list, list]]:
    if -2 not in source or origin["end"] >= turn["at"] or not origin["ok"]:
        return
    novel = {
        h
        for h, *_ in origin["out_anchors"]
        if 1 <= facts.count(t.OUTPUT_ANCHOR, h) <= 2
        and receiver.generated.get(h, float("inf")) >= turn["at"]
    }
    if not novel:
        return
    out, offsets = source[-2]
    anchors = {}
    for pos, key in t.winnow(out):
        if key.hex() in novel:
            anchors.setdefault(out[pos : pos + t.K], (pos, key.hex()))
    if not anchors:
        return
    for idx, (word, positions) in target.items():
        if idx == -2:
            continue
        # With a repetitive output one digest may have many possible starts.
        if (at := word.find(out)) >= 0:
            key = (
                origin["out_anchors"][0][0]
                if origin["out_anchors"]
                else next(iter(anchors.values()))[1]
            )
            yield (
                key,
                [-2, offsets[0], offsets[-1] + 1],
                [idx, positions[at], positions[at + len(out) - 1] + 1],
            )
            continue
        covered = 0
        for pos in range(len(word) - t.K + 1):
            if pos < covered or not (match := anchors.get(word[pos : pos + t.K])):
                continue
            i, key = match
            j, u, v = pos, i + t.K, pos + t.K
            while i and j and out[i - 1] == word[j - 1]:
                i -= 1
                j -= 1
            while u < len(out) and v < len(word) and out[u] == word[v]:
                u += 1
                v += 1
            covered = v
            yield (
                key,
                [-2, offsets[i], offsets[u - 1] + 1],
                [idx, positions[j], positions[v - 1] + 1],
            )


def compare_payloads(
    left_player_id: str,
    right_player_id: str,
    left_request_id: str | None = None,
    right_request_id: str | None = None,
    left_sample_id: str | None = None,
    right_sample_id: str | None = None,
) -> dict:
    barrier(strict=True)
    with s.read_only() as c:
        index = Index(c, selected={left_player_id, right_player_id})
        a, b = _pair(index, left_player_id, right_player_id)
        left = _load(c, a, left_request_id, left_sample_id)
        right = _load(c, b, right_request_id, right_sample_id)
        x, y = _messages(left), _messages(right)
        facts = index.facts
        ta = next((r for r in a.turns if r["id"] == left["request_id"]), None)
        tb = next((r for r in b.turns if r["id"] == right["request_id"]), None)
        highlights: dict[tuple[int, int], str] = {}
        ax = {m.index: t.skeleton(m.text) for m in x}
        by = {m.index: t.skeleton(m.text) for m in y}
        intervals = []
        if ta and tb:
            for source, target, origin, turn, receiver, reverse in (
                (ax, by, ta, tb, b, False),
                (by, ax, tb, ta, a, True),
            ):
                if (right if reverse else left)["out_flags"] & 2:
                    continue
                for key, out, inp in _echoes(
                    source, target, origin, turn, receiver, facts
                ):
                    lhs, rhs = (inp, out) if reverse else (out, inp)
                    highlights[lhs[0], rhs[0]] = "gateway_echo"
                    intervals.append(
                        {
                            "kind": t.OUTPUT_ANCHOR,
                            "k": facts.count(t.OUTPUT_ANCHOR, key),
                            "n": facts.n(("output_text",)),
                            "N": len(facts.masks),
                            "left": [lhs],
                            "right": [rhs],
                            "classification": "gateway_echo",
                        }
                    )
        return {
            "left": left,
            "right": right,
            "alignment": _align(x, y, highlights, ax, by),
            "intervals": intervals,
            "blocks": [
                {k: i[k] for k in ("kind", "k", "n", "N", "classification")}
                for i in intervals
            ],
        }
