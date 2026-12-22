"""Expiring shared credits. Always acquire the admission lock before the store lock."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from typing import Annotated

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, Field

from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

from . import enforcer, ge_channel, issuance, lottery
from .store import distribution_store as db


def _model(raw: str) -> str:
    name = enforcer.base_model_id(raw)
    if not re.fullmatch(r"(?:ge/)?[a-z0-9][a-z0-9._-]{0,126}", name):
        raise ValueError("请选择单个基础模型")
    return name


Model = Annotated[str, AfterValidator(_model)]


class Limits(BaseModel):
    rpm_limit: issuance.Amount = 0
    max_concurrency: issuance.Amount = 0


class Settings(Limits):
    enabled: bool = True
    model_limits: dict[Model, Limits] = Field(default_factory=dict)


class Credit(BaseModel):
    model: Model
    amount: issuance.Count
    expires_at: issuance.OptionalTimestamp = Field(
        default_factory=lambda: lottery.quota_day_end(time.time())
    )


class Donation(BaseModel):
    model: Model
    amount: issuance.Count
    note: str = ""


class Clear(BaseModel):
    model: Model


def _settings(conn):
    return (
        issuance.setting(conn, "public_pool", Settings().model_dump())
        if conn
        else Settings().model_dump()
    )


def configure(req: Settings):
    with enforcer._ENFORCER_LOCK:
        with db.connect() as conn:
            changed = _settings(conn)["enabled"] != req.enabled
        issuance.save_setting("public_pool", req.model_dump())
    if changed:
        ge_channel.sync_keys_to_ge()


def add(req: Credit):
    with enforcer._ENFORCER_LOCK, db.connect() as conn, conn:
        now = time.time()
        if req.expires_at is not None and req.expires_at <= now:
            raise HTTPException(400, "到期时间必须晚于当前时间")
        conn.execute(
            "INSERT INTO public_batches(model,amount,created_at,expires_at) VALUES(?,?,?,?)",
            (req.model, req.amount, now, req.expires_at),
        )
    if req.model.startswith("ge/"):
        ge_channel.sync_keys_to_ge()


def clear(model: str):
    with enforcer._ENFORCER_LOCK, db.connect() as conn, conn:
        now = time.time()
        conn.execute(
            """UPDATE public_batches SET revoked_at=? WHERE model=? AND revoked_at IS NULL
            AND used<amount AND (expires_at IS NULL OR expires_at>?)""",
            (now, model, now),
        )
    if model.startswith("ge/"):
        ge_channel.sync_keys_to_ge()


def hide_note(identifier: int):
    with db.connect() as conn, conn:
        if not conn.execute(
            "UPDATE public_donations SET note='' WHERE id=?", (identifier,)
        ).rowcount:
            raise HTTPException(404, "未找到捐赠记录")


def _batches(conn, now, model=None):
    sql = """SELECT id,model,amount,used,expires_at FROM public_batches
             WHERE revoked_at IS NULL AND amount>used AND (expires_at IS NULL OR expires_at>?)"""
    args = (now,)
    if model:
        sql += " AND model=? ORDER BY expires_at IS NULL,expires_at,id"
        args = (now, model)
    return conn.execute(sql, args)


def _left(row):
    return row["amount"] - row["used"] - enforcer._public_by_batch.get(row["id"], 0)


def remaining(model: str) -> int:
    with enforcer._ENFORCER_LOCK, db.portal_reader("public_batches") as conn:
        if not conn or not _settings(conn)["enabled"]:
            return 0
        return sum(_left(row) for row in _batches(conn, time.time(), model))


def _verified(conn, policy, now):
    return (
        policy.source == "user"
        and policy.account_uid
        and conn
        and conn.execute(
            "SELECT 1 FROM verified_users WHERE discord_id=? AND verified_at>?",
            (policy.account_uid, now - lottery.DEFAULT_VERIFY_TTL_DAYS * 86400),
        ).fetchone()
    )


def available_models(policy):
    now = time.time()
    with enforcer._ENFORCER_LOCK, db.portal_reader("public_batches") as conn:
        if not _verified(conn, policy, now) or not _settings(conn)["enabled"]:
            return set()
        return {r["model"] for r in _batches(conn, now) if _left(r) > 0}


def select_batch(policy, model, now):
    """Caller holds _ENFORCER_LOCK until admission has reserved this batch."""
    with db.portal_reader("public_batches") as conn:
        if _verified(conn, policy, now):
            settings = _settings(conn)
            if settings["enabled"]:
                for row in _batches(conn, now, model):
                    if _left(row) > 0:
                        return row["id"], settings
    return None, {}


def ge_users(now):
    with db.portal_reader("public_batches") as conn:
        if (
            not conn
            or not _settings(conn)["enabled"]
            or not conn.execute(
                """SELECT 1 FROM public_batches WHERE model LIKE 'ge/%' AND amount>used
               AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?) LIMIT 1""",
                (now,),
            ).fetchone()
        ):
            return set()
        return {
            row[0]
            for row in conn.execute(
                "SELECT discord_id FROM verified_users WHERE verified_at>?",
                (now - lottery.DEFAULT_VERIFY_TTL_DAYS * 86400,),
            )
        }


def obligations(now):
    with db.connect() as conn:
        active = _balances(conn, now).values()
    for row in active:
        if row["total"] == row["used"]:
            continue
        yield (
            "public_pool_unspent",
            {
                "allowed_models": [row["model"]],
                "quota_requests": row["total"] - row["used"],
                "model_quotas": {},
            },
            1,
        )


def _sources(conn, uid, now):
    row = conn.execute(
        """SELECT t.*,g.allowed_models_json AS inherited FROM managed_tokens t
           JOIN verified_users v ON v.discord_id=t.discord_id
           JOIN identity_groups g ON g.id=t.group_id
           WHERE t.discord_id=? AND t.source='user' AND v.verified_at>?
           AND t.enabled=1 AND g.enabled=1 AND t.unlimited_quota=0
           AND (t.expires_at IS NULL OR t.expires_at>?)""",
        (uid, now - lottery.DEFAULT_VERIFY_TTL_DAYS * 86400, now),
    ).fetchone()
    if not row:
        return []
    base = db._row_to_managed_token(row, now_ts=now)
    base["allowed_models"] = base["allowed_models"] or json.loads(row["inherited"])
    rows = [*db._list_active_grants_in_conn(conn, uid, now), base]
    return sorted(rows, key=lambda r: r["expires_at"] or float("inf"))


def _candidates(rows, models):
    from .capacity import MODELS

    names = (
        set(MODELS)
        | set(models)
        | model_discovery.cached_model_ids()
        | ge_channel.cached_model_ids()
    )
    for row in rows:
        names.update([*row["allowed_models"], *row["model_quotas"]])
    result = set()
    for raw in names:
        try:
            result.add(_model(raw))
        except ValueError:
            continue  # Wildcards authorize concrete models only.
    return sorted(result)


def _funding(rows, model):
    for row in rows:
        left, bucket = enforcer.finite_available(row, model, grant="id" in row)
        if left:
            yield row, bucket, left


def donate(uid: str, req: Donation):
    note = "".join(
        ch
        for ch in req.note
        if unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
    ).strip()
    if len(note) > 20:
        raise HTTPException(400, "留言最多 20 字")
    with enforcer._ENFORCER_LOCK, db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        if not _settings(conn)["enabled"]:
            raise HTTPException(400, "公共池已暂停")
        rows = _sources(conn, uid, now)
        if not rows:
            raise HTTPException(
                403, "需通过 Discord 验证，并使用启用中的有限额度专属密钥"
            )
        funding = list(_funding(rows, req.model))
        if sum(n for _, _, n in funding) < req.amount:
            raise HTTPException(400, "可捐额度不足，请刷新后重试")
        if req.model not in _candidates(rows, _balances(conn, now)):
            raise HTTPException(400, "请选择可捐赠的基础模型")
        conn.execute(
            "UPDATE public_donations SET note='' WHERE note<>'' AND note_expires_at<=?",
            (now,),
        )
        identifier = conn.execute(
            """INSERT INTO public_donations(discord_id,model,amount,created_at,note,note_expires_at)
               VALUES(?,?,?,?,?,?)""",
            (uid, req.model, req.amount, now, note, now + 86400),
        ).lastrowid
        left = req.amount
        for row, bucket, count in funding:
            n = min(left, count)
            used = row["used_model_quotas"]
            if bucket:
                used[bucket] = used.get(bucket, 0) + n
            if "id" in row:
                conn.execute(
                    "UPDATE token_grants SET used_requests=used_requests+?,used_model_quotas_json=? WHERE id=?",
                    (n, json.dumps(used), row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE managed_tokens SET used_requests=used_requests+?,used_model_quotas_json=? WHERE key=?",
                    (n, json.dumps(used), row["key"]),
                )
            conn.execute(
                """INSERT INTO public_batches(model,amount,created_at,expires_at,donation_id,grant_id)
                   VALUES(?,?,?,?,?,?)""",
                (
                    req.model,
                    n,
                    now,
                    row["expires_at"] or lottery.quota_day_end(now),
                    identifier,
                    row.get("id"),
                ),
            )
            left -= n
            if not left:
                break
    if req.model.startswith("ge/"):
        ge_channel.sync_keys_to_ge()


def _balances(conn, now):
    return {
        r["model"]: dict(r)
        for r in conn.execute(
            """SELECT model,SUM(amount) AS total,SUM(used) AS used FROM public_batches
           WHERE revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?) GROUP BY model""",
            (now,),
        )
    }


def snapshot(uid=None, *, admin=False, now_ts=None):
    now = time.time() if now_ts is None else now_ts
    reader = db.connect() if admin else db.portal_reader("public_batches")
    with enforcer._ENFORCER_LOCK, reader as conn:
        settings = _settings(conn)
        result = {
            "enabled": settings["enabled"],
            "models": [],
            "donations": [],
            "donatable": [],
        }
        if not conn:
            return result
        if admin:
            result.update(settings, inflight=enforcer._public_inflight.get("*", 0))
        balances = _balances(conn, now)
        reserved = {}
        if enforcer._public_by_batch:
            for batch in _batches(conn, now):
                model = batch["model"]
                reserved[model] = reserved.get(
                    model, 0
                ) + enforcer._public_by_batch.get(batch["id"], 0)
        for model in sorted(
            balances.keys()
            | settings["model_limits"].keys()
            | {k for k, n in enforcer._public_inflight.items() if k != "*" and n}
        ):
            row = balances.get(model, {"model": model, "total": 0, "used": 0})
            row["inflight"] = enforcer._public_inflight.get(model, 0)
            row["remaining"] = max(
                0, row["total"] - row["used"] - reserved.get(model, 0)
            )
            if admin or row["remaining"] or model in settings["model_limits"]:
                result["models"].append(row)
        since = lottery.quota_day_end(now) - 86400
        sql = """SELECT d.id,d.model,d.amount,d.created_at,d.note,
                 COALESCE(NULLIF(u.display_name,''),NULLIF(u.username,''),'匿名玩家') AS donor
                 FROM public_donations d LEFT JOIN verified_users u ON u.discord_id=d.discord_id
                 WHERE d.created_at>=? AND d.note_expires_at>?"""
        # 允许管理员跨过 16:00 后继续清除仍在展示的留言。
        sql += " AND (d.note<>'' OR (? AND d.created_at>=?)) ORDER BY d.created_at DESC"
        result["donations"] = [
            dict(row, previous_day=row["created_at"] < since) if admin else dict(row)
            for row in conn.execute(sql, (now - 86400, now, admin, since))
        ]
        if uid and settings["enabled"] and (rows := _sources(conn, uid, now)):
            for model in _candidates(rows, balances):
                if available := sum(n for _, _, n in _funding(rows, model)):
                    result["donatable"].append({"model": model, "max": available})
        return result
