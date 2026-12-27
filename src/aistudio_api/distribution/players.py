"""Player read models and side-effect-free admission simulation."""

from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import datetime

from fastapi import HTTPException, Request

from . import call_journal as journal, enforcer, issuance
from .client_meta import summarize_user_agent
from .diagnostics import _known_secrets, safe_caller_label
from .evidence import query as evidence
from .store import distribution_store as db, is_player_ip, normalize_client_ip


def token_for(identifier):
    tokens = db.list_unified_tokens()
    for field in ("player_id", "key"):
        for token in tokens:
            if token[field] == identifier:
                return token
    blocked = _known_secrets()
    for token in sorted(tokens, key=lambda t: bool(t["discord_id"])):
        if identifier in (
            token["name"],
            token["discord_display_name"],
            safe_caller_label(token["name"], blocked=blocked),
        ):
            return token
    raise HTTPException(404, "未找到该账号")


def _player(token, group, stats):
    key = token["key"]
    uid = token["player_id"]
    grants = [g for g in token["active_grants"] if not g["is_exhausted"]]
    expiry = [g["expires_at"] for g in grants if g["expires_at"] is not None]
    if token["expires_at"] is not None:
        expiry.append(token["expires_at"])
    summary = []
    for source in [*grants, token]:
        patterns = source["allowed_models"] or group["allowed_models"]
        buckets = source["model_quotas"]
        if (
            not source["quota_requests"]
            and buckets
            and not source.get("unlimited_quota")
        ):
            patterns = list(buckets)
        for model in patterns:
            left = issuance.exposure(source, model)
            if source.get("unlimited_quota") and not enforcer.select_model_quota_bucket(
                buckets, model
            ):
                left = -1
            if left:
                summary.append(
                    {
                        "model": model,
                        "remaining": left,
                        "expires_at": source["expires_at"],
                    }
                )
    return {
        "player_id": uid,
        "discord_id": token["discord_id"],
        "created_at": token["created_at"],
        "unlimited_quota": token["unlimited_quota"],
        "token_enabled": token["enabled"],
        "display_name": token["discord_display_name"] or token["name"],
        "discord_username": token["discord_username"],
        "last_ip": stats.get("last_ip"),
        "last_ip_at": stats.get("last_ip_at"),
        "last_ip_country": stats.get("last_ip_country", ""),
        "last_ua_summary": stats.get("last_ua_summary", ""),
        "last_ip_source": stats.get("last_ip_source", ""),
        "distinct_ip_count": stats.get("distinct_ip_count", 0),
        "shared_ip_user_count": stats.get("shared_ip_user_count", 0),
        "device_count": stats.get("device_count", 0),
        "shared_device_user_count": stats.get("shared_device_user_count", 0),
        "related_user_count": stats.get("related_user_count", 0),
        "group_id": group["id"],
        "group_name": group["name"],
        "token_key": key,
        "key_Mask": token["masked_key"],
        "key_suffix": key[-4:],
        "enabled": token["enabled"] and group["enabled"] and not token["is_expired"],
        "source": token["source"],
        "inflight": enforcer.active_concurrency_for_key(key),
        "max_concurrency": enforcer._combine_positive_limit(
            token["max_concurrency"], group["max_concurrency"]
        ),
        "rpm_limit": enforcer._combine_positive_limit(
            token["rpm_limit"], group["rpm_limit"]
        ),
        "used_today": stats.get("used", 0),
        "used_total": token["used_requests"] + stats.get("grants", 0),
        "errors_24h": stats.get("errors", 0),
        "last_used_at": stats.get("last"),
        "nearest_expires_at": min(expiry, default=None),
        "available_summary": summary,
        "active_grants_count": len(grants),
    }


def _footprint_counts(conn, uid, values):
    # Keep each exit's owners once. A busy gateway shared by thousands of
    # players must not produce one row per ordered pair in the legacy stats.
    sources = (("user_ip_records", "ip"), ("user_device_records", "device_id"))
    owners: dict[tuple[int, str], set[str]] = defaultdict(set)
    footprints: dict[str, tuple[list[set[str]], list[set[str]]]] = {}
    for kind, (table, column) in enumerate(sources):
        where = (
            f"WHERE {column} IN (SELECT {column} FROM {table} WHERE discord_id=?)"
            if uid
            else ""
        )
        for user, value in conn.execute(
            f"SELECT discord_id,{column} FROM {table} {where}", (uid,) if uid else ()
        ):
            if not value or (not kind and not is_player_ip(value)):
                continue
            group = owners[kind, value]
            group.add(user)
            if not uid or uid == user:
                footprints.setdefault(user, ([], []))[kind].append(group)

    def count(groups: list[set[str]]) -> int:
        if not groups:
            return 0
        largest = max(groups, key=len)
        extra = {
            user
            for group in groups
            if group is not largest
            for user in group
            if user not in largest
        }
        return len(largest) - 1 + len(extra)

    for user, (ips, devices) in footprints.items():
        values[user].update(
            distinct_ip_count=len(ips),
            device_count=len(devices),
            shared_ip_user_count=count(ips),
            shared_device_user_count=count(devices),
            related_user_count=count(ips + devices),
        )


