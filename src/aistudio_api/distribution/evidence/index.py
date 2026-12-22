"""Build one consistent view of owners, timelines and denominators per WAL read."""

from __future__ import annotations

import json
import sqlite3
import zlib
from collections import defaultdict

from . import network, rules, schema as s, snapshots, text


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
        self.reviews = {
            (r[0], r[1]): dict(r) for r in c.execute("SELECT * FROM ev_review")
        }
        counts: dict[tuple[int, str], int] = {}
        proxies = {
            json.loads(r[0])
            for r in c.execute(
                "SELECT raw_value FROM ev_atom WHERE kind=?", (snapshots.PROXY_EXIT,)
            )
        }
        hosts: dict[str, str] = {}
        denials: dict[str, float] = {}
        self.facts = rules.Facts(masks, counts, proxies, hosts, denials)
        candidate_kinds = [
            s.KINDS[name]
            for name in ("cookie_did", "storage_did", "etag_did", *network.DIRECT)
        ]
        candidate_kinds.extend(
            [
                snapshots.CORE,
                text.MESSAGE,
                text.PARAGRAPH,
                text.SHORT,
                text.PAIR,
                text.TRIPLE,
            ]
        )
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
                f"""SELECT a.atom_id,p.subject_id FROM ev_atom a
                JOIN ev_posting p USING(atom_id)
                WHERE a.kind IN (SELECT value FROM json_each(?)) AND
                (owner_count BETWEEN 2 AND 5 OR (kind IN (?,?,?) AND owner_count BETWEEN 6 AND 64)) {where}""",
                (
                    s.encode(candidate_kinds),
                    *signed,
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
            needed = {i for pair in self.pairs for i in pair}
            if focus is not None and gateways:
                needed.add(focus)
        else:
            needed = {self.by_uid[u].sid for u in selected if u in self.by_uid}
        if not needed:
            return
        args = (s.encode(sorted(needed)),)
        denials.update(
            c.execute(
                """SELECT request_id,started_at FROM call_events
            WHERE discord_id IN (SELECT account_uid FROM ev_subject WHERE subject_id IN (SELECT value FROM json_each(?)))
            AND json_extract(event_json,'$.deny_reason')='personal_quota' AND json_extract(event_json,'$.http_status')=429""",
                args,
            )
        )
        for r in c.execute(
            "SELECT * FROM ev_snapshot WHERE subject_id IN (SELECT value FROM json_each(?)) ORDER BY last_at DESC,snapshot_id DESC",
            args,
        ):
            data = json.loads(zlib.decompress(r["raw_z"]))
            # Pre-upgrade snapshots have no auxiliary exit postings.
            proxies.update(network.exits(data))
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
                    "observed": list(data),
                }
            )
        for r in c.execute(
            """SELECT p.*,a.kind,a.digest,a.raw_value,a.owner_count FROM ev_posting p
                JOIN ev_atom a USING(atom_id) WHERE p.subject_id IN (SELECT value FROM json_each(?))""",
            args,
        ):
            player = self.players[r["subject_id"]]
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
            if r["out_first_at"] is not None and kind == text.PARAGRAPH:
                player.generated[h] = r["out_first_at"]
            if r["flags"] & s.MULTI_FLOW and kind in (text.MESSAGE, text.SHORT):
                player.private.add(h)
        for r in c.execute(
            """SELECT request_id,subject_id,flow_id,created_at,meta_json
            FROM rp_payload WHERE subject_id IN (SELECT value FROM json_each(?)) ORDER BY created_at,rowid""",
            args,
        ):
            meta = json.loads(r[4])
            if ev := meta.get("_evidence"):
                player = self.players[r[1]]
                ev.update(
                    id=r[0],
                    at=ev.get("started", r[3]),
                    end=r[3],
                    flow=r[2],
                    growth=set(ev["grown"]) - player.private,
                )
                self.players[r[1]].turns.append(ev)

    def evaluate(self, pair: tuple[int, int]) -> list[dict]:
        return rules.evaluate(self.players[pair[0]], self.players[pair[1]], self.facts)
