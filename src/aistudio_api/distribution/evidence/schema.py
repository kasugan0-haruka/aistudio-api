"""Additive distribution.db migration and the posting primitives shared by writers."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import time
import zlib
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from aistudio_api.infrastructure.config import get_configured_api_key_items
from aistudio_api.infrastructure.utils.logger import get_logger

from ..store import account_uid, distribution_store, is_player_ip

GROUPS: dict[str, list[str]] = json.loads(
    Path(__file__).with_name("fields.json").read_text(encoding="utf8")
)
FIELDS = tuple(name for group in GROUPS.values() for name in group)
KINDS = {name: i for i, name in enumerate(FIELDS)}
WIDTH = (len(FIELDS) + 7) // 8
DAY = 86400
logger = get_logger("evidence.schema")

SQL = """
DELETE FROM user_device_records WHERE device_id GLOB 'ipua_*';

CREATE TABLE IF NOT EXISTS ev_subject(
 subject_id INTEGER PRIMARY KEY, account_uid TEXT NOT NULL UNIQUE,
 observed_mask BLOB NOT NULL DEFAULT X'', pin_overflows INTEGER NOT NULL DEFAULT 0,
 first_at REAL NOT NULL, last_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ev_snapshot(
 snapshot_id INTEGER PRIMARY KEY, subject_id INTEGER NOT NULL REFERENCES ev_subject(subject_id),
 source TEXT NOT NULL, env_digest BLOB NOT NULL, observed_mask BLOB NOT NULL,
 first_at REAL NOT NULL, last_at REAL NOT NULL, hits INTEGER NOT NULL DEFAULT 1, raw_z BLOB NOT NULL,
 UNIQUE(subject_id, source, env_digest));
CREATE INDEX IF NOT EXISTS idx_ev_snap_subj ON ev_snapshot(subject_id, last_at DESC);
CREATE TABLE IF NOT EXISTS ev_atom(
 atom_id INTEGER PRIMARY KEY, kind INTEGER NOT NULL, digest BLOB NOT NULL, raw_value TEXT,
 owner_count INTEGER NOT NULL DEFAULT 0 CHECK(owner_count >= 0), UNIQUE(kind,digest));
CREATE INDEX IF NOT EXISTS idx_ev_atom_rare ON ev_atom(kind,owner_count) WHERE owner_count BETWEEN 2 AND 5;
CREATE TABLE IF NOT EXISTS ev_posting(
 atom_id INTEGER NOT NULL REFERENCES ev_atom(atom_id), subject_id INTEGER NOT NULL REFERENCES ev_subject(subject_id),
 first_at REAL NOT NULL, last_at REAL NOT NULL, out_first_at REAL, hits INTEGER NOT NULL DEFAULT 1,
 first_flow_id INTEGER, flags INTEGER NOT NULL DEFAULT 0, hour_ring BLOB, witness_snapshot_id INTEGER,
 witness_request_id TEXT, locator_json TEXT, PRIMARY KEY(atom_id,subject_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_ev_posting_subj ON ev_posting(subject_id,atom_id);
CREATE TRIGGER IF NOT EXISTS ev_owner_add AFTER INSERT ON ev_posting
 BEGIN UPDATE ev_atom SET owner_count=owner_count+1 WHERE atom_id=NEW.atom_id; END;
CREATE TRIGGER IF NOT EXISTS ev_owner_remove AFTER DELETE ON ev_posting
 BEGIN UPDATE ev_atom SET owner_count=owner_count-1 WHERE atom_id=OLD.atom_id; END;
CREATE TABLE IF NOT EXISTS rp_flow(
 flow_id INTEGER PRIMARY KEY, subject_id INTEGER NOT NULL REFERENCES ev_subject(subject_id),
 state TEXT NOT NULL DEFAULT 'active', first_req TEXT NOT NULL, last_req TEXT NOT NULL,
 first_at REAL NOT NULL, last_at REAL NOT NULL, turn_count INTEGER NOT NULL DEFAULT 1,
 msg_digests BLOB NOT NULL, chunk_hashes BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS rp_payload(
 request_id TEXT PRIMARY KEY, sample_id TEXT NOT NULL UNIQUE,
 subject_id INTEGER NOT NULL REFERENCES ev_subject(subject_id), flow_id INTEGER REFERENCES rp_flow(flow_id),
 branch_of TEXT, content_hash TEXT NOT NULL, created_at REAL NOT NULL, meta_json TEXT NOT NULL,
 body_z BLOB, out_z BLOB, out_flags INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_rp_payload_subj ON rp_payload(subject_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_rp_payload_hash ON rp_payload(subject_id,content_hash);
CREATE TABLE IF NOT EXISTS ev_pin(
 pin_id INTEGER PRIMARY KEY, rule_code TEXT NOT NULL, subject_a INTEGER NOT NULL REFERENCES ev_subject(subject_id),
 subject_b INTEGER NOT NULL REFERENCES ev_subject(subject_id), request_a TEXT REFERENCES rp_payload(request_id),
 request_b TEXT REFERENCES rp_payload(request_id), proof_json TEXT NOT NULL, created_at REAL NOT NULL,
 expires_at REAL NOT NULL, released_at REAL, CHECK(subject_a < subject_b));
CREATE INDEX IF NOT EXISTS idx_ev_pin_pair ON ev_pin(subject_a,subject_b,expires_at);
CREATE INDEX IF NOT EXISTS idx_ev_pin_ra ON ev_pin(request_a);
CREATE INDEX IF NOT EXISTS idx_ev_pin_rb ON ev_pin(request_b);
CREATE TABLE IF NOT EXISTS ev_review(
 subject_a INTEGER NOT NULL REFERENCES ev_subject(subject_id), subject_b INTEGER NOT NULL REFERENCES ev_subject(subject_id),
 verdict TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL,
 dismissed_json TEXT NOT NULL DEFAULT '[]',
 PRIMARY KEY(subject_a,subject_b), CHECK(subject_a < subject_b)) WITHOUT ROWID;
"""


def encode(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def digest(value: str) -> bytes:
    return hashlib.blake2b(value.encode(), digest_size=16).digest()


def mask(names: Iterable[str]) -> bytes:
    value = 0
    for name in names:
        value |= 1 << KINDS[name]
    return value.to_bytes(WIDTH, "little")


def bits(data: bytes) -> int:
    return int.from_bytes(data, "little")


def subject(
    c: sqlite3.Connection,
    uid: str,
    at: float,
    observed: bytes = b"",
    first: float | None = None,
) -> int:
    old = c.execute(
        "SELECT observed_mask FROM ev_subject WHERE account_uid=?", (uid,)
    ).fetchone()
    combined = bits(observed) | (bits(old[0]) if old else 0)
    return c.execute(
        """INSERT INTO ev_subject(account_uid,observed_mask,first_at,last_at)
        VALUES(?,?,?,?) ON CONFLICT(account_uid) DO UPDATE SET observed_mask=excluded.observed_mask,
        first_at=min(first_at,excluded.first_at),last_at=max(last_at,excluded.last_at) RETURNING subject_id""",
        (uid, combined.to_bytes(WIDTH, "little"), at if first is None else first, at),
    ).fetchone()[0]


def times(blob: bytes | None) -> list[float]:
    return [v for (v,) in struct.iter_unpack("<d", blob or b"")]


def atom(c: sqlite3.Connection, kind: int, key: bytes, raw: str | None = None) -> int:
    row = c.execute(
        "SELECT atom_id FROM ev_atom WHERE kind=? AND digest=?", (kind, key)
    ).fetchone()
    if row:
        return row[0]
    return c.execute(
        "INSERT INTO ev_atom(kind,digest,raw_value) VALUES(?,?,?) RETURNING atom_id",
        (kind, key, raw),
    ).fetchone()[0]


def observe(
    c: sqlite3.Connection,
    sid: int,
    kind: int,
    raw: str,
    at: float,
    snapshot: int | None = None,
    first: float | None = None,
    hits: int = 1,
) -> None:
    aid = atom(c, kind, digest(raw), raw)
    row = c.execute(
        "SELECT hour_ring FROM ev_posting WHERE atom_id=? AND subject_id=?", (aid, sid)
    ).fetchone()
    stamps = times(row[0]) if row else []
    start = at if first is None else first
    for ts in sorted({start, at}):
        if ts in stamps:
            continue
        if len(stamps) >= 2 and 0 < ts - stamps[-1] < 300:
            stamps[-1] = ts
        else:
            stamps = sorted([*stamps, ts])[-64:]
    ring = b"".join(struct.pack("<d", ts) for ts in stamps)
    c.execute(
        """INSERT INTO ev_posting(atom_id,subject_id,first_at,last_at,hits,hour_ring,witness_snapshot_id)
        VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET last_at=max(last_at,excluded.last_at),
        hits=hits+excluded.hits, hour_ring=excluded.hour_ring, first_at=min(first_at,excluded.first_at),
        witness_snapshot_id=coalesce(excluded.witness_snapshot_id,witness_snapshot_id)""",
        (aid, sid, start, at, hits, ring, snapshot),
    )


def basic(
    c: sqlite3.Connection,
    uid: str,
    ip: str,
    device: str,
    at: float,
    first: float | None = None,
    hits: int = 1,
) -> None:
    fields = {}
    if is_player_ip(ip):
        fields["gateway_ip"] = ip
    if device.startswith(("api_", "did_")):
        fields["api_device" if device.startswith("api_") else "cookie_did"] = device
    if fields:
        from . import archiver

        archiver.write_gen += 1
        sid = subject(c, uid, at, mask(fields), first)
        for name, value in fields.items():
            observe(c, sid, KINDS[name], encode(value), at, first=first, hits=hits)


def _import_samples(c: sqlite3.Connection, folder: Path) -> None:
    if not folder.is_dir():
        return
    known = {
        r[0]
        for r in c.execute("""SELECT discord_id FROM verified_users UNION SELECT discord_id FROM call_events
        UNION SELECT discord_id FROM lottery_entries UNION SELECT discord_id FROM token_grants
        UNION SELECT account_uid FROM ev_subject UNION SELECT discord_id FROM redeem_claims""")
        if r[0]
    }
    for row in c.execute("SELECT key,discord_id,account_uid FROM managed_tokens"):
        known.add(account_uid(*row))
    for item in get_configured_api_key_items():
        known.add(account_uid(item["key"], saved=item.get("account_uid")))
    known.update(
        p.stem
        for p in folder.glob("*.json")
        if p.stem.isdecimal() and len(p.stem) <= 30
    )
    for uid in known:
        name = (
            uid
            if uid.isdecimal() and len(uid) <= 30
            else hashlib.sha256(uid.encode()).hexdigest()
        )
        path = folder / (name + ".json")
        if not path.is_file() or path.is_symlink():
            continue
        try:
            rows = json.loads(path.read_text(encoding="utf8"))
            for row in reversed(rows):
                raw = row.pop("request_payload")
                sid = subject(
                    c,
                    uid,
                    row["updated_at"],
                    mask(["request_text"]),
                    row["captured_at"],
                )
                c.execute(
                    """INSERT OR IGNORE INTO rp_payload(request_id,sample_id,subject_id,content_hash,created_at,meta_json,body_z)
                    VALUES(?,?,?,?,?,?,?)""",
                    (
                        "legacy_" + row["sample_id"],
                        row["sample_id"],
                        sid,
                        row["content_hash"],
                        row["updated_at"],
                        encode(row),
                        zlib.compress(encode(raw).encode(), 3),
                    ),
                )
        except (ValueError, TypeError, KeyError, AttributeError, OSError):
            logger.warning("无法导入旧 RP 样本 %s", name)


def migrate(c: sqlite3.Connection, folder: Path) -> None:
    c.executescript(SQL)
    with c:
        c.execute("BEGIN IMMEDIATE")
        if "dismissed_json" not in {
            r[1] for r in c.execute("PRAGMA table_info(ev_review)")
        }:
            c.execute(
                "ALTER TABLE ev_review ADD COLUMN dismissed_json TEXT NOT NULL DEFAULT '[]'"
            )
        if c.execute(
            "INSERT OR IGNORE INTO admin_settings VALUES('ev_import_v1','1')"
        ).rowcount:
            for r in c.execute(
                "SELECT discord_id,ip,last_seen_at,first_seen_at,hit_count FROM user_ip_records"
            ):
                basic(c, r[0], r[1], "", r[2], r[3], r[4])
            for r in c.execute(
                "SELECT discord_id,device_id,last_seen_at,first_seen_at,hit_count FROM user_device_records"
            ):
                basic(c, r[0], "", r[1], r[2], r[3], r[4])
            _import_samples(c, folder)
        legacy = c.execute(
            "INSERT OR IGNORE INTO admin_settings VALUES('ev_import_v3','1')"
        ).rowcount
        rebuild = c.execute(
            "INSERT OR IGNORE INTO admin_settings VALUES('ev_import_v4','1')"
        ).rowcount
        if not legacy and not rebuild:
            return
        from . import archive_text, retention
        from .index import Index

        if legacy:
            c.execute(
                "UPDATE ev_pin SET released_at=? WHERE released_at IS NULL",
                (time.time(),),
            )
            c.execute(
                "DELETE FROM ev_posting WHERE atom_id IN (SELECT atom_id FROM ev_atom WHERE kind IN (200,201,202,203,204,205))"
            )
            c.execute("DELETE FROM ev_atom WHERE kind IN (200,201,202,203,204,205)")
            c.execute("UPDATE rp_payload SET flow_id=NULL,branch_of=NULL")
            c.execute("DELETE FROM rp_flow")
            c.execute("DROP INDEX IF EXISTS idx_calls_personal_quota")
        # Upgrades that cross both versions need just one chronological replay.
        c.execute(
            "DELETE FROM ev_posting WHERE atom_id IN (SELECT atom_id FROM ev_atom WHERE kind IN (210,211))"
        )
        c.execute("DELETE FROM ev_atom WHERE kind IN (210,211)")
        archive_text.backfill(c)
        reviews = c.execute(
            """SELECT subject_a,subject_b,sa.account_uid,sb.account_uid FROM ev_review r
            JOIN ev_subject sa ON sa.subject_id=r.subject_a
            JOIN ev_subject sb ON sb.subject_id=r.subject_b
            WHERE verdict='false_positive' AND dismissed_json='[]'"""
        ).fetchall()
        if rebuild and reviews:
            selected = {uid for _, _, ua, ub in reviews for uid in (ua, ub)}
            index = Index(c, selected=selected)
            for a, b, _, _ in reviews:
                tokens = index.evaluate((a, b)).tokens
                c.execute(
                    "UPDATE ev_review SET dismissed_json=? WHERE subject_a=? AND subject_b=?",
                    (encode(sorted(tokens)), a, b),
                )
        target_sql = (
            """SELECT subject_id FROM rp_payload
            UNION SELECT subject_a FROM ev_pin WHERE released_at IS NULL
            UNION SELECT subject_b FROM ev_pin WHERE released_at IS NULL"""
            if legacy
            else """SELECT DISTINCT p.subject_id FROM ev_posting p
            JOIN ev_atom a ON a.atom_id=p.atom_id
            JOIN ev_atom b ON b.digest=a.digest AND b.kind IN (210,211) AND b.kind<>a.kind
            WHERE a.kind IN (210,211)
            UNION SELECT subject_a FROM ev_pin WHERE released_at IS NULL
            UNION SELECT subject_b FROM ev_pin WHERE released_at IS NULL"""
        )
        for (sid,) in c.execute(target_sql).fetchall():
            retention.maintain(c, sid)


@contextmanager
def read_only() -> Iterator[sqlite3.Connection]:
    path = distribution_store.db_path()
    if not distribution_store.initialized(path):
        with distribution_store.connect():
            pass
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("BEGIN")
        yield c