def _stats(uid=None, query=""):
    now = time.time()
    start = journal.window_start("quota_day", now)
    ge_start, _ = journal.ge_quota_window(now)
    values = defaultdict(dict)
    clause = "WHERE discord_id=?" if uid else ""
    params = (uid,) if uid else ()
    with db.connect() as conn:
        labels = journal.legacy_callers(conn)
        call_clause = ""
        call_params = ()
        if uid:
            label = next((name for name, owner in labels.items() if owner == uid), None)
            call_clause = (
                "WHERE discord_id=? OR (COALESCE(discord_id,'')='' AND caller=?)"
            )
            call_params = (uid, label)
            for r in conn.execute(
                f"""SELECT discord_id, CASE WHEN COALESCE(discord_id,'')='' THEN caller END AS legacy,
                    MAX(started_at),
                    SUM(CASE WHEN started_at >= (CASE WHEN channel='ge' THEN ? ELSE ? END) THEN -json_extract(event_json,'$.settlement_delta') ELSE 0 END),
                    SUM(CASE WHEN started_at>=? AND json_extract(event_json,'$.status')!='ok' THEN 1 ELSE 0 END)
                    FROM call_events {call_clause} GROUP BY discord_id,legacy""",
                (ge_start, start, now - 86400, *call_params),
            ):
                owner = r[0] or labels.get(r[1])
                if owner:
                    stats = values[owner]
                    stats.update(
                        last=max(r[2], stats.get("last", 0)),
                        used=stats.get("used", 0) + (r[3] or 0),
                        errors=stats.get("errors", 0) + r[4],
                    )
        else:
            # Covering-index scan for all-time last_used_at without touching event_json pages.
            for r in conn.execute(
                "SELECT discord_id, MAX(started_at) FROM call_events WHERE COALESCE(discord_id,'')<>'' GROUP BY discord_id"
            ):
                values[r[0]]["last"] = r[1]
            for r in conn.execute(
                "SELECT caller, MAX(started_at) FROM call_events WHERE COALESCE(discord_id,'')='' GROUP BY caller"
            ):
                owner = labels.get(r[0])
                if owner:
                    values[owner]["last"] = max(r[1], values[owner].get("last", 0))
            cutoff = min(ge_start, start, now - 86400)
            for r in conn.execute(
                """SELECT discord_id, CASE WHEN COALESCE(discord_id,'')='' THEN caller END AS legacy,
                    SUM(CASE WHEN started_at >= (CASE WHEN channel='ge' THEN ? ELSE ? END) THEN -json_extract(event_json,'$.settlement_delta') ELSE 0 END),
                    SUM(CASE WHEN started_at>=? AND json_extract(event_json,'$.status')!='ok' THEN 1 ELSE 0 END)
                    FROM call_events WHERE started_at>=? GROUP BY discord_id,legacy""",
                (ge_start, start, now - 86400, cutoff),
            ):
                owner = r[0] or labels.get(r[1])
                if owner:
                    stats = values[owner]
                    stats.update(
                        used=stats.get("used", 0) + (r[2] or 0),
                        errors=stats.get("errors", 0) + r[3],
                    )
        for r in conn.execute(
            f"SELECT discord_id,SUM(used_requests) FROM token_grants {clause} GROUP BY discord_id",
            params,
        ):
            values[r[0]]["grants"] = r[1]
        for r in conn.execute(
            f"""SELECT u.discord_id,u.last_ip,u.last_ip_at,r.country,r.last_ua,r.last_source
                FROM verified_users u LEFT JOIN user_ip_records r
                    ON r.discord_id=u.discord_id AND r.ip=u.last_ip
                {"WHERE u.discord_id=?" if uid else ""}
                UNION ALL
                SELECT discord_id,ip,last_seen_at,country,last_ua,last_source FROM (
                    SELECT r.*, ROW_NUMBER() OVER (
                        PARTITION BY discord_id ORDER BY last_seen_at DESC, ip
                    ) AS seq FROM user_ip_records r
                    WHERE NOT EXISTS (SELECT 1 FROM verified_users u WHERE u.discord_id=r.discord_id)
                    {"AND r.discord_id=?" if uid else ""}
                ) WHERE seq=1""",
            params * 2,
        ):
            values[r[0]].update(
                last_ip=r[1],
                last_ip_at=r[2],
                last_ip_country=r[3] or "",
                last_ua_summary=summarize_user_agent(r[4] or ""),
                last_ip_source=r[5] or "",
            )
        _footprint_counts(conn, uid, values)
        if query:
            if normalize_client_ip(query) != "unknown":
                matches = conn.execute(
                    "SELECT discord_id FROM user_ip_records WHERE ip=?", (query,)
                )
            else:
                matches = conn.execute(
                    """SELECT discord_id FROM user_ip_records WHERE instr(ip, ?)>0 OR country=?
                       UNION SELECT discord_id FROM user_device_records WHERE instr(device_id, ?)>0""",
                    (query, query.upper(), query),
                )
            for r in matches:
                values[r[0]]["footprint_match"] = True
    return values


