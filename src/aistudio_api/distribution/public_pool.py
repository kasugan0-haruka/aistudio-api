"""Expiring shared credits. Always acquire the admission lock before the store lock."""

from __future__ import annotations

import json
import math
import time
import unicodedata
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from aistudio_api.application.model_catalog import ModelCatalog
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

from . import call_journal, enforcer, ge_channel, issuance, lottery
from .store import distribution_store as db

CLAIM_QUOTA_LIMIT = 7
CLAIM_WINDOW_SECONDS = 600
FAST_FULL_SECONDS = 60.0
_MAIN_MODELS = frozenset(
    prefix + model
    for prefix in ("", "ge/")
    for model in (
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-helium",
    )
)
_HOLD_LIMITS = {"主力模型": 10, "其它模型": 20}
ClaimWindow = Literal["quota_day", "24h", "7d", "all"]
_FORBIDDEN_MODEL_CHARS = frozenset("*?[]\\#%\"'`<>")
_FIELD_LABELS = {
    "name": "名称/署名",
    "model_id": "对外模型 ID",
    "target_model": "上游模型 ID",
    "base_url": "Base URL",
    "api_key": "上游 API Key",
    "public_pool_credit": "投放公共池次数",
    "public_pool_expires_at": "公共池到期时间",
    "public_note": "公开寄语",
    "expires_at": "到期时间",
    "model": "模型",
    "amount": "次数",
    "content": "寄语内容",
    "code": "口令码",
}


def format_validation_errors(errors) -> str:
    parts: list[str] = []
    for err in errors:
        msg = (
            str(err.get("msg") or "参数格式有误")
            .removeprefix("Value error, ")
            .removeprefix("Assertion failed, ")
        )
        loc = err.get("loc") or ()
        field = next(
            (
                str(item)
                for item in reversed(loc)
                if isinstance(item, str) and item not in {"body", "query", "path"}
            ),
            "",
        )
        label = _FIELD_LABELS.get(field, "")
        text = f"{label}：{msg}" if label and not msg.startswith(label) else msg
        if text not in parts:
            parts.append(text)
    return "；".join(parts)


