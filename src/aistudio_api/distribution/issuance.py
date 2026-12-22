"""Finite rewards, transactionally idempotent issuance, redemption and revocation."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import string
import time
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from . import call_journal as journal, enforcer, ge_channel, lottery
from .store import (
    _ensure_user_personal_token_in_tx,
    distribution_store as db,
    record_user_ip_in_tx,
    reward_models,
)

Amount = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
Count = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
OptionalTimestamp = Annotated[
    float | None, BeforeValidator(lambda v: lottery.parse_optional_timestamp(v))
]
OptionalTtlHours = Annotated[
    Annotated[float, Field(ge=0, le=876000)] | None,
    BeforeValidator(lambda v: None if isinstance(v, str) and not v.strip() else v),
]


class Reward(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, str_strip_whitespace=True)
    allowed_models: list[str] = Field(default_factory=lambda: ["*"])
    quota_requests: Amount = 0
    model_quotas: dict[str, Amount] = Field(default_factory=dict)
    expires_at: OptionalTimestamp = None

    @model_validator(mode="after")
    def finite(self):
        if not self.quota_requests and not any(self.model_quotas.values()):
            raise ValueError("活动包必须至少有一项正整数额度")
        if not all(self.model_quotas):
            raise ValueError("模型名不能为空")
        self.allowed_models = reward_models(self.allowed_models, self.model_quotas)
        return self


class Direct(Reward):
    source_type: Literal["direct", "game", "compensation"] = "direct"
    title: str = "定向赠额"
    target_mode: Literal["players", "group", "fault_window"] = "players"
    player_identifiers: list[str] = Field(default_factory=list)
    group_id: str | None = None
    fault_window_start: OptionalTimestamp = None
    fault_window_end: OptionalTimestamp = None
    ttl_hours: OptionalTtlHours = 24
    rpm_limit: Amount = 0
    max_concurrency: Amount = 0
    idempotency_key: str | None = None


class Campaign(Reward):
    title: str = "口令福利"
    code: str | None = None
    max_claims: Count
    reward_quota_day: bool = False
    reward_ttl_hours: float = Field(24, ge=0, le=876000)


class CampaignChange(BaseModel):
    enabled: bool | None = None
    max_claims: Count | None = None


class GameBudget(BaseModel):
    enabled: bool = False
    daily_model_caps: dict[str, Amount] = Field(default_factory=dict)


class Budgets(BaseModel):
    game: GameBudget = Field(default_factory=GameBudget)


def setting(conn, key, default):
    row = conn.execute(
        "SELECT value FROM admin_settings WHERE name=?", (key,)
    ).fetchone()
    return json.loads(row[0]) if row else default


def save_setting(key, value):
    with db.connect() as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO admin_settings VALUES(?,?)",
            (key, json.dumps(value)),
        )
    return value


def remaining(r):
    if r.get("revoked_at") is not None:
        return 0
    used = r.get("used_requests", 0)
    if r["quota_requests"]:
        return max(0, r["quota_requests"] - used)
    return sum(
        max(0, n - r.get("used_model_quotas", {}).get(k, 0))
        for k, n in r["model_quotas"].items()
    )


def exposure(r, model):
    """Maximum spend on a single base model under both the total and bucket caps."""
    patterns = r.get("allowed_models") or ["*"]
    if model == "ge/*":
        names = [
            s
            for s in [*patterns, *r["model_quotas"]]
            if s.startswith("ge/") and s != "ge/*"
        ]
        if names:
            amounts = sum(exposure(r, m) for m in set(names))
            if not enforcer.matches_model_patterns(patterns, "ge/__other__"):
                return min(remaining(r), amounts)
            return min(remaining(r), amounts + exposure(r, "ge/__other__"))
    if not enforcer.matches_model_patterns(patterns, model):
        return 0
    bucket = enforcer.select_model_quota_bucket(r["model_quotas"], model)
    if bucket:
        value = max(0, bucket[1] - r.get("used_model_quotas", {}).get(bucket[0], 0))
        return min(remaining(r), value)
    return remaining(r) if r["quota_requests"] else 0


def _grant(conn, uid, reward, source, source_id, batch, now, expires):
    gid = "grant_" + secrets.token_hex(10)
    conn.execute(
        """INSERT INTO token_grants (id,discord_id,title,allowed_models_json,
        quota_requests,model_quotas_json,rpm_limit,max_concurrency,created_at,expires_at,
        source_type,source_id,batch_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            gid,
            uid,
            reward["title"],
            json.dumps(reward["allowed_models"]),
            reward["quota_requests"],
            json.dumps(reward["model_quotas"]),
            reward.get("rpm_limit", 0),
            reward.get("max_concurrency", 0),
            now,
            expires,
            source,
            source_id,
            batch,
        ),
    )
    return gid


