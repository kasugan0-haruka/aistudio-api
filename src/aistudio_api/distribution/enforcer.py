"""Request admission, model whitelist matching, rate/concurrency leasing, and fault-free quota settlement."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from anyio import CancelScope
from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection

from aistudio_api.application.model_catalog import parse_model_target
from aistudio_api.config import settings
from aistudio_api.infrastructure.config import get_configured_api_key_items
from aistudio_api.infrastructure.utils.logger import get_logger

from .client_meta import extract_client_metadata
from .store import distribution_store, is_player_ip, record_user_ip_in_tx

_BJT = ZoneInfo("Asia/Shanghai")
_GE_LABELS = ("（不支持工具调用）", "(不支持工具调用)")

_current_caller_var: ContextVar[str | None] = ContextVar(
    "distribution_current_caller", default=None
)


def current_request_caller() -> str | None:
    return _current_caller_var.get()


def set_current_request_caller(caller: str | None) -> None:
    _current_caller_var.set(caller)


def extract_token(conn: HTTPConnection) -> str | None:
    query_key = conn.query_params.get("key")
    if query_key and query_key.strip():
        return query_key.strip()

    goog_key = (conn.headers.get("x-goog-api-key") or "").strip()
    if goog_key:
        return goog_key

    api_key = (conn.headers.get("x-api-key") or "").strip()
    if api_key:
        return api_key

    authorization = (conn.headers.get("authorization") or "").strip()
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    cleaned = token.strip()
    return cleaned or None


def strip_ge_suffix(model: str) -> str:
    res = model.strip()
    for lbl in _GE_LABELS:
        res = res.removesuffix(lbl)
    return res.strip()


def is_ge_model_name(model: str) -> bool:
    clean = (model or "").strip().lower()
    return clean.startswith(("ge/", "models/ge/"))


def base_model_id(model: str) -> str:
    raw = strip_ge_suffix(model.lower()).removeprefix("models/")
    # Also accept older clients that concatenate multiple presentation suffixes.
    while (base := parse_model_target(raw).base_model) != raw:
        raw = base
    return raw


def matches_model_patterns(patterns: list[str] | None, requested_model: str) -> bool:
    """Case-insensitive glob matching separating PG (`gemini-*`) from GE (`ge/*`) unless `*` is granted."""
    if not patterns:
        return True
    cleaned_patterns = [p.strip() for p in patterns if isinstance(p, str) and p.strip()]
    if not cleaned_patterns or "*" in cleaned_patterns:
        return True

    clean_req = (requested_model or "").strip()
    if not clean_req:
        return False

    if is_ge_model_name(clean_req):
        ge_raw = clean_req
        if ge_raw.lower().startswith("models/"):
            ge_raw = ge_raw[7:]
        ge_bare = base_model_id(ge_raw)
        ge_full = ge_raw.lower()
        for pat in cleaned_patterns:
            p_low = pat.lower()
            if p_low == "*":
                return True
            if not p_low.startswith("ge/"):
                continue
            p_bare = strip_ge_suffix(pat).lower()
            if (
                fnmatchcase(ge_bare, p_bare)
                or fnmatchcase(ge_full, p_low)
                or fnmatchcase(strip_ge_suffix(ge_full), p_bare)
            ):
                return True
        return False

    # PG model matching: never match `ge/*` patterns
    pg_full = clean_req
    if pg_full.lower().startswith("models/"):
        pg_full = pg_full[7:]
    pg_no_level = pg_full.split(":", 1)[0]

    cand_full = pg_full.lower()
    cand_no_level = pg_no_level.lower()
    cand_base = base_model_id(pg_full)

    for pat in cleaned_patterns:
        p_raw = pat
        if p_raw.lower().startswith("ge/"):
            continue
        if p_raw.lower().startswith("models/"):
            p_raw = p_raw[7:]
        p_low = p_raw.lower()
        if p_low == "*":
            return True
        if ":" in p_low:
            if fnmatchcase(cand_full, p_low):
                return True
        elif any(sfx in p_raw for sfx in ("-流式", "-假流式", "-抗截断")):
            if fnmatchcase(cand_full, p_low) or fnmatchcase(cand_no_level, p_low):
                return True
        else:
            if (
                fnmatchcase(cand_base, p_low)
                or fnmatchcase(cand_no_level, p_low)
                or fnmatchcase(cand_full, p_low)
            ):
                return True
    return False


def allows_any_ge_model(patterns: list[str] | None) -> bool:
    if not patterns:
        return True
    for pat in patterns:
        clean = pat.strip().lower()
        if clean == "*" or clean.startswith("ge/"):
            return True
    return False


def select_model_quota_bucket(
    model_quotas: dict[str, int], requested_model: str
) -> tuple[str, int] | None:
    """Match the most specific bucket in `model_quotas` (non-`*` patterns checked before `*`)."""
    if not model_quotas:
        return None

    def _specificity_key(item: tuple[str, int]) -> tuple[int, int, int]:
        pat = item[0].strip()
        if pat == "*":
            return (2, 0, 0)
        has_wild = 1 if ("*" in pat or "?" in pat) else 0
        literal_len = len(pat.replace("*", "").replace("?", ""))
        return (0, has_wild, -literal_len)

    for pat, limit in sorted(model_quotas.items(), key=_specificity_key):
        clean_pat = pat.strip()
        if not clean_pat:
            continue
        if clean_pat == "*" or matches_model_patterns([clean_pat], requested_model):
            return clean_pat, int(limit)
    return None


@dataclass(slots=True)
class ResolvedTokenPolicy:
    key: str
    caller: str
    source: str = "config"
    discord_id: str | None = None
    account_uid: str | None = None
    group_id: str = "default"
    base_allowed_models: list[str] = field(default_factory=lambda: ["*"])
    allowed_models: list[str] = field(default_factory=lambda: ["*"])
    unlimited_quota: bool = True
    quota_requests: int = 0
    used_requests: int = 0
    model_quotas: dict[str, int] = field(default_factory=dict)
    used_model_quotas: dict[str, int] = field(default_factory=dict)
    token_rpm_limit: int = 0
    group_rpm_limit: int = 0
    rpm_limit: int = 0
    token_max_concurrency: int = 0
    group_max_concurrency: int = 0
    max_concurrency: int = 0
    daily_request_limit: int = 0
    active_grants: list[dict[str, Any]] = field(default_factory=list)
    is_managed: bool = False
    is_admin: bool = False
    is_anonymous: bool = False
    track_usage: bool = False


def _combine_positive_limit(*vals: int) -> int:
    positives = [v for v in vals if v > 0]
    return min(positives) if positives else 0


def _union_model_patterns(
    base_patterns: list[str], active_grants: list[dict[str, Any]]
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for pat in base_patterns or ["*"]:
        clean = pat.strip()
        if clean and clean not in seen:
            seen.add(clean)
            merged.append(clean)
    for g in active_grants:
        if g.get("is_exhausted"):
            continue
        for pat in g.get("allowed_models") or ["*"]:
            clean = str(pat).strip()
            if clean and clean not in seen:
                seen.add(clean)
                merged.append(clean)
    return merged or ["*"]


_ip_throttle: OrderedDict[tuple[str, str, str], float] = OrderedDict()
_ip_lock = threading.Lock()


def reset_ip_throttle_cache() -> None:
    with _ip_lock:
        _ip_throttle.clear()


def _record_api_ip(conn: HTTPConnection, uid: str, now: float) -> None:
    if not conn.client:
        return
    ip, country, ua = extract_client_metadata(conn)
    if not is_player_ip(ip):
        return
    # API clients cannot send the browser's /claim-scoped device cookie.
    client_id = conn.headers.get("x-device-id", "").strip()[:256]
    device = (
        "api_" + hashlib.sha256(client_id.encode()).hexdigest()[:24]
        if client_id
        else ""
    )
    key = (uid, ip, device)
    with _ip_lock:
        last = _ip_throttle.get(key)
        if last is not None and now - last < 3600:
            return
        _ip_throttle[key] = now
        _ip_throttle.move_to_end(key)
        if len(_ip_throttle) > 16384:
            _ip_throttle.popitem(last=False)
    try:
        with distribution_store.connect() as db, db:
            record_user_ip_in_tx(
                db,
                uid,
                ip,
                "api_call",
                now,
                country=country,
                user_agent=ua,
                device_id=device,
            )
    except sqlite3.Error as exc:
        get_logger("auth").warning("API 足迹写入失败: %s", exc)


def authenticate_connection(
    conn: HTTPConnection, *, now_ts: float | None = None, simulate: bool = False
) -> ResolvedTokenPolicy:
    """Authenticate an HTTP/WS connection and resolve its effective group & token policy."""
    now = time.time() if now_ts is None else now_ts
    token = extract_token(conn)

    # 1. Admin superuser password check
    if (
        token
        and settings.web_password
        and settings.web_password.strip()
        and secrets.compare_digest(token, settings.web_password)
    ):
        return ResolvedTokenPolicy(
            key=token,
            caller="admin",
            source="admin_password",
            is_admin=True,
        )

    yaml_items = get_configured_api_key_items()
    env_keys = settings.api_keys
    has_managed = distribution_store.has_any_managed_tokens()

    # 2. Unconfigured key-less mode (critical for existing unit tests!)
    if not yaml_items and not env_keys and not has_managed:
        if token and token.startswith(("sk-kasu-", "sk-daily-")):
            raise HTTPException(
                status_code=401,
                detail={
                    "message": "API Key 已过期或已停用",
                    "type": "authentication_error",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
        return ResolvedTokenPolicy(
            key=token or "",
            caller="anonymous",
            source="anonymous",
            is_anonymous=True,
        )

    # 3. Configured mode: token is required
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "message": "Invalid or missing API key. Pass via 'x-goog-api-key' header, 'key' query parameter, or 'Authorization: Bearer <key>'",
                "type": "authentication_error",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    # YAML and SQLite credentials share admission, grants, and accounting.
    managed = distribution_store.get_managed_token(token, now_ts=now)
    if managed is None:
        for item in yaml_items:
            if secrets.compare_digest(token, str(item.get("key") or "")):
                managed = distribution_store.get_yaml_token(item, now_ts=now)
                break
    if managed is not None and secrets.compare_digest(token, str(managed["key"])):
        if not managed["enabled"] or (
            managed["expires_at"] is not None and float(managed["expires_at"]) <= now
        ):
            raise HTTPException(
                status_code=401,
                detail={
                    "message": "API Key 已过期或已停用",
                    "type": "authentication_error",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
        grp = distribution_store.get_group(str(managed["group_id"]))
        if not grp["enabled"]:
            raise HTTPException(
                status_code=401,
                detail={
                    "message": "API Key 所属分组已停用",
                    "type": "authentication_error",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
        source = str(managed.get("source") or "admin")
        explicit_am = managed["allowed_models"]
        base_am = (
            list(explicit_am)
            if isinstance(explicit_am, list) and explicit_am
            else list(grp["allowed_models"])
        )
        active_grants = list(managed.get("active_grants") or [])
        effective_am = _union_model_patterns(base_am, active_grants)
        tok_rpm = int(managed["rpm_limit"] or 0)
        grp_rpm = int(grp["rpm_limit"] or 0)
        tok_conc = int(managed["max_concurrency"] or 0)
        grp_conc = int(grp["max_concurrency"] or 0)
        policy = ResolvedTokenPolicy(
            key=token,
            caller=str(managed["name"] or "managed-key"),
            source=source,
            account_uid=managed["player_id"],
            discord_id=str(managed["discord_id"])
            if managed.get("discord_id")
            else None,
            group_id=str(grp["id"]),
            base_allowed_models=base_am,
            allowed_models=effective_am,
            unlimited_quota=bool(managed.get("unlimited_quota")),
            quota_requests=int(managed["quota_requests"] or 0),
            used_requests=int(managed.get("used_requests") or 0),
            model_quotas=dict(managed["model_quotas"] or {}),
            used_model_quotas=dict(managed.get("used_model_quotas") or {}),
            token_rpm_limit=tok_rpm,
            group_rpm_limit=grp_rpm,
            rpm_limit=_combine_positive_limit(tok_rpm, grp_rpm),
            token_max_concurrency=tok_conc,
            group_max_concurrency=grp_conc,
            max_concurrency=_combine_positive_limit(tok_conc, grp_conc),
            daily_request_limit=int(grp["daily_request_limit"] or 0),
            active_grants=active_grants,
            is_managed=managed["storage"] == "sqlite",
            track_usage=True,
        )
        if not simulate and policy.account_uid:
            _record_api_ip(conn, policy.account_uid, now)
        return policy

    # 5. Environment / settings.api_keys
    if any(secrets.compare_digest(token, ek) for ek in env_keys if ek):
        return ResolvedTokenPolicy(
            key=token,
            caller="env-key",
            source="env",
        )

    if token.startswith(("sk-kasu-", "sk-daily-")):
        raise HTTPException(
            status_code=401,
            detail={
                "message": "API Key 已过期或已停用",
                "type": "authentication_error",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    raise HTTPException(
        status_code=401,
        detail={
            "message": "Invalid API key provided",
            "type": "authentication_error",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_request_policy(request: Request) -> ResolvedTokenPolicy:
    state = getattr(request, "state", None)
    cached = getattr(state, "token_policy", None) if state is not None else None
    if isinstance(cached, ResolvedTokenPolicy):
        return cached
    policy = authenticate_connection(request)
    if state is not None:
        state.token_policy = policy
        state.caller = None if policy.is_anonymous else policy.caller
    set_current_request_caller(None if policy.is_anonymous else policy.caller)
    return policy


def finite_available(
    row: dict[str, Any], model: str, *, grant: bool
) -> tuple[int, str | None]:
    """Shared by admission and donation under _ENFORCER_LOCK. Both caps include reservations."""
    if not matches_model_patterns(row["allowed_models"], model):
        return 0, None
    key = row["id"] if grant else row["key"]
    totals = _inflight_by_grant if grant else _inflight_base_by_key
    buckets = _inflight_by_grant_bucket if grant else _inflight_base_by_bucket
    total = row["quota_requests"]
    left = total - row["used_requests"] - totals.get(key, 0)
    match = select_model_quota_bucket(row["model_quotas"], model)
    if not match:
        return max(0, left), None
    pattern, cap = match
    available = (
        cap - row["used_model_quotas"].get(pattern, 0) - buckets.get((key, pattern), 0)
    )
    return max(0, min(left, available) if total else available), pattern


def _user_has_usable_quota_for_model(
    policy: ResolvedTokenPolicy, requested_model: str
) -> bool:
    """Return True iff an account currently has usable quota (grant or base) for `requested_model`."""
    if not requested_model.strip():
        return False

    for g in policy.active_grants:
        if g.get("is_exhausted"):
            continue
        if not matches_model_patterns(g.get("allowed_models"), requested_model):
            continue
        g_q = int(g.get("quota_requests") or 0)
        g_used = int(g.get("used_requests") or 0)
        g_mq = dict(g.get("model_quotas") or {})
        g_used_mq = dict(g.get("used_model_quotas") or {})

        if g_q == 0 and not g_mq:
            continue
        if g_q > 0 and not g_mq:
            if g_used < g_q:
                return True
        elif g_q == 0 and g_mq:
            gb = select_model_quota_bucket(g_mq, requested_model)
            if gb is not None and g_used_mq.get(gb[0], 0) < gb[1]:
                return True
        else:
            gb = select_model_quota_bucket(g_mq, requested_model)
            if g_used < g_q and (gb is None or g_used_mq.get(gb[0], 0) < gb[1]):
                return True

    if not matches_model_patterns(policy.base_allowed_models, requested_model):
        return False

    bb = select_model_quota_bucket(policy.model_quotas, requested_model)
    if policy.unlimited_quota:
        return bb is None or policy.used_model_quotas.get(bb[0], 0) < bb[1]
    if policy.quota_requests > 0 and not policy.model_quotas:
        return policy.used_requests < policy.quota_requests
    if policy.quota_requests == 0 and policy.model_quotas:
        return bb is not None and policy.used_model_quotas.get(bb[0], 0) < bb[1]
    if policy.quota_requests > 0 and policy.model_quotas:
        return policy.used_requests < policy.quota_requests and (
            bb is None or policy.used_model_quotas.get(bb[0], 0) < bb[1]
        )
    return False


def check_model_allowed(request: Request, requested_model: str) -> ResolvedTokenPolicy:
    policy = get_request_policy(request)
    if policy.is_admin or policy.is_anonymous:
        return policy
    if not policy.is_admin and not policy.is_anonymous and request.method != "GET":
        _enforce_call_admission_not_paused(policy)
    if policy.account_uid and (
        request.method == "GET"
        or not matches_model_patterns(policy.allowed_models, requested_model)
    ):
        from . import public_pool

        if base_model_id(requested_model) in public_pool.available_models(policy):
            return policy
    if policy.account_uid and request.method == "GET":
        if not _user_has_usable_quota_for_model(policy, requested_model):
            raise HTTPException(
                status_code=403,
                detail={
                    "message": f"当前密钥未授权或暂无模型 '{requested_model}' 的可用额度",
                    "type": "permission_error",
                    "code": "model_not_allowed",
                },
            )
        return policy
    if not matches_model_patterns(policy.allowed_models, requested_model):
        if (
            policy.account_uid
            and request.method != "GET"
            and any(
                g.get("is_exhausted")
                and matches_model_patterns(g.get("allowed_models"), requested_model)
                for g in policy.active_grants
            )
        ):
            from . import call_journal

            call_journal.personal_quota()
            raise HTTPException(
                status_code=429,
                detail={
                    "message": "当前密钥在该模型的活动奖励额度已用尽",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        raise HTTPException(
            status_code=403,
            detail={
                "message": f"当前密钥未授权访问模型 '{requested_model}'",
                "type": "permission_error",
                "code": "model_not_allowed",
            },
        )
    return policy


def filter_model_items(
    request: Request, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    policy = get_request_policy(request)
    if policy.is_admin or policy.is_anonymous:
        return items
    if policy.account_uid:
        from . import public_pool

        public = public_pool.available_models(policy)
        return [
            item
            for item in items
            if (
                base_model_id(name := str(item.get("id") or item.get("name") or ""))
                in public
                or _user_has_usable_quota_for_model(policy, name)
            )
        ]
    if not policy.allowed_models or "*" in policy.allowed_models:
        return items
    return [
        item
        for item in items
        if matches_model_patterns(
            policy.allowed_models, str(item.get("id") or item.get("name") or "")
        )
    ]


# ─── In-Memory Rolling 60s RPM & Active Concurrency + Fault-Free Quota Lease ───

_ENFORCER_LOCK = threading.RLock()
_CALL_PAUSE_SETTING_KEY = "call_admission_pause"
DEFAULT_CALL_PAUSE_MESSAGE = "网关临时维护中，暂停接收新的调用请求，请稍后再试～"
_admission_pause_cache: tuple[Path, dict[str, Any]] | None = None
_rpm_windows: dict[str, deque[float]] = {}
_inflight_by_key: dict[str, int] = {}
_inflight_base_by_key: dict[str, int] = {}
_inflight_base_by_bucket: dict[tuple[str, str], int] = {}
_inflight_by_grant: dict[str, int] = {}
_inflight_by_grant_bucket: dict[tuple[str, str], int] = {}
_inflight_by_group: dict[str, int] = {}
_public_rpm: dict[str, deque[float]] = {}
_public_inflight: dict[str, int] = {}
_public_by_batch: dict[int, int] = {}


def _check_public_limits(model: str, settings: dict, now: float) -> None:
    for name, limits in (
        ("*", settings),
        (model, settings["model_limits"].get(model, {})),
    ):
        concurrency = limits.get("max_concurrency", 0)
        rpm = limits.get("rpm_limit", 0)
        window = _public_rpm.setdefault(name, deque())
        while window and window[0] <= now - 60:
            window.popleft()
        if (concurrency and _public_inflight.get(name, 0) >= concurrency) or (
            rpm and len(window) >= rpm
        ):
            scope = "整体" if name == "*" else name
            raise HTTPException(
                429,
                {
                    "message": f"公共池{scope}已达到并发或每分钟调用上限",
                    "type": "rate_limit_error",
                    "code": "public_pool_rate_limited",
                },
            )


def reset_enforcer_state() -> None:
    global _admission_pause_cache
    reset_ip_throttle_cache()
    with _ENFORCER_LOCK:
        _admission_pause_cache = None
        _rpm_windows.clear()
        _inflight_by_key.clear()
        _inflight_base_by_key.clear()
        _inflight_base_by_bucket.clear()
        _inflight_by_grant.clear()
        _inflight_by_grant_bucket.clear()
        _inflight_by_group.clear()
        _public_rpm.clear()
        _public_inflight.clear()
        _public_by_batch.clear()
    set_current_request_caller(None)


def get_call_admission_pause() -> dict[str, Any]:
    """Return current user call admission pause state with zero DB creation for guests."""
    global _admission_pause_cache
    db_path = distribution_store.db_path()
    with _ENFORCER_LOCK:
        if _admission_pause_cache is not None and _admission_pause_cache[0] == db_path:
            return dict(_admission_pause_cache[1])

    default_state: dict[str, Any] = {
        "paused": False,
        "message": DEFAULT_CALL_PAUSE_MESSAGE,
        "updated_at": 0.0,
    }
    loaded = dict(default_state)
    with distribution_store.connect(create=False) as conn:
        if conn is not None:
            row = conn.execute(
                "SELECT value FROM admin_settings WHERE name=?",
                (_CALL_PAUSE_SETTING_KEY,),
            ).fetchone()
            if row and row["value"]:
                try:
                    parsed = json.loads(str(row["value"]))
                    if isinstance(parsed, dict):
                        msg = str(parsed.get("message") or "").strip()[:500]
                        loaded = {
                            "paused": bool(parsed.get("paused", False)),
                            "message": msg or DEFAULT_CALL_PAUSE_MESSAGE,
                            "updated_at": float(parsed.get("updated_at") or 0.0),
                        }
                except (ValueError, TypeError):
                    pass

    with _ENFORCER_LOCK:
        _admission_pause_cache = (db_path, dict(loaded))
    return loaded


def set_call_admission_pause(
    *, paused: bool, message: str | None = None, now_ts: float | None = None
) -> dict[str, Any]:
    """Persist and hot-update user call admission pause switch and custom error message."""
    global _admission_pause_cache
    now = time.time() if now_ts is None else float(now_ts)
    current = get_call_admission_pause()
    if message is None:
        clean_msg = str(current.get("message") or DEFAULT_CALL_PAUSE_MESSAGE)
    else:
        clean_msg = message.strip()[:500] or DEFAULT_CALL_PAUSE_MESSAGE
    state: dict[str, Any] = {
        "paused": bool(paused),
        "message": clean_msg,
        "updated_at": now,
    }
    db_path = distribution_store.db_path()
    with distribution_store.connect() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO admin_settings VALUES(?,?)",
            (_CALL_PAUSE_SETTING_KEY, json.dumps(state, ensure_ascii=False)),
        )
    with _ENFORCER_LOCK:
        _admission_pause_cache = (db_path, dict(state))
    return dict(state)


def _enforce_call_admission_not_paused(policy: ResolvedTokenPolicy) -> None:
    if policy.is_admin or policy.is_anonymous:
        return
    state = get_call_admission_pause()
    if not state["paused"]:
        return
    msg = str(state.get("message") or DEFAULT_CALL_PAUSE_MESSAGE)
    from . import call_journal

    call_journal.calls_paused(msg)
    raise HTTPException(
        status_code=503,
        detail={
            "message": msg,
            "type": "service_unavailable_error",
            "code": "calls_temporarily_paused",
        },
        headers={"Retry-After": "60"},
    )


def active_concurrency_for_key(token_key: str) -> int:
    with _ENFORCER_LOCK:
        return _inflight_by_key.get(token_key, 0)


def _today_bjt_key(now_ts: float) -> str:
    return datetime.fromtimestamp(now_ts, _BJT).date().isoformat()


@dataclass
class TokenLease:
    """Concurrency & fault-free quota reservation handle for a single generation call."""

    policy: ResolvedTokenPolicy
    requested_model: str
    bucket_pattern: str | None = None
    grant_id: str | None = None
    grant_bucket_pattern: str | None = None
    funded_by_base: bool = False
    public_batch_id: int | None = None
    date_key: str = ""
    _active: bool = False
    _released: bool = False
    _settled: bool = False

    def release(self) -> None:
        """Idempotently release active concurrency slot without deducting quota."""
        with _ENFORCER_LOCK:
            if self._released:
                return
            self._released = True
            if not self._active:
                return
            self._active = False
            key = self.policy.key
            new_k = _inflight_by_key.get(key, 1) - 1
            if new_k > 0:
                _inflight_by_key[key] = new_k
            else:
                _inflight_by_key.pop(key, None)

            if self.public_batch_id is not None:
                for scope in ("*", base_model_id(self.requested_model)):
                    _public_inflight[scope] -= 1
                _public_by_batch[self.public_batch_id] -= 1
                if not _public_by_batch[self.public_batch_id]:
                    del _public_by_batch[self.public_batch_id]
            elif self.grant_id:
                new_gr = _inflight_by_grant.get(self.grant_id, 1) - 1
                if new_gr > 0:
                    _inflight_by_grant[self.grant_id] = new_gr
                else:
                    _inflight_by_grant.pop(self.grant_id, None)
                if self.grant_bucket_pattern:
                    gb_key = (self.grant_id, self.grant_bucket_pattern)
                    new_gb = _inflight_by_grant_bucket.get(gb_key, 1) - 1
                    if new_gb > 0:
                        _inflight_by_grant_bucket[gb_key] = new_gb
                    else:
                        _inflight_by_grant_bucket.pop(gb_key, None)
            elif self.funded_by_base:
                new_bk = _inflight_base_by_key.get(key, 1) - 1
                if new_bk > 0:
                    _inflight_base_by_key[key] = new_bk
                else:
                    _inflight_base_by_key.pop(key, None)
                if self.bucket_pattern:
                    bkey = (key, self.bucket_pattern)
                    new_b = _inflight_base_by_bucket.get(bkey, 1) - 1
                    if new_b > 0:
                        _inflight_base_by_bucket[bkey] = new_b
                    else:
                        _inflight_base_by_bucket.pop(bkey, None)

            gid = self.policy.group_id
            if gid:
                new_g = _inflight_by_group.get(gid, 1) - 1
                if new_g > 0:
                    _inflight_by_group[gid] = new_g
                else:
                    _inflight_by_group.pop(gid, None)

    def settle(
        self,
        success: bool = False,
        *,
        succeeded: bool | None = None,
    ) -> None:
        """Idempotently release active concurrency slot and deduct 1 quota ONLY if `success` is True."""
        effective_success = bool(success if succeeded is None else succeeded)
        with _ENFORCER_LOCK:
            if self._settled or self._released:
                return
            self.release()
            self._settled = True
            if effective_success and self.policy.track_usage and self.policy.key:
                distribution_store.record_token_consumption(
                    token_key=self.policy.key,
                    is_managed=self.policy.is_managed,
                    bucket_pattern=self.bucket_pattern,
                    group_id=self.policy.group_id,
                    date_key=self.date_key or _today_bjt_key(time.time()),
                    grant_id=self.grant_id,
                    grant_bucket_pattern=self.grant_bucket_pattern,
                    public_batch_id=self.public_batch_id,
                )
            from . import call_journal

            call_journal.settle(self, effective_success)


class LeaseGuard:
    """Safety net releasing concurrency if an unstarted stream wrapper is garbage-collected."""

    __slots__ = ("_lease",)

    def __init__(self, lease: TokenLease) -> None:
        self._lease = lease

    def __del__(self) -> None:
        self._lease.release()


def _validate_base_quota_locked(
    *,
    token_key: str,
    requested_model: str,
    unlimited_quota: bool,
    quota_requests: int,
    used_requests: int,
    model_quotas: dict[str, int],
    used_model_quotas: dict[str, int],
    is_user_token: bool,
    saw_matching_exhausted_grant: bool = False,
) -> str | None:
    """Validate base token quota under `_ENFORCER_LOCK` and return matched bucket pattern (if any)."""
    bucket = select_model_quota_bucket(model_quotas, requested_model)
    b_pat = bucket[0] if bucket is not None else None
    b_lim = bucket[1] if bucket is not None else None
    inflight_base = _inflight_base_by_key.get(token_key, 0)
    inflight_base_b = (
        _inflight_base_by_bucket.get((token_key, b_pat), 0) if b_pat else 0
    )

    if unlimited_quota:
        if (
            b_pat is not None
            and b_lim is not None
            and used_model_quotas.get(b_pat, 0) + inflight_base_b >= b_lim
        ):
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥在模型分桶 '{b_pat}' 的调用额度 ({b_lim}) 已用尽",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        return b_pat

    if quota_requests > 0 and not model_quotas:
        if used_requests + inflight_base >= quota_requests:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥总请求额度 ({quota_requests}) 已用尽",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        return None

    if quota_requests == 0 and model_quotas:
        if b_pat is None or b_lim is None:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥在模型 '{requested_model}' 无可用分桶额度",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        if used_model_quotas.get(b_pat, 0) + inflight_base_b >= b_lim:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥在模型分桶 '{b_pat}' 的调用额度 ({b_lim}) 已用尽",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        return b_pat

    if quota_requests > 0 and model_quotas:
        if used_requests + inflight_base >= quota_requests:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥总请求额度 ({quota_requests}) 已用尽",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        if (
            b_pat is not None
            and b_lim is not None
            and used_model_quotas.get(b_pat, 0) + inflight_base_b >= b_lim
        ):
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥在模型分桶 '{b_pat}' 的调用额度 ({b_lim}) 已用尽",
                    "type": "rate_limit_error",
                    "code": "token_quota_exhausted",
                },
            )
        return b_pat

    # not unlimited_quota and quota_requests == 0 and not model_quotas
    if is_user_token:
        msg = (
            "当前密钥在该模型的活动奖励额度已用尽，且暂无常驻可用额度"
            if saw_matching_exhausted_grant
            else "当前专属密钥暂无可用额度，请前往领卡中心参与抽奖活动或联系管理员获取额度"
        )
    else:
        msg = "当前密钥暂无可用调用额度"
    raise HTTPException(
        status_code=429,
        detail={
            "message": msg,
            "type": "rate_limit_error",
            "code": "token_quota_exhausted",
        },
    )


def acquire_token_lease(
    request: Request,
    requested_model: str,
    *,
    now_ts: float | None = None,
    simulate: bool = False,
) -> TokenLease:
    """Validate model whitelist, check quotas & rate/concurrency limits, and acquire lease."""
    now = time.time() if now_ts is None else now_ts
    # Re-authenticate when a token exists so mid-session expiry/disable is caught immediately
    policy = authenticate_connection(request, now_ts=now, simulate=simulate)
    state = getattr(request, "state", None)
    if state is not None:
        state.token_policy = policy
        state.caller = None if policy.is_anonymous else policy.caller
    from . import call_journal

    if not simulate:
        call_journal.bind(request, requested_model, None, False)
        set_current_request_caller(None if policy.is_anonymous else policy.caller)

    if policy.is_admin or policy.is_anonymous:
        return TokenLease(
            policy=policy,
            requested_model=requested_model,
            _released=True,
            _settled=True,
        )

    if not simulate:
        _enforce_call_admission_not_paused(policy)

    date_key = _today_bjt_key(now)

    with _ENFORCER_LOCK:
        key = policy.key
        inflight_key = _inflight_by_key.get(key, 0)
        inflight_group = _inflight_by_group.get(policy.group_id, 0)

        selected_grant: dict[str, Any] | None = None
        selected_grant_bucket: str | None = None
        selected_base_bucket: str | None = None
        funded_by_base = False
        public_batch_id = None

        if policy.account_uid:
            if policy.is_managed:
                m_row = distribution_store.get_managed_token(key, now_ts=now)
            else:
                item = next(
                    (t for t in get_configured_api_key_items() if t["key"] == key), None
                )
                m_row = (
                    distribution_store.get_yaml_token(item, now_ts=now)
                    if item
                    else None
                )
            if (
                m_row is None
                or not m_row["enabled"]
                or (
                    m_row["expires_at"] is not None
                    and float(m_row["expires_at"]) <= now
                )
            ):
                raise HTTPException(
                    status_code=401,
                    detail={
                        "message": "API Key 已过期或已停用",
                        "type": "authentication_error",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )

            active_grants = m_row["active_grants"]
            policy.active_grants = active_grants
            saw_matching_exhausted_grant = False
            for g in active_grants:
                if not matches_model_patterns(g["allowed_models"], requested_model):
                    continue
                available, bucket = finite_available(g, requested_model, grant=True)
                if available:
                    selected_grant = g
                    selected_grant_bucket = bucket
                    break
                saw_matching_exhausted_grant = True

            if selected_grant is None:
                base_allowed = matches_model_patterns(
                    policy.base_allowed_models, requested_model
                )
                try:
                    if not base_allowed:
                        if saw_matching_exhausted_grant:
                            raise HTTPException(
                                429,
                                {
                                    "message": "当前密钥在该模型的活动奖励额度已用尽",
                                    "type": "rate_limit_error",
                                    "code": "token_quota_exhausted",
                                },
                            )
                        raise HTTPException(
                            403,
                            {
                                "message": f"当前密钥未授权访问模型 '{requested_model}'",
                                "type": "permission_error",
                                "code": "model_not_allowed",
                            },
                        )
                    selected_base_bucket = _validate_base_quota_locked(
                        token_key=key,
                        requested_model=requested_model,
                        unlimited_quota=bool(m_row["unlimited_quota"]),
                        quota_requests=int(m_row["quota_requests"] or 0),
                        used_requests=int(m_row["used_requests"] or 0),
                        model_quotas=dict(m_row["model_quotas"] or {}),
                        used_model_quotas=dict(m_row["used_model_quotas"] or {}),
                        is_user_token=policy.source == "user",
                        saw_matching_exhausted_grant=saw_matching_exhausted_grant,
                    )
                    funded_by_base = True
                except HTTPException as exc:
                    from . import public_pool

                    model = base_model_id(requested_model)
                    public_batch_id, limits = public_pool.select_batch(
                        policy, model, now
                    )
                    if public_batch_id is None:
                        if (
                            exc.status_code == 429
                            and not simulate
                            and not _user_has_usable_quota_for_model(
                                policy, requested_model
                            )
                        ):
                            call_journal.personal_quota()
                        raise
                    _check_public_limits(model, limits, now)
                eff_conc = _combine_positive_limit(
                    policy.token_max_concurrency, policy.group_max_concurrency
                )
                eff_rpm = _combine_positive_limit(
                    policy.token_rpm_limit, policy.group_rpm_limit
                )
            else:
                eff_conc = _combine_positive_limit(
                    policy.token_max_concurrency,
                    policy.group_max_concurrency,
                    int(selected_grant["max_concurrency"] or 0),
                )
                eff_rpm = _combine_positive_limit(
                    policy.token_rpm_limit,
                    policy.group_rpm_limit,
                    int(selected_grant["rpm_limit"] or 0),
                )
        else:
            if not matches_model_patterns(policy.allowed_models, requested_model):
                raise HTTPException(
                    status_code=403,
                    detail={
                        "message": f"当前密钥未授权访问模型 '{requested_model}'",
                        "type": "permission_error",
                        "code": "model_not_allowed",
                    },
                )

            funded_by_base = True
            eff_conc = policy.max_concurrency
            eff_rpm = policy.rpm_limit

        if policy.daily_request_limit > 0:
            group_used = distribution_store.get_group_daily_used(
                policy.group_id, date_key
            )
            if group_used + inflight_group >= policy.daily_request_limit:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"所属分组今日调用额度 ({policy.daily_request_limit}) 已用尽",
                        "type": "rate_limit_error",
                        "code": "token_quota_exhausted",
                    },
                )

        if eff_conc > 0 and inflight_key >= eff_conc:
            raise HTTPException(
                status_code=429,
                detail={
                    "message": f"当前密钥并发数已达上限 ({eff_conc})，请等待前一条请求完成后重试",
                    "type": "rate_limit_error",
                    "code": "token_rate_limited",
                },
            )

        if eff_rpm > 0:
            win = _rpm_windows.setdefault(key, deque())
            cutoff = now - 60.0
            while win and win[0] <= cutoff:
                win.popleft()
            if len(win) >= eff_rpm:
                wait_s = max(1, math.ceil(win[0] + 60.0 - now))
                raise HTTPException(
                    status_code=429,
                    detail={
                        "message": f"当前密钥触发每分钟调用限制 ({eff_rpm} RPM)，请在 {wait_s} 秒后重试",
                        "type": "rate_limit_error",
                        "code": "token_rate_limited",
                    },
                    headers={"Retry-After": str(wait_s)},
                )
            if not simulate:
                win.append(now)
        if simulate:
            return TokenLease(
                policy,
                requested_model,
                bucket_pattern=selected_base_bucket,
                grant_id=selected_grant["id"] if selected_grant else None,
                grant_bucket_pattern=selected_grant_bucket,
                funded_by_base=funded_by_base,
                public_batch_id=public_batch_id,
                _released=True,
                _settled=True,
            )

        _inflight_by_key[key] = inflight_key + 1
        grant_id_val: str | None = None
        if public_batch_id is not None:
            for scope in ("*", base_model_id(requested_model)):
                _public_rpm[scope].append(now)
                _public_inflight[scope] = _public_inflight.get(scope, 0) + 1
            _public_by_batch[public_batch_id] = (
                _public_by_batch.get(public_batch_id, 0) + 1
            )
        elif selected_grant is not None:
            grant_id_val = str(selected_grant["id"])
            _inflight_by_grant[grant_id_val] = (
                _inflight_by_grant.get(grant_id_val, 0) + 1
            )
            if selected_grant_bucket:
                gb_key = (grant_id_val, selected_grant_bucket)
                _inflight_by_grant_bucket[gb_key] = (
                    _inflight_by_grant_bucket.get(gb_key, 0) + 1
                )
        elif funded_by_base:
            _inflight_base_by_key[key] = _inflight_base_by_key.get(key, 0) + 1
            if selected_base_bucket:
                bkey = (key, selected_base_bucket)
                _inflight_base_by_bucket[bkey] = (
                    _inflight_base_by_bucket.get(bkey, 0) + 1
                )

        if policy.group_id:
            _inflight_by_group[policy.group_id] = inflight_group + 1

        return TokenLease(
            policy=policy,
            requested_model=requested_model,
            bucket_pattern=selected_base_bucket,
            grant_id=grant_id_val,
            grant_bucket_pattern=selected_grant_bucket,
            funded_by_base=funded_by_base,
            public_batch_id=public_batch_id,
            date_key=date_key,
            _active=True,
            _settled=False,
        )


def gemini_event_has_visible_output(event: dict[str, Any]) -> bool:
    candidates = event.get("candidates")
    if not isinstance(candidates, list):
        return False
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        content = cand.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            if (
                (isinstance(part.get("text"), str) and part["text"] != "")
                or part.get("functionCall")
                or part.get("function_call")
                or part.get("inlineData")
                or part.get("inline_data")
                or part.get("fileData")
            ):
                return True
    return False


_gemini_event_has_visible_output = gemini_event_has_visible_output


def gemini_event_has_terminal_finish(event: dict[str, Any]) -> bool:
    candidates = event.get("candidates")
    if not isinstance(candidates, list):
        return False
    for cand in candidates:
        if isinstance(cand, dict):
            finish_reason = cand.get("finishReason")
            if isinstance(finish_reason, str) and finish_reason.strip():
                return True
    return False


async def wrap_gemini_sse_with_lease(
    source: AsyncGenerator[str | bytes, None],
    lease: TokenLease,
) -> AsyncGenerator[str | bytes, None]:
    """Observe Gemini SSE frames to settle fault-free quota and guarantee concurrency release."""
    import json

    guard = LeaseGuard(lease)
    saw_visible = False
    saw_terminal = False
    saw_error = False
    completed_cleanly = False
    try:
        async for chunk in source:
            text = (
                chunk.decode("utf-8", errors="replace")
                if isinstance(chunk, bytes)
                else chunk
            )
            for line in text.splitlines():
                if not line.startswith("data:"):
                    continue
                raw_json = line[5:].strip()
                if raw_json and raw_json != "[DONE]":
                    try:
                        parsed = json.loads(raw_json)
                        if isinstance(parsed, dict):
                            if "error" in parsed:
                                saw_error = True
                            else:
                                if gemini_event_has_visible_output(parsed):
                                    saw_visible = True
                                if gemini_event_has_terminal_finish(parsed):
                                    saw_terminal = True
                    except ValueError:
                        saw_error = True
            yield chunk
        completed_cleanly = not saw_error and saw_terminal
    finally:
        try:
            with CancelScope(shield=True):
                await source.aclose()
        finally:
            lease.settle(success=bool(saw_visible and completed_cleanly))
        del guard


async def wrap_gemini_keepalive_json_with_lease(
    source: AsyncGenerator[str | bytes, None],
    lease: TokenLease,
) -> AsyncGenerator[str | bytes, None]:
    """Observe non-streaming Gemini JSON keepalive stream and settle fault-free quota."""
    import json

    guard = LeaseGuard(lease)
    payload_parts: list[bytes] = []
    completed_cleanly = False
    try:
        async for chunk in source:
            raw = chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
            if raw.strip():
                payload_parts.append(raw)
            yield chunk
        completed_cleanly = True
    finally:
        ok = False
        if completed_cleanly and payload_parts:
            try:
                parsed = json.loads(b"".join(payload_parts))
                if isinstance(parsed, dict) and "error" not in parsed:
                    ok = gemini_event_has_visible_output(parsed)
            except ValueError:
                ok = False
        try:
            with CancelScope(shield=True):
                await source.aclose()
        finally:
            lease.settle(success=ok)
        del guard
