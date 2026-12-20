"""Thread-safe API key CRUD helpers backed by config.yaml."""

from __future__ import annotations

import copy
import os
import secrets
from datetime import UTC, datetime
from typing import Any

from aistudio_api.config import resolve_config_file

_UNSET_FIELD: object = object()


def _normalize_allowed_models(raw: object) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return parts or None
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return None


def _normalize_model_quotas(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for k, v in raw.items():
        pat = str(k).strip()
        if not pat or isinstance(v, bool):
            continue
        try:
            limit = int(v)
        except (TypeError, ValueError):
            continue
        if pat == "*" and limit <= 0:
            continue
        if limit >= 0:
            result[pat] = limit
    return result


def _normalize_nonneg_int(raw: object, default: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(str(raw))
    except (TypeError, ValueError):
        return default
    return max(0, val)


def _normalize_api_key_entries(raw_keys: object) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if isinstance(raw_keys, list):
        for entry in raw_keys:
            if isinstance(entry, dict):
                key_val = str(entry.get("key") or "").strip()
                if not key_val:
                    continue
                name_val = str(entry.get("name") or "API Key").strip() or "API Key"
                created_val = str(entry.get("created_at") or "").strip()
                # Preserve all existing fields on the YAML dict (especially allowed_models!)
                preserved: dict[str, Any] = copy.deepcopy(entry)
                preserved["key"] = key_val
                preserved["name"] = name_val
                preserved["created_at"] = created_val
                if "allowed_models" in entry:
                    norm_models = _normalize_allowed_models(entry.get("allowed_models"))
                    if norm_models is not None:
                        preserved["allowed_models"] = norm_models
                    else:
                        preserved.pop("allowed_models", None)
                if "group_id" in entry:
                    gid = str(entry.get("group_id") or "").strip()
                    if gid:
                        preserved["group_id"] = gid
                    else:
                        preserved.pop("group_id", None)
                if "enabled" in entry and entry["enabled"] is not None:
                    preserved["enabled"] = bool(entry["enabled"])
                if "unlimited_quota" in entry and entry["unlimited_quota"] is not None:
                    preserved["unlimited_quota"] = bool(entry["unlimited_quota"])
                for int_field in ("rpm_limit", "max_concurrency", "quota_requests"):
                    if int_field in entry and entry[int_field] is not None:
                        preserved[int_field] = _normalize_nonneg_int(entry[int_field])
                if "model_quotas" in entry and entry["model_quotas"] is not None:
                    preserved["model_quotas"] = _normalize_model_quotas(
                        entry["model_quotas"]
                    )
                items.append(preserved)
            elif isinstance(entry, str) and entry.strip():
                items.append(
                    {"key": entry.strip(), "name": "API Key", "created_at": ""}
                )
    elif isinstance(raw_keys, str):
        for line in raw_keys.splitlines():
            for part in line.split(","):
                s = part.strip()
                if s:
                    items.append({"key": s, "name": "API Key", "created_at": ""})
    return items


def _apply_optional_fields(
    target: dict[str, Any],
    *,
    allowed_models: object = _UNSET_FIELD,
    group_id: object = _UNSET_FIELD,
    enabled: object = _UNSET_FIELD,
    unlimited_quota: object = _UNSET_FIELD,
    rpm_limit: object = _UNSET_FIELD,
    max_concurrency: object = _UNSET_FIELD,
    quota_requests: object = _UNSET_FIELD,
    model_quotas: object = _UNSET_FIELD,
) -> None:
    if allowed_models is not _UNSET_FIELD:
        norm_models = _normalize_allowed_models(allowed_models)
        if norm_models is not None:
            target["allowed_models"] = norm_models
        else:
            target.pop("allowed_models", None)
    if group_id is not _UNSET_FIELD:
        gid = str(group_id or "").strip()
        if gid:
            target["group_id"] = gid
        else:
            target.pop("group_id", None)
    if enabled is not _UNSET_FIELD:
        if enabled is None or enabled is True:
            if "enabled" in target and enabled is True:
                target["enabled"] = True
            elif enabled is None:
                target.pop("enabled", None)
        else:
            target["enabled"] = bool(enabled)
    if unlimited_quota is not _UNSET_FIELD:
        if unlimited_quota is True:
            target["unlimited_quota"] = True
        else:
            target.pop("unlimited_quota", None)
    for field_name, raw_val in (
        ("rpm_limit", rpm_limit),
        ("max_concurrency", max_concurrency),
        ("quota_requests", quota_requests),
    ):
        if raw_val is not _UNSET_FIELD:
            val = _normalize_nonneg_int(raw_val)
            if val > 0 or field_name in target:
                target[field_name] = val
                if val == 0:
                    target.pop(field_name, None)
    if model_quotas is not _UNSET_FIELD:
        mq = _normalize_model_quotas(model_quotas)
        if mq:
            target["model_quotas"] = mq
        else:
            target.pop("model_quotas", None)


def get_configured_api_key_items(
    config_path: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """获取 config.yaml 中配置的结构化 API Key 列表（完整保留 allowed_models 等策略字段）。"""
    from . import yaml_store

    resolved_path = resolve_config_file(config_path)
    path_key = str(resolved_path.resolve())
    with yaml_store._CONFIG_LOCK:
        mtime = yaml_store.config_mtime_ns(resolved_path)
        cached = yaml_store._API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return copy.deepcopy(cached[2])

        config = yaml_store.load_yaml_config(resolved_path)
        items = _normalize_api_key_entries(config.get("api_keys"))
        keys_set = frozenset(str(item["key"]) for item in items if item.get("key"))
        yaml_store._API_KEYS_CACHE[path_key] = (mtime, keys_set, items)
        return copy.deepcopy(items)


def get_configured_api_keys(
    config_path: str | os.PathLike[str] | None = None,
) -> frozenset[str]:
    """获取 config.yaml 中配置的所有 API Key 集合。"""
    from . import yaml_store

    resolved_path = resolve_config_file(config_path)
    path_key = str(resolved_path.resolve())
    with yaml_store._CONFIG_LOCK:
        mtime = yaml_store.config_mtime_ns(resolved_path)
        cached = yaml_store._API_KEYS_CACHE.get(path_key)
        if cached is not None and cached[0] == mtime:
            return cached[1]
        items = get_configured_api_key_items(config_path)
        return frozenset(str(item["key"]) for item in items if item.get("key"))


def add_configured_api_key(
    *,
    name: str,
    key: str | None = None,
    allowed_models: list[str] | None = None,
    group_id: str | None = None,
    enabled: bool | None = None,
    unlimited_quota: bool | None = None,
    rpm_limit: int | None = None,
    max_concurrency: int | None = None,
    quota_requests: int | None = None,
    model_quotas: dict[str, int] | None = None,
    expires_at: float | None = None,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Thread-safely append a new API key entry to config.yaml. Raises ValueError on duplicate."""
    from . import yaml_store

    resolved = resolve_config_file(config_path)
    new_key = (
        key.strip() if key and key.strip() else f"sk-aistudio-{secrets.token_hex(16)}"
    )
    created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    clean_name = name.strip() if name.strip() else "API Key"

    with yaml_store._CONFIG_LOCK:
        parsed = yaml_store._read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        if any(item["key"] == new_key for item in existing_items):
            raise ValueError("该 API Key 已存在")
        new_entry: dict[str, Any] = {
            "name": clean_name,
            "key": new_key,
            "created_at": created_at,
        }
        if expires_at is not None:
            new_entry["expires_at"] = expires_at
        _apply_optional_fields(
            new_entry,
            allowed_models=allowed_models
            if allowed_models is not None
            else _UNSET_FIELD,
            group_id=group_id if group_id is not None else _UNSET_FIELD,
            enabled=enabled if enabled is not None else _UNSET_FIELD,
            unlimited_quota=(
                unlimited_quota if unlimited_quota is not None else _UNSET_FIELD
            ),
            rpm_limit=rpm_limit if rpm_limit is not None else _UNSET_FIELD,
            max_concurrency=(
                max_concurrency if max_concurrency is not None else _UNSET_FIELD
            ),
            quota_requests=(
                quota_requests if quota_requests is not None else _UNSET_FIELD
            ),
            model_quotas=model_quotas if model_quotas is not None else _UNSET_FIELD,
        )
        existing_items.append(new_entry)
        parsed["api_keys"] = existing_items
        yaml_store._write_parsed_yaml(resolved, parsed)
        return copy.deepcopy(new_entry)


def delete_configured_api_key(
    key_value: str,
    config_path: str | os.PathLike[str] | None = None,
) -> bool:
    """Thread-safely remove an API key from config.yaml while preserving all other entries' fields."""
    from . import yaml_store

    resolved = resolve_config_file(config_path)
    with yaml_store._CONFIG_LOCK:
        if not resolved.exists():
            return False
        parsed = yaml_store._read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        new_list = [item for item in existing_items if item["key"] != key_value]
        if len(new_list) == len(existing_items):
            return False
        parsed["api_keys"] = new_list
        yaml_store._write_parsed_yaml(resolved, parsed)
        return True


def update_configured_api_key(
    key_value: str,
    *,
    new_name: str | None = None,
    new_key: str | None = None,
    account_uid: str | None = None,
    expires_at: object = _UNSET_FIELD,
    allowed_models: object = _UNSET_FIELD,
    group_id: object = _UNSET_FIELD,
    enabled: object = _UNSET_FIELD,
    unlimited_quota: object = _UNSET_FIELD,
    rpm_limit: object = _UNSET_FIELD,
    max_concurrency: object = _UNSET_FIELD,
    quota_requests: object = _UNSET_FIELD,
    model_quotas: object = _UNSET_FIELD,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """Thread-safely update fields of an API key in config.yaml without stripping existing fields."""
    from . import yaml_store

    resolved = resolve_config_file(config_path)
    with yaml_store._CONFIG_LOCK:
        if not resolved.exists():
            return None
        parsed = yaml_store._read_raw_parsed(resolved)
        existing_items = _normalize_api_key_entries(parsed.get("api_keys"))
        updated_item: dict[str, Any] | None = None
        for item in existing_items:
            if item["key"] == key_value:
                if new_key is not None:
                    if any(other["key"] == new_key for other in existing_items):
                        raise ValueError("该 API Key 已存在")
                    item["key"] = new_key
                    if account_uid:
                        item["account_uid"] = account_uid
                if expires_at is not _UNSET_FIELD:
                    if expires_at is None:
                        item.pop("expires_at", None)
                    else:
                        item["expires_at"] = expires_at
                if new_name is not None:
                    item["name"] = new_name.strip() if new_name.strip() else "API Key"
                _apply_optional_fields(
                    item,
                    allowed_models=allowed_models,
                    group_id=group_id,
                    enabled=enabled,
                    unlimited_quota=unlimited_quota,
                    rpm_limit=rpm_limit,
                    max_concurrency=max_concurrency,
                    quota_requests=quota_requests,
                    model_quotas=model_quotas,
                )
                updated_item = copy.deepcopy(item)
                break
        if updated_item is None:
            return None
        parsed["api_keys"] = existing_items
        yaml_store._write_parsed_yaml(resolved, parsed)
        return updated_item


def update_configured_api_key_name(
    key_value: str,
    new_name: str,
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """Thread-safely update the note/name of an API key in config.yaml."""
    return update_configured_api_key(
        key_value,
        new_name=new_name,
        config_path=config_path,
    )
