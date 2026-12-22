"""Rolling samples and independently expiring output evidence."""

import json
import sqlite3
import time

from .schema import DAY


def trim(c: sqlite3.Connection, sid: int, now: float) -> None:
    # One row may occupy several slots. The policy deliberately does not fill holes.
    keep: set[str] = set()
    recent: set[str] = set()
    successful: set[str] = set()
    active: set[int] = set()
    branches = 0
    for row in c.execute(
        """SELECT p.request_id,p.content_hash,p.flow_id,p.branch_of,f.state,
        json_extract(p.meta_json,'$.http_status') AS status FROM rp_payload p LEFT JOIN rp_flow f USING(flow_id)
        WHERE p.subject_id=? AND p.body_z IS NOT NULL ORDER BY created_at DESC,p.rowid DESC""",
        (sid,),
    ):
        req, key, fid, parent, state, status = row
        if len(recent) < 2 and key not in recent:
            keep.add(req)
            recent.add(key)
        if (
            len(successful) < 2
            and key not in successful
            and status
            and 200 <= status < 300
        ):
            keep.add(req)
            successful.add(key)
        if state == "active" and fid not in active and len(active) < 6:
            keep.add(req)
            active.add(fid)
        if parent and branches < 2:
            branches += 1
            keep.add(req)
    pinned = {
        r[0]
        for r in c.execute(
            """SELECT CASE WHEN subject_a=? THEN request_a ELSE request_b END
        FROM ev_pin WHERE (subject_a=? OR subject_b=?) AND expires_at>? AND released_at IS NULL""",
            (sid, sid, sid, now),
        )
        if r[0]
    }
    keep.update(pinned)
    c.execute(
        """UPDATE rp_payload SET body_z=NULL WHERE subject_id=? AND body_z IS NOT NULL
        AND request_id NOT IN (SELECT value FROM json_each(?))""",
        (sid, json.dumps(sorted(keep))),
    )
    protected = json.dumps(sorted(pinned))
    c.execute(
        """UPDATE rp_payload SET out_z=NULL WHERE subject_id=? AND out_z IS NOT NULL
        AND request_id NOT IN (SELECT value FROM json_each(?)) AND
        (created_at<? OR request_id IN (SELECT request_id FROM rp_payload WHERE subject_id=? AND out_z IS NOT NULL
        AND request_id NOT IN (SELECT value FROM json_each(?))
        ORDER BY created_at DESC,rowid DESC LIMIT -1 OFFSET 120))""",
        (sid, protected, now - 30 * DAY, sid, protected),
    )
    c.execute(
        """DELETE FROM rp_payload WHERE subject_id=? AND body_z IS NULL AND out_z IS NULL AND created_at<?
        AND NOT EXISTS(SELECT 1 FROM ev_pin WHERE request_a=rp_payload.request_id OR request_b=rp_payload.request_id)""",
        (sid, now - 30 * DAY),
    )
    c.execute(
        """DELETE FROM ev_snapshot WHERE snapshot_id IN (SELECT snapshot_id FROM ev_snapshot
        WHERE subject_id=? ORDER BY last_at DESC,snapshot_id DESC LIMIT -1 OFFSET 24)""",
        (sid,),
    )
    c.execute(
        """DELETE FROM ev_posting WHERE subject_id=? AND last_at<? AND
        (witness_request_id IS NULL OR witness_request_id NOT IN (SELECT value FROM json_each(?)))""",
        (sid, now - 45 * DAY, protected),
    )


def _reserve(
    c: sqlite3.Connection, pair: tuple[int, int], proof: dict, now: float
) -> set[int]:
    from .index import Index

    changed: set[int] = set()
    code = proof["rule_code"]
    requests = proof["requests"]
    ids = tuple(
        requests[r[0]]
        for r in c.execute(
            "SELECT account_uid FROM ev_subject WHERE subject_id IN (?,?) ORDER BY subject_id",
            pair,
        )
    )
    current = c.execute(
        """SELECT * FROM ev_pin WHERE subject_a=? AND subject_b=? AND
        released_at IS NULL AND expires_at>?""",
        (*pair, now),
    ).fetchone()
    if current:
        if code.startswith("R") and current["rule_code"].startswith("M"):
            c.execute(
                """UPDATE ev_pin SET rule_code=?,request_a=?,request_b=?,proof_json=?,created_at=?,expires_at=?
                WHERE pin_id=?""",
                (code, *ids, json.dumps(proof), now, now + 30 * DAY, current["pin_id"]),
            )
            changed.update(pair)
        return changed
    if c.execute(
        "SELECT 1 FROM ev_pin WHERE request_a=? AND request_b=?", ids
    ).fetchone():
        return changed
    replace = {}
    blocked = []
    for sid in pair:
        pins = c.execute(
            """SELECT * FROM ev_pin WHERE (subject_a=? OR subject_b=?)
            AND released_at IS NULL AND expires_at>? ORDER BY created_at,pin_id""",
            (sid, sid, now),
        ).fetchall()
        if len(pins) < 6:
            continue
        index = Index(c, sid, gateways=False)
        for pin in pins:
            if pin["rule_code"].startswith("R"):
                continue
            if not index.evaluate((pin["subject_a"], pin["subject_b"])):
                replace[pin["pin_id"]] = pin
                break
        else:
            blocked.append((sid,))
    if blocked:
        c.executemany(
            "UPDATE ev_subject SET pin_overflows=pin_overflows+1 WHERE subject_id=?",
            blocked,
        )
        return changed
    for key, pin in replace.items():
        c.execute("UPDATE ev_pin SET released_at=? WHERE pin_id=?", (now, key))
        changed.update((pin["subject_a"], pin["subject_b"]))
    c.execute(
        """INSERT INTO ev_pin(rule_code,subject_a,subject_b,request_a,request_b,proof_json,created_at,expires_at)
        VALUES(?,?,?,?,?,?,?,?)""",
        (code, *pair, *ids, json.dumps(proof), now, now + 30 * DAY),
    )
    changed.update(pair)
    return changed


def maintain(c: sqlite3.Connection, sid: int) -> None:
    from .index import Index

    now = time.time()
    affected = {sid}
    index = Index(c, sid, gateways=False)
    proofs = []
    for pair in sorted(index.pairs):
        proof = next((h for h in index.evaluate(pair) if h.get("requests")), None)
        if proof:
            proofs.append((pair, proof))
    with c:
        c.execute("BEGIN IMMEDIATE")
        for pair, proof in proofs:
            affected.update(_reserve(c, pair, proof, now))
        for subject in affected:
            trim(c, subject, now)
