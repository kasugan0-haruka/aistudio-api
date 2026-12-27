"""Build one consistent view of owners, timelines and denominators per WAL read."""

from __future__ import annotations

import json
import sqlite3
import time
import zlib
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

from . import network, rules, schema as s, snapshots, text


@lru_cache(maxsize=8192)
def _decode_snapshot(
    raw_z: bytes,
) -> tuple[dict, list[str], frozenset[str], str]:
    data = json.loads(zlib.decompress(raw_z))
    core_raw = snapshots.core(data)
    core_hex = s.digest(core_raw).hex() if core_raw else ""
    return data, list(data), frozenset(network.exits(data)), core_hex


@lru_cache(maxsize=16384)
def _decode_turn_evidence(
    raw_meta: str,
) -> tuple[dict, tuple[list, ...], tuple[list, ...]]:
    ev = json.loads(raw_meta)["_evidence"]
    return ev, tuple(ev["in_hits"]), tuple(ev["out_anchors"])


@dataclass
class Assessment:
    hits: list[dict]
    tokens: set[str]
    review: dict | None
    dismissed_tokens: frozenset[str]

    @property
    def dismissed(self) -> bool:
        return (
            bool(self.hits)
            and self.tokens <= self.dismissed_tokens
            and bool(self.review and self.review["verdict"] == "false_positive")
        )

    @property
    def pending_review(self) -> bool:
        verdict = self.review and self.review["verdict"]
        return bool(self.hits) and (
            not verdict or (verdict == "false_positive" and not self.dismissed)
        )

    @property
    def level(self) -> str:
        if any(h["rule_code"].startswith("R") for h in self.hits):
            return "strong"
        return "suspected" if self.hits else "public_overlap"


