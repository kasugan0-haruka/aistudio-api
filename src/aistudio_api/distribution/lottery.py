"""Custom multi-pool scheduled & instant lottery engine (ZERO automatic default or 16:00 pools!)."""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import sqlite3
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from aistudio_api.infrastructure.utils.logger import get_logger

from .enforcer import allows_any_ge_model
from .evidence import query
from .store import (
    _ensure_user_personal_token_in_tx,
    _json_int_dict,
    _json_list,
    distribution_store,
    is_player_ip,
    normalize_client_ip,
    normalize_quota_map,
    normalize_str_list,
    record_user_device_in_tx,
    record_user_ip_in_tx,
    reward_models,
)

logger = get_logger("distribution.lottery")

BJT = ZoneInfo("Asia/Shanghai")
DEFAULT_VERIFY_TTL_DAYS = 14
DEFAULT_HISTORY_HIDE_HOURS = 12.0
_LOTTERY_SETTINGS_KEY = "lottery_display"


def _read_lottery_settings_from_conn(conn: sqlite3.Connection | None) -> dict[str, Any]:
    default = {"history_hide_after_hours": DEFAULT_HISTORY_HIDE_HOURS}
    if conn is None:
        return default
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_settings'"
    ).fetchone()
    if not has_table:
        return default
    row = conn.execute(
        "SELECT value FROM admin_settings WHERE name=?", (_LOTTERY_SETTINGS_KEY,)
    ).fetchone()
    if not row:
        return default
    try:
        parsed = json.loads(row[0])
    except (TypeError, ValueError):
        return default
    if not isinstance(parsed, dict):
        return default
    raw_hours = parsed.get("history_hide_after_hours", DEFAULT_HISTORY_HIDE_HOURS)
    if isinstance(raw_hours, bool):
        return default
    try:
        hours = float(raw_hours)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(hours) or hours < 0 or hours > 87600:
        return default
    return {"history_hide_after_hours": hours}


def get_lottery_settings(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Read lottery public display settings (defaults to hiding drawn pools after 12h)."""
    if conn is not None:
        return _read_lottery_settings_from_conn(conn)
    with distribution_store.connect(create=False) as db_conn:
        return _read_lottery_settings_from_conn(db_conn)


def update_lottery_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist lottery public display settings in `admin_settings`."""
    if not isinstance(payload, dict) or "history_hide_after_hours" not in payload:
        raise ValueError("缺少 history_hide_after_hours 参数")
    raw_hours = payload.get("history_hide_after_hours")
    if isinstance(raw_hours, bool) or raw_hours is None:
        raise ValueError("history_hide_after_hours 必须是 0 到 87600 之间的数字")
    try:
        hours = float(raw_hours)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "history_hide_after_hours 必须是 0 到 87600 之间的数字"
        ) from exc
    if not math.isfinite(hours) or hours < 0.0 or hours > 87600.0:
        raise ValueError("history_hide_after_hours 必须在 0 到 87600 小时之间")
    value = {"history_hide_after_hours": round(hours, 4)}
    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO admin_settings VALUES(?,?)",
                (_LOTTERY_SETTINGS_KEY, json.dumps(value)),
            )
    return value


def parse_timestamp(raw: object, *, field_name: str = "timestamp") -> float:
    """Parse Unix seconds (or ms) or ISO-8601 / Beijing time string into Unix seconds."""
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{field_name} 不能为空")
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"{field_name} 必须是有效正数时间戳")
        # Auto-convert millisecond timestamps (> year 5138 in seconds)
        return val / 1000.0 if val > 1e11 else val
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{field_name} 不能为空")
        try:
            num = float(text)
            if math.isfinite(num) and num > 0:
                return num / 1000.0 if num > 1e11 else num
        except ValueError:
            pass
        iso = text.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError as exc:
            raise ValueError(
                f"{field_name} 格式无效（支持 Unix 秒或 ISO 时间字符串）: {text}"
            ) from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJT)
        return dt.timestamp()
    raise ValueError(f"{field_name} 类型无效")


def parse_optional_timestamp(
    raw: object, *, field_name: str = "timestamp"
) -> float | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return parse_timestamp(raw, field_name=field_name)


