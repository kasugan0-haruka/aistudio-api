"""Rolling samples and independently expiring output evidence."""

import json
import sqlite3
import time
from contextlib import nullcontext

from .schema import DAY
from .text import ECHO_MATCH, OUTPUT_ANCHOR


def _replace_witnesses(
    c: sqlite3.Connection, sid: int, kind: int, removed: list
) -> None:
    """A released pin may be the posting's witness even after a replay."""
    if not removed:
        return
    missing = {
        digest.hex(): aid
        for aid, digest in c.execute(
            """SELECT atom_id,digest FROM ev_posting JOIN ev_atom USING(atom_id)
            WHERE subject_id=? AND kind=? AND hits>1
            AND witness_request_id IN (SELECT value FROM json_each(?))""",
            (sid, kind, json.dumps([r[0] for r in removed])),
        )
    }
    if not missing:
        return
    output = kind == OUTPUT_ANCHOR
    field, order = ("out_z", "ASC") if output else ("body_z", "DESC")
    for request, meta in c.execute(
        f"""SELECT request_id,meta_json FROM rp_payload WHERE subject_id=? AND {field} IS NOT NULL
        ORDER BY created_at {order},rowid {order}""",
        (sid,),
    ):
        evidence = json.loads(meta)["_evidence"]
        for key, *loc in evidence["out_anchors" if output else "in_hits"]:
            if (aid := missing.pop(key, None)) is None:
                continue
            if output:
                loc.insert(0, -2)
            c.execute(
                """UPDATE ev_posting SET witness_request_id=?,locator_json=?
                WHERE subject_id=? AND atom_id=?""",
                (request, json.dumps(loc), sid, aid),
            )
            if not missing:
                return


def trim(c: sqlite3.Connection, sid: int, now: float) -> None:
    pinned = {
        r[0]
        for r in c.execute(
            """SELECT CASE WHEN subject_a=? THEN request_a ELSE request_b END
        FROM ev_pin WHERE (subject_a=? OR subject_b=?) AND expires_at>? AND released_at IS NULL""",
            (sid, sid, sid, now),
        )
        if r[0]
    }
    recent: dict[str, str] = {}
    for request, key in c.execute(
        """SELECT request_id,content_hash FROM rp_payload WHERE subject_id=? AND body_z IS NOT NULL
        ORDER BY created_at DESC,rowid DESC""",
        (sid,),
    ):
        recent.setdefault(key, request)
        if len(recent) == 10:
            break
    bodies = c.execute(
        """UPDATE rp_payload SET body_z=NULL WHERE subject_id=? AND body_z IS NOT NULL
        AND request_id NOT IN (SELECT value FROM json_each(?)) RETURNING request_id""",
        (sid, json.dumps([*recent.values(), *pinned])),
    ).fetchall()
    _replace_witnesses(c, sid, ECHO_MATCH, bodies)
    cutoff = now - 30 * DAY
    outputs = c.execute(
        """UPDATE rp_payload SET out_z=NULL WHERE subject_id=? AND out_z IS NOT NULL
        AND request_id NOT IN (SELECT value FROM json_each(?))
        AND request_id NOT IN (SELECT request_id FROM rp_payload WHERE subject_id=?
            AND out_z IS NOT NULL AND created_at>=? ORDER BY created_at DESC,rowid DESC LIMIT 150)
        RETURNING request_id""",
        (sid, json.dumps(list(pinned)), sid, cutoff),
    ).fetchall()
    _replace_witnesses(c, sid, OUTPUT_ANCHOR, outputs)
    c.execute(
        """DELETE FROM ev_posting AS p WHERE subject_id=? AND EXISTS (
        SELECT 1 FROM ev_atom a WHERE a.atom_id=p.atom_id AND
        CASE a.kind
          WHEN ? THEN NOT EXISTS(SELECT 1 FROM rp_payload WHERE request_id=p.witness_request_id AND out_z IS NOT NULL)
          WHEN ? THEN NOT EXISTS(SELECT 1 FROM rp_payload WHERE request_id=p.witness_request_id AND body_z IS NOT NULL)
          ELSE p.last_at<? END)""",
        (sid, OUTPUT_ANCHOR, ECHO_MATCH, now - 45 * DAY),
    )
    empty = """SELECT request_id FROM rp_payload WHERE subject_id=?
        AND body_z IS NULL AND out_z IS NULL AND created_at<?"""
    for field in ("request_a", "request_b"):
        c.execute(
            f"""UPDATE ev_pin SET {field}=NULL WHERE {field} IN ({empty})
            AND (released_at IS NOT NULL OR expires_at<=?)""",
            (sid, cutoff, now),
        )
    c.execute(
        f"""DELETE FROM rp_payload WHERE request_id IN ({empty})
        AND request_id NOT IN (SELECT value FROM json_each(?))""",
        (sid, cutoff, json.dumps(list(pinned))),
    )
    c.execute(
        """DELETE FROM ev_snapshot WHERE snapshot_id IN (SELECT snapshot_id FROM ev_snapshot
        WHERE subject_id=? ORDER BY last_at DESC,snapshot_id DESC LIMIT -1 OFFSET 24)""",
        (sid,),
    )