def players(q, filter_by, limit, offset):
    db.provision_personal_tokens_for_verified_users()
    groups = {g["id"]: g for g in db.list_groups()}
    q = q.strip().casefold()
    ip = normalize_client_ip(q)
    stats = _stats(query=ip if ip != "unknown" else q)
    summaries, matches = evidence.summaries(q)
    rows = []
    for t in db.list_unified_tokens():
        uid = t["player_id"]
        info = stats[uid]
        group = groups.get(t["group_id"], groups["default"])
        last_ip = info.get("last_ip") or ""
        footprint_match = info.get("footprint_match") or (
            ip == last_ip if ip != "unknown" else q in last_ip
        )
        display_name = t["discord_display_name"] or t["name"]
        if (
            q
            and q not in t["name"].casefold()
            and not footprint_match
            and uid not in matches
            and not any(
                q in str(val or "").casefold()
                for val in (
                    display_name,
                    uid,
                    t["discord_username"],
                    t["discord_id"],
                    group["id"],
                    group["name"],
                    t["key"][-4:],
                )
            )
        ):
            continue
        row = _player(t, group, info)
        summary = summaries.get(uid, evidence.summary())
        row["evidence_summary"] = summary
        if {
            "all": True,
            "disabled": not row["enabled"],
            "external": t["source"] != "user",
            "discord": t["source"] == "user",
            "has_quota": row["enabled"] and bool(row["available_summary"]),
            "exhausted": row["enabled"] and not row["available_summary"],
            "recent_error": row["errors_24h"] > 0,
            "shared_ip": row["related_user_count"] > 0,
            "strong": summary["strong_peer_count"] > 0,
            "suspected": summary["suspected_peer_count"] > 0,
            "pending_review": summary["pending_review_count"] > 0,
        }[filter_by]:
            rows.append(row)
    rows.sort(
        key=lambda r: (r["last_used_at"] or 0, r["source"] != "user", r["created_at"]),
        reverse=True,
    )
    return {"total": len(rows), "items": rows[offset : offset + limit]}


def request_as(token, method):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/v1/models" if method == "GET" else "/v1/chat/completions",
            "headers": [(b"authorization", ("Bearer " + token["key"]).encode())],
            "query_string": b"",
        }
    )


def simulate(token, model):
    result = {
        "model": model,
        "base_model": journal.base_model(model),
        "channel": journal.model_channel(model),
        "grant_id": None,
        "grant_title": None,
        "remaining_in_source": 0,
        "funding_source": None,
    }
    try:
        lease = enforcer.acquire_token_lease(
            request_as(token, "POST"), model, simulate=True
        )
    except HTTPException as exc:
        detail = (
            exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        )
        result.update(
            allowed=False,
            reason_code=detail.get("code") or detail.get("type", "DENIED"),
            explanation="❌ " + detail.get("message", "调用被拒绝"),
        )
        return result
    source = next(
        (g for g in lease.policy.active_grants if g["id"] == lease.grant_id), token
    )
    count = issuance.exposure(source, model)
    if source.get("unlimited_quota"):
        bucket = enforcer.select_model_quota_bucket(source["model_quotas"], model)
        count = (
            bucket[1] - source["used_model_quotas"].get(bucket[0], 0) if bucket else -1
        )
    title = source.get("title")
    label = f"活动包「{title}」" if lease.grant_id else "常驻额度"
    if lease.funded_by_public:
        label = "已领公共池额度"
    expires = source["expires_at"]
    expiry = (
        datetime.fromtimestamp(expires, journal.BJT).strftime("%Y-%m-%d %H:%M 到期")
        if expires
        else "长期有效"
    )
    left = f"剩余 {count} 次" if count >= 0 else "不限次数"
    result.update(
        allowed=True,
        reason_code="OK",
        grant_id=lease.grant_id,
        grant_title=title,
        funding_source="public_pool"
        if lease.funded_by_public
        else "grant"
        if lease.grant_id
        else "base",
        remaining_in_source=count,
        explanation=f"✅ 可正常调用，将优先扣减{label}（当前{left}，{expiry}）",
    )
    return result


