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
    a: list[t.Message], b: list[t.Message], highlights: dict[tuple[int, int], str]
) -> list[dict]:
    def keys(rows: list[t.Message]) -> list[str]:
        return [m.role + ":" + s.digest(t.skeleton(m.text)[0]).hex() for m in rows]

    result = []
    x, y = 0, 0
    for i, j in [*_lcs(keys(a), keys(b)), (len(a), len(b))]:
        while x < i or y < j:
            left = a[x].index if x < i else None
            right = b[y].index if y < j else None
            tag = "modified" if x < i and y < j else "single_side"
            if left is not None and right is not None:
                tag = highlights.get((left, right), tag)
            result.append({"left": left, "right": right, "classification": tag})
            x += int(x < i)
            y += int(y < j)
        if i < len(a):
            pair = a[i].index, b[j].index
            result.append(
                {
                    "left": pair[0],
                    "right": pair[1],
                    "classification": highlights.get(pair, "static_overlap"),
                }
            )
        x, y = i + 1, j + 1
    return result


def _blocks(messages: list[t.Message]) -> dict[tuple[int, bytes], list[t.Block]]:
    data: dict[tuple[int, bytes], list[t.Block]] = {}
    for m in messages:
        for block in t.blocks(m, output=m.index == -2, windows=False):
            data.setdefault((block.kind, block.key), []).append(block)
    return data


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
        growth: set[str] = set()
        if ta and tb and ta["active"] and tb["active"]:
            for source, target, first, second in ((a, b, ta, tb), (b, a, tb, ta)):
                matches: set[tuple[int, int, str]] = set()
                rules._conversation(source, target, facts, {}, matches)
                growth.update(
                    h
                    for f, g, h in matches
                    if f == first["flow"] and g == second["flow"]
                )
        lroles = {m.index: m.role for m in x}
        rroles = {m.index: m.role for m in y}
        ax, by = _blocks(x), _blocks(y)
        intervals = []
        n = facts.n(("request_text",))
        for kind, key in ax.keys() & by.keys():
            count = facts.count(kind, key.hex())
            ls, rs = ax[kind, key], by[kind, key]
            groups: dict[str, tuple[set[t.Block], set[t.Block]]] = {}
            for lhs in ls:
                for rhs in rs:
                    i, j = lhs.index, rhs.index
                    tag = "static_overlap"
                    if (
                        kind == t.PARAGRAPH
                        and ta
                        and tb
                        and (
                            (
                                i == -2
                                and j >= 0
                                and rroles[j] == "assistant"
                                and rules.gateway_echo(ta, tb, b, key.hex(), facts)
                            )
                            or (
                                j == -2
                                and i >= 0
                                and lroles[i] == "assistant"
                                and rules.gateway_echo(tb, ta, a, key.hex(), facts)
                            )
                        )
                    ):
                        tag = "gateway_echo"
                    elif (
                        kind in (t.MESSAGE, t.SHORT)
                        and key.hex() in growth
                        and i >= 0
                        and j >= 0
                        and lroles[i] == rroles[j]
                        and lroles[i] in ("user", "assistant")
                    ):
                        tag = "dynamic_growth"
                    if tag != "static_overlap":
                        highlights[i, j] = tag
                    lset, rset = groups.setdefault(tag, (set(), set()))
                    lset.add(lhs)
                    rset.add(rhs)
            for tag, (lset, rset) in groups.items():
                intervals.append(
                    {
                        "kind": kind,
                        "k": count,
                        "n": n,
                        "N": len(facts.masks),
                        "left": [v.location() for v in ls if v in lset],
                        "right": [v.location() for v in rs if v in rset],
                        "classification": tag,
                    }
                )
        return {
            "left": left,
            "right": right,
            "alignment": _align(x, y, highlights),
            "intervals": intervals,
            "blocks": [
                {k: i[k] for k in ("kind", "k", "n", "N", "classification")}
                for i in intervals
            ],
        }