def _row_to_pool(
    row: sqlite3.Row,
    *,
    signup_count: int = 0,
    won_count: int = 0,
    now_ts: float | None = None,
    hide_after_hours: float = DEFAULT_HISTORY_HIDE_HOURS,
) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    winner_count = int(row["winner_count"])
    mode = str(row["mode"] or "scheduled")
    status = str(row["status"] or "open")
    remaining_slots = (
        max(0, winner_count - won_count) if status in ("open", "upcoming") else 0
    )
    draw_at = float(row["draw_at"])
    drawn_at = float(row["drawn_at"]) if row["drawn_at"] is not None else None
    drawn_ref = drawn_at if drawn_at is not None else draw_at
    try:
        col_val = row["public_hidden"]
    except IndexError:
        col_val = None
    raw_hidden = int(col_val) if col_val is not None else None
    if raw_hidden == 1:
        public_visibility = "hidden"
    elif raw_hidden == 0:
        public_visibility = "visible"
    else:
        public_visibility = "auto"

    if status == "cancelled" or raw_hidden == 1:
        public_visible = False
    elif raw_hidden == 0 or status in ("open", "upcoming"):
        public_visible = True
    elif status == "drawn":
        public_visible = bool(
            hide_after_hours > 0 and (now - drawn_ref) < hide_after_hours * 3600.0
        )
    else:
        public_visible = False

    public_auto_hide_at = (
        drawn_ref + hide_after_hours * 3600.0
        if status == "drawn" and raw_hidden is None
        else None
    )
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "description": str(row["description"] or ""),
        "mode": mode,
        "status": status,
        "signup_start_at": float(row["signup_start_at"])
        if row["signup_start_at"] is not None
        else None,
        "draw_at": draw_at,
        "winner_count": winner_count,
        "win_probability": float(row["win_probability"])
        if row["win_probability"] is not None
        else None,
        "allowed_role_ids": _json_list(row["allowed_role_ids_json"]),
        "allowed_models": _json_list(row["allowed_models_json"], ["*"]),
        "reward_total_requests": int(row["reward_total_requests"] or 0),
        "reward_model_quotas": _json_int_dict(row["reward_model_quotas_json"]),
        "reward_quota_day": "reward_quota_day" in set(row.keys())
        and bool(row["reward_quota_day"]),
        "reward_key_ttl_hours": (
            float(row["reward_key_ttl_hours"])
            if row["reward_key_ttl_hours"] is not None
            else 24.0
        ),
        "reward_rpm": int(row["reward_rpm"] or 0),
        "reward_max_concurrency": int(row["reward_max_concurrency"] or 0),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "drawn_at": drawn_at,
        "public_visibility": public_visibility,
        "public_visible": public_visible,
        "public_auto_hide_at": public_auto_hide_at,
        "signup_count": signup_count,
        "won_count": won_count,
        "remaining_slots": remaining_slots,
    }


def _row_to_entry(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "pool_id": str(row["pool_id"]),
        "discord_id": str(row["discord_id"]),
        "username": str(row["username"]),
        "display_name": str(row["display_name"]),
        "joined_at": float(row["joined_at"]),
        "status": str(row["status"]),
        "issued_key": str(row["issued_key"]) if row["issued_key"] else None,
    }


def _pool_entry_counts(
    conn: sqlite3.Connection, pool_ids: list[str]
) -> dict[str, tuple[int, int]]:
    if not pool_ids:
        return {}
    placeholders = ",".join("?" for _ in pool_ids)
    rows = conn.execute(
        f"""
        SELECT pool_id,
               COUNT(*) AS total_cnt,
               SUM(CASE WHEN status='won' THEN 1 ELSE 0 END) AS won_cnt
        FROM lottery_entries
        WHERE pool_id IN ({placeholders})
        GROUP BY pool_id
        """,
        pool_ids,
    ).fetchall()
    return {
        str(r["pool_id"]): (int(r["total_cnt"] or 0), int(r["won_cnt"] or 0))
        for r in rows
    }