def detail(token, visible):
    uid = token["player_id"]
    observations = evidence.subject_detail(uid)
    player = _player(token, db.get_group(token["group_id"]), _stats(uid)[uid])
    player["evidence_summary"] = observations["evidence_summary"]
    with db.connect() as conn:
        ip_records = [
            {**dict(row), "ua_summary": summarize_user_agent(row["last_ua"])}
            for row in conn.execute(
                "SELECT * FROM user_ip_records WHERE discord_id=? ORDER BY last_seen_at DESC, ip",
                (uid,),
            )
        ]
        device_records = [
            {**dict(row), "ua_summary": summarize_user_agent(row["last_ua"])}
            for row in conn.execute(
                "SELECT * FROM user_device_records WHERE discord_id=? ORDER BY last_seen_at DESC, device_id",
                (uid,),
            )
        ]
        conn.create_function("is_player_ip", 1, is_player_ip, deterministic=True)
        shared_ip_accounts = [
            {
                **dict(row),
                "shared_ips": json.loads(row["shared_ips"]),
                "shared_ip_countries": json.loads(row["shared_ip_countries"]),
            }
            for row in conn.execute(
                """SELECT peer.discord_id, u.display_name, u.username AS discord_username,
                          json_group_object(peer.ip, COALESCE(NULLIF(peer.country,''), mine.country))
                              AS shared_ip_countries,
                          json_group_array(peer.ip) AS shared_ips, MAX(peer.last_seen_at) AS last_seen_at
                   FROM user_ip_records mine JOIN user_ip_records peer
                      ON peer.ip=mine.ip AND peer.discord_id<>mine.discord_id
                   LEFT JOIN verified_users u ON u.discord_id=peer.discord_id
                   WHERE mine.discord_id=? AND is_player_ip(mine.ip)
                   GROUP BY peer.discord_id ORDER BY last_seen_at DESC, peer.discord_id""",
                (uid,),
            )
        ]
        shared_device_accounts = [
            {**dict(row), "shared_devices": json.loads(row["shared_devices"])}
            for row in conn.execute(
                """SELECT peer.discord_id, u.display_name, u.username AS discord_username,
                          json_group_array(json_object('device_id',peer.device_id,
                              'last_seen_at',peer.last_seen_at)) AS shared_devices,
                          MAX(peer.last_seen_at) AS last_seen_at
                   FROM user_device_records mine JOIN user_device_records peer
                      ON peer.device_id=mine.device_id AND peer.discord_id<>mine.discord_id
                   LEFT JOIN verified_users u ON u.discord_id=peer.discord_id
                   WHERE mine.discord_id=? AND mine.device_id<>''
                   GROUP BY peer.discord_id ORDER BY last_seen_at DESC, peer.discord_id""",
                (uid,),
            )
        ]
        grants = [
            db._row_to_grant(r)
            for r in conn.execute(
                """SELECT * FROM token_grants WHERE discord_id=?
            ORDER BY expires_at IS NULL,expires_at,created_at""",
                (uid,),
            )
        ]
        external = {uid: label for label, uid in journal.legacy_callers(conn).items()}
        for peer in [*shared_ip_accounts, *shared_device_accounts]:
            if peer["discord_id"] in external:
                peer["display_name"] = external[peer["discord_id"]]
    now = time.time()
    next_id = next(
        (g["id"] for g in token["active_grants"] if not g["is_exhausted"]), None
    )
    for g in grants:
        expired = g["expires_at"] is not None and g["expires_at"] <= now
        g.update(
            is_next_deduct=g["id"] == next_id and player["enabled"],
            remaining_requests=0 if expired else issuance.remaining(g),
        )
    calls = journal.events(0, now, uid=uid)
    slots = [
        {
            "slot_id": r["failure_slot_id"],
            "time": r["started_at"],
            "model": r["requested_model"],
            "status": r["http_status"],
            "error_message": r["error_message"],
            "settlement_label": r["settlement_label"],
        }
        for r in calls
        if r["failure_slot_id"]
    ][:5]
    return {
        "player": player,
        **observations,
        "ip_records": ip_records,
        "device_records": device_records,
        "shared_ip_accounts": shared_ip_accounts,
        "shared_device_accounts": shared_device_accounts,
        "visible_models": visible,
        "grants": grants,
        "recent_calls": calls[:20],
        "failure_slots": slots,
        "rp_samples": [
            {k: v for k, v in r.items() if k != "request_payload"}
            for r in journal.samples(uid)
        ],
    }
