"""Read models for the protected administration API."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

from ..store import distribution_store as db
from . import archiver, network, rules, schema as s
from .index import Index
from .retention import maintain, trim


def barrier(*, strict: bool = False) -> None:
    if not archiver.flush(5.0 if strict else 1.5):
        s.logger.warning("观测归档刷新超时，继续读取已提交的数据")


def _groups() -> dict[str, list[dict]]:
    return {"strong": [], "suspected": [], "dismissed": [], "public_overlap": []}


def peers(index: Index) -> dict[str, dict[str, list[dict]]]:
    result = defaultdict(_groups)
    for pair in sorted(index.pairs | index.shared.keys()):
        match = index.evaluate(pair)
        if not match.hits and not index.shared.get(pair):
            continue
        group = "dismissed" if match.dismissed else match.level
        shared = sorted(index.shared.get(pair, ()))
        for owner, other in (pair, pair[::-1]):
            player = index.players[other]
            display, username = index.names.get(player.uid, ("", ""))
            result[index.players[owner].uid][group].append(
                {
                    "player_id": player.uid,
                    "display_name": display,
                    "discord_username": username,
                    "level": match.level,
                    "rule_codes": [h["rule_code"] for h in match.hits],
                    "rules": match.hits,
                    "shared_gateways": shared,
                    "review": match.review,
                    "pending_review": match.pending_review,
                    "dismissed": match.dismissed,
                }
            )
    return result


def summary(groups: dict | None = None) -> dict:
    if groups is None:
        groups = _groups()
    matches = groups["strong"] + groups["suspected"]
    return {
        "strong_peer_count": len(groups["strong"]),
        "suspected_peer_count": len(groups["suspected"]),
        "dismissed_peer_count": len(groups["dismissed"]),
        "shared_gateway_peer_count": sum(
            bool(p["shared_gateways"]) for group in groups.values() for p in group
        ),
        "top_reasons": list(
            dict.fromkeys(h["label"] for p in matches for h in p["rules"])
        )[:3],
        "pending_review_count": sum(bool(p["pending_review"]) for p in matches),
    }


@lru_cache(maxsize=1)
def _summaries(_path: Path, _generation: int) -> dict[str, dict]:
    with s.read_only() as c:
        index = Index(c)
        result = {uid: summary(groups) for uid, groups in peers(index).items()}
        # A single shared gateway needs only its owner count, even for a large exit.
        for sid, count in c.execute(
            """WITH gateways AS MATERIALIZED (
          SELECT p.subject_id,p.atom_id,a.owner_count FROM ev_posting p JOIN ev_atom a USING(atom_id)
          WHERE a.kind=? AND a.owner_count>1),
          owners AS (SELECT subject_id,count(*) AS total,max(owner_count)-1 AS peers FROM gateways GROUP BY subject_id)
          SELECT subject_id, peers FROM owners WHERE total=1
          UNION ALL
          SELECT g.subject_id,count(DISTINCT p2.subject_id) FROM owners o
          JOIN gateways g USING(subject_id) JOIN ev_posting p2 USING(atom_id)
          WHERE o.total>1 AND g.subject_id<>p2.subject_id GROUP BY g.subject_id""",
            (s.KINDS["gateway_ip"],),
        ):
            result.setdefault(index.players[sid].uid, summary())[
                "shared_gateway_peer_count"
            ] = count
        return result


_summary_lock = threading.Lock()


def summaries(q: str) -> tuple[dict[str, dict], set[str]]:
    if not archiver.flush(0.25 if q else 1.5):
        s.logger.warning("观测归档刷新超时，继续读取已提交的数据")
    with _summary_lock:
        result = _summaries(db.db_path(), archiver.write_gen)
    matches: set[str] = set()
    if q:
        q = q.casefold()
        ascii_or_caseless = q.isascii() or q == q.upper()
        atom_filter = "AND instr(lower(a.raw_value), ?)>0" if ascii_or_caseless else ""
        params = (len(s.FIELDS), q) if ascii_or_caseless else (len(s.FIELDS),)
        with s.read_only() as c:
            for uid, raw in c.execute(
                f"""SELECT s.account_uid, a.raw_value
                FROM ev_atom a
                CROSS JOIN ev_posting p ON p.atom_id=a.atom_id
                CROSS JOIN ev_subject s ON s.subject_id=p.subject_id
                WHERE a.kind>=0 AND a.kind<? AND a.owner_count>0 {atom_filter}
                AND p.witness_snapshot_id IS NOT NULL
                AND EXISTS(SELECT 1 FROM ev_snapshot snap WHERE snap.snapshot_id=p.witness_snapshot_id AND snap.subject_id=p.subject_id)""",
                params,
            ):
                value = json.loads(raw)
                if any(
                    isinstance(v, str) and q in v.casefold()
                    for v in (value if isinstance(value, list) else [value])
                ):
                    matches.add(uid)
    return result, matches


def pool_peers(entries: list[dict]) -> None:
    if not entries:
        return
    ids = {r["discord_id"] for r in entries}
    barrier()
    with s.read_only() as c:
        index = Index(c, pool=ids)
        grouped = peers(index)
        for entry in entries:
            groups = grouped[entry["discord_id"]]
            entry["pool_evidence_peers"] = [
                {
                    k: p[k]
                    for k in (
                        "player_id",
                        "display_name",
                        "discord_username",
                        "review",
                        "pending_review",
                        "dismissed",
                        "level",
                        "rule_codes",
                        "rules",
                    )
                }
                for p in groups["strong"] + groups["suspected"] + groups["dismissed"]
            ]


def slots(c: sqlite3.Connection, sid: int) -> list[dict]:
    now = time.time()
    pins: dict[str, list[dict]] = defaultdict(list)
    for r in c.execute(
        """SELECT pin.*,account_uid AS peer_player_id FROM ev_pin pin JOIN ev_subject
        ON subject_id=CASE WHEN subject_a=? THEN subject_b ELSE subject_a END WHERE (subject_a=? OR subject_b=?)
        AND released_at IS NULL AND expires_at>?""",
        (sid, sid, sid, now),
    ):
        key = r["request_a"] if sid == r["subject_a"] else r["request_b"]
        pins[key].append(
            {
                k: r[k]
                for k in (
                    "pin_id",
                    "peer_player_id",
                    "rule_code",
                    "expires_at",
                    "created_at",
                )
            }
        )
    rows = []
    for r in c.execute(
        """SELECT p.request_id,p.flow_id,p.branch_of,p.meta_json,p.body_z IS NOT NULL AS has_body,
        p.out_z IS NOT NULL AND (p.created_at>=? OR p.request_id IN (SELECT value FROM json_each(?))) AS has_output,NULL AS state,p.out_flags FROM rp_payload p
        WHERE p.subject_id=? ORDER BY created_at DESC,p.rowid DESC""",
        (now - 30 * s.DAY, s.encode(list(pins)), sid),
    ):
        if not r["has_body"] and not r["has_output"] and r["request_id"] not in pins:
            continue
        data = dict(r)
        meta = json.loads(data.pop("meta_json"))
        meta.pop("_evidence", None)
        rows.append({**meta, **data, "pins": pins[r["request_id"]]})
    return rows


def _profiles(player: rules.Player, facts: rules.Facts) -> list[dict]:
    profiles = []
    for snap in player.snapshots:
        d = snap["fields"]
        for name in (*network.IP_FIELDS, "ipv6_prefix"):
            if ip := d.get(name):
                host = facts.hosts.get(ip, "")
                profiles.append(
                    dict(
                        source=name,
                        ip=ip,
                        ptr=host,
                        snapshot_id=snap["snapshot_id"],
                        first_at=snap["first_at"],
                        last_at=snap["last_at"],
                        network_type=network.classify(d, ip, host),
                        known_proxy=ip in facts.proxies,
                        **{
                            key: d.get(key)
                            for key in ("province", "city", "isp", "country")
                        },
                        **facts.frequency(name, ip),
                    )
                )
    for value, item in player.observations.get("gateway_ip", {}).items():
        if not any(r["ip"] == value and r["source"] == "gateway_ip" for r in profiles):
            profiles.append(
                dict(
                    source="gateway_ip",
                    ip=value,
                    known_proxy=value in facts.proxies,
                    first_at=item["first_at"],
                    last_at=item["last_at"],
                    **facts.frequency("gateway_ip", value),
                )
            )
    return profiles


def subject_detail(uid: str) -> dict:
    barrier()
    with s.read_only() as c:
        row = c.execute(
            "SELECT subject_id,pin_overflows FROM ev_subject WHERE account_uid=?",
            (uid,),
        ).fetchone()
        p = rules.Player(0, uid)
        groups = _groups()
        profiles = []
        if row:
            index = Index(c, row[0], gateways=True)
            p = index.players[row[0]]
            groups = peers(index)[uid]
            profiles = _profiles(p, index.facts)
        return {
            "player_id": uid,
            "evidence_summary": summary(groups),
            "evidence_peers": groups,
            "network_profiles": profiles,
            "environment_snapshots": p.snapshots,
            "rp_slots": slots(c, p.sid),
            "pin_overflows": row[1] if row else 0,
        }


def _pair(index: Index, left: str, right: str) -> tuple[rules.Player, rules.Player]:
    if left == right:
        raise HTTPException(422, "请选择两个不同账号")
    known = None
    out: list[rules.Player] = []
    for uid in (left, right):
        if uid in index.by_uid:
            out.append(index.by_uid[uid])
            continue
        if known is None:
            known = {t["player_id"] for t in db.list_unified_tokens()}
        if uid not in known:
            raise HTTPException(404, "未找到账号观测")
        out.append(rules.Player(0, uid))
    return out[0], out[1]


def _snapshot(p: rules.Player, key: int | None) -> dict:
    if key is None:
        return next(
            (snap for snap in p.snapshots if len(snap["fields"]) >= 15),
            p.snapshots[0] if p.snapshots else {"fields": {}},
        )
    for row in p.snapshots:
        if row["snapshot_id"] == key:
            return row
    raise HTTPException(404, "未找到该账号快照")


def _field(p: rules.Player, snap: dict, name: str, facts: rules.Facts) -> dict | None:
    fields = snap["fields"]
    if name not in fields:
        if (
            name
            in ("cookie_did", "storage_did", "etag_did", "api_device", "gateway_ip")
            and name in p.observations
        ):
            value, obs = max(
                p.observations[name].items(), key=lambda item: item[1]["last_at"]
            )
            if name == "api_device":
                value = json.loads(value)
            return dict(
                value=value,
                source="history",
                first_at=obs["first_at"],
                last_at=obs["last_at"],
                **facts.frequency(name, value),
            )
        return None
    value = fields[name]
    return dict(
        value=value,
        source=snap["source"],
        first_at=snap["first_at"],
        last_at=snap["last_at"],
        **facts.frequency(name, value),
    )


def compare(
    left_player_id: str,
    right_player_id: str,
    left_snapshot_id: int | None = None,
    right_snapshot_id: int | None = None,
) -> dict:
    barrier(strict=True)
    with s.read_only() as c:
        index = Index(c, selected={left_player_id, right_player_id})
        a, b = _pair(index, left_player_id, right_player_id)
        x, y = _snapshot(a, left_snapshot_id), _snapshot(b, right_snapshot_id)
        match = index.evaluate((a.sid, b.sid))
        groups = []
        for group, names in s.GROUPS.items():
            rows = []
            for name in names:
                left = _field(a, x, name, index.facts)
                right = _field(b, y, name, index.facts)
                kind = (
                    "unobserved"
                    if not left or not right
                    else "different"
                    if left["value"] != right["value"]
                    else "common"
                    if left["k"] >= 6
                    else "rare"
                )
                rows.append(
                    {
                        "field": name,
                        "left": left,
                        "right": right,
                        "classification": kind,
                    }
                )
            groups.append({"group": group, "fields": rows})
        return {
            "summary": {"level": match.level, "rules": match.hits},
            "groups": groups,
            "left_snapshot_id": x.get("snapshot_id"),
            "right_snapshot_id": y.get("snapshot_id"),
            "snapshots": {
                "left": [
                    {
                        k: snap[k]
                        for k in (
                            "snapshot_id",
                            "source",
                            "first_at",
                            "last_at",
                            "hits",
                        )
                    }
                    for snap in a.snapshots
                ],
                "right": [
                    {
                        k: snap[k]
                        for k in (
                            "snapshot_id",
                            "source",
                            "first_at",
                            "last_at",
                            "hits",
                        )
                    }
                    for snap in b.snapshots
                ],
            },
            "rp_slots": {"left": slots(c, a.sid), "right": slots(c, b.sid)},
            "recommendations": [h["requests"] for h in match.hits if h.get("requests")],
            "review": match.review,
            "pending_review": match.pending_review,
            "dismissed": match.dismissed,
        }


def review(left_player_id: str, right_player_id: str, verdict: str, note: str) -> dict:
    barrier(strict=True)
    with db.connect() as c, c:
        c.execute("BEGIN IMMEDIATE")
        ids = [
            r[0]
            for r in c.execute(
                "SELECT subject_id FROM ev_subject WHERE account_uid IN (?,?) ORDER BY subject_id",
                (left_player_id, right_player_id),
            )
        ]
        if len(ids) != 2:
            raise HTTPException(404, "请选择两个已观测的账号")
        now = time.time()
        dismissed = "[]"
        if verdict == "false_positive":
            index = Index(c, selected={left_player_id, right_player_id})
            match = index.evaluate((ids[0], ids[1]))
            dismissed = s.encode(sorted(match.tokens | match.dismissed_tokens))
            c.execute(
                """UPDATE ev_pin SET released_at=? WHERE subject_a=? AND subject_b=?
                AND released_at IS NULL""",
                (now, *ids),
            )
            for sid in ids:
                trim(c, sid, now)
        result = dict(
            c.execute(
                """INSERT INTO ev_review(subject_a,subject_b,verdict,note,updated_at,dismissed_json)
                VALUES(?,?,?,?,?,?) ON CONFLICT DO UPDATE SET verdict=excluded.verdict,
                note=excluded.note,updated_at=excluded.updated_at,dismissed_json=excluded.dismissed_json
                RETURNING subject_a,subject_b,verdict,note,updated_at""",
                (*ids, verdict, note, now, dismissed),
            ).fetchone()
        )
        if verdict != "false_positive":
            maintain(c, ids[0])
    archiver.write_gen += 1
    return result


def release(pin_id: int) -> dict:
    barrier(strict=True)
    now = time.time()
    with db.connect() as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            """UPDATE ev_pin SET released_at=? WHERE pin_id=? AND released_at IS NULL
            RETURNING subject_a,subject_b""",
            (now, pin_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "未找到有效固定记录")
        for sid in row:
            trim(c, sid, now)
    archiver.write_gen += 1
    return {"pin_id": pin_id, "released_at": now}
