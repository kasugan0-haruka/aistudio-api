"""Thread-safe SQLite store for identity groups, managed tokens, verified users, and lottery pools."""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, overload

from aistudio_api.config import get_effective_data_dir
from aistudio_api.infrastructure.config import (
    add_configured_api_key,
    delete_configured_api_key,
    get_configured_api_key_items,
    update_configured_api_key,
)
from aistudio_api.infrastructure.config.api_key_store import _UNSET_FIELD
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("distribution.store")

_TOKEN_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS external_upstreams (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    model_id TEXT NOT NULL,
    target_model TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL,
    api_key TEXT NOT NULL,
    outbound_mode TEXT NOT NULL DEFAULT 'direct',
    rpm_limit INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 0,
    max_requests INTEGER NOT NULL DEFAULT 0,
    used_requests INTEGER NOT NULL DEFAULT 0,
    max_tokens INTEGER NOT NULL DEFAULT 0,
    used_tokens INTEGER NOT NULL DEFAULT 0,
    expires_at REAL,
    enabled INTEGER NOT NULL DEFAULT 1,
    tripped_at REAL,
    tripped_reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS identity_groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    discord_role_ids_json TEXT NOT NULL DEFAULT '[]',
    allowed_models_json TEXT NOT NULL DEFAULT '["*"]',
    rpm_limit INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 0,
    daily_request_limit INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS managed_tokens (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'admin',
    pool_id TEXT,
    discord_id TEXT,
    group_id TEXT NOT NULL DEFAULT 'default',
    allowed_models_json TEXT,
    unlimited_quota INTEGER NOT NULL DEFAULT 0,
    quota_requests INTEGER NOT NULL DEFAULT 0,
    used_requests INTEGER NOT NULL DEFAULT 0,
    model_quotas_json TEXT NOT NULL DEFAULT '{}',
    used_model_quotas_json TEXT NOT NULL DEFAULT '{}',
    rpm_limit INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    expires_at REAL
);

CREATE INDEX IF NOT EXISTS idx_managed_tokens_discord
    ON managed_tokens(discord_id);
CREATE INDEX IF NOT EXISTS idx_managed_tokens_pool
    ON managed_tokens(pool_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_managed_tokens_user_unique
    ON managed_tokens(discord_id) WHERE source = 'user' AND discord_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS token_grants (
    id TEXT PRIMARY KEY,
    discord_id TEXT NOT NULL,
    pool_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    allowed_models_json TEXT NOT NULL DEFAULT '["*"]',
    quota_requests INTEGER NOT NULL DEFAULT 0,
    used_requests INTEGER NOT NULL DEFAULT 0,
    model_quotas_json TEXT NOT NULL DEFAULT '{}',
    used_model_quotas_json TEXT NOT NULL DEFAULT '{}',
    rpm_limit INTEGER NOT NULL DEFAULT 0,
    max_concurrency INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL
);

CREATE INDEX IF NOT EXISTS idx_token_grants_discord
    ON token_grants(discord_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_token_grants_pool_user
    ON token_grants(pool_id, discord_id) WHERE pool_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS call_events (
 request_id TEXT PRIMARY KEY, started_at REAL NOT NULL, caller TEXT NOT NULL,
 discord_id TEXT, channel TEXT NOT NULL, base_model TEXT NOT NULL, event_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_time ON call_events(started_at);
CREATE INDEX IF NOT EXISTS calls_caller ON call_events(caller,started_at);
CREATE INDEX IF NOT EXISTS calls_player ON call_events(discord_id,started_at);
CREATE INDEX IF NOT EXISTS calls_channel ON call_events(channel,started_at);
CREATE INDEX IF NOT EXISTS calls_model ON call_events(base_model,started_at);

CREATE TABLE IF NOT EXISTS admin_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS public_donations (
    id INTEGER PRIMARY KEY, discord_id TEXT NOT NULL, model TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK(amount>0), created_at REAL NOT NULL,
    note TEXT NOT NULL, note_expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS donations_time ON public_donations(created_at);
CREATE TABLE IF NOT EXISTS public_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_id TEXT NOT NULL,
    model TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK(amount IN (1, 3)),
    claim_ip TEXT NOT NULL DEFAULT '',
    claimed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_public_claims_user_time ON public_claims(discord_id, claimed_at);
CREATE TABLE IF NOT EXISTS public_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_id TEXT,
    author TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    amount INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_public_notes_expires ON public_notes(expires_at, created_at DESC);
CREATE TABLE IF NOT EXISTS public_batches (
    id INTEGER PRIMARY KEY, model TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount>0),
    used INTEGER NOT NULL DEFAULT 0 CHECK(used BETWEEN 0 AND amount),
    created_at REAL NOT NULL, expires_at REAL, revoked_at REAL,
    donation_id INTEGER REFERENCES public_donations(id), grant_id TEXT
);
CREATE INDEX IF NOT EXISTS public_active ON public_batches(model,expires_at)
    WHERE revoked_at IS NULL AND used<amount;
CREATE TABLE IF NOT EXISTS quota_calibrations (
 account_id TEXT, model TEXT, window_start REAL, req_offset INTEGER, tok_offset INTEGER,
 PRIMARY KEY(account_id, model)
);
CREATE TABLE IF NOT EXISTS issuance_requests (
 idempotency_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS game_usage (
 window_start REAL, model TEXT, issued INTEGER NOT NULL, PRIMARY KEY(window_start,model)
);
CREATE TABLE IF NOT EXISTS redeem_codes (
 id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, reward TEXT NOT NULL,
 max_claims INTEGER NOT NULL, claimed_count INTEGER NOT NULL DEFAULT 0,
 enabled INTEGER NOT NULL DEFAULT 1, expires_at REAL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS redeem_claims (
 campaign_id TEXT, discord_id TEXT, claim_ip TEXT, claimed_at REAL,
 PRIMARY KEY(campaign_id,discord_id)
);

CREATE TABLE IF NOT EXISTS yaml_token_usage (
    key TEXT PRIMARY KEY,
    used_requests INTEGER NOT NULL DEFAULT 0,
    used_model_quotas_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS group_daily_usage (
    group_id TEXT NOT NULL,
    date_key TEXT NOT NULL,
    used_requests INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(group_id, date_key)
);

CREATE TABLE IF NOT EXISTS verified_users (
    discord_id TEXT PRIMARY KEY,
    username TEXT,
    display_name TEXT,
    roles_json TEXT NOT NULL DEFAULT '[]',
    verified_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_ip TEXT,
    last_ip_at REAL
);

CREATE TABLE IF NOT EXISTS user_ip_records (
    discord_id TEXT NOT NULL,
    ip TEXT NOT NULL,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 1,
    last_source TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '',
    last_ua TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (discord_id, ip)
);
CREATE INDEX IF NOT EXISTS idx_user_ip_records_ip ON user_ip_records(ip);

CREATE TABLE IF NOT EXISTS user_device_records (
    discord_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    first_seen_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 1,
    last_ip TEXT NOT NULL DEFAULT '',
    last_country TEXT NOT NULL DEFAULT '',
    last_ua TEXT NOT NULL DEFAULT '',
    last_source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (discord_id, device_id)
);
CREATE INDEX IF NOT EXISTS idx_user_device_records_did ON user_device_records(device_id);

CREATE TABLE IF NOT EXISTS lottery_pools (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'scheduled',
    status TEXT NOT NULL DEFAULT 'open',
    signup_start_at REAL,
    draw_at REAL NOT NULL,
    winner_count INTEGER NOT NULL,
    win_probability REAL,
    allowed_role_ids_json TEXT NOT NULL DEFAULT '[]',
    allowed_models_json TEXT NOT NULL DEFAULT '["*"]',
    reward_total_requests INTEGER NOT NULL DEFAULT 0,
    reward_model_quotas_json TEXT NOT NULL DEFAULT '{}',
    reward_key_ttl_hours REAL NOT NULL DEFAULT 24.0,
    reward_rpm INTEGER NOT NULL DEFAULT 2,
    reward_max_concurrency INTEGER NOT NULL DEFAULT 2,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    drawn_at REAL,
    public_hidden INTEGER
);

CREATE TABLE IF NOT EXISTS lottery_entries (
    pool_id TEXT NOT NULL,
    discord_id TEXT NOT NULL,
    username TEXT NOT NULL,
    display_name TEXT NOT NULL,
    joined_at REAL NOT NULL,
    status TEXT NOT NULL,
    issued_key TEXT,
    join_ip TEXT,
    PRIMARY KEY(pool_id, discord_id)
);

CREATE INDEX IF NOT EXISTS idx_lottery_entries_discord
    ON lottery_entries(discord_id);
"""


def account_uid(
    key: str, discord_id: str | None = None, saved: str | None = None
) -> str:
    """Derive once from the original credential. Persist the ID on key rotation."""
    if discord_id:
        return discord_id
    if (
        saved
        and saved.startswith("acct:")
        and len(saved) == 17
        and all(c in "0123456789abcdef" for c in saved[5:])
    ):
        return saved
    return "acct:" + hashlib.sha256(key.encode()).hexdigest()[:12]


def normalize_client_ip(value: str | None) -> str:
    raw = (value or "").strip()
    if not raw or len(raw) > 64 or "%" in raw:
        return "unknown"
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return "unknown"


@lru_cache(maxsize=16384)
def is_player_ip(value: str | None) -> bool:
    """内网地址可关联，回环、未指定及其他占位地址不可关联。"""
    try:
        addr = ipaddress.ip_address(value or "")
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return not (addr.is_loopback or addr.is_unspecified or addr.is_multicast)


def _record_basic(
    conn: sqlite3.Connection, uid: str, ip: str, device: str, now: float
) -> None:
    from .evidence.schema import basic

    try:
        basic(conn, uid, ip, device, now)
    except sqlite3.Error:
        logger.exception("保存基础观测失败")


def record_user_device_in_tx(
    conn: sqlite3.Connection,
    uid: str,
    device_id: str,
    ip: str,
    country: str,
    user_agent: str,
    source: str,
    now: float,
) -> None:
    changed = conn.execute(
        """INSERT INTO user_device_records
               (discord_id, device_id, first_seen_at, last_seen_at, last_ip, last_country, last_ua, last_source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(discord_id, device_id) DO UPDATE SET
                   last_seen_at=excluded.last_seen_at, hit_count=hit_count+1,
                   last_ip=excluded.last_ip, last_country=excluded.last_country,
                   last_ua=excluded.last_ua, last_source=excluded.last_source
               WHERE excluded.last_source <> 'claim_status'
                  OR excluded.last_seen_at >= last_seen_at + 3600""",
        (uid, device_id, now, now, ip, country, user_agent, source),
    )
    if changed.rowcount:
        _record_basic(conn, uid, "", device_id, now)


def record_user_ip_in_tx(
    conn: sqlite3.Connection,
    uid: str,
    client_ip: str | None,
    source: str,
    now: float,
    *,
    country: str = "",
    user_agent: str = "",
    device_id: str = "",
) -> str | None:
    if client_ip is None:
        return None
    ip = normalize_client_ip(client_ip)
    # 浏览器与 IP 分开节流，同 IP 下首次出现的浏览器也要记录。
    if device_id:
        record_user_device_in_tx(
            conn, uid, device_id, ip, country, user_agent, source, now
        )
    if source == "claim_status":
        if not is_player_ip(ip):
            return None
        recent = conn.execute(
            """SELECT 1 FROM verified_users u JOIN user_ip_records r
               ON r.discord_id=u.discord_id AND r.ip=u.last_ip
               WHERE u.discord_id=? AND r.ip=? AND r.last_seen_at>?
                 AND (r.country<>'' OR ?='') AND (r.last_ua<>'' OR ?='')""",
            (uid, ip, now - 3600, country, user_agent),
        ).fetchone()
        if recent:
            return ip
    conn.execute(
        """UPDATE verified_users SET last_ip=?, last_ip_at=?
           WHERE discord_id=? AND (last_ip_at IS NULL OR last_ip_at<=?)""",
        (ip, now, uid, now),
    )
    conn.execute(
        """INSERT INTO user_ip_records
           (discord_id, ip, first_seen_at, last_seen_at, last_source, country, last_ua)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(discord_id, ip) DO UPDATE SET
               first_seen_at=MIN(first_seen_at, excluded.first_seen_at),
               last_seen_at=MAX(last_seen_at, excluded.last_seen_at),
               hit_count=hit_count+1,
               last_source=CASE WHEN excluded.last_seen_at>=last_seen_at
                                THEN excluded.last_source ELSE last_source END,
               country=COALESCE(NULLIF(excluded.country, ''), country),
               last_ua=COALESCE(NULLIF(excluded.last_ua, ''), last_ua)""",
        (uid, ip, now, now, source, country, user_agent),
    )
    _record_basic(conn, uid, ip, "", now)
    return ip


def generate_kasu_token(prefix: str = "sk-kasu-", length: int = 24) -> str:
    """生成高熵可读密钥（默认 sk-kasu-<24位字母数字>）。"""
    rand = secrets.SystemRandom()
    body = "".join(rand.choice(_TOKEN_ALPHABET) for _ in range(length))
    return f"{prefix}{body}"


def mask_api_key(key: str) -> str:
    """脱敏显示密钥。"""
    clean = (key or "").strip()
    if len(clean) <= 10:
        return clean[:3] + "***"
    return f"{clean[:10]}...{clean[-4:]}"


def _json_list(raw: str | None, fallback: list[str] | None = None) -> list[str]:
    if not raw:
        return list(fallback) if fallback is not None else []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return list(fallback) if fallback is not None else []
    if not isinstance(parsed, list):
        return list(fallback) if fallback is not None else []
    return [str(x).strip() for x in parsed if str(x).strip()]


def _json_int_dict(raw: str | None) -> dict[str, int]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in parsed.items():
        pat = str(k).strip()
        if not pat or isinstance(v, bool):
            continue
        with contextlib.suppress(TypeError, ValueError):
            out[pat] = max(0, int(v))
    return out


def normalize_str_list(raw: object, *, default: list[str] | None = None) -> list[str]:
    if raw is None:
        return list(default) if default is not None else []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
        return items if items else (list(default) if default is not None else [])
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
        return items if items else (list(default) if default is not None else [])
    return list(default) if default is not None else []


def reward_models(models: list[str], buckets: dict[str, int]) -> list[str]:
    selected = models or [name for name, count in buckets.items() if count > 0]
    if not selected or not all(selected):
        raise ValueError("请先选择开放模型或配置有效的模型分桶")
    return selected


def normalize_quota_map(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        pat = str(k).strip()
        if not pat or isinstance(v, bool):
            continue
        try:
            limit = int(v)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"model_quotas['{pat}'] 必须是整数") from exc
        if limit < 0:
            raise ValueError(f"model_quotas['{pat}'] 不能为负数")
        if pat == "*" and limit == 0:
            continue
        out[pat] = limit
    return out


def _is_grant_exhausted(
    quota_requests: int,
    used_requests: int,
    model_quotas: dict[str, int],
    used_model_quotas: dict[str, int],
) -> bool:
    if not quota_requests and not any(model_quotas.values()):
        return True
    if quota_requests > 0 and used_requests >= quota_requests:
        return True
    return bool(
        model_quotas
        and (quota_requests == 0 or "*" in model_quotas)
        and all(
            int(used_model_quotas.get(pat, 0)) >= int(lim)
            for pat, lim in model_quotas.items()
        )
    )


def _format_user_token_name(display_name: str, username: str, discord_id: str) -> str:
    disp = (display_name or "").strip()
    uname = (username or "").strip()
    if disp and uname and disp != uname:
        return f"{disp} (@{uname})"
    if uname:
        return f"@{uname}"
    if disp:
        return disp
    return f"discord:{discord_id}"


def _ensure_user_personal_token_row_in_tx(
    conn: sqlite3.Connection,
    *,
    discord_id: str,
    username: str = "",
    display_name: str = "",
    roles: list[str] | None = None,
    now: float,
    yaml_keys: set[str] | None = None,
) -> tuple[sqlite3.Row, bool]:
    uid = (discord_id or "").strip()
    if not uid:
        raise ValueError("discord_id 不能为空")

    # 封禁安全红线：不过滤 enabled=1！若已存在（哪怕 enabled == 0 被封禁）直接返回，严禁新建第二把绕过封禁，严禁改回 enabled=1！
    existing = conn.execute(
        "SELECT * FROM managed_tokens WHERE discord_id=? AND source='user'",
        (uid,),
    ).fetchone()
    if existing is not None:
        return existing, False

    v_row = conn.execute(
        "SELECT username, display_name, roles_json FROM verified_users WHERE discord_id=?",
        (uid,),
    ).fetchone()
    eff_username = (username or "").strip() or (
        str(v_row["username"] or "").strip() if v_row is not None else ""
    )
    eff_display = (display_name or "").strip() or (
        str(v_row["display_name"] or "").strip() if v_row is not None else ""
    )
    eff_roles = (
        normalize_str_list(roles)
        if roles is not None
        else (_json_list(v_row["roles_json"]) if v_row is not None else [])
    )

    token_name = _format_user_token_name(eff_display, eff_username, uid)

    group_id = "default"
    role_set = set(eff_roles)
    if role_set:
        g_rows = conn.execute(
            "SELECT id, discord_role_ids_json FROM identity_groups WHERE enabled=1 AND id != 'default' ORDER BY created_at ASC"
        ).fetchall()
        for gr in g_rows:
            g_roles = _json_list(gr["discord_role_ids_json"])
            if g_roles and role_set.intersection(g_roles):
                group_id = str(gr["id"])
                break

    configured_keys = (
        yaml_keys
        if yaml_keys is not None
        else {str(x["key"]) for x in get_configured_api_key_items()}
    )
    token_key = generate_kasu_token()
    while (
        token_key in configured_keys
        or conn.execute(
            "SELECT 1 FROM managed_tokens WHERE key=?", (token_key,)
        ).fetchone()
        is not None
    ):
        token_key = generate_kasu_token()

    try:
        conn.execute(
            """
            INSERT INTO managed_tokens (
                key, name, source, pool_id, discord_id, group_id,
                allowed_models_json, unlimited_quota, quota_requests, used_requests,
                model_quotas_json, used_model_quotas_json,
                rpm_limit, max_concurrency, enabled, created_at, expires_at
            ) VALUES (?, ?, 'user', NULL, ?, ?, NULL, 0, 0, 0, '{}', '{}', 0, 0, 1, ?, NULL)
            """,
            (token_key, token_name, uid, group_id, now),
        )
    except sqlite3.IntegrityError:
        raced = conn.execute(
            "SELECT * FROM managed_tokens WHERE discord_id=? AND source='user'",
            (uid,),
        ).fetchone()
        if raced is not None:
            return raced, False
        raise

    created = conn.execute(
        "SELECT * FROM managed_tokens WHERE key=?", (token_key,)
    ).fetchone()
    assert created is not None
    return created, True


def _ensure_user_personal_token_in_tx(
    conn: sqlite3.Connection,
    *,
    discord_id: str,
    username: str = "",
    display_name: str = "",
    roles: list[str] | None = None,
    now: float,
) -> dict[str, Any]:
    row, _ = _ensure_user_personal_token_row_in_tx(
        conn,
        discord_id=discord_id,
        username=username,
        display_name=display_name,
        roles=roles,
        now=now,
    )
    return DistributionStore._hydrate_managed_row_in_conn(conn, row, now=now)


def _ensure_secure_db_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            if path.stat().st_mode & 0o077:
                path.chmod(0o600)


class DistributionStore:
    """Thread-safe SQLite repository for distribution, groups, tokens, and lottery."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialized_paths: set[Path] = set()
        self.external_upstreams: dict[str, list[dict[str, Any]]] = {}
        self.external_by_id: dict[str, dict[str, Any]] = {}
        self.external_keys: frozenset[str] = frozenset()

    def refresh_external_upstreams(self, conn: sqlite3.Connection) -> None:
        """Publish a new snapshot under the store lock, after committing changes."""
        grouped: dict[str, list[dict[str, Any]]] = {}
        by_id = {}
        for row in conn.execute("SELECT * FROM external_upstreams ORDER BY created_at"):
            slot = dict(row)
            grouped.setdefault(slot["model_id"], []).append(slot)
            by_id[slot["id"]] = slot
        self.external_keys = frozenset(s["api_key"] for s in by_id.values())
        self.external_by_id = by_id
        self.external_upstreams = grouped

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def db_path(self) -> Path:
        return get_effective_data_dir() / "distribution.db"

    def legacy_db_path(self) -> Path:
        return get_effective_data_dir() / "daily_claim.db"

    def reset_cache(self) -> None:
        from .evidence import archiver

        archiver.reset()
        with self._lock:
            self._initialized_paths.clear()
            self.external_upstreams = {}
            self.external_by_id = {}
            self.external_keys = frozenset()

    def initialized(self, path: Path) -> bool:
        return path in self._initialized_paths and path.is_file()

    def exists_on_disk(self) -> bool:
        path = self.db_path()
        return path.is_file() or self.legacy_db_path().is_file()

    @contextmanager
    def portal_reader(self, table: str) -> Iterator[sqlite3.Connection | None]:
        """匿名门户查询不建库、不迁移，也不切换 journal_mode。"""
        path = self.db_path()
        with self._lock:
            if not path.is_file():
                yield None
                return
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.row_factory = sqlite3.Row
                if (
                    path not in self._initialized_paths
                    and not conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone()
                ):
                    yield None
                    return
                yield conn

    @overload
    @contextmanager
    def connect(
        self, *, create: Literal[True] = True
    ) -> Iterator[sqlite3.Connection]: ...

    @overload
    @contextmanager
    def connect(self, *, create: bool) -> Iterator[sqlite3.Connection | None]: ...

    @contextmanager
    def connect(self, *, create: bool = True) -> Iterator[sqlite3.Connection | None]:
        path = self.db_path()
        with self._lock:
            if (
                not create
                and not path.is_file()
                and not self.legacy_db_path().is_file()
            ):
                yield None
                return
            need_init = path not in self._initialized_paths or not path.is_file()
            _ensure_secure_db_file(path)
            with closing(sqlite3.connect(path, timeout=10.0)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=5000")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA journal_mode=WAL")
                if need_init:
                    self._initialize_db(conn)
                    self._initialized_paths.add(path)
                yield conn

    def _initialize_db(self, conn: sqlite3.Connection) -> None:
        with conn:
            conn.executescript(_SCHEMA_SQL)
            for table, columns in {
                "managed_tokens": {"account_uid": "TEXT"},
                "verified_users": {"last_ip": "TEXT", "last_ip_at": "REAL"},
                "user_ip_records": {
                    "country": "TEXT NOT NULL DEFAULT ''",
                    "last_ua": "TEXT NOT NULL DEFAULT ''",
                },
                "lottery_pools": {
                    "public_hidden": "INTEGER",
                    "reward_quota_day": "INTEGER NOT NULL DEFAULT 0",
                },
                "lottery_entries": {"join_ip": "TEXT"},
                "redeem_claims": {"claim_ip": "TEXT", "claimed_at": "REAL"},
            }.items():
                existing = {
                    r["name"] for r in conn.execute(f"PRAGMA table_info({table})")
                }
                for name, sql in columns.items():
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_lottery_entries_ip ON lottery_entries(join_ip)"
            )
            grant_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(token_grants)")
            }
            for name, sql in {
                "source_type": "TEXT NOT NULL DEFAULT 'lottery'",
                "source_id": "TEXT",
                "batch_id": "TEXT",
                "revoked_at": "REAL",
                "revoked_requests": "INTEGER NOT NULL DEFAULT 0",
            }.items():
                if name not in grant_cols:
                    conn.execute(f"ALTER TABLE token_grants ADD COLUMN {name} {sql}")
            conn.execute(
                "UPDATE token_grants SET batch_id='batch_' || COALESCE(pool_id,id), source_id=pool_id WHERE batch_id IS NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS grants_batch ON token_grants(batch_id)"
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(managed_tokens)").fetchall()
            }
            if "unlimited_quota" not in cols:
                conn.execute(
                    "ALTER TABLE managed_tokens ADD COLUMN unlimited_quota INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    """
                    UPDATE managed_tokens
                    SET unlimited_quota = 1
                    WHERE source IN ('admin', 'lottery')
                      AND quota_requests = 0
                      AND (model_quotas_json IS NULL OR model_quotas_json = '' OR model_quotas_json = '{}')
                    """
                )
            now = time.time()
            # Auto-seed ONLY the "default" group; NEVER seed any lottery pool!
            conn.execute(
                """
                INSERT OR IGNORE INTO identity_groups (
                    id, name, description, discord_role_ids_json, allowed_models_json,
                    rpm_limit, max_concurrency, daily_request_limit, enabled,
                    created_at, updated_at
                ) VALUES (?, ?, ?, '[]', '["*"]', 0, 0, 0, 1, ?, ?)
                """,
                ("default", "默认分组", "默认全局准入分组", now, now),
            )
            self._import_legacy_verified_users(conn)
            if conn.execute(
                "INSERT OR IGNORE INTO admin_settings VALUES('public_notes_migrated','true')"
            ).rowcount:
                conn.execute(
                    """INSERT INTO public_notes(discord_id,author,model,amount,content,created_at,expires_at,updated_at)
                       SELECT d.discord_id,COALESCE(NULLIF(u.display_name,''),NULLIF(u.username,''),'匿名玩家'),
                              d.model,d.amount,d.note,d.created_at,d.note_expires_at,d.created_at
                       FROM public_donations d LEFT JOIN verified_users u ON u.discord_id=d.discord_id
                       WHERE d.note<>''"""
                )
                conn.execute("UPDATE public_donations SET note='' WHERE note<>''")
            self._provision_personal_tokens_in_conn(conn, now=now)

        from .evidence.schema import migrate

        migrate(conn, get_effective_data_dir() / "rp_samples")
        self.refresh_external_upstreams(conn)

    def _import_legacy_verified_users(self, conn: sqlite3.Connection) -> None:
        """首次初始化时只读迁移旧版 daily_claim.db 中的已验证社区成员（绝不创建任何奖池）。"""
        legacy_path = self.legacy_db_path()
        if not legacy_path.is_file():
            return
        count = int(conn.execute("SELECT COUNT(*) FROM verified_users").fetchone()[0])
        if count > 0:
            return
        try:
            uri = f"file:{legacy_path.as_posix()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as legacy_conn:
                legacy_conn.row_factory = sqlite3.Row
                tbl = legacy_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='verified_users'"
                ).fetchone()
                if tbl is None:
                    return
                rows = legacy_conn.execute(
                    "SELECT discord_id, username, display_name, verified_at, updated_at FROM verified_users"
                ).fetchall()
            if not rows:
                return
            conn.executemany(
                """
                INSERT OR IGNORE INTO verified_users (
                    discord_id, username, display_name, roles_json, verified_at, updated_at
                ) VALUES (?, ?, ?, '[]', ?, ?)
                """,
                [
                    (
                        str(r["discord_id"]),
                        str(r["username"] or ""),
                        str(r["display_name"] or r["username"] or ""),
                        float(r["verified_at"]),
                        float(r["updated_at"]),
                    )
                    for r in rows
                    if r["discord_id"]
                ],
            )
            logger.info("已从旧版 daily_claim.db 迁移 %d 位已验证用户", len(rows))
        except Exception as exc:
            logger.warning("读取旧版 daily_claim.db 失败，跳过迁移: %s", exc)

    # ─── Identity Groups CRUD ───

    @staticmethod
    def _row_to_group(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "discord_role_ids": _json_list(row["discord_role_ids_json"]),
            "allowed_models": _json_list(row["allowed_models_json"], ["*"]),
            "rpm_limit": int(row["rpm_limit"] or 0),
            "max_concurrency": int(row["max_concurrency"] or 0),
            "daily_request_limit": int(row["daily_request_limit"] or 0),
            "enabled": bool(row["enabled"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def list_groups(self) -> list[dict[str, Any]]:
        with self.connect(create=True) as conn:
            assert conn is not None
            rows = conn.execute(
                "SELECT * FROM identity_groups ORDER BY CASE WHEN id='default' THEN 0 ELSE 1 END, created_at ASC"
            ).fetchall()
            return [self._row_to_group(r) for r in rows]

    def get_group(self, group_id: str, *, create_db: bool = False) -> dict[str, Any]:
        gid = (group_id or "default").strip() or "default"
        with self.connect(create=create_db) as conn:
            if conn is None:
                return {
                    "id": "default",
                    "name": "默认分组",
                    "description": "默认全局准入分组",
                    "discord_role_ids": [],
                    "allowed_models": ["*"],
                    "rpm_limit": 0,
                    "max_concurrency": 0,
                    "daily_request_limit": 0,
                    "enabled": True,
                    "created_at": 0.0,
                    "updated_at": 0.0,
                }
            row = conn.execute(
                "SELECT * FROM identity_groups WHERE id=?", (gid,)
            ).fetchone()
            if row is None and gid != "default":
                row = conn.execute(
                    "SELECT * FROM identity_groups WHERE id='default'"
                ).fetchone()
            if row is None:
                return {
                    "id": "default",
                    "name": "默认分组",
                    "description": "",
                    "discord_role_ids": [],
                    "allowed_models": ["*"],
                    "rpm_limit": 0,
                    "max_concurrency": 0,
                    "daily_request_limit": 0,
                    "enabled": True,
                    "created_at": 0.0,
                    "updated_at": 0.0,
                }
            return self._row_to_group(row)

    def create_group(
        self,
        *,
        name: str,
        group_id: str | None = None,
        description: str = "",
        discord_role_ids: list[str] | None = None,
        allowed_models: list[str] | None = None,
        rpm_limit: int = 0,
        max_concurrency: int = 0,
        daily_request_limit: int = 0,
        enabled: bool = True,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("分组名称不能为空")
        gid = (group_id or "").strip() or f"grp_{secrets.token_hex(4)}"
        roles = normalize_str_list(discord_role_ids)
        models = normalize_str_list(allowed_models, default=["*"])
        now = time.time()
        with self.connect(create=True) as conn:
            assert conn is not None
            existing = conn.execute(
                "SELECT 1 FROM identity_groups WHERE id=?", (gid,)
            ).fetchone()
            if existing is not None:
                raise ValueError(f"分组 '{gid}' 已存在")
            with conn:
                conn.execute(
                    """
                    INSERT INTO identity_groups (
                        id, name, description, discord_role_ids_json, allowed_models_json,
                        rpm_limit, max_concurrency, daily_request_limit, enabled,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        gid,
                        clean_name,
                        (description or "").strip(),
                        json.dumps(roles, ensure_ascii=False),
                        json.dumps(models, ensure_ascii=False),
                        max(0, int(rpm_limit)),
                        max(0, int(max_concurrency)),
                        max(0, int(daily_request_limit)),
                        1 if enabled else 0,
                        now,
                        now,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM identity_groups WHERE id=?", (gid,)
            ).fetchone()
            assert row is not None
            return self._row_to_group(row)

    def update_group(
        self, group_id: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        gid = (group_id or "").strip()
        if not gid:
            return None
        with self.connect(create=True) as conn:
            assert conn is not None
            row = conn.execute(
                "SELECT * FROM identity_groups WHERE id=?", (gid,)
            ).fetchone()
            if row is None:
                return None
            current = self._row_to_group(row)
            new_name = (
                str(updates["name"]).strip()
                if "name" in updates and updates["name"] is not None
                else current["name"]
            )
            if not new_name:
                raise ValueError("分组名称不能为空")
            new_desc = (
                str(updates["description"] or "").strip()
                if "description" in updates
                else current["description"]
            )
            new_roles = (
                normalize_str_list(updates["discord_role_ids"])
                if "discord_role_ids" in updates
                else current["discord_role_ids"]
            )
            new_models = (
                normalize_str_list(updates["allowed_models"], default=["*"])
                if "allowed_models" in updates
                else current["allowed_models"]
            )
            new_rpm = (
                max(0, int(updates["rpm_limit"]))
                if "rpm_limit" in updates and updates["rpm_limit"] is not None
                else current["rpm_limit"]
            )
            new_conc = (
                max(0, int(updates["max_concurrency"]))
                if "max_concurrency" in updates
                and updates["max_concurrency"] is not None
                else current["max_concurrency"]
            )
            new_daily = (
                max(0, int(updates["daily_request_limit"]))
                if "daily_request_limit" in updates
                and updates["daily_request_limit"] is not None
                else current["daily_request_limit"]
            )
            new_enabled = (
                bool(updates["enabled"])
                if "enabled" in updates and updates["enabled"] is not None
                else current["enabled"]
            )
            if gid == "default" and not new_enabled:
                raise ValueError("默认分组不能被停用")
            now = time.time()
            with conn:
                conn.execute(
                    """
                    UPDATE identity_groups SET
                        name=?, description=?, discord_role_ids_json=?, allowed_models_json=?,
                        rpm_limit=?, max_concurrency=?, daily_request_limit=?, enabled=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        new_name,
                        new_desc,
                        json.dumps(new_roles, ensure_ascii=False),
                        json.dumps(new_models, ensure_ascii=False),
                        new_rpm,
                        new_conc,
                        new_daily,
                        1 if new_enabled else 0,
                        now,
                        gid,
                    ),
                )
            updated = conn.execute(
                "SELECT * FROM identity_groups WHERE id=?", (gid,)
            ).fetchone()
            assert updated is not None
            return self._row_to_group(updated)

    def delete_group(self, group_id: str) -> bool:
        gid = (group_id or "").strip()
        if gid == "default":
            raise ValueError("默认分组不能删除")
        with self.connect(create=True) as conn:
            assert conn is not None
            with conn:
                cur = conn.execute("DELETE FROM identity_groups WHERE id=?", (gid,))
                if cur.rowcount == 0:
                    return False
                conn.execute(
                    "UPDATE managed_tokens SET group_id='default' WHERE group_id=?",
                    (gid,),
                )
                conn.execute(
                    "DELETE FROM group_daily_usage WHERE group_id=?",
                    (gid,),
                )
            return True

    # ─── Managed & Unified Tokens CRUD + Grants ───

    def has_any_managed_tokens(self) -> bool:
        with self.connect(create=False) as conn:
            if conn is None:
                return False
            row = conn.execute("SELECT 1 FROM managed_tokens LIMIT 1").fetchone()
            return row is not None

    @staticmethod
    def _row_to_grant(row: sqlite3.Row) -> dict[str, Any]:
        quota_req = int(row["quota_requests"] or 0)
        used_req = int(row["used_requests"] or 0)
        mq = _json_int_dict(row["model_quotas_json"])
        used_mq = _json_int_dict(row["used_model_quotas_json"])
        expires_at = float(row["expires_at"]) if row["expires_at"] is not None else None
        return {
            "id": str(row["id"]),
            "discord_id": str(row["discord_id"]),
            "pool_id": str(row["pool_id"]) if row["pool_id"] else None,
            "title": str(row["title"] or ""),
            "allowed_models": _json_list(row["allowed_models_json"], ["*"]),
            "quota_requests": quota_req,
            "used_requests": used_req,
            "model_quotas": mq,
            "used_model_quotas": used_mq,
            "rpm_limit": int(row["rpm_limit"] or 0),
            "max_concurrency": int(row["max_concurrency"] or 0),
            "created_at": float(row["created_at"]),
            "expires_at": expires_at,
            "source_type": row["source_type"],
            "source_id": row["source_id"],
            "batch_id": row["batch_id"],
            "revoked_at": row["revoked_at"],
            "revoked_requests": row["revoked_requests"],
            "is_exhausted": row["revoked_at"] is not None
            or _is_grant_exhausted(quota_req, used_req, mq, used_mq),
        }

    @staticmethod
    def _list_active_grants_in_conn(
        conn: sqlite3.Connection, discord_id: str, now: float
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT * FROM token_grants
            WHERE discord_id = ? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY
              CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END ASC,
              expires_at ASC,
              created_at ASC
            """,
            (discord_id, now),
        ).fetchall()
        return [DistributionStore._row_to_grant(r) for r in rows]

    def list_active_grants_for_user(
        self, discord_id: str, *, now_ts: float | None = None
    ) -> list[dict[str, Any]]:
        uid = (discord_id or "").strip()
        if not uid:
            return []
        now = time.time() if now_ts is None else now_ts
        with self.connect(create=False) as conn:
            if conn is None:
                return []
            return self._list_active_grants_in_conn(conn, uid, now)

    def delete_grant(self, grant_id: str) -> bool:
        from .issuance import revoke

        return revoke(grant_id, batch=False) is not None

    @staticmethod
    def _row_to_managed_token(
        row: sqlite3.Row,
        *,
        pool_titles: dict[str, str] | None = None,
        verified_users_map: dict[str, tuple[str | None, str | None]] | None = None,
        grants_by_user: dict[str, list[dict[str, Any]]] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        now = time.time() if now_ts is None else now_ts
        raw_am = row["allowed_models_json"]
        allowed_models = _json_list(raw_am) if raw_am else None
        if allowed_models == []:
            allowed_models = None
        pool_id = str(row["pool_id"]) if row["pool_id"] else None
        discord_id = str(row["discord_id"]) if row["discord_id"] else None
        key_val = str(row["key"])
        source = str(row["source"] or "admin")
        quota_requests = int(row["quota_requests"] or 0)
        model_quotas = _json_int_dict(row["model_quotas_json"])
        raw_unlimited = bool(row["unlimited_quota"])
        if source == "user":
            unlimited_quota = raw_unlimited
        else:
            unlimited_quota = raw_unlimited or (
                quota_requests == 0 and not model_quotas
            )
        expires_at = float(row["expires_at"]) if row["expires_at"] is not None else None
        u_info = (verified_users_map or {}).get(discord_id) if discord_id else None
        uid = account_uid(key_val, discord_id, row["account_uid"])
        active_grants = list((grants_by_user or {}).get(uid, []))
        return {
            "key": key_val,
            "masked_key": mask_api_key(key_val),
            "name": str(row["name"]),
            "source": source,
            "storage": "sqlite",
            "pool_id": pool_id,
            "pool_title": (pool_titles or {}).get(pool_id) if pool_id else None,
            "player_id": uid,
            "discord_id": discord_id,
            "discord_username": u_info[0] if u_info else None,
            "discord_display_name": u_info[1] if u_info else None,
            "group_id": str(row["group_id"] or "default"),
            "allowed_models": allowed_models,
            "unlimited_quota": unlimited_quota,
            "quota_requests": quota_requests,
            "used_requests": int(row["used_requests"] or 0),
            "model_quotas": model_quotas,
            "used_model_quotas": _json_int_dict(row["used_model_quotas_json"]),
            "rpm_limit": int(row["rpm_limit"] or 0),
            "max_concurrency": int(row["max_concurrency"] or 0),
            "enabled": bool(row["enabled"]),
            "created_at": float(row["created_at"]),
            "expires_at": expires_at,
            "is_expired": bool(expires_at is not None and expires_at <= now),
            "active_grants": active_grants,
        }

    @classmethod
    def _hydrate_managed_row_in_conn(
        cls,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        pool_titles: dict[str, str] = {}
        if row["pool_id"]:
            p_row = conn.execute(
                "SELECT title FROM lottery_pools WHERE id=?",
                (str(row["pool_id"]),),
            ).fetchone()
            if p_row is not None:
                pool_titles[str(row["pool_id"])] = str(p_row["title"])

        verified_map: dict[str, tuple[str | None, str | None]] = {}
        grants_map: dict[str, list[dict[str, Any]]] = {}
        if row["discord_id"]:
            uid = str(row["discord_id"])
            v_row = conn.execute(
                "SELECT username, display_name FROM verified_users WHERE discord_id=?",
                (uid,),
            ).fetchone()
            if v_row is not None:
                uname = str(v_row["username"] or "").strip() or None
                dname = str(v_row["display_name"] or "").strip() or None
                verified_map[uid] = (uname, dname)
        uid = account_uid(row["key"], row["discord_id"], row["account_uid"])
        grants_map[uid] = cls._list_active_grants_in_conn(conn, uid, ts)

        return cls._row_to_managed_token(
            row,
            pool_titles=pool_titles,
            verified_users_map=verified_map,
            grants_by_user=grants_map,
            now_ts=ts,
        )

    def ensure_user_personal_token(
        self,
        *,
        discord_id: str,
        username: str = "",
        display_name: str = "",
        roles: list[str] | None = None,
        now_ts: float | None = None,
        client_ip: str | None = None,
        country: str = "",
        user_agent: str = "",
        device_id: str = "",
    ) -> dict[str, Any]:
        now = time.time() if now_ts is None else now_ts
        with self.connect(create=True) as conn:
            assert conn is not None
            with conn:
                row, _ = _ensure_user_personal_token_row_in_tx(
                    conn,
                    discord_id=discord_id,
                    username=username,
                    display_name=display_name,
                    roles=roles,
                    now=now,
                )
                record_user_ip_in_tx(
                    conn,
                    discord_id,
                    client_ip,
                    "claim_status",
                    now,
                    country=country,
                    user_agent=user_agent,
                    device_id=device_id,
                )
            return self._hydrate_managed_row_in_conn(conn, row, now=now)

    def _provision_personal_tokens_in_conn(
        self,
        conn: sqlite3.Connection,
        *,
        updated_since: float | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        if updated_since is not None:
            v_rows = conn.execute(
                """
                SELECT v.discord_id, v.username, v.display_name, v.roles_json
                FROM verified_users v
                LEFT JOIN managed_tokens m
                  ON m.discord_id = v.discord_id AND m.source = 'user'
                WHERE m.key IS NULL AND v.updated_at >= ?
                ORDER BY v.verified_at ASC
                """,
                (float(updated_since),),
            ).fetchall()
        else:
            v_rows = conn.execute(
                """
                SELECT v.discord_id, v.username, v.display_name, v.roles_json
                FROM verified_users v
                LEFT JOIN managed_tokens m
                  ON m.discord_id = v.discord_id AND m.source = 'user'
                WHERE m.key IS NULL
                ORDER BY v.verified_at ASC
                """
            ).fetchall()
        if not v_rows:
            return 0

        yaml_keys = {str(x["key"]) for x in get_configured_api_key_items()}
        created_count = 0
        with conn:
            for vr in v_rows:
                _, created = _ensure_user_personal_token_row_in_tx(
                    conn,
                    discord_id=str(vr["discord_id"]),
                    username=str(vr["username"] or ""),
                    display_name=str(vr["display_name"] or ""),
                    roles=_json_list(vr["roles_json"]),
                    now=ts,
                    yaml_keys=yaml_keys,
                )
                if created:
                    created_count += 1
        return created_count

    def provision_personal_tokens_for_verified_users(
        self, *, updated_since: float | None = None
    ) -> int:
        with self.connect(create=True) as conn:
            assert conn is not None
            return self._provision_personal_tokens_in_conn(
                conn, updated_since=updated_since
            )

    def rotate_managed_token_key(self, token_key: str) -> dict[str, Any] | None:
        clean_key = (token_key or "").strip()
        if not clean_key:
            return None

        with self.connect() as conn:
            yaml_items = {item["key"]: item for item in get_configured_api_key_items()}
            row = conn.execute(
                "SELECT * FROM managed_tokens WHERE key=?", (clean_key,)
            ).fetchone()
            if row is None and clean_key not in yaml_items:
                return None
            new_key = generate_kasu_token()
            while (
                new_key in yaml_items
                or conn.execute(
                    "SELECT 1 FROM managed_tokens WHERE key=? UNION ALL "
                    "SELECT 1 FROM yaml_token_usage WHERE key=?",
                    (new_key, new_key),
                ).fetchone()
            ):
                new_key = generate_kasu_token()

            if row is None:
                item = yaml_items[clean_key]
                uid = account_uid(clean_key, saved=item.get("account_uid"))
                # The YAML writer uses a locked atomic replace. Roll back the SQL
                # migration if it fails, and undo the replace on SQL commit failure.
                changed = None
                try:
                    with conn:
                        conn.execute(
                            "UPDATE yaml_token_usage SET key=? WHERE key=?",
                            (new_key, clean_key),
                        )
                        changed = update_configured_api_key(
                            clean_key, new_key=new_key, account_uid=uid
                        )
                        if changed is None:
                            raise ValueError("常驻账号已变更，请刷新")
                except Exception:
                    if changed is not None:
                        update_configured_api_key(new_key, new_key=clean_key)
                    raise
                return self.get_yaml_token(changed)

            uid = account_uid(clean_key, row["discord_id"], row["account_uid"])
            with conn:
                conn.execute(
                    "UPDATE managed_tokens SET key=?, account_uid=? WHERE key=?",
                    (new_key, uid, clean_key),
                )
                if row["discord_id"]:
                    conn.execute(
                        "UPDATE lottery_entries SET issued_key=? WHERE discord_id=? AND issued_key=?",
                        (new_key, uid, clean_key),
                    )
            refreshed = conn.execute(
                "SELECT * FROM managed_tokens WHERE key=?", (new_key,)
            ).fetchone()
            assert refreshed is not None
            return self._hydrate_managed_row_in_conn(conn, refreshed)

    def get_managed_token(
        self, token_key: str, *, now_ts: float | None = None
    ) -> dict[str, Any] | None:
        clean = (token_key or "").strip()
        if not clean:
            return None
        with self.connect(create=False) as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM managed_tokens WHERE key=?", (clean,)
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_managed_row_in_conn(conn, row, now=now_ts)

    def get_yaml_token_usage(self, token_key: str) -> tuple[int, dict[str, int]]:
        with self.connect(create=False) as conn:
            if conn is None:
                return 0, {}
            row = conn.execute(
                "SELECT used_requests, used_model_quotas_json FROM yaml_token_usage WHERE key=?",
                (token_key,),
            ).fetchone()
            if row is None:
                return 0, {}
            return int(row["used_requests"] or 0), _json_int_dict(
                row["used_model_quotas_json"]
            )

    def get_group_daily_used(self, group_id: str, date_key: str) -> int:
        with self.connect(create=False) as conn:
            if conn is None:
                return 0
            row = conn.execute(
                "SELECT used_requests FROM group_daily_usage WHERE group_id=? AND date_key=?",
                (group_id, date_key),
            ).fetchone()
            return int(row["used_requests"] or 0) if row is not None else 0

    def record_token_consumption(
        self,
        *,
        token_key: str,
        is_managed: bool,
        bucket_pattern: str | None,
        group_id: str,
        date_key: str,
        grant_id: str | None = None,
        grant_bucket_pattern: str | None = None,
        external_usage: tuple[str, int] | None = None,
    ) -> None:
        """仅在请求真实成功时扣减 1 次配额（无故障计费落盘）。"""
        now = time.time()
        with self.connect(create=True) as conn:
            assert conn is not None
            with conn:
                if external_usage:
                    slot_id, tokens = external_usage
                    counters = conn.execute(
                        """UPDATE external_upstreams SET used_requests=used_requests+1,
                           used_tokens=used_tokens+?, updated_at=? WHERE id=?
                           RETURNING used_requests,used_tokens,updated_at""",
                        (tokens, now, slot_id),
                    ).fetchone()
                    if counters is None:
                        raise LookupError("捐赠上游已不存在")
                if grant_id:
                    g_row = conn.execute(
                        "SELECT used_requests, used_model_quotas_json FROM token_grants WHERE id=?",
                        (grant_id,),
                    ).fetchone()
                    if g_row is not None:
                        used_req = int(g_row["used_requests"] or 0) + 1
                        used_mq = _json_int_dict(g_row["used_model_quotas_json"])
                        if grant_bucket_pattern:
                            used_mq[grant_bucket_pattern] = (
                                used_mq.get(grant_bucket_pattern, 0) + 1
                            )
                        conn.execute(
                            "UPDATE token_grants SET used_requests=?, used_model_quotas_json=? WHERE id=?",
                            (
                                used_req,
                                json.dumps(used_mq, ensure_ascii=False),
                                grant_id,
                            ),
                        )
                elif is_managed:
                    row = conn.execute(
                        "SELECT used_requests, used_model_quotas_json FROM managed_tokens WHERE key=?",
                        (token_key,),
                    ).fetchone()
                    if row is not None:
                        used_req = int(row["used_requests"] or 0) + 1
                        used_mq = _json_int_dict(row["used_model_quotas_json"])
                        if bucket_pattern:
                            used_mq[bucket_pattern] = used_mq.get(bucket_pattern, 0) + 1
                        conn.execute(
                            "UPDATE managed_tokens SET used_requests=?, used_model_quotas_json=? WHERE key=?",
                            (
                                used_req,
                                json.dumps(used_mq, ensure_ascii=False),
                                token_key,
                            ),
                        )
                elif token_key:
                    row = conn.execute(
                        "SELECT used_requests, used_model_quotas_json FROM yaml_token_usage WHERE key=?",
                        (token_key,),
                    ).fetchone()
                    used_req = (int(row["used_requests"] or 0) if row else 0) + 1
                    used_mq = (
                        _json_int_dict(row["used_model_quotas_json"]) if row else {}
                    )
                    if bucket_pattern:
                        used_mq[bucket_pattern] = used_mq.get(bucket_pattern, 0) + 1
                    conn.execute(
                        """
                        INSERT INTO yaml_token_usage (key, used_requests, used_model_quotas_json, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            used_requests=excluded.used_requests,
                            used_model_quotas_json=excluded.used_model_quotas_json,
                            updated_at=excluded.updated_at
                        """,
                        (
                            token_key,
                            used_req,
                            json.dumps(used_mq, ensure_ascii=False),
                            now,
                        ),
                    )
                if group_id:
                    conn.execute(
                        """
                        INSERT INTO group_daily_usage (group_id, date_key, used_requests)
                        VALUES (?, ?, 1)
                        ON CONFLICT(group_id, date_key) DO UPDATE SET
                            used_requests = used_requests + 1
                        """,
                        (group_id, date_key),
                    )
            if external_usage:
                # Both indexes reference the same slot. Publish only committed usage.
                self.external_by_id[slot_id].update(counters)

    def create_managed_token(
        self,
        *,
        name: str,
        key: str | None = None,
        source: str = "admin",
        pool_id: str | None = None,
        discord_id: str | None = None,
        group_id: str = "default",
        allowed_models: list[str] | None = None,
        unlimited_quota: bool | None = None,
        quota_requests: int = 0,
        model_quotas: dict[str, int] | None = None,
        rpm_limit: int = 0,
        max_concurrency: int = 0,
        enabled: bool = True,
        expires_at: float | None = None,
        persist_to_config: bool = False,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip() or "API Key"
        token_key = (key or "").strip() or generate_kasu_token()
        gid = (group_id or "default").strip() or "default"
        norm_am = (
            normalize_str_list(allowed_models) if allowed_models is not None else None
        )
        if norm_am == []:
            norm_am = None
        norm_mq = normalize_quota_map(model_quotas) if model_quotas else {}
        norm_quota_req = max(0, int(quota_requests))
        if unlimited_quota is None:
            eff_unlimited = (
                False if source == "user" else (norm_quota_req == 0 and not norm_mq)
            )
        else:
            eff_unlimited = bool(unlimited_quota)

        if persist_to_config:
            created_yaml = add_configured_api_key(
                name=clean_name,
                key=token_key,
                allowed_models=norm_am,
                group_id=gid if gid != "default" else None,
                enabled=enabled,
                unlimited_quota=True if unlimited_quota is True else None,
                rpm_limit=max(0, int(rpm_limit)),
                max_concurrency=max(0, int(max_concurrency)),
                quota_requests=norm_quota_req,
                model_quotas=norm_mq or None,
                expires_at=expires_at,
            )
            return self._yaml_item_to_unified(created_yaml, 0, {})

        yaml_keys = {str(x["key"]) for x in get_configured_api_key_items()}
        if token_key in yaml_keys:
            raise ValueError("该 API Key 已存在于 config.yaml")

        now = time.time()
        with self.connect(create=True) as conn:
            assert conn is not None
            dup = conn.execute(
                "SELECT 1 FROM managed_tokens WHERE key=?", (token_key,)
            ).fetchone()
            if dup is not None:
                raise ValueError("该 API Key 已存在")
            with conn:
                conn.execute(
                    """
                    INSERT INTO managed_tokens (
                        key, name, source, pool_id, discord_id, group_id,
                        allowed_models_json, unlimited_quota, quota_requests, used_requests,
                        model_quotas_json, used_model_quotas_json,
                        rpm_limit, max_concurrency, enabled, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '{}', ?, ?, ?, ?, ?)
                    """,
                    (
                        token_key,
                        clean_name,
                        source,
                        pool_id,
                        discord_id,
                        gid,
                        json.dumps(norm_am, ensure_ascii=False)
                        if norm_am is not None
                        else None,
                        1 if eff_unlimited else 0,
                        norm_quota_req,
                        json.dumps(norm_mq, ensure_ascii=False),
                        max(0, int(rpm_limit)),
                        max(0, int(max_concurrency)),
                        1 if enabled else 0,
                        now,
                        float(expires_at) if expires_at is not None else None,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM managed_tokens WHERE key=?", (token_key,)
            ).fetchone()
            assert row is not None
            return self._hydrate_managed_row_in_conn(conn, row, now=now)

    @staticmethod
    def _yaml_item_to_unified(
        item: dict[str, Any],
        used_requests: int,
        used_model_quotas: dict[str, int],
    ) -> dict[str, Any]:
        key_val = str(item.get("key") or "")
        created_raw = str(item.get("created_at") or "").strip()
        created_ts = 0.0
        if created_raw:
            with contextlib.suppress(ValueError):
                created_ts = (
                    datetime.strptime(created_raw, "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=UTC)
                    .timestamp()
                )
        am = item.get("allowed_models")
        q_req = int(item.get("quota_requests") or 0)
        mq = (
            dict(item["model_quotas"])
            if isinstance(item.get("model_quotas"), dict)
            else {}
        )
        expires = item.get("expires_at")
        return {
            "key": key_val,
            "player_id": account_uid(key_val, saved=item.get("account_uid")),
            "masked_key": mask_api_key(key_val),
            "name": str(item.get("name") or "API Key"),
            "source": "config",
            "storage": "config_yaml",
            "pool_id": None,
            "pool_title": None,
            "discord_id": None,
            "discord_username": None,
            "discord_display_name": None,
            "group_id": str(item.get("group_id") or "default"),
            "allowed_models": list(am) if isinstance(am, list) and am else None,
            "unlimited_quota": bool(item.get("unlimited_quota"))
            or (q_req == 0 and not mq),
            "quota_requests": q_req,
            "used_requests": used_requests,
            "model_quotas": mq,
            "used_model_quotas": used_model_quotas,
            "rpm_limit": int(item.get("rpm_limit") or 0),
            "max_concurrency": int(item.get("max_concurrency") or 0),
            "enabled": bool(item.get("enabled", True)),
            "created_at": created_ts,
            "created_at_text": created_raw or None,
            "expires_at": expires,
            "is_expired": expires is not None and expires <= time.time(),
            "active_grants": [],
        }

    def get_yaml_token(
        self, item: dict[str, Any], *, now_ts: float | None = None
    ) -> dict[str, Any]:
        token = self._yaml_item_to_unified(
            item, *self.get_yaml_token_usage(item["key"])
        )
        token["active_grants"] = self.list_active_grants_for_user(
            token["player_id"], now_ts=now_ts
        )
        return token

    def list_unified_tokens(self) -> list[dict[str, Any]]:
        now = time.time()
        yaml_items = get_configured_api_key_items()
        usage_map: dict[str, tuple[int, dict[str, int]]] = {}
        managed_list: list[dict[str, Any]] = []
        grants_by_user: dict[str, list[dict[str, Any]]] = {}

        with self.connect(create=False) as conn:
            if conn is not None:
                for u_row in conn.execute(
                    "SELECT key, used_requests, used_model_quotas_json FROM yaml_token_usage"
                ).fetchall():
                    usage_map[str(u_row["key"])] = (
                        int(u_row["used_requests"] or 0),
                        _json_int_dict(u_row["used_model_quotas_json"]),
                    )
                pool_titles = {
                    str(p["id"]): str(p["title"])
                    for p in conn.execute(
                        "SELECT id, title FROM lottery_pools"
                    ).fetchall()
                }
                verified_map: dict[str, tuple[str | None, str | None]] = {
                    str(v["discord_id"]): (
                        str(v["username"] or "").strip() or None,
                        str(v["display_name"] or "").strip() or None,
                    )
                    for v in conn.execute(
                        "SELECT discord_id, username, display_name FROM verified_users"
                    ).fetchall()
                }
                for g_row in conn.execute(
                    """
                    SELECT * FROM token_grants
                    WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY
                      CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END ASC,
                      expires_at ASC,
                      created_at ASC
                    """,
                    (now,),
                ).fetchall():
                    grants_by_user.setdefault(str(g_row["discord_id"]), []).append(
                        self._row_to_grant(g_row)
                    )
                for m_row in conn.execute(
                    "SELECT * FROM managed_tokens ORDER BY created_at DESC"
                ).fetchall():
                    managed_list.append(
                        self._row_to_managed_token(
                            m_row,
                            pool_titles=pool_titles,
                            verified_users_map=verified_map,
                            grants_by_user=grants_by_user,
                            now_ts=now,
                        )
                    )

        unified: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for y_item in yaml_items:
            k = str(y_item.get("key") or "")
            if not k:
                continue
            seen_keys.add(k)
            used_req, used_mq = usage_map.get(k, (0, {}))
            token = self._yaml_item_to_unified(y_item, used_req, used_mq)
            token["active_grants"] = grants_by_user.get(token["player_id"], [])
            unified.append(token)

        for m_item in managed_list:
            if m_item["key"] not in seen_keys:
                unified.append(m_item)
        return unified

    def _claim_before_label_change(self, key: str) -> None:
        """Preserve caller-only history when a label is renamed or freed."""
        from .call_journal import legacy_callers

        with self.connect() as conn, conn:
            row = conn.execute(
                "SELECT discord_id, account_uid FROM managed_tokens WHERE key=?", (key,)
            ).fetchone()
            if row is None:
                item = next(
                    (i for i in get_configured_api_key_items() if i["key"] == key), None
                )
                if item is None:
                    return
                uid = account_uid(key, saved=item.get("account_uid"))
            elif row["discord_id"]:
                return
            else:
                uid = account_uid(key, saved=row["account_uid"])
            for label, owner in legacy_callers(conn).items():
                if owner == uid:
                    conn.execute(
                        """UPDATE call_events SET discord_id=?, event_json=json_set(event_json, '$.discord_id', ?)
                           WHERE caller=? AND COALESCE(discord_id,'')=''""",
                        (uid, uid, label),
                    )

    def update_unified_token(
        self, token_key: str, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        clean_key = (token_key or "").strip()
        if not clean_key:
            return None

        if updates.get("name"):
            self._claim_before_label_change(clean_key)

        # 1. Check managed_tokens first
        with self.connect(create=False) as conn:
            managed_row = (
                conn.execute(
                    "SELECT * FROM managed_tokens WHERE key=?", (clean_key,)
                ).fetchone()
                if conn is not None
                else None
            )

        if managed_row is not None:
            with self.connect(create=True) as conn:
                assert conn is not None
                current = self._row_to_managed_token(managed_row)
                new_name = (
                    str(updates["name"]).strip() or "API Key"
                    if "name" in updates and updates["name"] is not None
                    else current["name"]
                )
                new_group = (
                    str(updates["group_id"] or "default").strip() or "default"
                    if "group_id" in updates
                    else current["group_id"]
                )
                if "allowed_models" in updates:
                    raw_am = updates["allowed_models"]
                    norm_am = normalize_str_list(raw_am) if raw_am is not None else None
                    if norm_am == []:
                        norm_am = None
                else:
                    norm_am = current["allowed_models"]

                new_quota = (
                    max(0, int(updates["quota_requests"]))
                    if "quota_requests" in updates
                    and updates["quota_requests"] is not None
                    else current["quota_requests"]
                )
                new_mq = (
                    normalize_quota_map(updates["model_quotas"])
                    if "model_quotas" in updates and updates["model_quotas"] is not None
                    else current["model_quotas"]
                )
                if (
                    "unlimited_quota" in updates
                    and updates["unlimited_quota"] is not None
                ):
                    new_unlimited = bool(updates["unlimited_quota"])
                elif current["source"] == "user":
                    new_unlimited = bool(managed_row["unlimited_quota"])
                elif "quota_requests" in updates or "model_quotas" in updates:
                    new_unlimited = new_quota == 0 and not new_mq
                else:
                    new_unlimited = bool(managed_row["unlimited_quota"])
                new_rpm = (
                    max(0, int(updates["rpm_limit"]))
                    if "rpm_limit" in updates and updates["rpm_limit"] is not None
                    else current["rpm_limit"]
                )
                new_conc = (
                    max(0, int(updates["max_concurrency"]))
                    if "max_concurrency" in updates
                    and updates["max_concurrency"] is not None
                    else current["max_concurrency"]
                )
                new_enabled = (
                    bool(updates["enabled"])
                    if "enabled" in updates and updates["enabled"] is not None
                    else current["enabled"]
                )
                new_expires = (
                    (
                        float(updates["expires_at"])
                        if updates["expires_at"] is not None
                        else None
                    )
                    if "expires_at" in updates
                    else current["expires_at"]
                )
                used_req = (
                    0
                    if updates.get("reset_usage")
                    else (
                        max(0, int(updates["used_requests"]))
                        if "used_requests" in updates
                        and updates["used_requests"] is not None
                        else current["used_requests"]
                    )
                )
                used_mq = (
                    {}
                    if updates.get("reset_usage")
                    else (
                        normalize_quota_map(updates["used_model_quotas"])
                        if "used_model_quotas" in updates
                        and updates["used_model_quotas"] is not None
                        else current["used_model_quotas"]
                    )
                )
                with conn:
                    conn.execute(
                        """
                        UPDATE managed_tokens SET
                            name=?, group_id=?, allowed_models_json=?,
                            unlimited_quota=?, quota_requests=?, used_requests=?,
                            model_quotas_json=?, used_model_quotas_json=?,
                            rpm_limit=?, max_concurrency=?, enabled=?, expires_at=?
                        WHERE key=?
                        """,
                        (
                            new_name,
                            new_group,
                            json.dumps(norm_am, ensure_ascii=False)
                            if norm_am is not None
                            else None,
                            1 if new_unlimited else 0,
                            new_quota,
                            used_req,
                            json.dumps(new_mq, ensure_ascii=False),
                            json.dumps(used_mq, ensure_ascii=False),
                            new_rpm,
                            new_conc,
                            1 if new_enabled else 0,
                            new_expires,
                            clean_key,
                        ),
                    )
                refreshed = conn.execute(
                    "SELECT * FROM managed_tokens WHERE key=?", (clean_key,)
                ).fetchone()
                assert refreshed is not None
                return self._hydrate_managed_row_in_conn(conn, refreshed)

        # 2. Otherwise update config.yaml api_keys entry (preserving untouched fields!)
        updated_yaml = update_configured_api_key(
            clean_key,
            new_name=(
                str(updates["name"])
                if "name" in updates and updates["name"] is not None
                else None
            ),
            allowed_models=updates.get("allowed_models", _UNSET_FIELD),
            group_id=updates.get("group_id", _UNSET_FIELD),
            enabled=updates.get("enabled", _UNSET_FIELD),
            unlimited_quota=updates.get("unlimited_quota", _UNSET_FIELD),
            rpm_limit=updates.get("rpm_limit", _UNSET_FIELD),
            max_concurrency=updates.get("max_concurrency", _UNSET_FIELD),
            quota_requests=updates.get("quota_requests", _UNSET_FIELD),
            model_quotas=updates.get("model_quotas", _UNSET_FIELD),
            expires_at=updates.get("expires_at", _UNSET_FIELD),
        )
        if updated_yaml is None:
            return None
        if updates.get("reset_usage"):
            with self.connect(create=False) as conn:
                if conn is not None:
                    with conn:
                        conn.execute(
                            "DELETE FROM yaml_token_usage WHERE key=?", (clean_key,)
                        )
        return self.get_yaml_token(updated_yaml)

    def delete_unified_token(self, token_key: str) -> bool:
        clean_key = (token_key or "").strip()
        if not clean_key:
            return False
        self._claim_before_label_change(clean_key)
        deleted = False
        with self.connect(create=False) as conn:
            if conn is not None:
                with conn:
                    if conn.execute(
                        "SELECT 1 FROM managed_tokens WHERE key=? AND source='user'",
                        (clean_key,),
                    ).fetchone():
                        raise ValueError("Discord 验证账号不可删除，请停用或换 Key")
                    cur = conn.execute(
                        "DELETE FROM managed_tokens WHERE key=? AND source!='user'",
                        (clean_key,),
                    )
                    conn.execute(
                        "DELETE FROM yaml_token_usage WHERE key=?", (clean_key,)
                    )
                    if cur.rowcount > 0:
                        deleted = True
        if delete_configured_api_key(clean_key):
            deleted = True
        return deleted

    def list_user_active_keys(
        self, discord_id: str, *, now_ts: float | None = None
    ) -> list[dict[str, Any]]:
        uid = (discord_id or "").strip()
        if not uid:
            return []
        now = time.time() if now_ts is None else now_ts
        with self.connect(create=False) as conn:
            if conn is None:
                return []
            rows = conn.execute(
                """
                SELECT * FROM managed_tokens
                WHERE discord_id=? AND enabled=1 AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY CASE WHEN source='user' THEN 0 ELSE 1 END, created_at DESC
                """,
                (uid, now),
            ).fetchall()
            return [self._hydrate_managed_row_in_conn(conn, r, now=now) for r in rows]

    # ─── Verified Discord Users ───

    def upsert_verified_user(
        self,
        *,
        discord_id: str,
        username: str,
        display_name: str,
        roles: list[str] | None = None,
        now_ts: float | None = None,
        client_ip: str | None = None,
        country: str = "",
        user_agent: str = "",
        device_id: str = "",
    ) -> dict[str, Any]:
        uid = (discord_id or "").strip()
        if not uid:
            raise ValueError("discord_id 不能为空")
        now = time.time() if now_ts is None else now_ts
        clean_roles = normalize_str_list(roles)
        with self.connect(create=True) as conn:
            assert conn is not None
            with conn:
                conn.execute(
                    """
                    INSERT INTO verified_users (
                        discord_id, username, display_name, roles_json, verified_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(discord_id) DO UPDATE SET
                        username=excluded.username,
                        display_name=excluded.display_name,
                        roles_json=excluded.roles_json,
                        verified_at=excluded.verified_at,
                        updated_at=excluded.updated_at
                    """,
                    (
                        uid,
                        (username or "").strip(),
                        (display_name or username or "").strip(),
                        json.dumps(clean_roles, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                record_user_ip_in_tx(
                    conn,
                    uid,
                    client_ip,
                    "oauth_callback",
                    now,
                    country=country,
                    user_agent=user_agent,
                    device_id=device_id,
                )
        return {
            "discord_id": uid,
            "username": (username or "").strip(),
            "display_name": (display_name or username or "").strip(),
            "roles": clean_roles,
            "verified_at": now,
            "updated_at": now,
        }

    def revoke_verified_user(self, discord_id: str) -> None:
        uid = (discord_id or "").strip()
        if not uid:
            return
        with self.connect(create=False) as conn:
            if conn is not None:
                with conn:
                    conn.execute(
                        "DELETE FROM verified_users WHERE discord_id=?", (uid,)
                    )

    def get_verified_user(
        self,
        discord_id: str | None,
        *,
        verify_ttl_days: int = 14,
        now_ts: float | None = None,
        read_only: bool = False,
    ) -> dict[str, Any] | None:
        uid = (discord_id or "").strip()
        if not uid:
            return None
        now = time.time() if now_ts is None else now_ts
        cutoff = now - verify_ttl_days * 86400.0
        reader = (
            self.portal_reader("verified_users")
            if read_only
            else self.connect(create=False)
        )
        with reader as conn:
            if conn is None:
                return None
            row = conn.execute(
                "SELECT * FROM verified_users WHERE discord_id=? AND verified_at > ?",
                (uid, cutoff),
            ).fetchone()
            if row is None:
                return None
            return {
                "discord_id": str(row["discord_id"]),
                "username": str(row["username"] or ""),
                "display_name": str(row["display_name"] or row["username"] or ""),
                "roles": _json_list(row["roles_json"]),
                "verified_at": float(row["verified_at"]),
                "updated_at": float(row["updated_at"]),
            }


distribution_store = DistributionStore()


def reset_distribution_cache() -> None:
    distribution_store.reset_cache()