def _model(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("请填写或选择模型 ID")
    name = model_discovery.canonical_model_id(enforcer.base_model_id(cleaned)).lower()
    if not name or len(name) > 160:
        raise ValueError("模型 ID 长度需在 1 至 160 个字符之间")
    if any(
        ch.isspace()
        or ch in _FORBIDDEN_MODEL_CHARS
        or unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        for ch in name
    ):
        raise ValueError("模型 ID 不能包含空格或 * ? [ ] 等通配特殊字符")
    parts = name.split("/")
    if any(not seg or not any(ch.isalnum() for ch in seg) for seg in parts):
        raise ValueError("模型 ID 格式无效（斜杠分段不能为空或纯标点）")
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
    expected_own_amount: issuance.Amount | None = None


class Clear(BaseModel):
    model: Model


class Claim(BaseModel):
    model: Model
    amount: Literal[1, 3]

    @field_validator("amount", mode="before")
    @classmethod
    def strict_count(cls, value):
        if type(value) is not int:
            raise ValueError("请选择领取 1 次或 3 次")
        return value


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
        add_in_tx(conn, req)


def add_in_tx(conn, req: Credit):
    now = time.time()
    if req.expires_at is not None and req.expires_at <= now:
        raise HTTPException(400, "到期时间必须晚于当前时间")
    conn.execute(
        "INSERT INTO public_batches(model,amount,created_at,expires_at) VALUES(?,?,?,?)",
        (req.model, req.amount, now, req.expires_at),
    )


def clear(model: str):
    with enforcer._ENFORCER_LOCK, db.connect() as conn, conn:
        now = time.time()
        conn.execute(
            """UPDATE public_batches SET revoked_at=? WHERE model=? AND revoked_at IS NULL
            AND used<amount AND (expires_at IS NULL OR expires_at>?)""",
            (now, model, now),
        )


def limits():
    with db.portal_reader("admin_settings") as conn:
        return _settings(conn)


def _batches(conn, now, model, amount):
    return conn.execute(
        """SELECT id,amount,used,expires_at FROM public_batches
           WHERE model=? AND revoked_at IS NULL AND amount>used
           AND (expires_at IS NULL OR expires_at>?)
           ORDER BY expires_at IS NULL,expires_at,id LIMIT ?""",
        (model, now, amount),
    ).fetchall()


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


def _personal(conn, uid, now):
    return conn.execute(
        """SELECT t.*,g.allowed_models_json AS inherited FROM managed_tokens t
           JOIN verified_users v ON v.discord_id=t.discord_id
           JOIN identity_groups g ON g.id=t.group_id
           WHERE t.discord_id=? AND t.source='user' AND v.verified_at>?
           AND t.enabled=1 AND g.enabled=1
           AND (t.expires_at IS NULL OR t.expires_at>?)""",
        (uid, now - lottery.DEFAULT_VERIFY_TTL_DAYS * 86400, now),
    ).fetchone()


def _claim_quota(conn, uid, now):
    limit, window = CLAIM_QUOTA_LIMIT, CLAIM_WINDOW_SECONDS
    used, first = (0, None)
    if conn and uid:
        used, first = conn.execute(
            """SELECT COALESCE(SUM(amount),0), MIN(claimed_at) FROM public_claims
               WHERE discord_id=? AND claimed_at>?""",
            (uid, now - window),
        ).fetchone()
    return {
        "limit": limit,
        "window_seconds": window,
        "used": used,
        "remaining": max(0, limit - used),
        "reset_in_seconds": math.ceil(first + window - now) if first is not None else 0,
    }


def _holding_bucket(model):
    return "主力模型" if model in _MAIN_MODELS else "其它模型"


def _holdings(rows):
    held = dict.fromkeys(_HOLD_LIMITS, 0)
    for row in rows:
        if row.get("source_type") == "public_pool":
            # Each claim grant covers one base model. Reservations are still held
            # until settlement, so don't subtract them as finite_available does.
            bucket = _holding_bucket(row["allowed_models"][0])
            held[bucket] += max(0, row["quota_requests"] - row["used_requests"])
    return {
        bucket: {
            "bucket": bucket,
            "limit": limit,
            "held": held[bucket],
            "remaining": max(0, limit - held[bucket]),
        }
        for bucket, limit in _HOLD_LIMITS.items()
    }


def _credit_claim(conn, uid, model, amount, now, expires):
    existing = conn.execute(
        """SELECT id FROM token_grants WHERE discord_id=? AND source_type='public_pool'
           AND revoked_at IS NULL AND allowed_models_json=? AND expires_at IS ? LIMIT 1""",
        (uid, json.dumps([model]), expires),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE token_grants SET quota_requests=quota_requests+? WHERE id=?",
            (amount, existing["id"]),
        )
    else:
        issuance._grant(
            conn,
            uid,
            {
                "title": f"公共池 · {model}",
                "allowed_models": [model],
                "quota_requests": amount,
                "model_quotas": {},
            },
            "public_pool",
            "public_pool",
            "batch_public_pool",
            now,
            expires,
        )


def claim(uid: str, req: Claim, *, client_ip: str = "", now_ts: float | None = None):
    with enforcer._ENFORCER_LOCK, db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time() if now_ts is None else now_ts
        if not _settings(conn)["enabled"]:
            raise HTTPException(400, "公共池已暂停")
        token = _personal(conn, uid, now)
        if not token:
            raise HTTPException(403, "需通过 Discord 验证，并使用启用中的专属密钥")
        if token["unlimited_quota"]:
            raise HTTPException(400, "当前专属密钥已是常驻畅享额度，无需领取公共池")
        quota = _claim_quota(conn, uid, now)
        if req.amount > quota["remaining"]:
            raise HTTPException(
                429,
                f"10 分钟内最多领取 {CLAIM_QUOTA_LIMIT} 次公共池额度，当前还可领 {quota['remaining']} 次"
                f"（约 {quota['reset_in_seconds']} 秒后恢复）",
            )
        grants = db._list_active_grants_in_conn(conn, uid, now)
        holding = _holdings(grants)[_holding_bucket(req.model)]
        if req.amount > holding["remaining"]:
            raise HTTPException(
                400,
                f"{holding['bucket']}公共池额度合计最多持有 {holding['limit']} 次，"
                f"当前已持有 {holding['held']} 次，还可领 {holding['remaining']} 次。"
                "请先使用或放回已领的公共池额度。",
            )
        batches = _batches(conn, now, req.model, req.amount)
        if sum(row["amount"] - row["used"] for row in batches) < req.amount:
            raise HTTPException(400, "该模型公共池剩余额度不足")
        left = req.amount
        for row in batches:
            n = min(left, row["amount"] - row["used"])
            conn.execute(
                "UPDATE public_batches SET used=used+? WHERE id=?", (n, row["id"])
            )
            _credit_claim(
                conn,
                uid,
                req.model,
                n,
                now,
                row["expires_at"] or lottery.quota_day_end(now),
            )
            left -= n
            if not left:
                break
        conn.execute(
            "INSERT INTO public_claims(discord_id,model,amount,claim_ip,claimed_at) VALUES(?,?,?,?,?)",
            (uid, req.model, req.amount, client_ip, now),
        )
    if req.model.startswith("ge/"):
        ge_channel.sync_keys_to_ge()


def _sources(conn, uid, now):
    row = _personal(conn, uid, now)
    if not row or row["unlimited_quota"]:
        return []
    base = db._row_to_managed_token(row, now_ts=now)
    base["allowed_models"] = base["allowed_models"] or json.loads(row["inherited"])
    grants = db._list_active_grants_in_conn(conn, uid, now)
    return sorted(
        [*grants, base],
        key=lambda r: (
            r.get("source_type") != "public_pool",
            r["expires_at"] or math.inf,
        ),
    )


def _candidates(rows, models):
    from .capacity import MODELS

    # Capacity defaults are only a fallback until ListModels is available.
    discovered = model_discovery.cached_models()
    catalog = ModelCatalog(discovered or [{"id": m} for m in MODELS])
    pg = {enforcer.base_model_id(str(row["baseModelId"])) for row in catalog}
    # A balance or an explicit grant must not reintroduce a hidden PG model.
    hidden = {name.lower() for name in catalog.index} - pg
    names = (
        pg | set(models) | ge_channel.cached_model_ids() | set(db.external_upstreams)
    )
    for row in rows:
        names.update([*row["allowed_models"], *row["model_quotas"]])
    result = set()
    for raw in names:
        try:
            result.add(_model(raw))
        except ValueError:
            continue  # Wildcards authorize concrete models only.
    return sorted(result - hidden)


def _funding(rows, model):
    sources = []
    public_max = own_max = 0
    for row in rows:
        is_public = row.get("source_type") == "public_pool"
        if is_public and row["allowed_models"] != [model]:
            continue
        left, bucket = enforcer.finite_available(row, model, grant="id" in row)
        if left:
            sources.append((row, bucket, left))
            if is_public:
                public_max += left
            else:
                own_max += left
    return sources, public_max, own_max


def _clean(text):
    return "".join(
        ch
        for ch in text
        if unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
    ).strip()


NoteStatus = Literal["all", "active", "expired"]
_NOTE_WHERE = {
    "all": "1",
    "active": "(expires_at IS NULL OR expires_at>:now)",
    "expired": "expires_at<=:now",
}


def _content(value):
    value = _clean(value)
    if not 1 <= len(value) <= 20:
        raise ValueError("寄语需为 1 至 20 字")
    return value


NoteContent = Annotated[str, AfterValidator(_content)]


class NoteEdit(BaseModel, extra="forbid"):
    content: NoteContent = ""
    author: str = "公益站寄语"
    model: Model | Literal[""] = ""
    amount: issuance.Amount = 0
    expires_at: issuance.OptionalTimestamp = None

    @field_validator("author")
    @classmethod
    def signature(cls, value):
        return _clean(value) or "公益站寄语"


class NoteCreate(NoteEdit):
    content: NoteContent
    expires_at: issuance.OptionalTimestamp = Field(
        default_factory=lambda: time.time() + 86400
    )


class ClearNotes(BaseModel, extra="forbid"):
    ids: list[issuance.Count] | None = Field(None, min_length=1)
    scope: NoteStatus | None = None

    @model_validator(mode="after")
    def single_target(self):
        if bool(self.ids) == bool(self.scope):
            raise ValueError("请指定勾选项或清理范围之一")
        return self


def list_notes(q="", status: NoteStatus = "all"):
    where = _NOTE_WHERE[status]
    if q.strip():
        where += """ AND (instr(lower(content),lower(:q)) OR instr(lower(author),lower(:q))
                   OR instr(lower(model),lower(:q)) OR instr(discord_id,:q))"""
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM public_notes WHERE {where} ORDER BY created_at DESC,id DESC",
            {"now": time.time(), "q": q.strip()},
        )
        return [dict(row) for row in rows]


