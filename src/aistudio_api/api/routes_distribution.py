"""Admin `/api/distribution/*` routes for identity groups, tokens, GE sync, lottery pools, and analytics."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel

from aistudio_api.api.dependencies import get_runtime_state
from aistudio_api.application.model_catalog import ModelCatalog
from aistudio_api.distribution import (
    diagnostics,
    enforcer,
    external_channel,
    ge_channel,
    lottery,
    players,
    public_pool,
)
from aistudio_api.distribution.store import distribution_store
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

from .routes_evidence import admin as evidence_admin
from .routes_panel import router as panel_router

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState

router = APIRouter(prefix="/api/distribution", tags=["distribution"])
router.include_router(panel_router)
router.include_router(evidence_admin)


class GroupCreateRequest(BaseModel):
    id: str | None = None
    name: str
    description: str = ""
    discord_role_ids: list[str] | None = None
    allowed_models: list[str] | None = None
    rpm_limit: int = 0
    max_concurrency: int = 0
    daily_request_limit: int = 0
    enabled: bool = True


class TokenCreateRequest(BaseModel):
    name: str = "API Key"
    key: str | None = None
    group_id: str = "default"
    allowed_models: list[str] | None = None
    unlimited_quota: bool | None = None
    quota_requests: int = 0
    model_quotas: dict[str, int] | None = None
    rpm_limit: int = 0
    max_concurrency: int = 0
    enabled: bool = True
    expires_at: float | int | str | None = None
    ttl_hours: float | None = None
    persist_to_config: bool = False


class GeSyncResponse(BaseModel):
    ok: bool
    skipped: bool
    synced: int
    reason: str | None = None


# ─── Identity Groups CRUD ───


@router.get("/groups")
async def list_identity_groups() -> dict[str, Any]:
    return {"items": distribution_store.list_groups()}


@router.post("/groups")
async def create_identity_group(req: GroupCreateRequest) -> dict[str, Any]:
    try:
        created = distribution_store.create_group(
            group_id=req.id,
            name=req.name,
            description=req.description,
            discord_role_ids=req.discord_role_ids,
            allowed_models=req.allowed_models,
            rpm_limit=req.rpm_limit,
            max_concurrency=req.max_concurrency,
            daily_request_limit=req.daily_request_limit,
            enabled=req.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ge_channel.sync_keys_to_ge()
    return created


@router.put("/groups/{group_id}")
async def update_identity_group(
    group_id: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        updated = distribution_store.update_group(group_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"未找到分组 '{group_id}'")
    ge_channel.sync_keys_to_ge()
    return updated


@router.delete("/groups/{group_id}")
async def delete_identity_group(group_id: str) -> dict[str, bool]:
    try:
        deleted = distribution_store.delete_group(group_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"未找到分组 '{group_id}'")
    ge_channel.sync_keys_to_ge()
    return {"ok": True}


# ─── Unified Tokens CRUD & GE Sync & Available Models ───


@router.get("/tokens")
async def list_distribution_tokens() -> dict[str, Any]:
    return {"items": distribution_store.list_unified_tokens()}


@router.post("/tokens")
async def create_distribution_token(req: TokenCreateRequest) -> dict[str, Any]:
    import time

    expires_ts: float | None = None
    if req.expires_at is not None:
        try:
            expires_ts = lottery.parse_timestamp(
                req.expires_at, field_name="expires_at"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif req.ttl_hours is not None:
        if req.ttl_hours <= 0:
            raise HTTPException(status_code=400, detail="ttl_hours 必须大于 0")
        expires_ts = time.time() + float(req.ttl_hours) * 3600.0

    try:
        created = distribution_store.create_managed_token(
            name=req.name,
            key=req.key,
            source="admin",
            group_id=req.group_id,
            allowed_models=req.allowed_models,
            unlimited_quota=req.unlimited_quota,
            quota_requests=req.quota_requests,
            model_quotas=req.model_quotas,
            rpm_limit=req.rpm_limit,
            max_concurrency=req.max_concurrency,
            enabled=req.enabled,
            expires_at=expires_ts,
            persist_to_config=req.persist_to_config,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    ge_channel.sync_keys_to_ge()
    return created


# The management UI uses stable IDs so credentials stay out of access logs.
@router.get("/accounts/{player_id}")
def account_config(player_id: str) -> dict[str, Any]:
    token = players.token_for(player_id)
    if token["player_id"] != player_id:
        raise HTTPException(404, "未找到该账号")
    return token


@router.put("/accounts/{player_id}")
async def update_account(player_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    token = account_config(player_id)
    if token["source"] == "user" and set(payload) - {"enabled"}:
        raise HTTPException(403, "Discord 验证账号仅支持停启用或换 Key")
    return await update_distribution_token(token["key"], payload)


@router.post("/accounts/{player_id}/rotate")
async def rotate_account(player_id: str) -> dict[str, Any]:
    return await rotate_distribution_token(account_config(player_id)["key"])


@router.delete("/accounts/{player_id}")
async def delete_account(player_id: str) -> dict[str, bool]:
    return await delete_distribution_token(account_config(player_id)["key"])


@router.post("/tokens/{token_key:path}/rotate")
async def rotate_distribution_token(token_key: str) -> dict[str, Any]:
    try:
        with enforcer._ENFORCER_LOCK:
            if enforcer.active_concurrency_for_key(token_key):
                raise HTTPException(409, "该账号尚有在途调用，请结算后换 Key")
            rotated = distribution_store.rotate_managed_token_key(token_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if rotated is None:
        raise HTTPException(status_code=404, detail="未找到该 API Key")
    ge_channel.sync_keys_to_ge()
    return rotated


@router.put("/tokens/{token_key:path}")
async def update_distribution_token(
    token_key: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    updates = dict(payload)
    if "expires_at" in updates and updates["expires_at"] is not None:
        try:
            updates["expires_at"] = lottery.parse_timestamp(
                updates["expires_at"], field_name="expires_at"
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        updated = distribution_store.update_unified_token(token_key, updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="未找到该 API Key")
    ge_channel.sync_keys_to_ge()
    return updated


@router.delete("/tokens/{token_key:path}")
async def delete_distribution_token(token_key: str) -> dict[str, bool]:
    try:
        deleted = distribution_store.delete_unified_token(token_key)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到该 API Key")
    ge_channel.sync_keys_to_ge()
    return {"ok": True}


@router.delete("/grants/{grant_id}")
async def delete_distribution_grant(grant_id: str) -> dict[str, bool]:
    if not distribution_store.delete_grant(grant_id):
        raise HTTPException(status_code=404, detail="未找到该活动奖励记录")
    return {"ok": True}


@router.post("/ge/sync", response_model=GeSyncResponse)
async def trigger_ge_key_sync() -> GeSyncResponse:
    res = ge_channel.sync_keys_to_ge()
    return GeSyncResponse(
        ok=bool(res.get("ok")),
        skipped=bool(res.get("skipped")),
        synced=int(res.get("synced") or 0),
        reason=str(res["reason"]) if res.get("reason") is not None else None,
    )


@router.get("/external-upstreams")
def list_external_upstreams():
    return {"items": external_channel.slots()}


@router.post("/external-upstreams")
def create_external_upstream(req: external_channel.CreateSlot):
    return external_channel.create(req)


@router.put("/external-upstreams/{slot_id}")
def update_external_upstream(slot_id: str, payload: dict[str, Any]):
    return external_channel.update(slot_id, payload)


@router.delete("/external-upstreams/{slot_id}")
def delete_external_upstream(slot_id: str):
    return external_channel.delete(slot_id)


@router.post("/external-upstreams/{slot_id}/probe")
async def probe_external_upstream(slot_id: str):
    return await external_channel.probe(slot_id)


@router.get("/available-models")
async def get_available_models_catalog(
    state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, Any]:
    session = state.client.session if state.client else None
    discovered = await model_discovery.get_models(session=session)
    pg_rows = list(ModelCatalog(discovered))
    pg_models: list[dict[str, str]] = []
    seen_pg: set[str] = set()
    for row in pg_rows:
        mid = enforcer.base_model_id(
            str(row.get("baseModelId") or row.get("id") or row.get("name") or "")
        )
        if mid and mid not in seen_pg:
            seen_pg.add(mid)
            pg_models.append(
                {
                    "id": mid,
                    "channel": "pg",
                    "display_name": mid,
                }
            )

    ge_raw = await ge_channel.list_models()
    ge_ids = dict.fromkeys(
        enforcer.base_model_id("ge/" + ge_channel.strip_ge_model(str(item["id"])))
        for item in ge_raw
        if item.get("id")
    )
    ge_models = [
        {"id": mid, "bare_id": mid, "channel": "ge", "display_name": mid}
        for mid in ge_ids
    ]

    external_models = [
        {"id": item["id"], "channel": "ext", "display_name": item["id"]}
        for item in external_channel.list_models()
    ]
    return {
        "patterns": ["*", "gemini-*", "ge/*", "*carbon*", "*neon*", "*flash*"],
        "pg_models": pg_models,
        "ge_models": ge_models,
        "external_models": external_models,
        "items": [*pg_models, *ge_models, *external_models],
    }


@router.get("/public-pool")
def get_public_pool():
    public_pool.tick_public_pool_scheduler()
    return public_pool.snapshot(admin=True)


@router.put("/public-pool")
def configure_public_pool(req: public_pool.Settings):
    public_pool.configure(req)
    return get_public_pool()


@router.post("/public-pool/add")
def add_public_credit(req: public_pool.Credit):
    public_pool.add(req)
    return get_public_pool()


@router.post("/public-pool/clear")
def clear_public_credit(req: public_pool.Clear):
    public_pool.clear(req.model)
    return get_public_pool()


@router.post("/public-pool/groups/{group_id}/topup")
def topup_public_group(group_id: str):
    public_pool.update_group_stock(group_id)
    return get_public_pool()


@router.post("/public-pool/groups/{group_id}/clear")
def clear_public_group(group_id: str):
    public_pool.update_group_stock(group_id, clear=True)
    return get_public_pool()


@router.get("/public-pool/claims")
def get_public_claims(
    window: public_pool.ClaimWindow = "quota_day",
    q: str = "",
    model: str = "",
):
    return public_pool.list_claims(window, q=q, model=model)


@router.get("/public-pool/notes")
def get_public_notes(q: str = "", status: public_pool.NoteStatus = "all"):
    return {"items": public_pool.list_notes(q, status)}


@router.post("/public-pool/notes")
def add_public_note(req: public_pool.NoteCreate):
    return public_pool.save_note(req)


@router.post("/public-pool/notes/clear")
def clear_public_notes(req: public_pool.ClearNotes):
    return public_pool.clear_notes(req)


@router.put("/public-pool/notes/{note_id}")
def edit_public_note(note_id: int, req: public_pool.NoteEdit):
    return public_pool.save_note(req, note_id)


@router.delete("/public-pool/notes/{note_id}")
def remove_public_note(note_id: int):
    return public_pool.delete_note(note_id)


# ─── Custom Scheduled & Instant Lottery Pools CRUD (Starts 100% Empty!) ───


@router.get("/pools")
def list_lottery_pools() -> dict[str, Any]:
    return {"items": lottery.list_pools(include_entries_summary=True)}


@router.get("/pools/settings")
async def get_lottery_display_settings() -> dict[str, Any]:
    return lottery.get_lottery_settings()


@router.put("/pools/settings")
async def update_lottery_display_settings(
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        return lottery.update_lottery_settings(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/pools/{pool_id}")
def get_lottery_pool(pool_id: str) -> dict[str, Any]:
    detail = lottery.get_pool_detail(pool_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="未找到该奖池")
    return detail


@router.post("/pools")
async def create_lottery_pool(
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        return lottery.create_pool(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/pools/{pool_id}")
async def update_lottery_pool(
    pool_id: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        updated = lottery.update_pool(pool_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="未找到该奖池")
    return updated


@router.post("/pools/{pool_id}/visibility")
async def set_lottery_pool_visibility(
    pool_id: str,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        updated = lottery.set_pool_visibility(pool_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="未找到该奖池")
    return updated


@router.post("/pools/{pool_id}/draw-now")
def draw_lottery_pool_now(pool_id: str) -> dict[str, Any]:
    try:
        drawn = lottery.draw_pool_now(pool_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if drawn is None:
        raise HTTPException(status_code=404, detail="未找到该奖池")
    return drawn


@router.post("/pools/{pool_id}/cancel")
async def cancel_lottery_pool(pool_id: str) -> dict[str, Any]:
    try:
        cancelled = lottery.cancel_pool(pool_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if cancelled is None:
        raise HTTPException(status_code=404, detail="未找到该奖池")
    return cancelled


@router.delete("/pools/{pool_id}")
async def delete_lottery_pool(pool_id: str) -> dict[str, bool]:
    if not lottery.delete_pool(pool_id):
        raise HTTPException(status_code=404, detail="未找到该奖池")
    return {"ok": True}


# ─── Usage Analytics Summary ───


@router.get("/analytics")
async def get_distribution_analytics(days: int = 7) -> dict[str, Any]:
    return diagnostics.get_usage_analytics(days=days)
