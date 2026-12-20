"""账号管理接口 Pydantic DTO 与转换辅助函数。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.proxy_policy import (
    mask_proxy_url,
    resolve_account_proxy_source,
    resolve_effective_proxy,
)


class AccountResponse(BaseModel):
    id: str
    name: str
    email: str | None
    created_at: str
    last_used: str | None
    auth_user: str = "0"
    cookie_id: str | None = None
    tier: str = "Free"
    enabled: bool = True
    needs_verification: bool = False
    verification_reason: str | None = None
    group: str = "default"
    notes: str = ""
    outbound_proxy: str = ""
    effective_proxy: str | None = None
    proxy_source: str = ""
    proxy_version: int = 0


def to_account_response(account: AccountMeta) -> AccountResponse:
    cid = getattr(account, "cookie_id", None) or (
        f"cookie_{account.created_at[:16]}"
        if getattr(account, "created_at", None)
        else f"cookie_{account.id}"
    )
    raw_outbound = getattr(account, "outbound_proxy", "") or ""
    _, source = resolve_account_proxy_source(account)
    eff_proxy = resolve_effective_proxy(account)
    return AccountResponse(
        id=account.id,
        name=account.name,
        email=account.email,
        created_at=account.created_at or "",
        last_used=account.last_used,
        auth_user=getattr(account, "auth_user", "0") or "0",
        cookie_id=cid,
        tier=getattr(account, "tier", "Free") or "Free",
        enabled=getattr(account, "enabled", True),
        needs_verification=getattr(account, "needs_verification", False),
        verification_reason=mask_proxy_url(
            getattr(account, "verification_reason", None)
        )
        or None,
        group=getattr(account, "group", "default") or "default",
        notes=getattr(account, "notes", "") or "",
        outbound_proxy=mask_proxy_url(raw_outbound),
        effective_proxy=mask_proxy_url(eff_proxy) or None,
        proxy_source=source,
        proxy_version=int(getattr(account, "proxy_version", 0) or 0),
    )


class UpdateAccountRequest(BaseModel):
    name: str | None = None
    notes: str | None = None
    group: str | None = None
    tier: str | None = None
    outbound_proxy: str | None = None
    apply_to_siblings: bool = True


class UpdateProxyRequest(BaseModel):
    outbound_proxy: str = ""
    apply_to_siblings: bool = True


class UpdateGroupRequest(BaseModel):
    group: str


class UpdateNotesRequest(BaseModel):
    notes: str


class UpdateTierRequest(BaseModel):
    tier: str


class ToggleAccountRequest(BaseModel):
    enabled: bool | None = None


class PresetResponse(BaseModel):
    id: str
    name: str
    description: str = ""
    action: str = "snapshot"
    account_ids: list[str] = []
    target_tiers: list[str] = []
    target_groups: list[str] = []
    is_system: bool = False
    created_at: str = ""
    updated_at: str = ""


class CreatePresetRequest(BaseModel):
    name: str
    description: str = ""
    action: str = "snapshot"
    account_ids: list[str] = []
    target_tiers: list[str] = []
    target_groups: list[str] = []


class SnapshotPresetRequest(BaseModel):
    name: str
    description: str = ""


class ApplyPresetResponse(BaseModel):
    ok: bool = True
    preset_id: str
    preset_name: str
    enabled_count: int
    disabled_count: int
    enabled_account_ids: list[str]
    disabled_account_ids: list[str]


class ImportCookiesRequest(BaseModel):
    cookies: str
    name: str | None = None
    email: str | None = None
    account_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_\-\.@]+$")
    auth_user: str = "0"
    tier: str | None = None
    outbound_proxy: str | None = None


class ImportCookiesResponse(BaseModel):
    account_id: str
    name: str
    cookie_count: int
    auth_user: str = "0"
    tier: str = "Free"


class ProbeAndImportRequest(BaseModel):
    cookies: str
    name_prefix: str | None = None
    outbound_proxy: str | None = None


class ProbeAndImportResponse(BaseModel):
    imported_count: int
    accounts: list[AccountResponse]


class BundleAccountItem(BaseModel):
    id: str | None = None
    name: str | None = None
    email: str | None = None
    cookies: str
    auth_user: str = "0"
    tier: str | None = None
    outbound_proxy: str | None = None


class ImportBundleRequest(BaseModel):
    file_path: str | None = None
    content: str | None = None
    accounts: list[BundleAccountItem] | None = None
    outbound_proxy: str | None = None


class ImportBundleResponse(BaseModel):
    imported_count: int
    accounts: list[AccountResponse]
