"""Index only new delivered text and actual matches against earlier outputs."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
import zlib
from collections import defaultdict, deque
from itertools import chain

from ..diagnostics import PayloadSanitizer
from . import schema as s, text as t
from .archiver import Write

MAX_BODY = 1536 * 1024
_ESCAPES = re.compile(r'(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))+')


def _body(clean: dict, raw: bytes | None = None) -> bytes:
    raw = raw or s.encode(clean).encode()
    if len(raw) <= MAX_BODY:
        return raw

    # Spend the excess on older messages first, preserving recent dialogue.
    excess = len(raw) - MAX_BODY

    def clip(value: object, limit: int) -> object:
        nonlocal excess
        if excess <= 0:
            return value
        if isinstance(value, dict):
            return {k: clip(v, limit) for k, v in value.items()}
        if isinstance(value, list):
            return [clip(v, limit) for v in value]
        if isinstance(value, str) and len(value) > limit:
            shorter = (
                value[: limit // 2] + "…[原文过长，已截断]…" + value[-limit // 2 :]
            )
            excess -= len(s.encode(value).encode()) - len(s.encode(shorter).encode())
            return shorter
        return value

    limit = 256 * 1024
    while limit >= 128:
        excess = len(raw) - MAX_BODY
        clean = {key: clip(value, limit) for key, value in clean.items()}
        raw = s.encode(clean).encode()
        if len(raw) <= MAX_BODY:
            return raw
        limit //= 2
    return s.encode(
        {"messages": [{"role": "system", "content": "[原文结构过大，已截断]"}]}
    ).encode()


def _novel(output: str, rows: list[t.Message], expanded: dict | None) -> list[list]:
    word, offsets = t.skeleton(output)
    # Hash collisions only cause an extra lookup. Removal needs the exact 64 characters.
    candidates: dict[int, set[str]] = defaultdict(set)
    anchors = []
    for pos, key in deque(t.winnow(word), maxlen=128):
        gram = word[pos : pos + t.K]
        _, rolling = next(t.grams(gram))
        candidates[rolling].add(gram)
        anchors.append(
            (rolling, gram, [key.hex(), offsets[pos], offsets[pos + t.K - 1] + 1])
        )
    if not candidates:
        return []

    def subtract(raw: str) -> None:
        source, _ = t.skeleton(raw)
        for i, rolling in t.grams(source):
            if bucket := candidates.get(rolling):
                bucket.discard(source[i : i + t.K])
                if not bucket:
                    del candidates[rolling]
                    if not candidates:
                        return

    for msg in chain(rows, t.messages(expanded or {})):
        subtract(msg.text)
        if candidates and "\\" in msg.text:
            # Pseudo-JSON may close a string mid-message. Decode one layer only
            # for subtraction, never for the viewer's code-point offsets.
            decoded = _ESCAPES.sub(lambda m: json.loads(f'"{m[0]}"'), msg.text)
            if decoded != msg.text:
                subtract(decoded)
        if not candidates:
            return []
    return [anchor for h, gram, anchor in anchors if gram in candidates.get(h, ())]


def _hits(
    c: sqlite3.Connection, uid: str, rows: list[t.Message], started: float
) -> list[list]:
    recent: dict[bytes, list] = {}
    remaining = 2048
    for msg in reversed(rows):
        word, offsets = t.skeleton(msg.text)
        tail = deque(t.winnow(word), maxlen=remaining)
        for pos, key in reversed(tail):
            recent.setdefault(
                key, [key.hex(), msg.index, offsets[pos], offsets[pos + t.K - 1] + 1]
            )
        remaining -= len(tail)
        if not remaining:
            break
    if not recent:
        return []
    marks = ",".join("?" for _ in recent)
    found = {
        r[0]
        for r in c.execute(
            f"""SELECT a.digest FROM ev_atom a WHERE a.kind=? AND a.digest IN ({marks})
        AND EXISTS (SELECT 1 FROM ev_posting p JOIN ev_subject s USING(subject_id)
        WHERE p.atom_id=a.atom_id AND s.account_uid<>? AND p.out_first_at<?)""",
            (t.OUTPUT_ANCHOR, *recent, uid, started),
        )
    }
    return [loc for key, loc in recent.items() if key in found]


def _evidence(
    c: sqlite3.Connection,
    uid: str,
    started: float,
    ok: bool,
    rows: list[t.Message],
    output: str,
    flags: int,
    *,
    full: list[t.Message] | None = None,
    expanded: dict | None = None,
) -> dict:
    return {
        "started": started,
        "ok": ok,
        "out_anchors": _novel(output, full if full is not None else rows, expanded)
        if output and ok and not flags & 2
        else [],
        "in_hits": _hits(c, uid, rows, started),
    }


def _post(
    c: sqlite3.Connection, sid: int, request: str, now: float, evidence: dict
) -> None:
    active_at = time.time()
    for kind, locations in (
        (t.OUTPUT_ANCHOR, evidence["out_anchors"]),
        (t.ECHO_MATCH, evidence["in_hits"]),
    ):
        output = kind == t.OUTPUT_ANCHOR
        at = now if output else evidence["started"]
        for key, *loc in locations:
            aid = s.atom(c, kind, bytes.fromhex(key))
            if output:
                loc.insert(0, -2)
            c.execute(
                """INSERT INTO ev_posting(atom_id,subject_id,first_at,last_at,out_first_at,
                witness_request_id,locator_json) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT DO UPDATE SET first_at=min(first_at,excluded.first_at),
                last_at=max(last_at,excluded.last_at),hits=hits+1,
                out_first_at=coalesce(min(out_first_at,excluded.out_first_at),excluded.out_first_at),
                (witness_request_id,locator_json)=(
                    SELECT witness_request_id,locator_json FROM rp_payload
                    WHERE request_id=witness_request_id AND (
                        (excluded.out_first_at IS NOT NULL AND out_z IS NOT NULL) OR
                        (excluded.out_first_at IS NULL AND body_z IS NOT NULL AND EXISTS (
                            SELECT 1 FROM ev_pin WHERE (request_a=request_id OR request_b=request_id)
                            AND released_at IS NULL AND expires_at>?)))
                    UNION ALL SELECT excluded.witness_request_id,excluded.locator_json LIMIT 1
                )""",
                (
                    aid,
                    sid,
                    at,
                    at,
                    at if output else None,
                    request,
                    s.encode(loc),
                    active_at,
                ),
            )


def _filter_old_hits(
    c: sqlite3.Connection, uid: str, old_hits: list[list], started: float
) -> list[list]:
    if not old_hits:
        return []
    digests = [bytes.fromhex(loc[0]) for loc in old_hits]
    marks = ",".join("?" for _ in digests)
    found = {
        r[0].hex()
        for r in c.execute(
            f"""SELECT a.digest FROM ev_atom a WHERE a.kind=? AND a.digest IN ({marks})
        AND EXISTS (SELECT 1 FROM ev_posting p JOIN ev_subject s USING(subject_id)
        WHERE p.atom_id=a.atom_id AND s.account_uid<>? AND p.out_first_at<?)""",
            (t.OUTPUT_ANCHOR, *digests, uid, started),
        )
    }
    return [loc for loc in old_hits if loc[0] in found]


def backfill(c: sqlite3.Connection) -> None:
    keys = c.execute(
        """SELECT request_id,subject_id,account_uid,created_at
        FROM rp_payload p JOIN ev_subject USING(subject_id) ORDER BY created_at,p.rowid"""
    ).fetchall()
    for request, sid, uid, now in keys:
        row = c.execute(
            """SELECT meta_json,body_z,CASE WHEN body_z IS NOT NULL THEN out_z END,
            out_z IS NOT NULL,out_flags FROM rp_payload WHERE request_id=?""",
            (request,),
        ).fetchone()
        if row is None:
            continue
        meta_json, body, out, has_out, flags = row
        meta = json.loads(meta_json)
        old = meta.get("_evidence", {})
        started = old.get("started", meta.get("captured_at", now))
        ok = old.get(
            "ok", (meta.get("http_status") or 200) < 400 and not meta.get("deny_reason")
        )
        if body is None:
            # The input rolled out. Only the original novelty check is available.
            ev = {
                "started": started,
                "ok": ok,
                "out_anchors": old.get("out_anchors", []) if has_out else [],
                "in_hits": [],
            }
        else:
            raw_body = zlib.decompress(body).decode()
            has_prior = "out_anchors" in old and "in_hits" in old
            unchanged_msgs = (
                has_prior
                and '"tool"' not in raw_body
                and "NaN" not in raw_body
                and "Infinity" not in raw_body
            )
            if unchanged_msgs and (not old["out_anchors"] or "\\\\" not in raw_body):
                ev = {
                    "started": started,
                    "ok": ok,
                    "out_anchors": old["out_anchors"]
                    if has_out and ok and not flags & 2
                    else [],
                    "in_hits": _filter_old_hits(c, uid, old["in_hits"], started),
                }
            else:
                rows = t.messages(json.loads(raw_body))
                output = zlib.decompress(out).decode() if out is not None else ""
                ev = _evidence(c, uid, started, ok, rows, output, flags)
        if ev != old:
            meta["_evidence"] = ev
            c.execute(
                "UPDATE rp_payload SET meta_json=? WHERE request_id=?",
                (s.encode(meta), request),
            )
        _post(c, sid, request, now, ev)


def prepare(
    c: sqlite3.Connection, uid: str, event: dict, clean: dict, markers: list[str]
) -> Write:
    started = event["started_at"]
    now = event["finished_at"]
    request = event.get("request_id") or "req_" + secrets.token_hex(12)
    output = PayloadSanitizer(full_text=True).scrub_text(event.get("_out_text", ""))
    raw = clean.get("messages", clean.get("contents", []))
    system = clean.get("systemInstruction", clean.get("system_instruction"))
    content_hash = hashlib.sha256(s.encode([raw, system]).encode()).hexdigest()
    rows = t.messages(clean)
    raw_body = s.encode(clean).encode()
    body = _body(clean, raw_body)
    flags = event.get("_out_flags", 0)
    full = rows
    if body is not raw_body:
        rows = t.messages(json.loads(body))
    evidence = _evidence(
        c,
        uid,
        started,
        event["http_status"] < 400 and not event.get("deny_reason"),
        rows,
        output,
        flags,
        full=full,
        expanded=event.get("_expanded_payload"),
    )
    sample_id = "rp_" + secrets.token_hex(10)
    meta = {
        "sample_id": sample_id,
        "content_hash": content_hash,
        "captured_at": started,
        "updated_at": now,
        "hit_count": 1,
        "model": event["requested_model"],
        "channel": event["channel"],
        "protocol": event["protocol"],
        "stream": event["stream"],
        "http_status": event["http_status"],
        "message_count": len(raw) if isinstance(raw, list) else 1,
        "char_count": sum(len(m.text) for m in rows),
        "detected_presets": markers,
        "_evidence": evidence,
    }
    old = c.execute(
        """SELECT meta_json FROM rp_payload JOIN ev_subject USING(subject_id)
        WHERE account_uid=? AND content_hash=? ORDER BY created_at DESC,rp_payload.rowid DESC LIMIT 1""",
        (uid, content_hash),
    ).fetchone()
    if old:
        last = json.loads(old[0])
        meta.update(captured_at=last["captured_at"], hit_count=last["hit_count"] + 1)
    body_z = zlib.compress(body, 3)
    out_z = zlib.compress(output.encode(), 3) if output else None
    observed = s.mask(["request_text", "output_text"] if output else ["request_text"])
    metadata = s.encode(meta)

    def write(c: sqlite3.Connection) -> int:
        sid = s.subject(c, uid, now, observed, started)
        c.execute(
            """INSERT INTO rp_payload VALUES(?,?,?,NULL,NULL,?,?,?,?,?,?)""",
            (
                request,
                sample_id,
                sid,
                content_hash,
                now,
                metadata,
                body_z,
                out_z,
                flags,
            ),
        )
        _post(c, sid, request, now, evidence)
        return sid

    return write