def _reserve(
    c: sqlite3.Connection,
    pair: tuple[int, int],
    proof: dict,
    now: float,
    *,
    retriggered: bool = False,
) -> set[int]:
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
        upgrade = code.startswith("R") and (
            current["rule_code"].startswith("M")
            or (code == "R3" and current["rule_code"] != "R3")
        )
        if upgrade or (
            retriggered and ids != (current["request_a"], current["request_b"])
        ):
            c.execute(
                """UPDATE ev_pin SET rule_code=?,request_a=?,request_b=?,proof_json=?,created_at=?,expires_at=?
                WHERE pin_id=?""",
                (code, *ids, json.dumps(proof), now, now + 30 * DAY, current["pin_id"]),
            )
            changed.update(pair)
        return changed
    if c.execute(
        "SELECT 1 FROM ev_pin WHERE request_a=? AND request_b=? AND released_at IS NULL AND expires_at>?",
        (*ids, now),
    ).fetchone():
        return changed
    # A single pinned output can serve arbitrarily many receivers without
    # taking another output slot from the producer.
    blocked = []
    for sid, request in zip(pair, ids, strict=True):
        count, shared = c.execute(
            """SELECT count(DISTINCT coalesce(p.request_id,pin_id)), max(p.request_id=?)
            FROM ev_pin LEFT JOIN rp_payload p ON p.out_z IS NOT NULL AND
                p.request_id=CASE WHEN subject_a=? THEN request_a ELSE request_b END
            WHERE (subject_a=? OR subject_b=?) AND released_at IS NULL AND expires_at>?""",
            (request, sid, sid, sid, now),
        ).fetchone()
        if count >= 6 and not shared:
            blocked.append((sid,))
    if blocked:
        c.executemany(
            "UPDATE ev_subject SET pin_overflows=pin_overflows+1 WHERE subject_id=?",
            blocked,
        )
        return changed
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
    # Read reviews and change pins under the same lock. Imports and manual
    # reviews already own their transaction.
    with nullcontext() if c.in_transaction else c:
        if not c.in_transaction:
            c.execute("BEGIN IMMEDIATE")
        index = Index(c, sid, gateways=False)
        proofs = {}
        for pair in sorted(index.pairs):
            match = index.evaluate(pair)
            if match.dismissed:
                continue
            if proof := next((h for h in match.hits if h.get("requests")), None):
                proofs[pair] = proof
        for pin, a, b in c.execute(
            """SELECT pin_id,subject_a,subject_b FROM ev_pin WHERE (subject_a=? OR subject_b=?)
            AND released_at IS NULL AND expires_at>?""",
            (sid, sid, now),
        ).fetchall():
            pair = a, b
            if pair not in proofs and index.reviews.get(pair, {}).get(
                "verdict"
            ) not in ("confirmed_alt", "shared_context"):
                c.execute("UPDATE ev_pin SET released_at=? WHERE pin_id=?", (now, pin))
                affected.update(pair)
        for pair, proof in proofs.items():
            affected.update(
                _reserve(c, pair, proof, now, retriggered=pair in index.dismissals)
            )
        for subject in affected:
            trim(c, subject, now)