class Index:
    def __init__(
        self,
        c: sqlite3.Connection,
        focus: int | None = None,
        *,
        selected: set[str] | None = None,
        gateways: bool = True,
        pool: set[str] | None = None,
    ):
        self.players: dict[int, rules.Player] = {}
        self.by_uid: dict[str, rules.Player] = {}
        self.names: dict[str, tuple[str | None, str | None]] = {}
        if (focus is not None and gateways) or pool is not None:
            from ..call_journal import legacy_callers

            self.names.update(
                {
                    r[0]: (r[1], r[2])
                    for r in c.execute(
                        "SELECT discord_id,display_name,username FROM verified_users"
                    )
                }
            )
            if pool is None:
                self.names.update(
                    {uid: (name, None) for name, uid in legacy_callers(c).items()}
                )
        masks = []
        for r in c.execute(
            "SELECT subject_id,account_uid,observed_mask FROM ev_subject"
        ):
            player = rules.Player(r[0], r[1])
            self.players[r[0]] = self.by_uid[r[1]] = player
            masks.append(s.bits(r[2]))
        self.pairs: set[tuple[int, int]] = set()
        self.shared: dict[tuple[int, int], set[str]] = defaultdict(set)
        self.reviews: dict[tuple[int, int], dict] = {}
        self.dismissals: dict[tuple[int, int], frozenset[str]] = {}
        for row in c.execute("SELECT * FROM ev_review"):
            pair = row["subject_a"], row["subject_b"]
            review = dict(row)
            # Fingerprints contain private beacon and address values.
            raw = review.pop("dismissed_json")
            if review["verdict"] == "false_positive":
                self.dismissals[pair] = frozenset(json.loads(raw))
            self.reviews[pair] = review
        counts: dict[tuple[int, str], int] = {}
        proxies = {
            json.loads(r[0])
            for r in c.execute(
                "SELECT raw_value FROM ev_atom WHERE kind=? AND owner_count>0",
                (snapshots.PROXY_EXIT,),
            )
        }
        hosts: dict[str, str] = {}
        self.facts = rules.Facts(masks, counts, proxies, hosts)
        text_players: set[int] = set()
        owners: dict[int, list[int]] = defaultdict(list)
        if focus is not None and gateways:
            for other, raw in c.execute(
                """SELECT p.subject_id,a.raw_value FROM ev_posting mine
                JOIN ev_atom a USING(atom_id) JOIN ev_posting p USING(atom_id)
                WHERE mine.subject_id=? AND a.kind=? AND p.subject_id<>?""",
                (focus, s.KINDS["gateway_ip"], focus),
            ):
                self.shared[min(other, focus), max(other, focus)].add(json.loads(raw))
        if selected is None:
            where = (
                ""
                if focus is None
                else """AND a.atom_id IN (SELECT atom_id FROM ev_posting WHERE subject_id=?)"""
            )
            signed = [s.KINDS[k] for k in ("cookie_did", "storage_did", "etag_did")]
            for aid, sid in c.execute(
                f"""SELECT a.atom_id,p.subject_id FROM ev_atom a JOIN ev_posting p USING(atom_id)
                WHERE ((kind IN (?,?,?) AND owner_count BETWEEN 2 AND 256)
                OR (kind IN (?,?) AND owner_count BETWEEN 2 AND 16)
                OR (kind=? AND owner_count BETWEEN 2 AND 8)) {where}""",
                (
                    *signed,
                    *(s.KINDS[k] for k in network.DIRECT),
                    snapshots.CORE,
                    *(() if focus is None else (focus,)),
                ),
            ):
                if pool is not None and self.players[sid].uid not in pool:
                    continue
                if focus is not None:
                    if focus != sid:
                        self.pairs.add((min(focus, sid), max(focus, sid)))
                else:
                    for other in owners[aid]:
                        self.pairs.add((min(other, sid), max(other, sid)))
                    owners[aid].append(sid)
            # Start with rare ECHO_MATCH atoms so SQLite never scans all 1M OUTPUT_ANCHORs.
            if focus is None:
                echo_pairs = c.execute(
                    """SELECT DISTINCT p.subject_id, q.subject_id
                    FROM ev_atom a
                    CROSS JOIN ev_atom b ON b.kind=? AND b.digest=a.digest
                    CROSS JOIN ev_posting p ON p.atom_id=a.atom_id
                    CROSS JOIN ev_posting q ON q.atom_id=b.atom_id
                    WHERE a.kind=? AND a.owner_count>0 AND b.owner_count BETWEEN 1 AND 2
                    AND p.subject_id<>q.subject_id""",
                    (text.OUTPUT_ANCHOR, text.ECHO_MATCH),
                ).fetchall()
            else:
                echo_pairs = c.execute(
                    """SELECT DISTINCT p.subject_id, q.subject_id
                    FROM ev_posting p
                    CROSS JOIN ev_atom a ON a.atom_id=p.atom_id
                    CROSS JOIN ev_atom b ON b.kind=? AND b.digest=a.digest
                    CROSS JOIN ev_posting q ON q.atom_id=b.atom_id
                    WHERE p.subject_id=? AND a.kind=? AND b.owner_count BETWEEN 1 AND 2
                    AND q.subject_id<>p.subject_id
                    UNION
                    SELECT DISTINCT q.subject_id, p.subject_id
                    FROM ev_atom a
                    CROSS JOIN ev_atom b ON b.kind=? AND b.digest=a.digest
                    CROSS JOIN ev_posting q ON q.atom_id=b.atom_id
                    CROSS JOIN ev_posting p ON p.atom_id=a.atom_id
                    WHERE a.kind=? AND a.owner_count>0 AND b.owner_count BETWEEN 1 AND 2
                    AND q.subject_id=? AND p.subject_id<>q.subject_id""",
                    (
                        text.OUTPUT_ANCHOR,
                        focus,
                        text.ECHO_MATCH,
                        text.OUTPUT_ANCHOR,
                        text.ECHO_MATCH,
                        focus,
                    ),
                ).fetchall()
            for x, y in echo_pairs:
                if pool is not None and (
                    self.players[x].uid not in pool or self.players[y].uid not in pool
                ):
                    continue
                self.pairs.add((min(x, y), max(x, y)))
                text_players.update((x, y))
            needed = {i for pair in self.pairs for i in pair}
            if focus is not None and gateways:
                needed.add(focus)
        else:
            needed = {self.by_uid[u].sid for u in selected if u in self.by_uid}
            text_players = needed
        if not needed:
            return
        args = (s.encode(sorted(needed)),)
        # Count a font once per account even across different installed-font lists.
        if c.execute(
            """SELECT 1 FROM ev_posting JOIN ev_atom USING(atom_id)
            WHERE subject_id IN (SELECT value FROM json_each(?)) AND kind=?
            AND owner_count BETWEEN 2 AND 8 LIMIT 1""",
            (*args, snapshots.CORE),
        ).fetchone():
            fonts: dict[str, set[int]] = defaultdict(set)
            for sid, raw in c.execute(
                """SELECT subject_id,raw_value FROM ev_posting JOIN ev_atom USING(atom_id)
                WHERE kind=?""",
                (s.KINDS["fonts"],),
            ):
                for font in (
                    snapshots.names({"fonts": json.loads(raw)}, "fonts")
                    - snapshots.DEFAULT_FONTS
                ):
                    fonts[font].add(sid)
            for font, users in fonts.items():
                counts[s.KINDS["fonts"], s.digest(s.encode(font)).hex()] = len(users)
        for r in c.execute(
            "SELECT * FROM ev_snapshot WHERE subject_id IN (SELECT value FROM json_each(?)) ORDER BY last_at DESC,snapshot_id DESC",
            args,
        ):
            cached_data, observed_keys, snap_exits, core_hex = _decode_snapshot(
                bytes(r["raw_z"])
            )
            data = cached_data.copy()
            # Pre-upgrade snapshots have no auxiliary exit postings.
            proxies.update(snap_exits)
            for name in ("gateway_ip", "cn_direct_ip", "ipv6"):
                ip = data.get(name)
                if ip and ip not in hosts:
                    hosts[ip] = network.ptr(ip)
                    if network.classify(data, ip, hosts[ip]) == "cloud":
                        proxies.add(ip)
            self.players[r["subject_id"]].snapshots.append(
                {
                    **{
                        k: r[k]
                        for k in (
                            "source",
                            "snapshot_id",
                            "first_at",
                            "last_at",
                            "hits",
                        )
                    },
                    "fields": data,
                    "observed": list(observed_keys),
                    "_core_hex": core_hex,
                }
            )
        if focus is None and selected is None:
            rule_kinds = (
                *(s.KINDS[k] for k in ("cookie_did", "storage_did", "etag_did")),
                *(s.KINDS[k] for k in network.DIRECT),
                snapshots.CORE,
                snapshots.EXTRA,
                text.ECHO_MATCH,
            )
            posting_rows = c.execute(
                """SELECT p.subject_id,p.first_at,p.last_at,p.out_first_at,p.hour_ring,
                          a.kind,a.digest,a.raw_value,a.owner_count
                FROM ev_atom a CROSS JOIN ev_posting p ON p.atom_id=a.atom_id
                WHERE a.kind IN (?,?,?,?,?,?,?,?) AND a.owner_count>0""",
                rule_kinds,
            )
        else:
            posting_rows = c.execute(
                """SELECT p.subject_id,p.first_at,p.last_at,p.out_first_at,p.hour_ring,
                          a.kind,a.digest,a.raw_value,a.owner_count
                FROM ev_posting p JOIN ev_atom a USING(atom_id)
                WHERE p.subject_id IN (SELECT value FROM json_each(?)) AND a.kind<>?""",
                (*args, text.OUTPUT_ANCHOR),
            )
        for r in posting_rows:
            sid = r["subject_id"]
            if sid not in needed:
                continue
            player = self.players[sid]
            kind = r["kind"]
            h = r["digest"].hex()
            counts[kind, h] = r["owner_count"]
            if kind < len(s.FIELDS):
                name = s.FIELDS[kind]
                player.observations.setdefault(name, {})[
                    r["raw_value"]
                    if name
                    not in (
                        *network.DIRECT,
                        "gateway_ip",
                        "cookie_did",
                        "storage_did",
                        "etag_did",
                    )
                    else json.loads(r["raw_value"])
                ] = {
                    "k": r["owner_count"],
                    "first_at": r["first_at"],
                    "last_at": r["last_at"],
                    "times": s.times(r["hour_ring"]),
                }
            elif kind == text.ECHO_MATCH:
                player.received.add(h)
        if not text_players:
            return
        for sid, out_first_at, raw_digest, owner_count in c.execute(
            """SELECT q.subject_id, q.out_first_at, b.digest, b.owner_count
            FROM ev_atom a
            CROSS JOIN ev_atom b ON b.kind=? AND b.digest=a.digest
            CROSS JOIN ev_posting q ON q.atom_id=b.atom_id
            WHERE a.kind=? AND a.owner_count>0 AND b.owner_count BETWEEN 1 AND 2""",
            (text.OUTPUT_ANCHOR, text.ECHO_MATCH),
        ):
            if sid not in text_players:
                continue
            h = raw_digest.hex()
            counts[text.OUTPUT_ANCHOR, h] = owner_count
            self.players[sid].generated[h] = out_first_at
        now = time.time()
        for request, sid, end, raw_meta, has_body, has_output in c.execute(
            """SELECT request_id,subject_id,created_at,meta_json,body_z IS NOT NULL,
            out_z IS NOT NULL AND (created_at>=? OR EXISTS (
                SELECT 1 FROM ev_pin WHERE (request_a=p.request_id OR request_b=p.request_id)
                AND released_at IS NULL AND expires_at>?))
            FROM rp_payload p WHERE subject_id IN (SELECT value FROM json_each(?))
            AND (body_z IS NOT NULL OR out_z IS NOT NULL) ORDER BY created_at DESC,rowid DESC""",
            (now - 30 * s.DAY, now, s.encode(sorted(text_players))),
        ):
            player = self.players[sid]
            base_ev, raw_in, raw_out = _decode_turn_evidence(raw_meta)
            if selected is None:
                in_hits = (
                    [x for x in raw_in if x[0] in player.received] if has_body else []
                )
                out_anchors = (
                    [x for x in raw_out if x[0] in player.generated]
                    if has_output
                    else []
                )
                if not in_hits and not out_anchors:
                    continue
            else:
                in_hits = list(raw_in) if has_body else []
                out_anchors = list(raw_out) if has_output else []
            ev = base_ev.copy()
            ev.update(
                id=request,
                at=base_ev["started"],
                end=end,
                in_hits=in_hits,
                out_anchors=out_anchors,
            )
            player.turns.append(ev)

    def evaluate(self, pair: tuple[int, int]) -> Assessment:
        if 0 in pair:  # A known account without any observations.
            return Assessment([], set(), None, frozenset())
        key = min(pair), max(pair)
        dismissed = self.dismissals.get(key, frozenset())
        hits, tokens = rules.evaluate(
            self.players[pair[0]], self.players[pair[1]], self.facts, dismissed
        )
        return Assessment(hits, tokens, self.reviews.get(key), dismissed)