def _targets(conn, req, now):
    groups = {
        r["id"] for r in conn.execute("SELECT id FROM identity_groups WHERE enabled=1")
    }
    players = [
        t
        for t in db.list_unified_tokens()
        if t["enabled"]
        and t["group_id"] in groups
        and (t["expires_at"] is None or t["expires_at"] > now)
    ]
    if req.target_mode == "group":
        return {p["player_id"] for p in players if p["group_id"] == req.group_id}
    if req.target_mode == "fault_window":
        start, end = req.fault_window_start, req.fault_window_end
        if start is None or end is None or end < start:
            raise HTTPException(400, "缺少有效故障时间窗")
        affected = {
            e["discord_id"]
            for e in journal.events(start, end)
            if e["status"] == "error"
            and e["settlement_status"] == "free_fault"
            and (
                e["http_status"] in (408, 429)
                or 500 <= e["http_status"] < 600
                or "timeout" in str(e["error_message"]).lower()
                or "超时" in str(e["error_message"])
            )
        }
        return affected & {p["player_id"] for p in players}
    ids = set()
    for name in req.player_identifiers:
        matches = [p for p in players if name in (p["player_id"], p["key"])] or [
            p
            for p in players
            if p["discord_username"]
            and p["discord_username"].casefold() == name.casefold()
        ]
        if len(matches) != 1:
            raise HTTPException(400, "存在未找到、停用或重名的玩家")
        ids.add(matches[0]["player_id"])
    return ids


def _charge_game(conn, req, n, now):
    cfg = setting(conn, "method_budgets", Budgets().model_dump())["game"]
    if not cfg["enabled"]:
        raise HTTPException(403, "小游戏发放未开启")
    start = journal.window_start("quota_day", now)
    models = req.allowed_models if req.quota_requests else list(req.model_quotas)
    charges = {}
    if req.quota_requests and any(
        journal.base_model(p) != p or (any(c in p for c in "*?[") and p != "ge/*")
        for p in req.model_quotas
    ):
        raise HTTPException(400, "小游戏总额包的分桶需使用基础模型")
    for model in set(models):
        if model != "ge/*" and any(c in model for c in "*?["):
            raise HTTPException(400, "小游戏预算需指定具体模型或 ge/*")
        key = (
            "ge/*"
            if model.lower().startswith("ge/")
            else journal.base_model(model).lower()
        )
        charge = exposure(req.model_dump(), model) * n
        charges[key] = charges.get(key, 0) + charge
    if not sum(charges.values()):
        raise HTTPException(400, "无匹配的模型额度")
    for model, amount in charges.items():
        row = conn.execute(
            """INSERT INTO game_usage VALUES(?,?,?) ON CONFLICT(window_start,model)
            DO UPDATE SET issued=issued+excluded.issued RETURNING issued""",
            (start, model, amount),
        ).fetchone()
        if row[0] > cfg["daily_model_caps"].get(model, 0):
            raise HTTPException(409, "超出小游戏今日模型预算")


