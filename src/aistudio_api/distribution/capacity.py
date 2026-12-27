"""Quota-day supply and reward commitments, evaluated per account and model."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from aistudio_api.application.rotator_stats import quota_window
from aistudio_api.config import settings
from aistudio_api.infrastructure.account import extension_bridge
from aistudio_api.infrastructure.config import (
    get_configured_rotator_settings,
    resolve_tier_quota_limits,
    yaml_store,
)

from . import (
    call_journal as journal,
    external_channel,
    ge_channel,
    issuance,
    lottery,
    public_pool,
)
from .store import distribution_store as db

MODELS = (
    "gemini-4-carbon",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-helium",
    "gemini-3.1-pro-preview",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3-flash-preview",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-4-argon",
)
RESETS = {
    "fixed_bjt_16": {"timezone": "Asia/Shanghai", "hour": 16, "minute": 0},
    "pacific_midnight": {"timezone": "America/Los_Angeles", "hour": 0, "minute": 0},
}


class Parameters(BaseModel):
    k503: float = Field(3, ge=0, allow_inf_nan=False)
    reserve_ratio: float = Field(0.1, ge=0, le=1)
    reset_mode: Literal["fixed_bjt_16", "pacific_midnight"] | None = None


class Calibration(BaseModel):
    account_id: str
    model: str
    actual_remaining_requests: issuance.Amount | None = None
    actual_remaining_tokens: issuance.Amount | None = None
    clear: bool = False


class Preview(issuance.Reward):
    recipient_count: issuance.Count
    method: str = "lottery"
    ttl_hours: issuance.OptionalTtlHours = 24
    draw_at: issuance.OptionalTimestamp = None
    exclude_pool_id: str | None = None
    exclude_public_group_id: str | None = None


def settings_update(params):
    if params.reset_mode:
        yaml_store.update_quota_reset(RESETS[params.reset_mode])
    with db.connect() as conn:
        values = issuance.setting(conn, "capacity", {})
    values.update(params.model_dump(exclude={"reset_mode"}, exclude_unset=True))
    issuance.save_setting("capacity", values)


_ge_lock = threading.Lock()
_ge_cache = (None, 0, None)


def _ge_admin():
    global _ge_cache
    base = settings.ge_base_url
    if not base:
        return None
    with _ge_lock:
        now = time.monotonic()
        if (
            _ge_cache[0] == base
            and now < _ge_cache[1]
            and (not _ge_cache[2] or _ge_cache[2]["next_reset_at"] > time.time())
        ):
            return _ge_cache[2]
        result = None
        try:
            secret = os.getenv("AISTUDIO_GE_ADMIN_KEY")
            if not secret and settings.ge_config_path:
                path = Path(settings.ge_config_path)
                if path.is_file():
                    secret = json.loads(path.read_text(encoding="utf-8")).get(
                        "admin_key"
                    )
            headers = (
                {"Authorization": f"Bearer {secret}", "X-Admin-Key": secret}
                if secret
                else {}
            )
            resp = httpx.get(
                base + "/admin/api/state", headers=headers, trust_env=False, timeout=1.5
            )
            resp.raise_for_status()
            data = resp.json()
            data = data.get("data", data)
            today_total = (
                data.get("today_total")
                if isinstance(data.get("today_total"), dict)
                else {}
            )
            server_sec = (
                data.get("server") if isinstance(data.get("server"), dict) else {}
            )
            stats = {**data, **data.get("stats", {}), **data.get("quota", {})}
            raw_quota = stats.get("quota_daily", stats.get("daily_limit"))
            if raw_quota is None and today_total:
                raw_quota = int(os.getenv("AISTUDIO_GE_DAILY_QUOTA", "160"))
            quota = int(raw_quota)
            if (
                "used_today" not in stats
                and "used" not in stats
                and "remaining_today" not in stats
                and today_total
            ):
                answered_default = int(today_total.get("ok", 0))
                skipped = int(today_total.get("skipped", 0))
                used = answered_default + skipped
            else:
                used = int(
                    stats.get(
                        "used_today",
                        stats.get(
                            "used", quota - int(stats.get("remaining_today", quota))
                        ),
                    )
                )
                skipped = int(stats.get("skipped_today", stats.get("skipped", 0)))
                answered_default = max(0, used - skipped)
            reset = float(stats.get("next_reset_at") or 0)
            if reset <= 0:
                reset = journal.ge_quota_window(time.time())[1]
            if not math.isfinite(reset) or quota < 0 or used < 0:
                raise ValueError
            result = {
                "online": bool(stats.get("online", True)),
                "reachable": True,
                "source": "ge_admin_api",
                "quota_daily": quota,
                "used_today": used,
                "skipped_today": skipped,
                "answered_today": int(stats.get("answered_today", answered_default)),
                "remaining_today": max(
                    0, int(stats.get("remaining_today", quota - used))
                ),
                "inflight": int(
                    stats.get(
                        "inflight",
                        server_sec.get("active", ge_channel.ge_inflight_count()),
                    )
                ),
                "next_reset_at": reset,
                "stale": False,
            }
        except (
            httpx.HTTPError,
            ValueError,
            TypeError,
            AttributeError,
            OSError,
            OverflowError,
        ):
            pass
        _ge_cache = (base, now + 10, result)
        return result


def ge_state(rows, now):
    _, reset = journal.ge_quota_window(now)
    state = _ge_admin()
    if state is None:
        answered = sum(
            r["status"] == "ok" and r["settlement_status"] != "free_ge_skipped"
            for r in rows
        )
        skipped = sum(r["settlement_status"] == "free_ge_skipped" for r in rows)
        used = answered + skipped
        state = {
            "online": False,
            "reachable": False,
            "source": "local",
            "quota_daily": 160,
            "used_today": used,
            "answered_today": answered,
            "skipped_today": skipped,
            "remaining_today": max(0, 160 - used),
            "inflight": ge_channel.ge_inflight_count(),
            "next_reset_at": reset,
            "stale": True,
        }
    if state.get("next_reset_at", 0) > 0:
        reset = state["next_reset_at"]
    return dict(
        state,
        quota_timezone=journal.GE_QUOTA_TZ.key,
        next_reset_at=reset,
        seconds_remaining=max(0, int(reset - now)),
    )


def account_stats(state):
    rotator = state.rotator
    stats = rotator.get_all_stats() if rotator else {}
    if state.account_service:
        for acc in state.account_service.list_accounts():
            row = stats.setdefault(
                acc.id, {"name": acc.name, "tier": acc.tier, "enabled": acc.enabled}
            )
            row["needs_verification"] = getattr(acc, "needs_verification", False)
    for aid, row in stats.items():
        row["extension_connected"] = extension_bridge.has_online_instance_for_account(
            aid
        )
        row["offline"] = extension_bridge.is_account_browser_offline(aid)
        row["inflight"] = rotator.get_inflight_count(aid) if rotator else 0
    return stats


def _samples(rows):
    sizes = sorted(
        r["total_tokens"] for r in rows if r["status"] == "ok" and r["total_tokens"] > 0
    )
    return {
        "sample_count": len(sizes),
        "avg_tokens_per_call": round(sum(sizes) / len(sizes)) if sizes else 0,
        "p75_tokens_per_call": sizes[math.ceil(0.75 * len(sizes)) - 1] if sizes else 0,
    }


def _account(aid, row, model, p75, count, k503, offset, now, reset):
    limits = resolve_tier_quota_limits(row.get("tier"), model)
    cap, token_cap = limits.daily_limit, limits.daily_token_limit or 0
    if not cap:
        return None
    details = row.get("today_models", {})
    usage = details.get(model, {})
    req = usage.get("requests", usage.get("success", 0))
    tok = usage.get("total_tokens", 0)
    loss = math.ceil(count * k503)
    req_adj, tok_adj = offset or (0, 0)
    left = max(0, min(cap, cap - req - loss + req_adj))
    tokens = max(0, min(token_cap, token_cap - tok + tok_adj))
    token_calls = (
        tokens // p75 if token_cap and p75 else (left if tokens or not token_cap else 0)
    )
    cooldown = max(row.get("model_cooldowns", {}).get(k, 0) for k in (model, "general"))
    locked = cooldown > 0 and (
        cooldown >= reset - now - 2 or usage.get("last_limit_unit") == "day"
    )
    proxy_ok = row.get("network_avoid_until", 0) <= now
    status, reason = "healthy", ""
    if not row.get("enabled", True):
        status, reason = "disabled", "账号已停用"
    elif row.get("session_expired") or row.get("needs_verification"):
        status, reason = "offline", "登录已失效或待验证"
    elif row.get("offline"):
        status, reason = "offline", "浏览器扩展离线"
    elif locked:
        status, reason = "locked", "429 日锁"
    elif not proxy_ok:
        status, reason = "offline", "网络故障避让中"
    elif cooldown:
        status, reason = "cooldown", "账号冷却中"
    healthy = status == "healthy"
    last = row.get("last_used")
    if isinstance(last, str):
        last = datetime.fromisoformat(last).timestamp()
    return {
        "account_id": aid,
        "name": row.get("name", aid),
        "tier": row.get("tier", "Free"),
        "enabled": row.get("enabled", True),
        "healthy": healthy,
        "status": status,
        "status_reason": reason,
        "extension_connected": row.get("extension_connected", False),
        "proxy_ok": proxy_ok,
        "last_used": last,
        "inflight": row.get("inflight", 0),
        "req_limit": cap,
        "req_used": req,
        "count_503": count,
        "loss_503": loss,
        "calibrated_req_offset": req_adj,
        "calibrated_tok_offset": tok_adj,
        "req_remaining": left,
        "tok_limit": token_cap,
        "tok_used": tok,
        "tok_remaining": tokens,
        "effective_remaining": min(left, token_calls)
        if status in ("healthy", "cooldown")
        else 0,
        "bottleneck": "tokens" if token_calls < left else "requests",
        "is_calibrated": offset is not None,
    }


def supply(accounts, samples):
    healthy = [a for a in accounts if a["healthy"]]
    locked = [a for a in accounts if a["status"] == "locked"]

    def total(key, rows=accounts):
        return sum(a[key] for a in rows)

    cap = total("req_limit")
    tokens = total("tok_limit")
    left = total("req_remaining", healthy)
    effective = total("effective_remaining")
    return dict(
        **samples,
        accounts_total=len(accounts),
        accounts_healthy=len(healthy),
        accounts_locked=len(locked),
        accounts_offline=len(accounts) - len(healthy) - len(locked),
        request_limit_total=cap,
        token_limit_total=tokens,
        used_requests_today=total("req_used"),
        used_tokens_today=total("tok_used"),
        count_503_today=total("count_503"),
        loss_503_requests=total("loss_503"),
        loss_locked_requests=total("req_remaining", locked),
        remaining_requests_raw=left,
        remaining_tokens_raw=total("tok_remaining", healthy),
        breakeven_tokens=tokens // cap if cap else 0,
        effective_remaining=effective,
        single_account_avg_effective=effective // max(1, len(healthy)),
        bottleneck="tokens" if effective < left else "requests",
    )


def _obligations(now, exclude):
    groups = {g["id"]: g for g in db.list_groups()}
    for token in db.list_unified_tokens():
        group = groups.get(token["group_id"], {})
        if (
            not token["enabled"]
            or token.get("is_expired")
            or not group.get("enabled", True)
        ):
            continue
        token["allowed_models"] = (
            token.get("allowed_models") or group.get("allowed_models") or ["*"]
        )
        if not token.get("unlimited_quota") and issuance.remaining(token):
            yield "permanent_unspent", token, 1
        for g in token.get("active_grants", []):
            if not g["is_exhausted"]:
                yield "granted_unspent", g, 1
    for pool in lottery.list_pools(
        include_entries_summary=False, tick=False, now_ts=now
    ):
        if pool["id"] != exclude and pool["remaining_slots"]:
            start = (
                pool["draw_at"]
                if pool["mode"] == "scheduled"
                else max(now, pool["signup_start_at"] or 0)
            )
            if start < now:
                continue
            yield (
                "pending_lottery",
                {
                    "effective_start": start,
                    "allowed_models": pool["allowed_models"],
                    "quota_requests": pool["reward_total_requests"],
                    "model_quotas": pool["reward_model_quotas"],
                },
                pool["remaining_slots"],
            )
    for item in issuance.campaigns():
        if item["enabled"] and (item["expires_at"] is None or item["expires_at"] > now):
            yield "pending_redeem", item, item["remaining_claims"]


def _is_multi_family_grant(reward) -> bool:
    matched = 0
    for candidate in (*MODELS, "ge/*", *db.external_upstreams):
        if candidate == "gemini-4-argon":
            continue
        if issuance.exposure(reward, candidate) > 0:
            matched += 1
            if matched > 1:
                return True
    return False


def liabilities(model, rows, rewards, reset=math.inf, next_reset=math.inf):
    pending = 0
    amounts = {
        "granted_unspent": 0,
        "permanent_unspent": 0,
        "public_pool_unspent": 0,
        "shared_max_exposure": 0,
        "pending_lottery": 0,
        "pending_schedule": 0,
        "pending_redeem": 0,
    }
    for kind, r, n in rewards:
        amount = issuance.exposure(r, model) * n
        if not amount:
            continue
        start = r.get("effective_start", 0)
        if start >= reset:
            if start < next_reset:
                pending += amount
            continue
        if (
            kind in ("permanent_unspent", "granted_unspent")
            and r["quota_requests"]
            and _is_multi_family_grant(r)
        ):
            kind = "shared_max_exposure"
        amounts[kind] += amount
    total = sum(amounts.values())
    consumed = sum(-r["settlement_delta"] for r in rows)
    rate = consumed / (consumed + total) if consumed else 0.65
    return dict(
        **amounts,
        outstanding_total=total,
        next_window_pending=pending,
        player_consumed_today=consumed,
        redemption_rate=rate,
        expected_pressure_today=math.ceil(total * rate),
    )


def evaluate(effective, reserve, total, expected):
    safe = math.floor(effective * (1 - reserve) + 1e-9)
    return {
        "safe_capacity": safe,
        "safe_to_issue": safe - total,
        "full_utilization_ratio": total / max(1, effective),
        "expected_utilization_ratio": expected / max(1, effective),
        "verdict": "red"
        if total > effective or not effective
        else "yellow"
        if total > safe
        else "green",
    }


def _external_supply(slots, samples):
    # Manual budgets have no daily reset. Convert each donor's tighter limit
    # separately so a spare token balance cannot fund a different slot.
    result = supply([], samples)
    healthy = [slot for slot in slots if slot["status"] == "ok"]
    result.update(
        accounts_total=len(slots),
        accounts_healthy=len(healthy),
        accounts_offline=len(slots) - len(healthy),
        request_limit_total=sum(s["max_requests"] for s in slots),
        token_limit_total=sum(s["max_tokens"] for s in slots),
        unlimited_requests=any(not s["max_requests"] for s in healthy),
        unlimited=any(not s["max_requests"] and not s["max_tokens"] for s in healthy),
    )
    for slot in healthy:
        remaining = max(
            0, slot["max_requests"] - slot["used_requests"] - slot["inflight"]
        )
        tokens = max(0, slot["max_tokens"] - slot["used_tokens"])
        result["remaining_requests_raw"] += remaining
        result["remaining_tokens_raw"] += tokens
        # A finite preview sentinel for an unbounded donor, never a dispatch limit.
        calls = remaining if slot["max_requests"] else 10**10
        if slot["max_tokens"]:
            per_call = samples["p75_tokens_per_call"] or (
                max(1, math.ceil(slot["used_tokens"] / slot["used_requests"]))
                if slot["used_requests"] and slot["used_tokens"]
                else 1024
            )
            token_calls = tokens // per_call
            if token_calls < calls:
                result["bottleneck"] = "tokens"
            calls = min(calls, token_calls)
        result["effective_remaining"] += calls
    return result


def snapshot(state, k503=None, reserve_ratio=None, exclude=None):
    return _snapshot(state, k503, reserve_ratio, exclude)[0]


def _snapshot(state, k503=None, reserve_ratio=None, exclude=None, preview_req=None):
    now = time.time()
    start = journal.window_start("quota_day", now)
    date, reset = quota_window(now)
    cfg = get_configured_rotator_settings()["quota_reset"]
    mode = next((k for k, v in RESETS.items() if v == cfg), "custom")
    with db.connect() as conn:
        params = Parameters(**issuance.setting(conn, "capacity", {}))
        offsets = {
            (r["account_id"], r["model"]): (r["req_offset"], r["tok_offset"])
            for r in conn.execute(
                "SELECT * FROM quota_calibrations WHERE window_start=?", (start,)
            )
        }
    if k503 is None:
        k503 = params.k503
    if reserve_ratio is None:
        reserve_ratio = params.reserve_ratio
    events = journal.window_events("quota_day", now)
    stats = account_stats(state)
    stock, groups = public_pool.capacity_plan(
        now, preview_req.exclude_public_group_id if preview_req else None
    )
    rewards = stock + list(_obligations(now, exclude))
    commitments = rewards + list(public_pool.scheduled_obligations(groups, stock, now))
    ge = ge_state([r for r in events if r["channel"] == "ge"], now)
    ge_reset = ge["next_reset_at"]
    windows = {
        "pg": (reset, quota_window(reset + 1)[1]),
        "ge": (ge_reset, journal.ge_quota_window(ge_reset + 1)[1]),
        "ext": (math.inf, math.inf),
    }
    models = []
    attention = set()
    external = {}
    for slot in external_channel.slots():
        external.setdefault(slot["model_id"], []).append(slot)
    shared_models = {
        r["allowed_models"][0]
        for kind, r, _ in commitments
        if kind in ("public_pool_unspent", "pending_schedule")
        and not r["allowed_models"][0].startswith("ge/")
    }
    if preview_req and preview_req.method == "public_pool_topup":
        shared_models.update(
            m for m in preview_req.model_quotas if not m.startswith("ge/")
        )
    for model in (
        *MODELS,
        *sorted(shared_models.difference(MODELS, external)),
        "ge/*",
        *external,
    ):
        is_ge = model == "ge/*"
        channel = "ge" if is_ge else "ext" if model in external else "pg"
        rows = [
            e
            for e in events
            if e["channel"] == channel and (is_ge or e["base_model"] == model)
        ]
        samples = _samples(rows)
        accounts = []
        if channel == "ext":
            name = f"外部捐赠 · {model}"
            s = _external_supply(external[model], samples)
        elif is_ge:
            name = "GE 企业共享池"
            s = supply([], samples)
            left = ge["remaining_today"]
            s.update(
                request_limit_total=ge["quota_daily"],
                used_requests_today=ge["used_today"],
                remaining_requests_raw=left,
                effective_remaining=left,
                single_account_avg_effective=left,
            )
        else:
            name = model.replace("-", " ").title()
            counts = Counter(
                a["account_id"]
                for e in rows
                for a in e["attempts"] or [e]
                if a["http_status"] == 503 and e["status"] != "rejected"
            )
            for aid, info in stats.items():
                account = _account(
                    aid,
                    info,
                    model,
                    samples["p75_tokens_per_call"],
                    counts[aid],
                    k503,
                    offsets.get((aid, model)),
                    now,
                    reset,
                )
                if account:
                    accounts.append(account)
                    if not account["healthy"]:
                        attention.add(aid)
            if not accounts and model not in shared_models:
                continue
            s = supply(accounts, samples)
        debt = liabilities(model, rows, commitments, *windows[channel])
        evaluation = evaluate(
            s["effective_remaining"],
            reserve_ratio,
            debt["outstanding_total"],
            debt["expected_pressure_today"],
        )
        models.append(
            {
                "channel": channel,
                "model": model,
                "display_name": name,
                "supply": s,
                "liabilities": debt,
                "evaluation": evaluation,
                "accounts": accounts,
            }
        )
    pg = max(
        sum(r["channel"] == "pg" for r in journal.inflight()),
        sum(r.get("inflight", 0) for r in stats.values()),
    )
    ext = external_channel.ext_inflight_count()
    snap = {
        "as_of": now,
        "k503": k503,
        "reserve_ratio": reserve_ratio,
        "inflight_total": pg + ge["inflight"] + ext,
        "ext_inflight": ext,
        "pg_inflight": pg,
        "ge_inflight": ge["inflight"],
        "pg_reset": dict(
            **cfg,
            mode=mode,
            quota_date=date,
            next_reset_at=reset,
            seconds_remaining=int(reset - now),
        ),
        "ge_status": ge,
        "attention_accounts_count": len(attention),
        "models": models,
    }
    return snap, rewards, groups, windows


def calibrate(state, req):
    if req.clear:
        with db.connect() as conn, conn:
            conn.execute(
                "DELETE FROM quota_calibrations WHERE account_id=? AND model=?",
                (req.account_id, req.model),
            )
        return {"ok": True}
    snap = snapshot(state)
    a = next(
        (
            a
            for m in snap["models"]
            if m["model"] == req.model
            for a in m["accounts"]
            if a["account_id"] == req.account_id
        ),
        None,
    )
    if not a:
        raise HTTPException(404, "未找到账号或模型")
    r, t = req.actual_remaining_requests, req.actual_remaining_tokens
    if (
        (r is None and t is None)
        or (r or 0) > a["req_limit"]
        or (t or 0) > a["tok_limit"]
    ):
        raise HTTPException(400, "校准余量超出范围")
    req_adj = (
        a["calibrated_req_offset"]
        if r is None
        else r - a["req_limit"] + a["req_used"] + a["loss_503"]
    )
    tok_adj = (
        a["calibrated_tok_offset"] if t is None else t - a["tok_limit"] + a["tok_used"]
    )
    with db.connect() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO quota_calibrations VALUES(?,?,?,?,?)",
            (
                req.account_id,
                req.model,
                journal.window_start("quota_day", snap["as_of"]),
                req_adj,
                tok_adj,
            ),
        )
    return {"ok": True}


def _future_rewards(rewards, groups, start, end):
    for kind, r, n in rewards:
        if kind == "pending_lottery":
            if start <= r["effective_start"] < end:
                yield kind, r, n
        elif r.get("expires_at") is None or r["expires_at"] > start:
            yield kind, r, n
    yield from public_pool.scheduled_obligations(groups, rewards, start, end)


def _full_capacity(model):
    supply = model["supply"]
    if model["channel"] == "ge":
        return supply["request_limit_total"], 0
    p75 = supply["p75_tokens_per_call"]
    calls = [
        min(a["req_limit"], a["tok_limit"] // p75)
        if p75 and a["tok_limit"]
        else a["req_limit"]
        for a in model["accounts"]
        if a["status"] in ("healthy", "locked", "cooldown")
    ]
    return sum(calls), sum(calls) // max(1, len(calls))


def preview(state, req):
    snap, rewards, groups, windows = _snapshot(
        state,
        exclude=req.exclude_pool_id,
        preview_req=req,
    )
    reset = snap["pg_reset"]
    start = max(snap["as_of"], req.draw_at or 0)
    end = (
        req.expires_at
        if req.expires_at is not None
        else start + req.ttl_hours * 3600
        if req.ttl_hours
        else math.inf
    )
    if end <= start:
        raise HTTPException(400, "到期时间必须晚于发放时间")
    fractions = {}
    future = {}
    notes = []
    targets = []
    warnings = []
    requested = reward = req.model_dump()
    # The group editor sends target levels. Only unfilled slots add new liability.
    topup = req.method == "public_pool_topup"
    if topup:
        remaining = public_pool.remaining_at(rewards, start)
        reward = dict(
            requested,
            model_quotas={
                model: max(0, target - remaining[model])
                for model, target in req.model_quotas.items()
            },
        )
    for m in snap["models"]:
        per = issuance.exposure(reward, m["model"])
        if not per and not (topup and issuance.exposure(requested, m["model"])):
            continue
        channel = m["channel"]
        if channel == "ext":
            fractions[channel] = 1
        elif channel not in fractions:
            boundary, following = windows[channel]
            if start >= boundary:
                p0, p1 = boundary, following
                if start >= following:
                    if channel == "ge":
                        p0, p1 = journal.ge_quota_window(start)
                    else:
                        p0, p1 = (
                            journal.window_start("quota_day", start),
                            quota_window(start)[1],
                        )
                future[channel] = list(_future_rewards(rewards, groups, p0, p1))
                boundary = p1
            fraction = min(1, max(0, boundary - start) / (end - start))
            fractions[channel] = fraction
            if fraction < 1:
                title = (
                    "GE 太平洋零点"
                    if channel == "ge"
                    else f"PG {reset['hour']:02d}:{reset['minute']:02d}"
                )
                notes.append(
                    f"生效后约 {(boundary - start) / 3600:.1f} 小时到 {title} 重置，约 {fraction:.0%} 落在生效周期，{1 - fraction:.0%} 结转"
                )
        fraction = fractions[channel]
        s, d = m["supply"], m["liabilities"]
        if channel in future:
            cap, average = _full_capacity(m)
            existing = sum(
                issuance.exposure(r, m["model"]) * n for _, r, n in future[channel]
            )
        else:
            cap, average = s["effective_remaining"], s["single_account_avg_effective"]
            existing = d["outstanding_total"]
        new = req.recipient_count * per
        total = existing + new
        expected = math.ceil((existing + new * fraction) * d["redemption_rate"])
        ev = evaluate(cap, snap["reserve_ratio"], total, expected)
        margin = ev["safe_capacity"] - total
        count = max(0, ev["safe_capacity"] - existing) // per if per else 0
        if margin < 0:
            warnings.append(f"{m['display_name']} 超出安全容量 {-margin} 次")
        targets.append(
            {
                "model": m["model"],
                "channel": channel,
                "unlimited": s.get("unlimited", False),
                "display_name": m["display_name"],
                "effective_remaining": cap,
                "safe_capacity": ev["safe_capacity"],
                "existing_outstanding": existing,
                "projected_outstanding": total,
                "full_utilization_ratio": ev["full_utilization_ratio"],
                "expected_pressure": expected,
                "expected_utilization_ratio": ev["expected_utilization_ratio"],
                "after_safe_to_issue": margin,
                "max_safe_recipients": count,
                "additional_safe_recipients": max(0, count - req.recipient_count),
                "n_minus_1_account_margin": margin - average
                if m["channel"] == "pg"
                else margin,
                "verdict": ev["verdict"],
            }
        )
    if not targets:
        warnings.append("没有匹配的容量模型")
    warning = None
    if end - start < 3600 and any(
        t["projected_outstanding"] > t["safe_capacity"] for t in targets
    ):
        warning = "有效期不足一小时且超出安全容量，可能集中排队"
    return {
        "projected_issuance": req.recipient_count * issuance.remaining(reward),
        "evaluates_next_period": bool(future),
        "period_note": (
            f"{'、'.join(c.upper() for c in future)} 生效时间在重置后，已按新配额日满血算力和该周期承诺独立预演，不占用今日剩余额度。"
            if future
            else None
        ),
        "crosses_reset": bool(notes),
        "today_window_fraction": min(fractions.values(), default=1),
        "cross_reset_note": "。".join(notes) or None,
        "throughput_warning": warning,
        "targets": targets,
        "warnings": warnings,
    }
