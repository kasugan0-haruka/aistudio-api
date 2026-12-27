"""Admin endpoints mounted under the authenticated distribution router."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from aistudio_api.distribution import (
    call_journal as journal,
    capacity,
    enforcer,
    issuance,
    players,
    pricing,
)
from aistudio_api.distribution.store import distribution_store as db

from . import routes_openai
from .dependencies import get_runtime_state

router = APIRouter()
Window = Literal["quota_day", "bjt_day", "1h", "24h", "7d"]


@router.get("/capacity")
def capacity_snapshot(
    k503: float | None = Query(None, ge=0, allow_inf_nan=False),
    reserve_ratio: float | None = Query(None, ge=0, le=1),
    state=Depends(get_runtime_state),
):
    return capacity.snapshot(state, k503, reserve_ratio)


@router.post("/capacity/settings")
def update_settings(req: capacity.Parameters, state=Depends(get_runtime_state)):
    capacity.settings_update(req)
    return capacity.snapshot(state)


@router.post("/capacity/calibrate")
def calibrate(req: capacity.Calibration, state=Depends(get_runtime_state)):
    return capacity.calibrate(state, req)


@router.post("/issuance/preview")
def preview(req: capacity.Preview, state=Depends(get_runtime_state)):
    return capacity.preview(state, req)


@router.post("/issuance/direct")
def direct(req: issuance.Direct):
    return issuance.direct(req)


@router.get("/issuance/batches")
def batches(limit: int = Query(50, ge=1)):
    return issuance.batches(limit)


@router.post("/issuance/batches/{batch_id}/revoke")
def revoke_batch(batch_id: str):
    result = issuance.revoke(batch_id, True)
    if not result:
        raise HTTPException(404, "未找到发放批次")
    return result


@router.post("/grants/{grant_id}/revoke")
def revoke_grant(grant_id: str):
    result = issuance.revoke(grant_id, False)
    if not result:
        raise HTTPException(404, "未找到额度包")
    return result


@router.get("/issuance/method-budgets")
def budgets():
    with db.connect() as conn:
        return issuance.setting(conn, "method_budgets", issuance.Budgets().model_dump())


@router.put("/issuance/method-budgets")
def update_budgets(req: issuance.Budgets):
    return issuance.save_setting("method_budgets", req.model_dump())


@router.get("/redeem-codes")
def campaigns():
    return {"items": issuance.campaigns()}


@router.post("/redeem-codes")
def create_code(req: issuance.Campaign):
    return issuance.create_code(req)


@router.patch("/redeem-codes/{campaign_id}")
def edit_code(campaign_id: str, req: issuance.CampaignChange):
    return issuance.change_code(campaign_id, req)


@router.delete("/redeem-codes/{campaign_id}")
def delete_code(campaign_id: str):
    return issuance.change_code(campaign_id, None)


@router.get("/players")
def list_players(
    q: str = Query("", description="玩家资料、历史 IP、国家码或设备 ID"),
    filter_by: Literal[
        "all",
        "external",
        "discord",
        "has_quota",
        "exhausted",
        "recent_error",
        "disabled",
        "shared_ip",
        "strong",
        "suspected",
        "pending_review",
    ] = Query(
        "all", alias="filter", description="shared_ip 匹配同 IP 或同设备的关联账号"
    ),
    limit: int = Query(200, ge=1),
    offset: int = Query(0, ge=0),
):
    return players.players(q, filter_by, limit, offset)


@router.get("/players/{player_id:path}/rp-samples/{sample_id}")
def sample(player_id: str, sample_id: str):
    row = journal.sample(players.token_for(player_id)["player_id"], sample_id)
    if row:
        return row
    raise HTTPException(404, "未找到该请求原文")


class Simulation(BaseModel):
    model: str = Field(min_length=1)


@router.post("/players/{player_id:path}/simulate")
def simulate(player_id: str, req: Simulation):
    return players.simulate(players.token_for(player_id), req.model)


@router.get("/players/{player_id:path}")
async def player_detail(player_id: str, state=Depends(get_runtime_state)):
    token = await run_in_threadpool(players.token_for, player_id)
    try:
        catalog = await routes_openai.list_models(
            players.request_as(token, "GET"), state
        )
        visible = [r["id"] for r in catalog["data"]]
    except HTTPException as exc:
        if exc.status_code not in (401, 403):
            raise
        visible = []
    return await run_in_threadpool(players.detail, token, visible)


class CallAdmissionPausePayload(BaseModel):
    paused: bool
    message: str = Field(default="", max_length=500)


@router.get("/calls/pause")
def get_calls_pause():
    return enforcer.get_call_admission_pause()


@router.put("/calls/pause")
def update_calls_pause(req: CallAdmissionPausePayload):
    return enforcer.set_call_admission_pause(paused=req.paused, message=req.message)


@router.get("/calls")
def calls(
    window: Window | Literal["all"] = "quota_day",
    channel: Literal["", "pg", "ge", "ext"] = "",
    model: str = "",
    caller: str = "",
    account_id: str = "",
    status: Literal["", "ok", "error", "aborted", "rejected"] = "",
    settlement: Literal["", "charged", "free"] = "",
    group_by: Literal["none", "player"] = "none",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    now = time.time()
    rows = journal.window_events(
        window,
        now,
        channel=channel,
        model=model,
        caller=caller,
        account=account_id,
        status=status,
        settlement=settlement,
    )
    grouped = group_by == "player"
    items = journal.groups(rows) if grouped else rows
    page = items[offset : offset + limit]
    active = [
        a
        for a in journal.inflight()
        if (not channel or channel == a["channel"])
        and (not account_id or a["account_id"] == account_id)
        and model.casefold() in a["model"].casefold()
        and caller.casefold()
        in (a["caller"] + " " + str(a["discord_id"] or "")).casefold()
    ]
    return {
        "total": len(items),
        "inflight": active,
        "items": [] if grouped else page,
        "player_groups": page if grouped else [],
        "admission_pause": enforcer.get_call_admission_pause(),
    }


@router.get("/overview")
def overview(window: Window = "quota_day", state=Depends(get_runtime_state)):
    snap = capacity.snapshot(state)
    now = snap["as_of"]
    start = journal.window_start(window, now)
    rows = journal.window_events(window, now)
    if window == "quota_day":
        start = min(start, journal.ge_quota_window(now)[0])
    groups = journal.groups(rows)
    hours = {}
    failures = []
    errors = 0
    for r in reversed(rows):
        ts = int(r["started_at"] // 3600) * 3600
        hour = hours.setdefault(
            ts,
            {
                "hour_ts": ts,
                "label": datetime.fromtimestamp(ts, journal.BJT).strftime("%H:%M"),
                "pg_ok": 0,
                "ge_ok": 0,
                "ext_ok": 0,
                "errors": 0,
            },
        )
        if r["status"] == "ok":
            hour[r["channel"] + "_ok"] += 1
        else:
            errors += 1
            hour["errors"] += 1
            failures.append(
                dict(
                    ts=r["started_at"],
                    model=r["requested_model"],
                    **{
                        k: r[k]
                        for k in (
                            "request_id",
                            "caller",
                            "discord_id",
                            "channel",
                            "account_id",
                            "http_status",
                            "error_message",
                            "settlement_status",
                            "settlement_label",
                        )
                    },
                )
            )
    top = [
        {
            "player_id": g["discord_id"] or g["caller"],
            "display_name": g["caller"],
            "requests": g["requests"],
            "charged": g["charged_count"],
            "errors": g["error_count"],
            "total_tokens": g["total_tokens"],
        }
        for g in groups[:10]
    ]
    count = len(rows)
    ge = snap["ge_status"]
    carbon = snap["models"][0]
    all_accounts = {a["account_id"] for m in snap["models"] for a in m["accounts"]}
    alerts = []
    pause_state = enforcer.get_call_admission_pause()
    if pause_state["paused"]:
        alerts.append(
            {
                "level": "warning",
                "code": "calls_paused",
                "message": f"当前已手动暂停接收用户新调用：{pause_state['message']}",
                "target_route": "/calls",
            }
        )
    seen = set()
    for m in snap["models"]:
        for a in m["accounts"]:
            key = (
                a["account_id"],
                a["status"],
                m["model"] if a["status"] == "locked" else "",
            )
            if not a["healthy"] and key not in seen:
                seen.add(key)
                alerts.append(
                    {
                        "level": "warning",
                        "code": "account_" + a["status"],
                        "message": f"{a['name']} 在 {m['model']} 处于{a['status_reason']}状态",
                        "target_route": "/channels",
                    }
                )
    if ge["stale"]:
        alerts.append(
            {
                "level": "warning",
                "code": "ge_stale",
                "message": "GE 管理接口不可达，使用本地估算",
                "target_route": "/channels",
            }
        )
    online_accounts = {
        a["account_id"]
        for m in snap["models"]
        for a in m["accounts"]
        if a["status"] not in ("offline", "disabled")
    }
    carbon_margin = carbon["evaluation"]["safe_to_issue"]
    carbon_note = (
        f"Carbon 还可安全发放 {carbon_margin} 次"
        if carbon_margin >= 0
        else f"Carbon 满额兑现缺口 {carbon_margin} 次（健康 {carbon['supply']['accounts_healthy']}/{carbon['supply']['accounts_total']} 号）"
    )
    headline = (
        f"PG {len(online_accounts)}/{len(all_accounts)} 号在线 · "
        f"{carbon_note} · GE 今日剩余 {ge['remaining_today']}/{ge['quota_daily']} 次"
    )
    cost_summary = pricing.summarize_window_costs(rows)
    kpis = {
        "total_requests": count,
        "success_requests": count - errors,
        "error_requests": errors,
        "success_rate": (count - errors) / count if count else 0,
        "active_players": len(groups),
        "charged_quota_total": sum(-r["settlement_delta"] for r in rows),
        "free_fault_total": sum(r["settlement_status"] == "free_fault" for r in rows),
        **cost_summary,
        "inflight_total": snap["inflight_total"],
        "pg_requests": sum(r["channel"] == "pg" for r in rows),
        "ge_requests": sum(r["channel"] == "ge" for r in rows),
        "ext_requests": sum(r["channel"] == "ext" for r in rows),
        "total_tokens": sum(r["total_tokens"] for r in rows),
    }
    return {
        "window": window,
        "window_start": start,
        "window_end": now,
        "headline": headline,
        "kpis": kpis,
        "hourly_series": list(hours.values()),
        "alerts": alerts,
        "top_players": top,
        "recent_failures": failures[-10:][::-1],
    }