def insert_note_in_tx(conn, req: NoteEdit):
    return conn.execute(
        """INSERT INTO public_notes(author,model,amount,content,created_at,expires_at,updated_at)
           VALUES(:author,:model,:amount,:content,:now,:expires_at,:now)""",
        {**req.model_dump(), "now": time.time()},
    ).lastrowid


def save_note(req: NoteEdit, note_id: int | None = None):
    with db.connect() as conn, conn:
        now = time.time()
        if note_id is None:
            note_id = insert_note_in_tx(conn, req)
        else:
            fields = req.model_dump(exclude_unset=True)
            if not fields:
                raise HTTPException(400, "请选择要修改的内容")
            assignments = ",".join(f"{name}=:{name}" for name in fields)
            if not conn.execute(
                f"UPDATE public_notes SET {assignments},updated_at=:now WHERE id=:id",
                {**fields, "now": now, "id": note_id},
            ).rowcount:
                raise HTTPException(404, "未找到寄语")
        return dict(
            conn.execute("SELECT * FROM public_notes WHERE id=?", (note_id,)).fetchone()
        )


def delete_note(note_id: int):
    with db.connect() as conn, conn:
        if not conn.execute("DELETE FROM public_notes WHERE id=?", (note_id,)).rowcount:
            raise HTTPException(404, "未找到寄语")
    return {"deleted": 1}


