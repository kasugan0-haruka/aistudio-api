"""One journal row per generation, including retries in child streaming tasks."""

from __future__ import annotations

import json
import secrets
import threading
import time
import zlib
from contextvars import ContextVar
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import anyio

from aistudio_api.application.rotator_stats import quota_window
from aistudio_api.config import get_effective_data_dir
from aistudio_api.infrastructure.config import get_configured_api_key_items
from aistudio_api.infrastructure.utils.logger import get_logger

from . import diagnostics
from .evidence import archiver, capture, schema
from .store import account_uid, distribution_store as db

logger = get_logger("distribution.journal")
_current: ContextVar[dict | None] = ContextVar("journal", default=None)
_active = {}
_lock = threading.RLock()
BJT = ZoneInfo("Asia/Shanghai")
GE_QUOTA_TZ = ZoneInfo("America/Los_Angeles")


def ge_quota_window(now: float) -> tuple[float, float]:
    """Pacific calendar days can span 23, 24 or 25 hours."""
    start = datetime.fromtimestamp(now, GE_QUOTA_TZ).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def window_start(window, now):
    if window == "quota_day":
        from aistudio_api.infrastructure.config import get_configured_rotator_settings

        cfg = get_configured_rotator_settings()["quota_reset"]
        if not isinstance(cfg, dict):
            raise TypeError("quota_reset must be a mapping")
        return (
            datetime.fromisoformat(quota_window(now)[0])
            .replace(
                tzinfo=ZoneInfo(cfg["timezone"]), hour=cfg["hour"], minute=cfg["minute"]
            )
            .timestamp()
        )
    if window == "bjt_day":
        return (
            datetime.fromtimestamp(now, BJT)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
    return (
        0 if window == "all" else now - {"1h": 3600, "24h": 86400, "7d": 604800}[window]
    )


def base_model(model):
    from .enforcer import base_model_id

    return base_model_id(model)


def model_channel(model):
    from .external_channel import is_external_model

    if is_external_model(model):
        return "ext"
    return "ge" if model.lower().removeprefix("models/").startswith("ge/") else "pg"


def bind(request, model, payload, stream):
    event = _current.get()
    if event is None:
        return
    policy = getattr(getattr(request, "state", None), "token_policy", None)
    if not policy:
        return
    uid = None if policy.is_admin else policy.account_uid
    if uid and isinstance(payload, dict):
        event["_payload"] = payload
    if "channel" in event:
        return
    model = diagnostics.redact_secrets(model)
    channel = model_channel(model)
    ge = channel == "ge"
    event.update(
        caller=diagnostics.safe_caller_label(policy.caller),
        discord_id=uid,
        key_suffix=policy.key[-4:] if policy.key and not policy.is_admin else "",
        requested_model=model,
        base_model=base_model(model),
        stream=stream,
        channel=channel,
        account_id="GE-VPS" if ge else "",
        account_name="GE-VPS" if ge else "",
        stage="waiting",
    )
    with _lock:
        _active[event["request_id"]] = event


def bind_expanded_input(payload: dict) -> None:
    if (event := _current.get()) and event.get("discord_id"):
        event["_expanded_payload"] = payload


def inflight():
    with _lock:
        return [
            {
                "request_id": e["request_id"],
                "caller": e["caller"],
                "discord_id": e["discord_id"],
                "channel": e["channel"],
                "account_id": e["account_id"],
                "account_name": e["account_name"],
                "model": e["requested_model"],
                "elapsed_ms": int((time.time() - e["started_at"]) * 1000),
                "stage": e["stage"],
                "stream": e["stream"],
            }
            for e in _active.values()
        ]


def upstream(account_id, name):
    if e := _current.get():
        e.update(
            account_id=account_id or "", account_name=name or "", stage="generating"
        )


def first_token():
    if (e := _current.get()) and e["ttft_ms"] is None:
        e.update(
            ttft_ms=round((time.time() - e["started_at"]) * 1000, 1), stage="streaming"
        )


def failed_attempt(account_id, name, status, error, duration, *, retrying=False):
    if e := _current.get():
        upstream(account_id, name)
        e["stage"] = "retrying"
        e["attempts"].append(
            {
                "seq": len(e["attempts"]) + 1,
                "account_id": account_id or "",
                "account_name": name or "",
                "http_status": status,
                "error_message": diagnostics.redact_secrets(str(error))[:500],
                "duration_ms": duration,
            }
        )
        e["_pending"] = not retrying


def usage(row, name, error, ttft):
    e = _current.get()
    if not e or "channel" not in e:
        return
    row["request_id"] = e["request_id"]
    account = row["account_id"]
    msg = diagnostics.redact_secrets(str(error or ""))[:500] or None
    attempts = e["attempts"]
    pending = e.pop("_pending", False)
    if pending and row["status"] != "ok" and attempts:
        attempts.pop()
    attempts.append(
        {
            "seq": len(attempts) + 1,
            "account_id": account,
            "account_name": name or e["account_name"] or account,
            "http_status": row["http_status"],
            "error_message": msg,
            "duration_ms": row["duration_ms"],
        }
    )
    e.update(
        account_id=account,
        account_name=attempts[-1]["account_name"],
        error_message=msg,
        ttft_ms=e["ttft_ms"] if e["ttft_ms"] is not None else ttft,
        _upstream_status=row["status"],
    )
    for key, value in row.items():
        if key.endswith("_tokens"):
            e[key] += value


def failure(slot_id, msg, code):
    if e := _current.get():
        e.update(failure_slot_id=slot_id, error_message=msg, _failure_code=code)


def settle(lease, success):
    e = _current.get()
    if not e:
        return
    e["_success"] = success
    if success and lease.policy.track_usage and lease.policy.key:
        if lease.funded_by_public:
            e.update(
                grant_id=lease.grant_id,
                settlement_delta=-1,
                settlement_status="charged_public_pool",
                settlement_label="-1 公共池",
            )
            return
        title = next(
            (
                g["title"]
                for g in lease.policy.active_grants
                if g["id"] == lease.grant_id
            ),
            None,
        )
        e.update(
            grant_id=lease.grant_id,
            grant_title=title,
            settlement_delta=-1,
            settlement_status="charged_grant" if lease.grant_id else "charged_base",
            settlement_label="-1 活动包" if lease.grant_id else "-1 常驻",
        )


def sample(uid: str, sample_id: str) -> dict | None:
    from .evidence.query import barrier

    barrier(strict=True)
    with schema.read_only() as conn:
        row = conn.execute(
            """SELECT meta_json, body_z FROM rp_payload JOIN ev_subject USING(subject_id)
            WHERE account_uid=? AND sample_id=? AND body_z IS NOT NULL""",
            (uid, sample_id),
        ).fetchone()
        if not row:
            return None
        item = json.loads(row[0])
        item.pop("_evidence", None)
        item["request_payload"] = json.loads(zlib.decompress(row[1]))
        return item


def samples(uid: str) -> list[dict]:
    from .evidence.query import barrier

    barrier()
    with schema.read_only() as conn:
        rows = conn.execute(
            """WITH ranked AS (
            SELECT p.*,row_number() OVER (PARTITION BY p.content_hash ORDER BY created_at DESC,p.rowid DESC) AS seq
            FROM rp_payload p JOIN ev_subject s USING(subject_id)
            WHERE account_uid=? AND body_z IS NOT NULL)
            SELECT meta_json,body_z FROM ranked WHERE seq=1 ORDER BY created_at DESC LIMIT 2""",
            (uid,),
        )
        result = []
        for meta, body in rows:
            item = json.loads(meta)
            item.pop("_evidence", None)
            item["request_payload"] = json.loads(zlib.decompress(body))
            result.append(item)
        return result


def save_sample(uid: str, event: dict, payload: dict) -> None:
    from .evidence.archive_text import prepare

    cleaner = diagnostics.PayloadSanitizer(full_text=True)
    clean = cleaner.clean(payload)
    markers = sorted(cleaner.markers)
    metadata = {
        k: v
        for k, v in event.items()
        if k
        in (
            "request_id",
            "started_at",
            "finished_at",
            "requested_model",
            "channel",
            "protocol",
            "stream",
            "http_status",
            "deny_reason",
            "_out_text",
            "_out_flags",
        )
    }
    if expanded := event.get("_expanded_payload"):
        metadata["_expanded_payload"] = cleaner.clean(expanded)
    size = len(schema.encode(clean).encode()) + len(schema.encode(metadata).encode())
    archiver.submit(lambda c: prepare(c, uid, metadata, clean, markers), size)


def personal_quota() -> None:
    if (event := _current.get()) and event.get("discord_id"):
        event["deny_reason"] = "personal_quota"


def calls_paused(message: str) -> None:
    if event := _current.get():
        event["deny_reason"] = "calls_paused"
        event["error_message"] = diagnostics.redact_secrets(message)[:500]


def persist(event):
    with db.connect() as conn, conn:
        conn.execute(
            "INSERT INTO call_events VALUES(?,?,?,?,?,?,?)",
            (
                event["request_id"],
                event["started_at"],
                event["caller"],
                event["discord_id"],
                event["channel"],
                event["base_model"],
                json.dumps(
                    {k: v for k, v in event.items() if not k.startswith("_")},
                    ensure_ascii=False,
                ),
            ),
        )


def _finish(e, status):
    now = time.time()
    attempts = e["attempts"]
    last = attempts[-1] if attempts else {}
    paused = (
        not attempts
        and status == 503
        and e.get("deny_reason") == "calls_paused"
        and "_success" not in e
    )
    rejected = paused or (
        not attempts and status in (400, 401, 403, 422, 429) and "_success" not in e
    )
    aborted = status == 499 or e.get("_upstream_status") == "aborted"
    success = status < 400 and e.get(
        "_success", e.get("_upstream_status", "ok") == "ok"
    )
    if not success:
        status = (
            499
            if aborted
            else e.get("_failure_code") or last.get("http_status") or status
        )
        if status < 400:
            status = 502
        e["error_message"] = (
            e["error_message"] or last.get("error_message") or f"HTTP {status}"
        )
        if rejected:
            if paused:
                code, label = ("free_paused", "0 暂停接单")
            else:
                quota = status == 429 and (
                    "额度" in e["error_message"] or "quota" in e["error_message"]
                )
                code, label = (
                    ("free_quota", "0 额度不足")
                    if quota
                    else ("free_rejected", "0 请求拒绝")
                )
        elif e["channel"] == "ge" and "skipped" in e["error_message"].lower():
            code, label = "free_ge_skipped", "0 GE跳过"
        elif aborted:
            code, label = "free_aborted", "0 已中止"
        else:
            code, label = "free_fault", "0 故障免扣"
        e.update(settlement_status=code, settlement_label=label)
    if (success and e.get("_pending")) or (
        not attempts and not rejected and not aborted
    ):
        attempts.append(
            {
                "seq": len(attempts) + 1,
                "account_id": e["account_id"],
                "account_name": e["account_name"],
                "http_status": status,
                "error_message": e["error_message"],
                "duration_ms": max(
                    0,
                    (now - e["started_at"]) * 1000
                    - sum(a["duration_ms"] for a in attempts),
                ),
            }
        )
    e.update(
        finished_at=now,
        duration_ms=round((now - e["started_at"]) * 1000, 1),
        status="ok"
        if success
        else "aborted"
        if aborted
        else "rejected"
        if rejected
        else "error",
        http_status=status,
        attempt_count=len(attempts),
    )
    persist(e)
    if e.get("discord_id") and "_payload" in e:
        save_sample(e["discord_id"], e, e["_payload"])


class JournalMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope.get("method") != "POST" or not path.startswith(
            ("/chat/completions", "/v1/", "/v1beta/")
        ):
            return await self.app(scope, receive, send)
        e = {
            "request_id": "req_" + secrets.token_hex(12),
            "started_at": time.time(),
            "attempts": [],
            "protocol": "openai" if path.endswith("/chat/completions") else "gemini",
            "error_message": None,
            "ttft_ms": None,
            "grant_id": None,
            "grant_title": None,
            "failure_slot_id": None,
            "prompt_tokens": 0,
            "reasoning_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
            "total_tokens": 0,
            "settlement_status": "free",
            "settlement_delta": 0,
            "settlement_label": "0 免扣",
        }
        token = _current.set(e)
        status = 500
        delivered = capture.Delivered()

        async def observe(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif (
                message["type"] == "http.response.body"
                and status >= 400
                and not e["error_message"]
            ):
                try:
                    data = json.loads(message["body"])
                    err = data.get("error", data.get("detail", ""))
                    msg = err.get("message") if isinstance(err, dict) else err
                    if msg:
                        e["error_message"] = diagnostics.redact_secrets(str(msg))[:500]
                except (ValueError, AttributeError, KeyError):
                    pass
            await send(message)
            if (
                message["type"] == "http.response.body"
                and status < 400
                and e.get("discord_id")
            ):
                try:
                    delivered.accept(
                        message.get("body", b""), message.get("more_body", False), e
                    )
                except Exception:
                    logger.exception("输出采集失败")

        try:
            await self.app(scope, receive, observe)
        except BaseException as exc:
            status = 499 if isinstance(exc, anyio.get_cancelled_exc_class()) else 500
            raise
        finally:
            _current.reset(token)
            e["_out_text"] = delivered.text
            e["_out_flags"] = delivered.flags
            with _lock:
                active = _active.pop(e["request_id"], None)
            if active:
                try:
                    with anyio.CancelScope(shield=True):
                        await anyio.to_thread.run_sync(_finish, e, status)
                except Exception:
                    logger.exception("保存调用记录失败")


def _history(start, end):
    path = get_effective_data_dir() / "usage.jsonl"
    if not path.is_file():
        return
    with path.open(encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            try:
                row = json.loads(line)
                ts = float(row["ts"])
                if row.get("request_id") or not start <= ts < end:
                    continue
                model = str(row.get("base_model") or base_model(row["model"]))
                status = row.get("status", "ok")
                account = str(row.get("account_id") or "")
                yield dict(
                    request_id=f"legacy_{i}",
                    started_at=ts,
                    finished_at=row.get("finished_at", ts),
                    duration_ms=row.get("duration_ms", 0),
                    ttft_ms=row.get("ttft_ms"),
                    caller=row.get("caller") or "default",
                    discord_id=row.get("discord_id"),
                    key_suffix="",
                    channel=row.get("channel", "pg"),
                    account_id=account,
                    account_name=row.get("account_name") or account,
                    requested_model=row.get("model", model),
                    base_model=model,
                    protocol=row.get("protocol", "gemini"),
                    stream=bool(row.get("stream")),
                    status="ok" if status == "success" else status,
                    http_status=int(row.get("http_status", 200)),
                    error_message=row.get("error_message"),
                    settlement_status="historical",
                    settlement_label="历史记录",
                    settlement_delta=0,
                    grant_id=None,
                    grant_title=None,
                    failure_slot_id=None,
                    attempts=[],
                    attempt_count=0,
                    **{
                        k + "_tokens": int(row.get(k + "_tokens") or 0)
                        for k in (
                            "prompt",
                            "completion",
                            "reasoning",
                            "cached",
                            "total",
                        )
                    },
                )
            except (ValueError, TypeError, KeyError, AttributeError):
                continue


def legacy_callers(conn):
    """Caller-only events predate account IDs. Never claim another Discord ID."""
    labels = {}
    blocked = diagnostics._known_secrets()
    for item in get_configured_api_key_items():
        label = diagnostics.safe_caller_label(item["name"], blocked=blocked)
        labels.setdefault(
            label, account_uid(item["key"], saved=item.get("account_uid"))
        )
    for row in conn.execute(
        "SELECT name, key, account_uid FROM managed_tokens WHERE COALESCE(discord_id,'')='' ORDER BY created_at DESC"
    ):
        label = diagnostics.safe_caller_label(row["name"], blocked=blocked)
        labels.setdefault(label, account_uid(row["key"], saved=row["account_uid"]))
    return labels


def window_events(window, now, **filters):
    start = window_start(window, now)
    if window != "quota_day":
        return events(start, now, **filters)
    ge_start, _ = ge_quota_window(now)
    return [
        r
        for r in events(min(start, ge_start), now, **filters)
        if r["started_at"] >= (ge_start if r["channel"] == "ge" else start)
    ]


def events(
    start,
    end,
    uid=None,
    channel="",
    account="",
    caller="",
    model="",
    status="",
    settlement="",
):
    clauses = ["started_at BETWEEN ? AND ?"]
    args = [start, end]
    if channel:
        clauses.append("channel=?")
        args.append(channel)
    with db.connect() as conn:
        labels = legacy_callers(conn)
        if uid:
            label = next((name for name, owner in labels.items() if owner == uid), None)
            clauses.append(
                "(discord_id=? OR (COALESCE(discord_id,'')='' AND caller=?))"
            )
            args.extend([uid, label])
        blocked = diagnostics._known_secrets()
        names_by_uid = {
            r[0]: diagnostics.safe_caller_label(r[1], blocked=blocked)
            for r in conn.execute(
                "SELECT discord_id, name FROM managed_tokens WHERE source='user' AND discord_id IS NOT NULL"
            )
            if r[0] and r[1]
        }
        first = conn.execute("SELECT MIN(started_at) FROM call_events").fetchone()[0]
        rows = [
            json.loads(r[0])
            for r in conn.execute(
                "SELECT event_json FROM call_events WHERE "
                + " AND ".join(clauses)
                + " ORDER BY started_at DESC",
                args,
            )
        ]
    for r in rows:
        uid_val = r.get("discord_id")
        if not uid_val and r["caller"] in labels:
            r["discord_id"] = labels[r["caller"]]
        if (
            uid_val
            and r.get("caller") in (None, "", "default")
            and uid_val in names_by_uid
        ):
            r["caller"] = names_by_uid[uid_val]
    if not uid and start < (first or end):
        history = _history(start, min(first or end, end + 0.001))
        rows.extend(
            sorted(
                (r for r in history if not uid or r["discord_id"] == uid),
                key=lambda r: -r["started_at"],
            )
        )
    return [
        r
        for r in rows
        if (not channel or r["channel"] == channel)
        and (
            not account
            or r["account_id"] == account
            or any(a["account_id"] == account for a in r["attempts"])
        )
        and (
            not model
            or model.lower() in (r["requested_model"] + " " + r["base_model"]).lower()
        )
        and (
            not caller
            or caller.casefold()
            in (r["caller"] + " " + str(r["discord_id"] or "")).casefold()
        )
        and (not status or status == r["status"])
        and (
            not settlement
            or (
                r["settlement_status"] != "historical"
                and (settlement == "charged") == bool(r["settlement_delta"])
            )
        )
    ]


def groups(rows):
    result = {}
    for r in rows:
        uid = r["discord_id"] or r["caller"]
        item = result.setdefault(
            uid,
            {
                "caller": r["caller"],
                "discord_id": r["discord_id"],
                "requests": 0,
                "ok_count": 0,
                "error_count": 0,
                "charged_count": 0,
                "free_count": 0,
                "total_tokens": 0,
                "last_call_at": r["finished_at"],
            },
        )
        item["requests"] += 1
        item["ok_count" if r["status"] == "ok" else "error_count"] += 1
        if r["settlement_status"] != "historical":
            item["charged_count" if r["settlement_delta"] else "free_count"] += 1
        item["total_tokens"] += r["total_tokens"]
        item["last_call_at"] = max(item["last_call_at"], r["finished_at"])
    return sorted(result.values(), key=lambda r: -r["requests"])
