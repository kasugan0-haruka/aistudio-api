"""Index changed turns and keep compact witnesses even after the body rolls out."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import zlib
from dataclasses import dataclass

from ..diagnostics import PayloadSanitizer
from . import schema as s, text as t
from .archiver import Write

# Chunk groups follow the original message order. The first hash is the message,
# followed by paragraphs and windows. No plaintext is stored in the index.
Groups = list[list[str]]


def _prefix(left: bytes, right: bytes) -> int:
    n = min(len(left), len(right))
    if left[:n] == right[:n]:
        return n // 8
    return next(i // 8 for i in range(0, n, 8) if left[i : i + 8] != right[i : i + 8])


@dataclass
class Flow:
    row: sqlite3.Row
    common: int
    groups: Groups


def _flows(c: sqlite3.Connection, uid: str, stamps: bytes) -> list[Flow]:
    rows = c.execute(
        """SELECT f.* FROM rp_flow f JOIN ev_subject USING(subject_id)
        WHERE account_uid=? AND state='active' ORDER BY last_at DESC,flow_id DESC LIMIT 24""",
        (uid,),
    )
    return [
        Flow(r, _prefix(r["msg_digests"], stamps), json.loads(r["chunk_hashes"]))
        for r in rows
    ]


def _match(
    c: sqlite3.Connection, flows: list[Flow], groups: Groups
) -> tuple[Flow | None, str]:
    if not flows:
        return None, "active"
    ignored = {
        r[0].hex()
        for r in c.execute(
            """SELECT digest FROM ev_posting JOIN ev_atom USING(atom_id)
        WHERE subject_id=? AND kind>=? AND (owner_count>=6 OR flags & ?)""",
            (flows[0].row["subject_id"], t.MESSAGE, s.MULTI_FLOW),
        )
    }

    def eligible(items: Groups) -> set[str]:
        return {h for group in items for h in group if h and h not in ignored}

    current = eligible(groups)
    best = None
    score = 0.0
    for flow in flows:
        old = eligible(flow.groups)
        # A continuation may more than double the context in a single turn.
        overlap = len(old & current) / max(1, min(len(old), len(current)))
        if overlap > score or (overlap == score and best and flow.common > best.common):
            score, best = overlap, flow
    if score >= 0.5:
        return best, "active"
    return None, "pending" if score >= 0.2 else "active"


def _upsert(
    c: sqlite3.Connection,
    sid: int,
    flow_id: int | None,
    request: str,
    at: float,
    block: t.Block,
    flags: int,
    output: bool,
) -> None:
    aid = s.atom(c, block.kind, block.key)
    c.execute(
        """INSERT INTO ev_posting(atom_id,subject_id,first_at,last_at,out_first_at,
        first_flow_id,flags,witness_request_id,locator_json) VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT DO UPDATE SET last_at=max(last_at,excluded.last_at),
        first_at=min(first_at,excluded.first_at),hits=hits+1,
        out_first_at=CASE WHEN out_first_at IS NULL OR excluded.out_first_at<out_first_at
          THEN excluded.out_first_at ELSE out_first_at END,
        first_flow_id=coalesce(first_flow_id,excluded.first_flow_id),
        flags=flags | excluded.flags | CASE WHEN first_flow_id<>excluded.first_flow_id THEN 1 ELSE 0 END,
        witness_request_id=CASE WHEN (excluded.out_first_at IS NOT NULL AND out_first_at IS NULL)
          OR (excluded.flags & 2 AND NOT flags & 2) THEN excluded.witness_request_id ELSE witness_request_id END,
        locator_json=CASE WHEN (excluded.out_first_at IS NOT NULL AND out_first_at IS NULL)
          OR (excluded.flags & 2 AND NOT flags & 2) THEN excluded.locator_json ELSE locator_json END""",
        (
            aid,
            sid,
            at,
            at,
            at if output else None,
            flow_id,
            flags,
            request,
            s.encode(block.location()),
        ),
    )


def _flow_id(
    c: sqlite3.Connection,
    sid: int,
    flow: Flow | None,
    state: str,
    request: str,
    at: float,
    stamps: bytes,
    chunks: bytes,
) -> int:
    if flow:
        fid = flow.row["flow_id"]
        c.execute(
            """UPDATE rp_flow SET last_req=?,last_at=?,turn_count=turn_count+1,
            msg_digests=?,chunk_hashes=? WHERE flow_id=?""",
            (request, at, stamps, chunks, fid),
        )
        return fid
    return c.execute(
        """INSERT INTO rp_flow(subject_id,state,first_req,last_req,first_at,last_at,msg_digests,chunk_hashes)
        VALUES(?,?,?,?,?,?,?,?) RETURNING flow_id""",
        (sid, state, request, request, at, at, stamps, chunks),
    ).fetchone()[0]


MAX_BODY = 1536 * 1024


def _body(clean: dict) -> bytes:
    raw = s.encode(clean).encode()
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
    stamps = b"".join(m.stamp() for m in rows)
    flows = _flows(c, uid, stamps)
    prior = max(flows, key=lambda f: f.common, default=None)
    live = t.dialogue(rows)
    live_indices = set(live)
    parsed: dict[int, list[t.Block]] = {}

    def rebuild(base: Flow | None) -> tuple[int, Groups, list[t.Block]]:
        prefix = base.common if base else 0
        groups = base.groups[:prefix] if base else []
        changes: list[t.Block] = []
        for i in range(prefix, len(rows)):
            if i not in parsed:
                parsed[i] = t.blocks(rows[i], windows=i in live_indices)
            found = parsed[i]
            changes.extend(found)
            groups.append([b.key.hex() for b in found] if i in live_indices else [])
        return prefix, groups, changes

    prefix, groups, changes = rebuild(prior)
    flow, state = _match(c, flows, groups)
    if flow is not prior:
        prefix, groups, changes = rebuild(flow)
    previous = {h for group in flow.groups for h in group} if flow else set()
    branch = flow.row["last_req"] if flow and prefix < len(flow.groups) else None
    tail: list[dict] = []
    grown: set[str] = set()
    old_live = sum(bool(group) for group in flow.groups) if flow else 0
    for pos, i in enumerate(live):
        if not groups[i]:
            continue
        m = rows[i]
        key = groups[i][0]
        for n in (2, 3):
            if pos + 1 < n or i < prefix:
                continue
            indices = live[pos + 1 - n : pos + 1]
            if all(groups[j] for j in indices):
                seq = t.sequence_key(
                    [rows[j].role for j in indices], [groups[j][0] for j in indices]
                )
                changes.append(
                    t.Block(
                        t.PAIR if n == 2 else t.TRIPLE, seq, m.index, 0, len(m.text), n
                    )
                )
        example_reply = (
            i > 0
            and m.role == "assistant"
            and rows[i - 1].role == "user"
            and t.EXAMPLE.search(rows[i - 1].text)
        )
        if (
            not example_reply
            and i >= prefix
            and flow
            and key not in previous
            and pos >= old_live
        ):
            grown.add(key)
        if pos >= len(live) - 8:
            if i not in parsed:
                parsed[i] = t.blocks(m, windows=False)
            if not parsed[i]:
                continue
            tail.append(
                {
                    "i": m.index,
                    "n": parsed[i][0].length,
                    "r": m.role,
                    "m": key,
                    "p": [b.key.hex() for b in parsed[i] if b.kind == t.PARAGRAPH],
                }
            )
    out_blocks = [
        b
        for b in t.blocks(t.Message(-2, "assistant", output), output=True)
        if b.kind == t.PARAGRAPH
    ]
    if out_blocks:
        input_paras = {
            b.key
            for i, m in enumerate(rows)
            for b in (parsed[i] if i in parsed else t.blocks(m, windows=False))
            if b.kind == t.PARAGRAPH
        }
        out_blocks = [b for b in out_blocks if b.key not in input_paras]
    out = [b.key.hex() for b in out_blocks]
    # Contextual witnesses are hashes, never a second copy of the transcript.
    evidence = {
        "tail": tail,
        "out": out,
        "grown": sorted(grown),
        "started": started,
        "first": not flow and state == "active",
        "active": state == "active",
        "ok": event["http_status"] < 400 and not event.get("deny_reason"),
        "denied": event.get("deny_reason") == "personal_quota",
    }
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
    body_z = zlib.compress(_body(clean), 3)
    out_z = zlib.compress(output.encode(), 3) if output else None
    observed = s.mask(["request_text", "output_text"] if output else ["request_text"])
    chunks = s.encode(groups).encode()
    metadata = s.encode(meta)
    posting: dict[tuple[int, bytes], tuple[t.Block, int]] = {}
    growing_indices = {x["i"] for x in tail if x["m"] in grown}
    for b in changes:
        if b.kind == t.WINDOW:
            continue
        flags = s.FIRST_TURN if evidence["first"] else 0
        if b.index in growing_indices and b.key.hex() not in previous:
            flags |= s.MIDFLOW_GROWTH
        posting[(b.kind, b.key)] = (b, flags)

    def write(c: sqlite3.Connection) -> int:
        sid = s.subject(c, uid, now, observed, started)
        fid = _flow_id(c, sid, flow, state, request, started, stamps, chunks)
        c.execute(
            """INSERT INTO rp_payload VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                request,
                sample_id,
                sid,
                fid,
                branch,
                content_hash,
                now,
                metadata,
                body_z,
                out_z,
                event.get("_out_flags", 0),
            ),
        )
        for b, flags in posting.values():
            _upsert(
                c,
                sid,
                fid if state == "active" else None,
                request,
                started,
                b,
                flags,
                False,
            )
        for b in out_blocks:
            _upsert(c, sid, None, request, now, b, 0, True)
        return sid

    return write