def clear_notes(req: ClearNotes):
    with db.connect() as conn, conn:
        if req.ids:
            result = conn.executemany(
                "DELETE FROM public_notes WHERE id=?", [(i,) for i in req.ids]
            )
        else:
            result = conn.execute(
                f"DELETE FROM public_notes WHERE {_NOTE_WHERE[req.scope]}",
                {"now": time.time()},
            )
        return {"deleted": result.rowcount}


def _record_donation(conn, uid, model, own_amount, note, now):
    identifier = conn.execute(
        """INSERT INTO public_donations(discord_id,model,amount,created_at,note,note_expires_at)
           VALUES(?,?,?,?,'',?)""",
        (uid, model, own_amount, now, now + 86400),
    ).lastrowid
    if note:
        conn.execute(
            """INSERT INTO public_notes(discord_id,author,model,amount,content,created_at,expires_at,updated_at)
               SELECT discord_id,COALESCE(NULLIF(display_name,''),NULLIF(username,''),'匿名玩家'),
                      ?,?,?,?,?,? FROM verified_users WHERE discord_id=?""",
            (model, own_amount, note, now, now + 86400, now, uid),
        )
    return identifier


def _debit_own(conn, row, bucket, n):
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


def donate(uid: str, req: Donation):
    note = _clean(req.note)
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
        funding, public_max, own_max = _funding(rows, req.model)
        own_amount = max(0, req.amount - public_max)
        if own_amount > own_max:
            raise HTTPException(400, "可放回或捐赠的额度不足，请刷新后重试")
        if not own_amount and note:
            raise HTTPException(400, "纯放回公共池额度不支持附带公开寄语")
        if len(note) > 20:
            raise HTTPException(400, "留言最多 20 字")
        if (
            req.expected_own_amount is not None
            and req.expected_own_amount != own_amount
        ):
            raise HTTPException(400, "可放回的额度已变化，请刷新后重新确认捐赠次数")
        if req.model not in _candidates(rows, _balances(conn, now)):
            raise HTTPException(400, "请选择可捐赠或放回的基础模型")
        donation_id = None
        if own_amount:
            donation_id = _record_donation(conn, uid, req.model, own_amount, note, now)
        left = req.amount
        for row, bucket, count in funding:
            n = min(left, count)
            is_return = row.get("source_type") == "public_pool"
            expires_at = row["expires_at"]
            if is_return:
                # A return reduces the grant total, never the actual usage count.
                total = row["quota_requests"] - n
                conn.execute(
                    "UPDATE token_grants SET quota_requests=?,revoked_at=? WHERE id=?",
                    (total, now if total == 0 else None, row["id"]),
                )
            else:
                _debit_own(conn, row, bucket, n)
                expires_at = expires_at or lottery.quota_day_end(now)
            conn.execute(
                """INSERT INTO public_batches(model,amount,created_at,expires_at,donation_id,grant_id)
                   VALUES(?,?,?,?,?,?)""",
                (
                    req.model,
                    n,
                    now,
                    expires_at,
                    None if is_return else donation_id,
                    row.get("id"),
                ),
            )
            left -= n
            if not left:
                break
    if req.model.startswith("ge/"):
        ge_channel.sync_keys_to_ge()


