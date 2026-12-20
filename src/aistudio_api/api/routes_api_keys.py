"""API key management routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from aistudio_api.infrastructure.config import (
    add_configured_api_key,
    delete_configured_api_key,
    get_configured_api_key_items,
    update_configured_api_key,
)
from aistudio_api.infrastructure.config.api_key_store import _UNSET_FIELD
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("routes.system")

router = APIRouter()


class ApiKeyItemModel(BaseModel):
    name: str = "API Key"
    key: str = ""
    created_at: str | None = None
    allowed_models: list[str] | None = None
    group_id: str | None = None
    enabled: bool = True
    rpm_limit: int = 0
    max_concurrency: int = 0
    quota_requests: int = 0
    model_quotas: dict[str, int] | None = None


class CreateApiKeyRequest(BaseModel):
    name: str = "API Key"
    key: str | None = None
    allowed_models: list[str] | None = None
    group_id: str | None = None
    enabled: bool | None = None
    rpm_limit: int | None = None
    max_concurrency: int | None = None
    quota_requests: int | None = None
    model_quotas: dict[str, int] | None = None


class UpdateApiKeyRequest(BaseModel):
    name: str | None = None
    allowed_models: list[str] | None = None
    group_id: str | None = None
    enabled: bool | None = None
    rpm_limit: int | None = None
    max_concurrency: int | None = None
    quota_requests: int | None = None
    model_quotas: dict[str, int] | None = None


def _to_api_key_model(item: dict[str, Any]) -> ApiKeyItemModel:
    return ApiKeyItemModel(
        name=str(item.get("name") or "API Key"),
        key=str(item.get("key") or ""),
        created_at=str(item["created_at"]) if item.get("created_at") else None,
        allowed_models=item.get("allowed_models")
        if isinstance(item.get("allowed_models"), list)
        else None,
        group_id=str(item["group_id"]) if item.get("group_id") else None,
        enabled=bool(item.get("enabled", True)),
        rpm_limit=int(item.get("rpm_limit") or 0),
        max_concurrency=int(item.get("max_concurrency") or 0),
        quota_requests=int(item.get("quota_requests") or 0),
        model_quotas=item.get("model_quotas")
        if isinstance(item.get("model_quotas"), dict)
        else None,
    )


@router.get("/api-keys", response_model=list[ApiKeyItemModel])
async def list_api_keys() -> list[ApiKeyItemModel]:
    """获取 config.yaml 中配置的 API Keys 列表。"""
    items = get_configured_api_key_items()
    return [_to_api_key_model(item) for item in items]


@router.post("/api-keys", response_model=ApiKeyItemModel)
async def create_api_key(req: CreateApiKeyRequest) -> ApiKeyItemModel:
    """在 config.yaml 中添加新的 API Key。"""
    try:
        created = add_configured_api_key(
            name=req.name,
            key=req.key,
            allowed_models=req.allowed_models,
            group_id=req.group_id,
            enabled=req.enabled,
            rpm_limit=req.rpm_limit,
            max_concurrency=req.max_concurrency,
            quota_requests=req.quota_requests,
            model_quotas=req.model_quotas,
        )
    except ValueError as e:
        raise HTTPException(409, detail=str(e)) from e
    from aistudio_api.distribution import ge_channel

    ge_channel.sync_keys_to_ge()
    logger.info(
        "创建 API Key: 备注=%s, 前缀=%s", created["name"], created["key"][:8] + "..."
    )
    return _to_api_key_model(created)


@router.delete("/api-keys/{key_value:path}")
async def delete_api_key(key_value: str) -> dict[str, bool]:
    """在 config.yaml 中删除指定 API Key。"""
    if not delete_configured_api_key(key_value):
        raise HTTPException(404, detail="未找到该 API Key")
    from aistudio_api.distribution import ge_channel

    ge_channel.sync_keys_to_ge()
    logger.info("删除 API Key: 前缀=%s", key_value[:8] + "...")
    return {"ok": True}


@router.put("/api-keys/{key_value:path}", response_model=ApiKeyItemModel)
async def update_api_key_name(
    key_value: str, req: UpdateApiKeyRequest
) -> ApiKeyItemModel:
    """在 config.yaml 中更新指定 API Key 的备注名或扩展策略字段（保留未传字段）。"""
    fields_set = req.model_fields_set
    updated = update_configured_api_key(
        key_value,
        new_name=req.name if "name" in fields_set else None,
        allowed_models=(
            req.allowed_models if "allowed_models" in fields_set else _UNSET_FIELD
        ),
        group_id=req.group_id if "group_id" in fields_set else _UNSET_FIELD,
        enabled=req.enabled if "enabled" in fields_set else _UNSET_FIELD,
        rpm_limit=req.rpm_limit if "rpm_limit" in fields_set else _UNSET_FIELD,
        max_concurrency=(
            req.max_concurrency if "max_concurrency" in fields_set else _UNSET_FIELD
        ),
        quota_requests=(
            req.quota_requests if "quota_requests" in fields_set else _UNSET_FIELD
        ),
        model_quotas=(
            req.model_quotas if "model_quotas" in fields_set else _UNSET_FIELD
        ),
    )
    if updated is None:
        raise HTTPException(404, detail="未找到该 API Key")
    from aistudio_api.distribution import ge_channel

    ge_channel.sync_keys_to_ge()
    logger.info(
        "更新 API Key: 前缀=%s, 备注=%s",
        key_value[:8] + "...",
        updated["name"],
    )
    return _to_api_key_model(updated)