def direct(req: Direct):
    now = time.time()
    key = req.idempotency_key
    if req.source_type == "game" and not key:
        raise HTTPException(400, "小游戏发放需要幂等键")
    data = req.model_dump()
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    db.provision_personal_tokens_for_verified_users()
    with db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if key:
            row = conn.execute(
                "SELECT * FROM issuance_requests WHERE idempotency_key=?", (key,)
            ).fetchone()
            if row:
                if row["fingerprint"] != digest:
                    raise HTTPException(409, "幂等键已用于其他发放")
                return json.loads(row["result"])
        if req.expires_at is None and req.ttl_hours is None:
            raise HTTPException(400, "请指定有效时长或截止时间")
        expires = (
            req.expires_at
            if req.expires_at is not None
            else now + 3600 * req.ttl_hours
            if req.ttl_hours
            else None
        )
        if expires is not None and expires <= now:
            raise HTTPException(400, "到期时间必须晚于当前时间")
        ids = _targets(conn, req, now)
        if not ids:
            raise HTTPException(400, "未匹配到启用的玩家")
        n = len(ids)
        if req.source_type == "game":
            _charge_game(conn, req, n, now)
        batch = "batch_" + secrets.token_hex(10)
        for uid in ids:
            _grant(conn, uid, data, req.source_type, None, batch, now, expires)
        result = {
            "ok": True,
            "batch_id": batch,
            "recipient_count": n,
            "total_quota_issued": remaining(data) * n,
            "grants_created": n,
        }
        if key:
            conn.execute(
                "INSERT INTO issuance_requests VALUES(?,?,?)",
                (key, digest, json.dumps(result)),
            )
    ge_channel.sync_keys_to_ge()
    return result


def batches(limit):
    now = time.time()
    items = {}
    with db.connect() as conn:
        # 公共池共用一个来源标记，不能把所有人的历次申领展示为可整批撤回的单次发放。
        rows = conn.execute(
            """SELECT * FROM token_grants WHERE batch_id IN
            (SELECT batch_id FROM token_grants WHERE source_type<>'public_pool'
             GROUP BY batch_id ORDER BY MAX(created_at) DESC LIMIT ?)
            ORDER BY created_at DESC""",
            (limit,),
        )
        for row in rows:
            g = db._row_to_grant(row)
            amount = g["used_requests"] + remaining(g) + g["revoked_requests"]
            item = items.setdefault(
                g["batch_id"],
                dict(
                    **{
                        k: g[k]
                        for k in (
                            "batch_id",
                            "source_type",
                            "source_id",
                            "title",
                            "created_at",
                            "allowed_models",
                            "expires_at",
                        )
                    },
                    per_recipient_quota=amount,
                    recipient_count=0,
                    total_issued=0,
                    total_used=0,
                    total_revoked=0,
                    active_remaining=0,
                    revoked=True,
                ),
            )
            item["recipient_count"] += 1
            item["total_issued"] += amount
            item["total_used"] += g["used_requests"]
            item["total_revoked"] += g["revoked_requests"]
            item["revoked"] &= g["revoked_at"] is not None
            if g["expires_at"] is None or g["expires_at"] > now:
                item["active_remaining"] += remaining(g)
    return {"items": list(items.values())}


def revoke(identifier, batch):
    now = time.time()
    count = 0
    field = "batch_id" if batch else "id"
    with enforcer._ENFORCER_LOCK, db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            f"SELECT * FROM token_grants WHERE {field}=?", (identifier,)
        ).fetchall()
        if not rows:
            return None
        for row in rows:
            g = db._row_to_grant(row)
            if g["revoked_at"] is not None:
                continue
            if enforcer._inflight_by_grant.get(g["id"]):
                raise HTTPException(409, "活动包尚有在途调用，请结算后重试")
            left = remaining(g)
            count += left
            conn.execute(
                """UPDATE token_grants SET revoked_at=?,revoked_requests=?,
                quota_requests=used_requests,model_quotas_json=used_model_quotas_json WHERE id=?""",
                (now, left, g["id"]),
            )
    ge_channel.sync_keys_to_ge()
    return {"ok": True, "revoked_requests": count}


def _campaign(row):
    if not row:
        raise HTTPException(404, "兑换活动不存在")
    item = dict(row)
    item.update(json.loads(item.pop("reward")))
    item.update(
        enabled=bool(row["enabled"]),
        remaining_claims=row["max_claims"] - row["claimed_count"],
    )
    return item