def _analyze_user_claims(uid: str, meta: dict[str, str], rows: list) -> dict:
    asc_items: list[dict] = []
    model_totals: dict[str, int] = {}
    total_amount = 0
    prev_ts: float | None = None
    min_gap: float | None = None

    for row in rows:
        ts = float(row["claimed_at"])
        amt = int(row["amount"])
        mdl = str(row["model"])
        gap = max(0.0, ts - prev_ts) if prev_ts is not None else None
        if gap is not None:
            min_gap = gap if min_gap is None else min(min_gap, gap)
        total_amount += amt
        model_totals[mdl] = model_totals.get(mdl, 0) + amt
        asc_items.append(
            {
                "id": int(row["id"]),
                "model": mdl,
                "amount": amt,
                "claimed_at": ts,
                "interval_prev_sec": round(gap, 2) if gap is not None else None,
                "full_round_index": None,
                "fast_full": False,
                "in_consecutive_full": False,
                "continues_prev_full": False,
            }
        )
        prev_ts = ts

    rounds: list[dict] = []
    last_full_end = -1
    for j, cur in enumerate(asc_items):
        cur_ts = float(cur["claimed_at"])
        acc = 0
        start_idx: int | None = None
        for k in range(j, last_full_end, -1):
            if cur_ts - float(asc_items[k]["claimed_at"]) >= CLAIM_WINDOW_SECONDS:
                break
            acc += int(asc_items[k]["amount"])
            if acc >= CLAIM_QUOTA_LIMIT:
                start_idx = k
                break
        if start_idx is None:
            continue

        duration = max(0.0, cur_ts - float(asc_items[start_idx]["claimed_at"]))
        fast_full = duration <= FAST_FULL_SECONDS
        continues_prev = last_full_end >= 0 and all(
            float(asc_items[m + 1]["claimed_at"]) - float(asc_items[m]["claimed_at"])
            < CLAIM_WINDOW_SECONDS
            for m in range(last_full_end + 1, start_idx)
        )
        streak = (int(rounds[-1]["streak"]) + 1) if continues_prev else 1
        round_index = len(rounds) + 1
        round_info = {
            "round_index": round_index,
            "start_idx": start_idx,
            "end_idx": j,
            "amount": acc,
            "claim_count": j - start_idx + 1,
            "started_at": float(asc_items[start_idx]["claimed_at"]),
            "ended_at": cur_ts,
            "duration_sec": round(duration, 2),
            "fast_full": fast_full,
            "streak": streak,
            "continues_prev_full": continues_prev,
            "in_consecutive_full": continues_prev,
        }
        if continues_prev:
            rounds[-1]["in_consecutive_full"] = True
        rounds.append(round_info)
        last_full_end = j

    rounds_by_index: dict[int, dict] = {}
    for r_info in rounds:
        s_idx = int(r_info["start_idx"])
        e_idx = int(r_info["end_idx"])
        r_idx = int(r_info["round_index"])
        is_fast = bool(r_info["fast_full"])
        in_consec = bool(r_info["in_consecutive_full"])
        cont_prev = bool(r_info["continues_prev_full"])
        rounds_by_index[r_idx] = {
            "round_index": r_idx,
            "amount": int(r_info["amount"]),
            "claim_count": int(r_info["claim_count"]),
            "started_at": float(r_info["started_at"]),
            "ended_at": float(r_info["ended_at"]),
            "duration_sec": float(r_info["duration_sec"]),
            "fast_full": is_fast,
            "streak": int(r_info["streak"]),
            "continues_prev_full": cont_prev,
            "in_consecutive_full": in_consec,
        }
        for idx in range(s_idx, e_idx + 1):
            asc_items[idx]["full_round_index"] = r_idx
            asc_items[idx]["fast_full"] = is_fast
            asc_items[idx]["in_consecutive_full"] = in_consec
        if cont_prev:
            asc_items[s_idx]["continues_prev_full"] = True

    fast_full_count = sum(1 for r_info in rounds if r_info["fast_full"])
    consecutive_full_count = sum(
        1 for r_info in rounds if r_info["continues_prev_full"]
    )
    max_consecutive_full = max((int(r_info["streak"]) for r_info in rounds), default=0)
    if max_consecutive_full < 2:
        max_consecutive_full = 0

    models_breakdown = [
        {"model": mdl, "amount": amt}
        for mdl, amt in sorted(model_totals.items(), key=lambda x: (-x[1], x[0]))
    ]
    claims_desc = list(reversed(asc_items))

    return {
        "discord_id": uid,
        "display_name": meta["display_name"],
        "discord_username": meta["discord_username"],
        "total_amount": total_amount,
        "claim_count": len(asc_items),
        "first_claimed_at": float(asc_items[0]["claimed_at"]),
        "last_claimed_at": float(asc_items[-1]["claimed_at"]),
        "min_interval_sec": round(min_gap, 2) if min_gap is not None else None,
        "full_round_count": len(rounds),
        "fast_full_count": fast_full_count,
        "consecutive_full_count": consecutive_full_count,
        "max_consecutive_full": max_consecutive_full,
        "has_fast_full": fast_full_count > 0,
        "has_consecutive_full": consecutive_full_count > 0,
        "is_red_flagged": fast_full_count > 0 or consecutive_full_count > 0,
        "models": models_breakdown,
        "full_rounds": list(rounds_by_index.values()),
        "claims": claims_desc,
    }