def quota_day_end(effective: float) -> float:
    """北京时间 16:00 即 UTC 08:00，边界本身属于新额度日。"""
    return ((effective - 28800) // 86400 + 1) * 86400 + 28800


def _reward_timing(payload, mode, draw, start, now, current=None):
    current = current or {}
    raw = payload.get("reward_key_ttl_hours", current.get("reward_key_ttl_hours"))
    auto = payload.get(
        "reward_quota_day",
        raw is None
        or (
            "reward_key_ttl_hours" not in payload
            and current.get("reward_quota_day", False)
        ),
    )
    if not isinstance(auto, bool):
        raise ValueError("reward_quota_day 必须为布尔值")
    if auto:
        effective = draw if mode == "scheduled" else max(start or now, now)
        return (quota_day_end(effective) - effective) / 3600, True
    try:
        hours = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("reward_key_ttl_hours 必须是非负数") from exc
    if not math.isfinite(hours) or hours < 0:
        raise ValueError("reward_key_ttl_hours 必须是非负数")
    return hours, False


def _validate_reward(total, buckets):
    if (
        type(total) is not int
        or total < 0
        or not isinstance(buckets, dict)
        or any(
            not str(k).strip() or type(v) is not int or v < 0
            for k, v in buckets.items()
        )
        or not (total or any(buckets.values()))
    ):
        raise ValueError("奖励必须包含正整数额度")
    return total, normalize_quota_map(buckets)


def _grant_winner_reward_in_tx(
    conn: sqlite3.Connection,
    *,
    pool: dict[str, Any],
    discord_id: str,
    username: str,
    display_name: str = "",
    roles: list[str] | None = None,
    now: float,
) -> str:
    _validate_reward(pool["reward_total_requests"], pool["reward_model_quotas"])
    personal_tok = _ensure_user_personal_token_in_tx(
        conn,
        discord_id=discord_id,
        username=username,
        display_name=display_name,
        roles=roles,
        now=now,
    )
    personal_key = str(personal_tok["key"])
    ttl_hours = float(pool["reward_key_ttl_hours"])
    if pool.get("reward_quota_day"):
        effective = pool["draw_at"] if pool["mode"] == "scheduled" else now
        expires_at = quota_day_end(effective)
    else:
        expires_at = (now + ttl_hours * 3600.0) if ttl_hours > 0 else None
    grant_id = f"grant_{secrets.token_hex(8)}"
    conn.execute(
        """
        INSERT OR IGNORE INTO token_grants (
            id, discord_id, pool_id, source_id,batch_id,title, allowed_models_json,
            quota_requests, used_requests, model_quotas_json, used_model_quotas_json,
            rpm_limit, max_concurrency, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '{}', ?, ?, ?, ?)
        """,
        (
            grant_id,
            discord_id,
            pool["id"],
            pool["id"],
            "batch_" + pool["id"],
            pool["title"],
            json.dumps(pool["allowed_models"], ensure_ascii=False),
            int(pool["reward_total_requests"]),
            json.dumps(pool["reward_model_quotas"], ensure_ascii=False),
            int(pool["reward_rpm"]),
            int(pool["reward_max_concurrency"]),
            now,
            expires_at,
        ),
    )
    return personal_key


def create_pool(
    payload: dict[str, Any], *, now_ts: float | None = None
) -> dict[str, Any]:
    """Explicitly create a custom lottery pool (never called automatically!)."""
    now = time.time() if now_ts is None else now_ts
    title = str(payload.get("title") or "").strip()
    if not title:
        raise ValueError("奖池标题不能为空")

    description = str(payload.get("description") or "").strip()
    mode = str(payload.get("mode") or "scheduled").strip().lower()
    if mode not in ("scheduled", "instant"):
        raise ValueError("奖池模式必须是 'scheduled' 或 'instant'")

    draw_at = parse_timestamp(payload.get("draw_at"), field_name="draw_at")
    signup_start_at = parse_optional_timestamp(
        payload.get("signup_start_at"), field_name="signup_start_at"
    )
    if signup_start_at is not None and signup_start_at >= draw_at:
        raise ValueError("signup_start_at 必须早于开奖时间 draw_at")

    try:
        winner_count = int(payload.get("winner_count", 1))
    except (TypeError, ValueError) as exc:
        raise ValueError("winner_count 必须是正整数") from exc
    if winner_count < 1:
        raise ValueError("winner_count 必须大于等于 1")

    raw_prob = payload.get("win_probability")
    win_probability: float | None = None
    if raw_prob is not None and str(raw_prob).strip() != "":
        try:
            win_probability = float(raw_prob)
        except (TypeError, ValueError) as exc:
            raise ValueError("win_probability 必须是 0 到 1 之间的数字") from exc
        if not (0.0 < win_probability <= 1.0):
            raise ValueError("win_probability 必须满足 0 < p <= 1")

    ttl_hours, quota_day = _reward_timing(payload, mode, draw_at, signup_start_at, now)
    allowed_role_ids = normalize_str_list(payload.get("allowed_role_ids"))
    allowed_models = normalize_str_list(payload.get("allowed_models", ["*"]))
    reward_total_requests, reward_model_quotas = _validate_reward(
        payload.get("reward_total_requests", 0), payload.get("reward_model_quotas", {})
    )
    allowed_models = reward_models(allowed_models, reward_model_quotas)
    reward_rpm = max(0, int(payload.get("reward_rpm", 2)))
    reward_max_concurrency = max(0, int(payload.get("reward_max_concurrency", 2)))

    initial_status = (
        "upcoming" if signup_start_at is not None and signup_start_at > now else "open"
    )
    pool_id = f"pool_{secrets.token_hex(6)}"

    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        with conn:
            conn.execute(
                """
                INSERT INTO lottery_pools (
                    id, title, description, mode, status, signup_start_at, draw_at,
                    winner_count, win_probability, allowed_role_ids_json, allowed_models_json,
                    reward_total_requests, reward_model_quotas_json, reward_key_ttl_hours, reward_quota_day,
                    reward_rpm, reward_max_concurrency, created_at, updated_at, drawn_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    pool_id,
                    title,
                    description,
                    mode,
                    initial_status,
                    signup_start_at,
                    draw_at,
                    winner_count,
                    win_probability,
                    json.dumps(allowed_role_ids, ensure_ascii=False),
                    json.dumps(allowed_models, ensure_ascii=False),
                    reward_total_requests,
                    json.dumps(reward_model_quotas, ensure_ascii=False),
                    ttl_hours,
                    quota_day,
                    reward_rpm,
                    reward_max_concurrency,
                    now,
                    now,
                ),
            )
        row = conn.execute(
            "SELECT * FROM lottery_pools WHERE id=?", (pool_id,)
        ).fetchone()
        assert row is not None
        return _row_to_pool(row)


def update_pool(
    pool_id: str, payload: dict[str, Any], *, now_ts: float | None = None
) -> dict[str, Any] | None:
    now = time.time() if now_ts is None else now_ts
    pid = (pool_id or "").strip()
    if not pid:
        return None
    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM lottery_pools WHERE id=?", (pid,)
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            counts = _pool_entry_counts(conn, [pid]).get(pid, (0, 0))
            current = _row_to_pool(row, signup_count=counts[0], won_count=counts[1])
            if current["status"] in ("drawn", "cancelled"):
                raise ValueError("已开奖或已取消的奖池不可编辑")

            title = (
                str(payload["title"]).strip()
                if "title" in payload and payload["title"] is not None
                else current["title"]
            )
            if not title:
                raise ValueError("奖池标题不能为空")

            description = (
                str(payload["description"] or "").strip()
                if "description" in payload
                else current["description"]
            )
            mode = (
                str(payload["mode"]).strip().lower()
                if "mode" in payload and payload["mode"] is not None
                else current["mode"]
            )
            if mode not in ("scheduled", "instant"):
                raise ValueError("奖池模式必须是 'scheduled' 或 'instant'")
            if counts[0] > 0 and mode != current["mode"]:
                raise ValueError("已有用户参与的奖池不能切换开奖模式，请新建奖池")

            draw_at = (
                parse_timestamp(payload["draw_at"], field_name="draw_at")
                if "draw_at" in payload and payload["draw_at"] is not None
                else current["draw_at"]
            )
            signup_start_at = (
                parse_optional_timestamp(
                    payload["signup_start_at"], field_name="signup_start_at"
                )
                if "signup_start_at" in payload
                else current["signup_start_at"]
            )
            if signup_start_at is not None and signup_start_at >= draw_at:
                raise ValueError("signup_start_at 必须早于开奖时间 draw_at")

            winner_count = (
                int(payload["winner_count"])
                if "winner_count" in payload and payload["winner_count"] is not None
                else current["winner_count"]
            )
            if winner_count < 1:
                raise ValueError("winner_count 必须大于等于 1")

            if "win_probability" in payload:
                raw_prob = payload["win_probability"]
                if raw_prob is None or str(raw_prob).strip() == "":
                    win_probability = None
                else:
                    win_probability = float(raw_prob)
                    if not (0.0 < win_probability <= 1.0):
                        raise ValueError("win_probability 必须满足 0 < p <= 1")
            else:
                win_probability = current["win_probability"]

            ttl_hours, quota_day = _reward_timing(
                payload, mode, draw_at, signup_start_at, now, current
            )
            allowed_role_ids = (
                normalize_str_list(payload["allowed_role_ids"])
                if "allowed_role_ids" in payload
                else current["allowed_role_ids"]
            )
            allowed_models = (
                normalize_str_list(payload["allowed_models"])
                if "allowed_models" in payload
                else current["allowed_models"]
            )
            reward_total_requests, reward_model_quotas = _validate_reward(
                payload.get("reward_total_requests", current["reward_total_requests"]),
                payload.get("reward_model_quotas", current["reward_model_quotas"]),
            )
            allowed_models = reward_models(allowed_models, reward_model_quotas)
            reward_rpm = (
                max(0, int(payload["reward_rpm"]))
                if "reward_rpm" in payload and payload["reward_rpm"] is not None
                else current["reward_rpm"]
            )
            reward_max_concurrency = (
                max(0, int(payload["reward_max_concurrency"]))
                if "reward_max_concurrency" in payload
                and payload["reward_max_concurrency"] is not None
                else current["reward_max_concurrency"]
            )

            new_status = (
                "upcoming"
                if signup_start_at is not None and signup_start_at > now
                else "open"
            )
            conn.execute(
                """
                UPDATE lottery_pools SET
                    title=?, description=?, mode=?, status=?, signup_start_at=?, draw_at=?,
                    winner_count=?, win_probability=?, allowed_role_ids_json=?, allowed_models_json=?,
                    reward_total_requests=?, reward_model_quotas_json=?, reward_key_ttl_hours=?, reward_quota_day=?,
                    reward_rpm=?, reward_max_concurrency=?, updated_at=?
                WHERE id=?
                """,
                (
                    title,
                    description,
                    mode,
                    new_status,
                    signup_start_at,
                    draw_at,
                    winner_count,
                    win_probability,
                    json.dumps(allowed_role_ids, ensure_ascii=False),
                    json.dumps(allowed_models, ensure_ascii=False),
                    reward_total_requests,
                    json.dumps(reward_model_quotas, ensure_ascii=False),
                    ttl_hours,
                    quota_day,
                    reward_rpm,
                    reward_max_concurrency,
                    now,
                    pid,
                ),
            )
            refreshed = conn.execute(
                "SELECT * FROM lottery_pools WHERE id=?", (pid,)
            ).fetchone()
            assert refreshed is not None
            conn.commit()
            return _row_to_pool(refreshed, signup_count=counts[0], won_count=counts[1])
        except Exception:
            conn.rollback()
            raise


def cancel_pool(pool_id: str, *, now_ts: float | None = None) -> dict[str, Any] | None:
    now = time.time() if now_ts is None else now_ts
    pid = (pool_id or "").strip()
    if not pid:
        return None
    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        row = conn.execute("SELECT * FROM lottery_pools WHERE id=?", (pid,)).fetchone()
        if row is None:
            return None
        if str(row["status"]) == "drawn":
            raise ValueError("已开奖的奖池不可取消")
        with conn:
            conn.execute(
                "UPDATE lottery_pools SET status='cancelled', updated_at=? WHERE id=?",
                (now, pid),
            )
        refreshed = conn.execute(
            "SELECT * FROM lottery_pools WHERE id=?", (pid,)
        ).fetchone()
        assert refreshed is not None
        counts = _pool_entry_counts(conn, [pid]).get(pid, (0, 0))
        return _row_to_pool(refreshed, signup_count=counts[0], won_count=counts[1])


def set_pool_visibility(
    pool_id: str,
    payload: dict[str, Any],
    *,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Control whether a lottery pool (especially drawn history) is visible on `/claim`."""
    now = time.time() if now_ts is None else now_ts
    pid = (pool_id or "").strip()
    if not pid:
        return None
    if not isinstance(payload, dict):
        raise ValueError("请求格式无效")

    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        row = conn.execute("SELECT * FROM lottery_pools WHERE id=?", (pid,)).fetchone()
        if row is None:
            return None
        if str(row["status"]) == "cancelled":
            raise ValueError("已取消的奖池不会在用户前端展示")

        hide_hours = _read_lottery_settings_from_conn(conn)["history_hide_after_hours"]
        vis = payload.get("visibility")
        hidden = payload.get("hidden")
        new_flag: int | None
        if vis is not None:
            vis_str = str(vis).strip().lower()
            if vis_str == "auto":
                new_flag = None
            elif vis_str == "hidden":
                new_flag = 1
            elif vis_str == "visible":
                new_flag = 0
            else:
                raise ValueError("visibility 必须是 'auto'、'hidden' 或 'visible'")
        elif isinstance(hidden, bool):
            if hidden:
                new_flag = 1
            else:
                drawn_ref = (
                    float(row["drawn_at"])
                    if row["drawn_at"] is not None
                    else float(row["draw_at"])
                )
                expired_auto = str(row["status"]) == "drawn" and (
                    hide_hours <= 0 or (now - drawn_ref) >= hide_hours * 3600.0
                )
                new_flag = 0 if expired_auto else None
        else:
            raise ValueError(
                "请提供布尔值 hidden 或 visibility ('auto' / 'hidden' / 'visible')"
            )

        with conn:
            conn.execute(
                "UPDATE lottery_pools SET public_hidden=?, updated_at=? WHERE id=?",
                (new_flag, now, pid),
            )
        refreshed = conn.execute(
            "SELECT * FROM lottery_pools WHERE id=?", (pid,)
        ).fetchone()
        assert refreshed is not None
        counts = _pool_entry_counts(conn, [pid]).get(pid, (0, 0))
        return _row_to_pool(
            refreshed,
            signup_count=counts[0],
            won_count=counts[1],
            now_ts=now,
            hide_after_hours=hide_hours,
        )


def delete_pool(pool_id: str) -> bool:
    pid = (pool_id or "").strip()
    if not pid:
        return False
    with distribution_store.connect(create=False) as conn:
        if conn is None:
            return False
        with conn:
            conn.execute("DELETE FROM lottery_entries WHERE pool_id=?", (pid,))
            cur = conn.execute("DELETE FROM lottery_pools WHERE id=?", (pid,))
            return cur.rowcount > 0


def _admin_entries(
    conn: sqlite3.Connection, pool_ids: list[str], *, winners_only: bool = False
) -> list[dict[str, Any]]:
    # 先按全池报名人数计数，最后再筛选中奖名单。公网响应只使用 _row_to_entry。
    placeholders = ",".join("?" for _ in pool_ids)
    rows = conn.execute(
        f"""SELECT e.*, COALESCE(r.country, '') AS join_country FROM (
                SELECT *, COUNT(*) OVER (PARTITION BY pool_id, join_ip) - 1 AS peers
                FROM lottery_entries WHERE pool_id IN ({placeholders})
            ) e LEFT JOIN user_ip_records r ON r.discord_id=e.discord_id AND r.ip=e.join_ip
            WHERE ? = 0 OR e.status='won' ORDER BY e.joined_at ASC""",
        (*pool_ids, winners_only),
    )
    return [
        {
            **_row_to_entry(row),
            "join_ip": row["join_ip"],
            "join_country": row["join_country"],
            "same_ip_in_pool": row["peers"] if is_player_ip(row["join_ip"]) else 0,
        }
        for row in rows
    ]


def list_pools(
    *,
    include_entries_summary: bool = True,
    tick: bool = True,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """List all admin pools (returns `[]` initially; ZERO auto-created pools!)."""
    now = time.time() if now_ts is None else now_ts
    if tick:
        tick_lottery_scheduler(now_ts=now)
    with distribution_store.connect(create=False) as conn:
        if conn is None:
            return []
        hide_hours = _read_lottery_settings_from_conn(conn)["history_hide_after_hours"]
        rows = conn.execute(
            "SELECT * FROM lottery_pools ORDER BY created_at DESC"
        ).fetchall()
        if not rows:
            return []
        pids = [str(r["id"]) for r in rows]
        counts_map = _pool_entry_counts(conn, pids)
        winners_by_pool: dict[str, list[dict[str, Any]]] = {}
        if include_entries_summary:
            for winner in _admin_entries(conn, pids, winners_only=True):
                winners_by_pool.setdefault(winner["pool_id"], []).append(winner)

        result: list[dict[str, Any]] = []
        for r in rows:
            pid = str(r["id"])
            sc, wc = counts_map.get(pid, (0, 0))
            item = _row_to_pool(
                r,
                signup_count=sc,
                won_count=wc,
                now_ts=now,
                hide_after_hours=hide_hours,
            )
            if include_entries_summary:
                item["winners"] = winners_by_pool.get(pid, [])
            result.append(item)
        return result


def get_pool_detail(
    pool_id: str, *, now_ts: float | None = None
) -> dict[str, Any] | None:
    now = time.time() if now_ts is None else now_ts
    tick_lottery_scheduler(now_ts=now)
    detail = _pool_detail(pool_id, now)
    if detail:
        entries = detail["entries"]
        try:
            query.pool_peers(entries)
        except Exception:
            logger.exception("读取奖池关联失败")
            for entry in entries:
                entry["pool_evidence_peers"] = []
    return detail


def _pool_detail(pool_id: str, now: float) -> dict[str, Any] | None:
    pid = (pool_id or "").strip()
    if not pid:
        return None
    with distribution_store.connect(create=False) as conn:
        if conn is None:
            return None
        hide_hours = _read_lottery_settings_from_conn(conn)["history_hide_after_hours"]
        row = conn.execute("SELECT * FROM lottery_pools WHERE id=?", (pid,)).fetchone()
        if row is None:
            return None
        entries = _admin_entries(conn, [pid])
        winners = [e for e in entries if e["status"] == "won"]
        pool_dict = _row_to_pool(
            row,
            signup_count=len(entries),
            won_count=len(winners),
            now_ts=now,
            hide_after_hours=hide_hours,
        )
        pool_dict["entries"] = entries
        pool_dict["winners"] = winners
        return pool_dict


def list_public_pools(
    *,
    discord_id: str | None = None,
    user_verified: bool = False,
    user_roles: list[str] | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Return publicly visible pools (`open`, `upcoming`, or unhidden `drawn` within hide window) for `/claim/status`."""
    now = time.time() if now_ts is None else now_ts
    with distribution_store.portal_reader("lottery_pools") as conn:
        if conn is None:
            return []
        hide_hours = _read_lottery_settings_from_conn(conn)["history_hide_after_hours"]
        cutoff = now - hide_hours * 3600.0
        cols = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(lottery_pools)").fetchall()
        }
        if "public_hidden" in cols:
            rows = conn.execute(
                """
                SELECT * FROM lottery_pools
                WHERE (status IN ('open', 'upcoming') AND COALESCE(public_hidden, 0) != 1)
                   OR (
                       status = 'drawn'
                       AND (
                           public_hidden = 0
                           OR (public_hidden IS NULL AND ? > 0 AND COALESCE(drawn_at, draw_at) > ?)
                       )
                   )
                ORDER BY
                    CASE status WHEN 'open' THEN 0 WHEN 'upcoming' THEN 1 ELSE 2 END,
                    draw_at ASC
                """,
                (hide_hours, cutoff),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM lottery_pools
                WHERE status IN ('open', 'upcoming')
                   OR (status = 'drawn' AND ? > 0 AND COALESCE(drawn_at, draw_at) > ?)
                ORDER BY
                    CASE status WHEN 'open' THEN 0 WHEN 'upcoming' THEN 1 ELSE 2 END,
                    draw_at ASC
                """,
                (hide_hours, cutoff),
            ).fetchall()
        if not rows:
            return []
        pids = [str(r["id"]) for r in rows]
        counts_map = _pool_entry_counts(conn, pids)
        my_entries: dict[str, dict[str, Any]] = {}
        if discord_id:
            placeholders = ",".join("?" for _ in pids)
            m_rows = conn.execute(
                f"SELECT * FROM lottery_entries WHERE discord_id=? AND pool_id IN ({placeholders})",
                (discord_id, *pids),
            ).fetchall()
            personal_row = conn.execute(
                "SELECT key, enabled, expires_at FROM managed_tokens WHERE discord_id=? AND source='user'",
                (discord_id,),
            ).fetchone()
            personal_active = bool(
                personal_row is not None
                and int(personal_row["enabled"]) == 1
                and (
                    personal_row["expires_at"] is None
                    or float(personal_row["expires_at"]) > now
                )
            )
            g_rows = conn.execute(
                f"SELECT * FROM token_grants WHERE discord_id=? AND pool_id IN ({placeholders})",
                (discord_id, *pids),
            ).fetchall()
            grants_by_pool = {
                str(gr["pool_id"]): distribution_store._row_to_grant(gr)
                for gr in g_rows
                if gr["pool_id"]
            }
            for mr in m_rows:
                pid_str = str(mr["pool_id"])
                ikey = str(mr["issued_key"]) if mr["issued_key"] else None
                status_str = str(mr["status"])
                grant = grants_by_pool.get(pid_str)
                if status_str == "won" and grant is not None:
                    grant_unexpired = (
                        grant["expires_at"] is None or float(grant["expires_at"]) > now
                    )
                    issued_key_active = bool(personal_active and grant_unexpired)
                    grant_exhausted = bool(grant["is_exhausted"])
                else:
                    issued_key_active = False
                    grant_exhausted = False
                my_entries[pid_str] = {
                    "status": status_str,
                    "issued_key": ikey,
                    "issued_key_active": issued_key_active,
                    "grant_exhausted": grant_exhausted,
                    "joined_at": float(mr["joined_at"]),
                }

        role_set = set(user_roles or [])
        out: list[dict[str, Any]] = []
        for r in rows:
            pid = str(r["id"])
            sc, wc = counts_map.get(pid, (0, 0))
            pool_dict = _row_to_pool(
                r,
                signup_count=sc,
                won_count=wc,
                now_ts=now,
                hide_after_hours=hide_hours,
            )
            req_roles = pool_dict["allowed_role_ids"]
            role_ok = (not req_roles) or bool(role_set.intersection(req_roles))
            pool_dict["eligible"] = bool(user_verified and role_ok)
            pool_dict["my_entry"] = my_entries.get(pid)
            out.append(pool_dict)
        return out


def execute_scheduled_draw(
    pool_id: str,
    now_ts: float | None = None,
    *,
    force: bool = False,
) -> dict[str, Any] | None:
    """Atomically draw winners for a scheduled pool (or close an instant pool) and mint keys."""
    now = time.time() if now_ts is None else now_ts
    pid = (pool_id or "").strip()
    if not pid:
        return None

    need_ge_sync = False
    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM lottery_pools WHERE id=?", (pid,)
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            pool = _row_to_pool(row)
            if pool["status"] == "cancelled":
                conn.commit()
                if force:
                    raise ValueError("已取消的奖池无法开奖")
                return pool
            if pool["status"] == "drawn":
                conn.commit()
                return _pool_detail(pid, now)
            if not force and float(pool["draw_at"]) > now:
                conn.commit()
                return _pool_detail(pid, now)

            if pool["mode"] == "instant":
                conn.execute(
                    "UPDATE lottery_pools SET status='drawn', drawn_at=?, updated_at=? WHERE id=?",
                    (now, now, pid),
                )
                conn.commit()
                return _pool_detail(pid, now)

            already_won_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM lottery_entries WHERE pool_id=? AND status='won'",
                    (pid,),
                ).fetchone()[0]
            )
            reg_rows = conn.execute(
                "SELECT * FROM lottery_entries WHERE pool_id=? AND status='registered' ORDER BY joined_at ASC",
                (pid,),
            ).fetchall()
            entries = [_row_to_entry(er) for er in reg_rows]
            remaining_winners = max(0, int(pool["winner_count"]) - already_won_count)
            k = min(remaining_winners, len(entries))
            winners = secrets.SystemRandom().sample(entries, k) if k > 0 else []
            winner_ids = {w["discord_id"] for w in winners}

            for winner in winners:
                personal_key = _grant_winner_reward_in_tx(
                    conn,
                    pool=pool,
                    discord_id=winner["discord_id"],
                    username=winner["username"],
                    display_name=winner["display_name"],
                    now=now,
                )
                conn.execute(
                    "UPDATE lottery_entries SET status='won', issued_key=? WHERE pool_id=? AND discord_id=?",
                    (personal_key, pid, winner["discord_id"]),
                )

            for entry in entries:
                if entry["discord_id"] not in winner_ids:
                    conn.execute(
                        "UPDATE lottery_entries SET status='lost' WHERE pool_id=? AND discord_id=?",
                        (pid, entry["discord_id"]),
                    )

            conn.execute(
                "UPDATE lottery_pools SET status='drawn', drawn_at=?, updated_at=? WHERE id=?",
                (now, now, pid),
            )
            conn.commit()
            need_ge_sync = bool(winners) and allows_any_ge_model(pool["allowed_models"])
            logger.info(
                "定时奖池开奖完成: pool_id=%s, title=%s, 报名=%d, 中签=%d",
                pid,
                pool["title"],
                len(entries),
                len(winners),
            )
        except Exception:
            conn.rollback()
            raise

    if need_ge_sync:
        from . import ge_channel

        ge_channel.sync_keys_to_ge()
    return _pool_detail(pid, now)


def draw_pool_now(
    pool_id: str, *, now_ts: float | None = None
) -> dict[str, Any] | None:
    """Admin manual immediate draw action."""
    return execute_scheduled_draw(pool_id, now_ts=now_ts, force=True)


def join_pool(
    pool_id: str,
    discord_id: str,
    *,
    verify_ttl_days: int = DEFAULT_VERIFY_TTL_DAYS,
    now_ts: float | None = None,
    client_ip: str | None = None,
    country: str = "",
    user_agent: str = "",
    device_id: str = "",
) -> dict[str, Any]:
    """Player signup for a `scheduled` pool or single-shot draw for an `instant` pool."""
    now = time.time() if now_ts is None else now_ts
    pid = (pool_id or "").strip()
    uid = (discord_id or "").strip()
    if not uid:
        raise HTTPException(status_code=401, detail="请先通过 Discord 验证")

    user = distribution_store.get_verified_user(
        uid, verify_ttl_days=verify_ttl_days, now_ts=now
    )
    if user is None:
        raise HTTPException(
            status_code=401, detail="Discord 验证已过期或未认证，请重新登录验证"
        )

    tick_lottery_scheduler(now_ts=now)

    need_ge_sync = False
    result_entry: dict[str, Any]

    with distribution_store.connect(create=True) as conn:
        assert conn is not None
        conn.execute("BEGIN IMMEDIATE")
        try:
            p_row = conn.execute(
                "SELECT * FROM lottery_pools WHERE id=?", (pid,)
            ).fetchone()
            if p_row is None:
                conn.commit()
                raise HTTPException(status_code=404, detail="奖池不存在")

            pool = _row_to_pool(p_row)
            req_roles = pool["allowed_role_ids"]
            if req_roles and not set(user["roles"]).intersection(req_roles):
                conn.commit()
                raise HTTPException(
                    status_code=403,
                    detail="当前账号未拥有参与该奖池所需的 Discord 身份组",
                )

            if (
                pool["status"] != "open"
                or now >= float(pool["draw_at"])
                or (
                    pool["signup_start_at"] is not None
                    and now < float(pool["signup_start_at"])
                )
            ):
                conn.commit()
                raise HTTPException(
                    status_code=409,
                    detail="该奖池当前未处于开放报名时段",
                )

            existing = conn.execute(
                "SELECT * FROM lottery_entries WHERE pool_id=? AND discord_id=?",
                (pid, uid),
            ).fetchone()

            if existing is not None:
                # 已报名时仍可能来自新浏览器，原报名 IP 和报名次数保持不变。
                if device_id:
                    record_user_device_in_tx(
                        conn,
                        uid,
                        device_id,
                        normalize_client_ip(client_ip),
                        country,
                        user_agent,
                        "lottery_join",
                        now,
                    )
                conn.commit()
                return _row_to_entry(existing)

            if pool["mode"] == "scheduled":
                ip = record_user_ip_in_tx(
                    conn,
                    uid,
                    client_ip,
                    "lottery_join",
                    now,
                    country=country,
                    user_agent=user_agent,
                    device_id=device_id,
                )
                conn.execute(
                    """
                    INSERT INTO lottery_entries (
                        pool_id, discord_id, username, display_name, joined_at, status, issued_key, join_ip
                    ) VALUES (?, ?, ?, ?, ?, 'registered', NULL, ?)
                    """,
                    (pid, uid, user["username"], user["display_name"], now, ip),
                )
                created_row = conn.execute(
                    "SELECT * FROM lottery_entries WHERE pool_id=? AND discord_id=?",
                    (pid, uid),
                ).fetchone()
                assert created_row is not None
                result_entry = _row_to_entry(created_row)
                conn.commit()
                return result_entry

            # Instant draw mode: single attempt per (pool_id, discord_id)
            won_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM lottery_entries WHERE pool_id=? AND status='won'",
                    (pid,),
                ).fetchone()[0]
            )
            if won_cnt >= int(pool["winner_count"]):
                conn.execute(
                    "UPDATE lottery_pools SET status='drawn', drawn_at=?, updated_at=? WHERE id=?",
                    (now, now, pid),
                )
                conn.commit()
                raise HTTPException(status_code=409, detail="该奖池名额已全部抽完")

            prob = (
                float(pool["win_probability"])
                if pool["win_probability"] is not None
                else 1.0
            )
            won = secrets.SystemRandom().random() < prob
            issued_key: str | None = None
            if won:
                issued_key = _grant_winner_reward_in_tx(
                    conn,
                    pool=pool,
                    discord_id=uid,
                    username=user["username"],
                    display_name=user["display_name"],
                    roles=user["roles"],
                    now=now,
                )
                if won_cnt + 1 >= int(pool["winner_count"]):
                    conn.execute(
                        "UPDATE lottery_pools SET status='drawn', drawn_at=?, updated_at=? WHERE id=?",
                        (now, now, pid),
                    )
                need_ge_sync = allows_any_ge_model(pool["allowed_models"])

            ip = record_user_ip_in_tx(
                conn,
                uid,
                client_ip,
                "lottery_join",
                now,
                country=country,
                user_agent=user_agent,
                device_id=device_id,
            )
            conn.execute(
                """
                INSERT INTO lottery_entries (
                    pool_id, discord_id, username, display_name, joined_at, status, issued_key, join_ip
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    uid,
                    user["username"],
                    user["display_name"],
                    now,
                    "won" if won else "lost",
                    issued_key,
                    ip,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM lottery_entries WHERE pool_id=? AND discord_id=?",
                (pid, uid),
            ).fetchone()
            assert created_row is not None
            result_entry = _row_to_entry(created_row)
            conn.commit()
        except HTTPException:
            raise
        except Exception:
            conn.rollback()
            raise

    if need_ge_sync:
        from . import ge_channel

        ge_channel.sync_keys_to_ge()
    return result_entry


def tick_lottery_scheduler(now_ts: float | None = None) -> list[str]:
    """Check due transitions & draws without ever creating any automatic pool."""
    if not distribution_store.exists_on_disk():
        return []
    now = time.time() if now_ts is None else now_ts
    due_pool_ids: list[str] = []

    with distribution_store.connect(create=False) as conn:
        if conn is None:
            return []
        with conn:
            conn.execute(
                """
                UPDATE lottery_pools
                SET status='open', updated_at=?
                WHERE status='upcoming'
                  AND signup_start_at IS NOT NULL
                  AND signup_start_at <= ?
                  AND draw_at > ?
                """,
                (now, now, now),
            )
        due_rows = conn.execute(
            """
            SELECT id FROM lottery_pools
            WHERE status IN ('open', 'upcoming') AND draw_at <= ?
            ORDER BY draw_at ASC
            """,
            (now,),
        ).fetchall()
        due_pool_ids = [str(r["id"]) for r in due_rows]

    drawn: list[str] = []
    for pid in due_pool_ids:
        try:
            execute_scheduled_draw(pid, now_ts=now)
            drawn.append(pid)
        except Exception as exc:
            logger.error("自动开奖执行失败: pool_id=%s, err=%s", pid, exc)
    return drawn


async def lottery_scheduler_loop(interval: float = 1.0) -> None:
    """Background 1.0s loop executing admin-scheduled pool draws (0 auto-created pools!)."""
    while True:
        try:
            await asyncio.sleep(interval)
            if distribution_store.exists_on_disk():
                await asyncio.to_thread(tick_lottery_scheduler)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("定时抽奖轮询异常: %s", exc)