def campaigns():
    with db.connect() as conn:
        return [
            _campaign(r)
            for r in conn.execute("SELECT * FROM redeem_codes ORDER BY created_at DESC")
        ]


def create_code(req: Campaign):
    now = time.time()
    if req.expires_at is not None and req.expires_at <= now:
        raise HTTPException(400, "兑换活动已过期")
    code = (
        req.code or "".join(secrets.choice(string.ascii_uppercase) for _ in range(8))
    ).upper()
    cid = "code_" + secrets.token_hex(10)
    reward = req.model_dump_json(exclude={"code", "max_claims", "expires_at"})
    with db.connect() as conn, conn:
        try:
            conn.execute(
                "INSERT INTO redeem_codes(id,code,reward,max_claims,expires_at,created_at) VALUES(?,?,?,?,?,?)",
                (cid, code, reward, req.max_claims, req.expires_at, now),
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "口令已存在") from exc
        return _campaign(
            conn.execute("SELECT * FROM redeem_codes WHERE id=?", (cid,)).fetchone()
        )


def change_code(cid, req: CampaignChange | None):
    with db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        item = _campaign(
            conn.execute("SELECT * FROM redeem_codes WHERE id=?", (cid,)).fetchone()
        )
        if req is None:
            conn.execute("DELETE FROM redeem_codes WHERE id=?", (cid,))
            return {"ok": True}
        item.update(req.model_dump(exclude_none=True))
        if item["max_claims"] < item["claimed_count"]:
            raise HTTPException(400, "库存不可低于已领取数")
        conn.execute(
            "UPDATE redeem_codes SET enabled=?,max_claims=? WHERE id=?",
            (item["enabled"], item["max_claims"], cid),
        )
        return _campaign(
            conn.execute("SELECT * FROM redeem_codes WHERE id=?", (cid,)).fetchone()
        )


def redeem(
    uid,
    code,
    verify_days,
    *,
    client_ip: str | None = None,
    country: str = "",
    user_agent: str = "",
    device_id: str = "",
):
    now = time.time()
    with db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM verified_users WHERE discord_id=? AND verified_at>?",
            (uid, now - 86400 * verify_days),
        ).fetchone():
            raise HTTPException(401, "请重新通过 Discord 验证")
        item = _campaign(
            conn.execute(
                "SELECT * FROM redeem_codes WHERE code=?", (code.strip().upper(),)
            ).fetchone()
        )
        if not item["enabled"] or (
            item["expires_at"] is not None and item["expires_at"] <= now
        ):
            raise HTTPException(400, "兑换活动已结束")
        player = _ensure_user_personal_token_in_tx(conn, discord_id=uid, now=now)
        if not player["enabled"] or player["is_expired"]:
            raise HTTPException(403, "玩家已停用")
        cid = item["id"]
        ip = record_user_ip_in_tx(
            conn,
            uid,
            client_ip,
            "redeem",
            now,
            country=country,
            user_agent=user_agent,
            device_id=device_id,
        )
        if not conn.execute(
            """INSERT OR IGNORE INTO redeem_claims (campaign_id, discord_id, claim_ip, claimed_at)
               VALUES (?, ?, ?, ?)""",
            (cid, uid, ip, now),
        ).rowcount:
            raise HTTPException(409, "已领取过本次福利")
        if not conn.execute(
            "UPDATE redeem_codes SET claimed_count=claimed_count+1 WHERE id=? AND claimed_count<max_claims",
            (cid,),
        ).rowcount:
            raise HTTPException(409, "兑换库存已用尽")
        ttl = item["reward_ttl_hours"]
        gid = _grant(
            conn,
            uid,
            item,
            "redeem",
            cid,
            "batch_" + cid,
            now,
            lottery.quota_day_end(now)
            if item.get("reward_quota_day")
            else (now + ttl * 3600 if ttl else None),
        )
    ge_channel.sync_keys_to_ge()
    return {"ok": True, "grant_id": gid}