def list_claims(
    window: ClaimWindow = "quota_day",
    *,
    q: str = "",
    model: str = "",
    now_ts: float | None = None,
) -> dict:
    now = time.time() if now_ts is None else now_ts
    start_ts = call_journal.window_start(window, now)
    query_text = q.strip().casefold()
    model_filter = _model(model) if model.strip() else ""

    grouped_rows: dict[str, list] = {}
    user_meta: dict[str, dict[str, str]] = {}

    with db.connect() as conn:
        rows = conn.execute(
            """SELECT c.id, c.discord_id, c.model, c.amount, c.claimed_at,
                      u.display_name, u.username, t.name AS token_name
               FROM public_claims c
               LEFT JOIN verified_users u ON u.discord_id = c.discord_id
               LEFT JOIN managed_tokens t ON t.discord_id = c.discord_id AND t.source = 'user'
               WHERE c.claimed_at >= ?
               ORDER BY c.discord_id, c.claimed_at ASC, c.id ASC""",
            (start_ts,),
        ).fetchall()

    for row in rows:
        uid = str(row["discord_id"])
        grouped_rows.setdefault(uid, []).append(row)
        if uid not in user_meta:
            disp = str(row["display_name"] or "").strip()
            uname = str(row["username"] or "").strip()
            tname = str(row["token_name"] or "").strip()
            user_meta[uid] = {
                "display_name": disp or uname or tname or f"玩家({uid[-4:]})",
                "discord_username": uname,
            }

    users = [
        _analyze_user_claims(uid, user_meta[uid], u_rows)
        for uid, u_rows in grouped_rows.items()
    ]

    if model_filter:
        users = [
            u for u in users if any(m["model"] == model_filter for m in u["models"])
        ]
    if query_text:
        users = [
            u
            for u in users
            if query_text in str(u["display_name"]).casefold()
            or query_text in str(u["discord_username"]).casefold()
            or query_text in str(u["discord_id"]).casefold()
        ]

    users.sort(
        key=lambda u: (
            -int(u["total_amount"]),
            -float(u["last_claimed_at"]),
            str(u["discord_id"]),
        )
    )

    return {
        "window": window,
        "window_start": start_ts,
        "as_of": now,
        "user_count": len(users),
        "total_claims": sum(int(u["claim_count"]) for u in users),
        "total_amount": sum(int(u["total_amount"]) for u in users),
        "red_flagged_user_count": sum(1 for u in users if u["is_red_flagged"]),
        "fast_full_user_count": sum(1 for u in users if u["has_fast_full"]),
        "consecutive_full_user_count": sum(
            1 for u in users if u["has_consecutive_full"]
        ),
        "users": users,
    }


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
    reader = db.connect() if admin else db.portal_reader("public_claims")
    with enforcer._ENFORCER_LOCK, reader as conn:
        settings = _settings(conn)
        result = {
            "enabled": settings["enabled"],
            "claim_quota": _claim_quota(conn, uid, now),
            "models": [],
            "notes": [],
            "donatable": [],
        }
        if not conn:
            return result
        if admin:
            result.update(settings, inflight=enforcer._public_inflight.get("*", 0))
        balances = _balances(conn, now)
        for model in sorted(
            balances.keys()
            | settings["model_limits"].keys()
            | {k for k, n in enforcer._public_inflight.items() if k != "*" and n}
        ):
            row = balances.get(model, {"model": model, "total": 0, "used": 0})
            row["inflight"] = enforcer._public_inflight.get(model, 0)
            row["remaining"] = row["total"] - row["used"]
            if admin or model in balances or model in settings["model_limits"]:
                result["models"].append(row)
        if not admin:
            result["notes"] = [
                dict(row)
                for row in conn.execute(
                    """SELECT id,author,model,amount,content,created_at,expires_at FROM public_notes
                   WHERE expires_at IS NULL OR expires_at>? ORDER BY created_at DESC,id DESC""",
                    (now,),
                )
            ]
        if uid and settings["enabled"] and (rows := _sources(conn, uid, now)):
            holdings = _holdings(rows)
            for item in result["models"]:
                item["holding"] = holdings[_holding_bucket(item["model"])]
            for model in _candidates(rows, balances):
                _, public_max, own_max = _funding(rows, model)
                if public_max or own_max:
                    result["donatable"].append(
                        {
                            "model": model,
                            "max": public_max + own_max,
                            "public_max": public_max,
                            "own_max": own_max,
                        }
                    )
        return result
