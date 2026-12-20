"""Player read models and side-effect-free admission simulation."""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime

from fastapi import HTTPException, Request

from . import call_journal as journal, enforcer, issuance
from .store import distribution_store as db


def token_for(identifier):
    token = db.get_managed_token(identifier)
    if not token:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT key FROM managed_tokens WHERE source='user' AND discord_id=?",
                (identifier,),
            ).fetchone()
        if row:
            token = db.get_managed_token(row[0])
    if not token or token["source"] != "user":
        raise HTTPException(404, "未找到该玩家")
    return token


def _player(token, group, stats):
    key = token["key"]
    uid = token["discord_id"]
    grants = [g for g in token["active_grants"] if not g["is_exhausted"]]
    expiry = [g["expires_at"] for g in grants if g["expires_at"] is not None]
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
        "discord_id": uid,
        "display_name": token["discord_display_name"] or token["name"],
        "discord_username": token["discord_username"],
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


def _stats(uid=None):
    now = time.time()
    start = journal.window_start("quota_day", now)
    values = defaultdict(dict)
    clause = "WHERE discord_id=?" if uid else ""
    params = (uid,) if uid else ()
    with db.connect() as conn:
        for r in conn.execute(
            f"""SELECT discord_id,MAX(started_at),
        SUM(CASE WHEN started_at>=? THEN -json_extract(event_json,'$.settlement_delta') ELSE 0 END),
        SUM(CASE WHEN started_at>=? AND json_extract(event_json,'$.status')!='ok' THEN 1 ELSE 0 END)
        FROM call_events {clause} GROUP BY discord_id""",
            (start, now - 86400, *params),
        ):
            values[r[0]].update(last=r[1], used=r[2], errors=r[3])
        for r in conn.execute(
            f"SELECT discord_id,SUM(used_requests) FROM token_grants {clause} GROUP BY discord_id",
            params,
        ):
            values[r[0]]["grants"] = r[1]
    return values


def players(q, filter_by, limit, offset):
    db.provision_personal_tokens_for_verified_users()
    groups = {g["id"]: g for g in db.list_groups()}
    stats = _stats()
    rows = []
    for t in db.list_unified_tokens():
        if t["source"] != "user":
            continue
        row = _player(
            t, groups.get(t["group_id"], groups["default"]), stats[t["discord_id"]]
        )
        if q and not any(
            q.casefold() in str(row[k] or "").casefold()
            for k in (
                "display_name",
                "discord_username",
                "discord_id",
                "group_id",
                "group_name",
                "key_suffix",
            )
        ):
            continue
        if {
            "all": True,
            "disabled": not row["enabled"],
            "has_quota": bool(row["available_summary"]),
            "exhausted": not row["available_summary"],
            "recent_error": row["errors_24h"] > 0,
        }[filter_by]:
            rows.append(row)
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
        "channel": "ge" if enforcer.is_ge_model_name(model) else "pg",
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
        funding_source="grant" if lease.grant_id else "base",
        remaining_in_source=count,
        explanation=f"✅ 可正常调用，将优先扣减{label}（当前{left}，{expiry}）",
    )
    return result


def detail(token, visible):
    uid = token["discord_id"]
    player = _player(token, db.get_group(token["group_id"]), _stats(uid)[uid])
    with db.connect() as conn:
        grants = [
            db._row_to_grant(r)
            for r in conn.execute(
                """SELECT * FROM token_grants WHERE discord_id=?
            ORDER BY expires_at IS NULL,expires_at,created_at""",
                (uid,),
            )
        ]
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
        "visible_models": visible,
        "grants": grants,
        "recent_calls": calls[:20],
        "failure_slots": slots,
        "rp_samples": [
            {k: v for k, v in r.items() if k != "request_payload"}
            for r in journal.samples(uid)
        ],
    }
