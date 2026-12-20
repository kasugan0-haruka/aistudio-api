"""GE `:8800` OpenAI channel proxy, streaming/non-streaming keepalive relay, and atomic key sync."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from anyio import CancelScope
from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from aistudio_api.config import heartbeat_interval, settings
from aistudio_api.infrastructure.config import get_configured_api_key_items
from aistudio_api.infrastructure.utils.logger import get_logger

from . import call_journal
from .diagnostics import (
    begin_live_activity,
    finish_live_activity,
    record_error_entry,
    record_failure_slot,
)
from .enforcer import (
    LeaseGuard,
    TokenLease,
    _combine_positive_limit,
    allows_any_ge_model,
    extract_token,
)
from .store import distribution_store

logger = get_logger("distribution.ge_channel")

GE_NO_TOOL_LABEL = "（不支持工具调用）"
_GE_ERROR_MARKERS = ("[upstream error]", "[Gemini Enterprise skipped this query:")

_models_cache: tuple[str, float, list[dict[str, Any]]] = ("", 0.0, [])
_ge_inflight = 0


def ge_inflight_count() -> int:
    return _ge_inflight


def reset_ge_cache() -> None:
    global _models_cache
    _models_cache = ("", 0.0, [])


def is_ge_model(model: str | None) -> bool:
    return isinstance(model, str) and model.strip().lower().startswith("ge/")


def strip_ge_model(model: str) -> str:
    raw = (model or "").strip()
    if raw.lower().startswith("ge/"):
        raw = raw[3:]
    return raw.removesuffix(GE_NO_TOOL_LABEL).removesuffix("(不支持工具调用)").strip()


def _has_available_ge_quota(
    *,
    unlimited_quota: bool,
    quota_requests: int,
    used_requests: int,
    model_quotas: dict[str, int],
    used_model_quotas: dict[str, int],
) -> bool:
    if unlimited_quota:
        if "ge/*" in model_quotas and int(used_model_quotas.get("ge/*", 0)) >= int(
            model_quotas["ge/*"]
        ):
            return any(
                p.strip().lower().startswith("ge/")
                and p.strip().lower() != "ge/*"
                and int(used_model_quotas.get(p, 0)) < int(lim)
                for p, lim in model_quotas.items()
            )
        if "*" in model_quotas and int(used_model_quotas.get("*", 0)) >= int(
            model_quotas["*"]
        ):
            return any(
                p.strip().lower().startswith("ge/")
                and int(used_model_quotas.get(p, 0)) < int(lim)
                for p, lim in model_quotas.items()
            )
        return True

    if quota_requests > 0 and not model_quotas:
        return used_requests < quota_requests

    if quota_requests == 0 and model_quotas:
        return any(
            allows_any_ge_model([str(p)])
            and int(used_model_quotas.get(p, 0)) < int(lim)
            for p, lim in model_quotas.items()
        )

    if quota_requests > 0 and model_quotas:
        if used_requests >= quota_requests:
            return False
        if "ge/*" in model_quotas and int(used_model_quotas.get("ge/*", 0)) >= int(
            model_quotas["ge/*"]
        ):
            return any(
                p.strip().lower().startswith("ge/")
                and p.strip().lower() != "ge/*"
                and int(used_model_quotas.get(p, 0)) < int(lim)
                for p, lim in model_quotas.items()
            )
        if "*" in model_quotas and int(used_model_quotas.get("*", 0)) >= int(
            model_quotas["*"]
        ):
            return any(
                p.strip().lower().startswith("ge/")
                and int(used_model_quotas.get(p, 0)) < int(lim)
                for p, lim in model_quotas.items()
            )
        return True

    return False


def _merge_funding_limits(limits: list[int]) -> int:
    if not limits or any(v <= 0 for v in limits):
        return 0
    return max(limits)


def _collect_ge_eligible_keys(now_ts: float | None = None) -> list[dict[str, Any]]:
    """Collect active permanent `api_keys` and GE-authorized `managed_tokens` allowed to use `ge/*`."""
    now = time.time() if now_ts is None else now_ts
    eligible: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in get_configured_api_key_items():
        key_val = str(item.get("key") or "").strip()
        if not key_val or key_val in seen or item.get("enabled", True) is False:
            continue
        grp = distribution_store.get_group(str(item.get("group_id") or "default"))
        if not grp["enabled"]:
            continue
        item_am = item.get("allowed_models")
        effective_am = (
            list(item_am)
            if isinstance(item_am, list) and item_am
            else list(grp["allowed_models"])
        )
        if allows_any_ge_model(effective_am):
            seen.add(key_val)
            eligible.append(
                {
                    "key": key_val,
                    "name": str(item.get("name") or "API Key"),
                    "rpm": _combine_positive_limit(
                        int(item.get("rpm_limit") or 0), int(grp["rpm_limit"] or 0)
                    ),
                    "max_concurrency": _combine_positive_limit(
                        int(item.get("max_concurrency") or 0),
                        int(grp["max_concurrency"] or 0),
                    ),
                    "quota_total": int(item.get("quota_requests") or 0),
                }
            )

    if distribution_store.exists_on_disk():
        for tok in distribution_store.list_unified_tokens():
            if tok.get("storage") != "sqlite":
                continue
            key_val = str(tok.get("key") or "").strip()
            if not key_val or key_val in seen or not tok.get("enabled", True):
                continue
            exp = tok.get("expires_at")
            if exp is not None and float(exp) <= now:
                continue
            grp = distribution_store.get_group(str(tok.get("group_id") or "default"))
            if not grp["enabled"]:
                continue
            tok_am = tok.get("allowed_models")
            base_am = (
                list(tok_am)
                if isinstance(tok_am, list) and tok_am
                else list(grp["allowed_models"])
            )
            base_rpm = _combine_positive_limit(
                int(tok.get("rpm_limit") or 0), int(grp["rpm_limit"] or 0)
            )
            base_conc = _combine_positive_limit(
                int(tok.get("max_concurrency") or 0), int(grp["max_concurrency"] or 0)
            )

            if tok.get("source") == "user":
                base_ge_ok = allows_any_ge_model(base_am) and _has_available_ge_quota(
                    unlimited_quota=bool(tok.get("unlimited_quota")),
                    quota_requests=int(tok.get("quota_requests") or 0),
                    used_requests=int(tok.get("used_requests") or 0),
                    model_quotas=dict(tok.get("model_quotas") or {}),
                    used_model_quotas=dict(tok.get("used_model_quotas") or {}),
                )
                ge_grants = [
                    g
                    for g in (tok.get("active_grants") or [])
                    if (g.get("expires_at") is None or float(g["expires_at"]) > now)
                    and not g.get("is_exhausted")
                    and allows_any_ge_model(g.get("allowed_models"))
                    and _has_available_ge_quota(
                        unlimited_quota=False,
                        quota_requests=int(g.get("quota_requests") or 0),
                        used_requests=int(g.get("used_requests") or 0),
                        model_quotas=dict(g.get("model_quotas") or {}),
                        used_model_quotas=dict(g.get("used_model_quotas") or {}),
                    )
                ]
                if not base_ge_ok and not ge_grants:
                    continue

                rpm_candidates: list[int] = []
                conc_candidates: list[int] = []
                if base_ge_ok:
                    rpm_candidates.append(base_rpm)
                    conc_candidates.append(base_conc)
                for g in ge_grants:
                    rpm_candidates.append(
                        _combine_positive_limit(base_rpm, int(g.get("rpm_limit") or 0))
                    )
                    conc_candidates.append(
                        _combine_positive_limit(
                            base_conc, int(g.get("max_concurrency") or 0)
                        )
                    )
                seen.add(key_val)
                eligible.append(
                    {
                        "key": key_val,
                        "name": str(tok.get("name") or "Player Key"),
                        "rpm": _merge_funding_limits(rpm_candidates),
                        "max_concurrency": _merge_funding_limits(conc_candidates),
                        "quota_total": 0,
                    }
                )
            elif allows_any_ge_model(base_am):
                seen.add(key_val)
                eligible.append(
                    {
                        "key": key_val,
                        "name": str(tok.get("name") or "Managed Key"),
                        "rpm": base_rpm,
                        "max_concurrency": base_conc,
                        "quota_total": 0,
                    }
                )

    for env_k in sorted(settings.api_keys):
        if env_k and env_k not in seen:
            seen.add(env_k)
            eligible.append(
                {
                    "key": env_k,
                    "name": "env-key",
                    "rpm": 0,
                    "max_concurrency": 0,
                    "quota_total": 0,
                }
            )

    return eligible


def sync_keys_to_ge() -> dict[str, Any]:
    """Atomically sync active GE-authorized PG keys into `ge-vps/config.json` (`managed_by: 'pg'`)."""
    reset_ge_cache()
    if not settings.ge_base_url:
        return {
            "ok": True,
            "skipped": True,
            "synced": 0,
            "reason": "同机 GE 通道未启用 (AISTUDIO_GE_BASE_URL=off)",
        }
    target = settings.ge_config_path
    if not target:
        return {
            "ok": True,
            "skipped": True,
            "synced": 0,
            "reason": "同机 GE 配置同步已关闭 (AISTUDIO_GE_CONFIG_PATH=off)",
        }
    path = Path(target)
    try:
        if not path.is_file():
            return {
                "ok": True,
                "skipped": True,
                "synced": 0,
                "reason": f"未找到同机 GE 配置文件 ({path})",
            }
        with ExitStack() as stack:
            if os.name == "posix":
                import fcntl

                dir_fd = os.open(path.parent, os.O_RDONLY)
                stack.callback(os.close, dir_fd)
                fcntl.flock(dir_fd, fcntl.LOCK_EX)

            eligible_items = _collect_ge_eligible_keys()
            pg_map = {item["key"]: item for item in eligible_items if item["key"]}
            st = path.stat()
            conf = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(conf, dict):
                return {
                    "ok": False,
                    "skipped": False,
                    "synced": 0,
                    "reason": "GE 配置文件根节点不是有效 JSON 对象",
                }

            raw_keys = conf.get("keys", [])
            existing_list = (
                [dict(k) for k in raw_keys if isinstance(k, dict)]
                if isinstance(raw_keys, list)
                else []
            )
            # Keep unmanaged GE keys + still-active PG-managed keys (copy dicts so in-place updates don't alias existing_list!)
            kept_keys = [
                dict(k)
                for k in existing_list
                if k.get("managed_by") != "pg" or str(k.get("key") or "") in pg_map
            ]
            by_secret = {str(k.get("key") or ""): k for k in kept_keys}
            used_names = {
                str(k.get("name") or "")
                for k in kept_keys
                if str(k.get("key") or "") not in pg_map
            }

            for secret, meta in pg_map.items():
                base_name = (str(meta["name"]).strip() or "API Key").replace("/", "_")
                candidate_name = base_name
                suffix_idx = 2
                while candidate_name in used_names:
                    candidate_name = f"{base_name} ({suffix_idx})"
                    suffix_idx += 1
                used_names.add(candidate_name)

                entry = by_secret.get(secret)
                if entry is None:
                    entry = {
                        "key": secret,
                        "enabled": True,
                        "note": "",
                        "used_offset": 0,
                        "created": datetime.now()
                        .astimezone()
                        .isoformat(timespec="seconds"),
                        "rpm": int(meta.get("rpm") or 0),
                        "max_concurrency": int(meta.get("max_concurrency") or 0),
                        "quota_daily": 0,
                        "quota_total": int(meta.get("quota_total") or 0),
                    }
                    kept_keys.append(entry)
                    by_secret[secret] = entry
                else:
                    entry["enabled"] = True
                    entry["rpm"] = int(meta.get("rpm") or 0)
                    entry["max_concurrency"] = int(meta.get("max_concurrency") or 0)
                    entry["quota_total"] = int(meta.get("quota_total") or 0)
                entry["name"] = candidate_name
                entry["managed_by"] = "pg"

            if kept_keys == existing_list:
                return {
                    "ok": True,
                    "skipped": False,
                    "synced": len(pg_map),
                    "reason": None,
                }

            conf["keys"] = kept_keys
            with tempfile.NamedTemporaryFile(
                "w", dir=path.parent, encoding="utf-8", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)
                stack.callback(tmp_path.unlink, missing_ok=True)
                json.dump(conf, tmp, indent=2, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
                if os.name == "posix":
                    with contextlib.suppress(OSError):
                        os.fchown(tmp.fileno(), st.st_uid, st.st_gid)
                    os.fchmod(tmp.fileno(), st.st_mode & 0o777)
            tmp_path.replace(path)
            return {
                "ok": True,
                "skipped": False,
                "synced": len(pg_map),
                "reason": None,
            }
    except Exception as exc:
        logger.warning("GE 密钥同步失败 (%s): %s", type(exc).__name__, exc)
        return {
            "ok": False,
            "skipped": False,
            "synced": 0,
            "reason": f"{type(exc).__name__}: {exc}",
        }


async def list_models() -> list[dict[str, Any]]:
    """Fetch GE `/v1/models` and expose as `ge/<id>（不支持工具调用）` (cached 60s ok / 5s fail)."""
    global _models_cache
    base = settings.ge_base_url
    if not base:
        return []
    now_mono = time.monotonic()
    if _models_cache[0] == base and now_mono < _models_cache[1]:
        return list(_models_cache[2])

    eligible = _collect_ge_eligible_keys()
    if not eligible:
        return []
    probe_key = next(
        (item["key"] for item in eligible if item["name"] == "owner-local"),
        eligible[0]["key"],
    )
    models: list[dict[str, Any]] = []
    try:
        async with (
            asyncio.timeout(2.0),
            httpx.AsyncClient(
                trust_env=False,
                timeout=httpx.Timeout(2.0, connect=0.5),
            ) as client,
        ):
            resp = await client.get(
                f"{base}/v1/models",
                headers={"Authorization": f"Bearer {probe_key}"},
            )
            resp.raise_for_status()
            raw_data = resp.json().get("data", [])
            if isinstance(raw_data, list):
                models = [
                    {
                        **item,
                        "id": f"ge/{strip_ge_model(str(item['id']))}{GE_NO_TOOL_LABEL}",
                        "owned_by": str(item.get("owned_by") or "gemini-enterprise"),
                    }
                    for item in raw_data
                    if isinstance(item, dict)
                    and isinstance(item.get("id"), str)
                    and item["id"].strip()
                ]
    except Exception:
        models = []

    _models_cache = (base, time.monotonic() + (60.0 if models else 5.0), models)
    return list(models)


def _estimate_tokens(byte_len: int) -> int:
    return (byte_len + 3) // 4


class GEChatRelayResponse(Response):
    """ASGI response relaying `/v1/chat/completions` to GE `:8800` with keepalive & fault-free billing."""

    def __init__(
        self,
        request: Request,
        payload: dict[str, Any],
        token_lease: TokenLease,
    ) -> None:
        super().__init__(background=BackgroundTask(token_lease.release))
        self._guard = LeaseGuard(token_lease)
        bare_model = strip_ge_model(str(payload.get("model") or ""))
        self.raw_payload = payload
        self.payload = {**payload, "model": bare_model}
        self.bare_model = bare_model
        self.model = f"ge/{bare_model}" if bare_model else "ge/"
        self.lease = token_lease
        self.caller = (
            None
            if token_lease.policy.is_anonymous
            else (token_lease.policy.caller or "default")
        )
        self.path = request.url.path
        self.token = extract_token(request)
        self.stream = bool(payload.get("stream"))
        self.started_mono = time.monotonic()
        self.status = "aborted"
        self.status_code = 200
        self.error: str | None = None
        self.error_code: str | None = None
        self.usage: dict[str, int] = {}
        self.output_bytes = 0
        self.saw_visible = False
        self._marker_tail = ""

    def _resolve_forward_token(self) -> str | None:
        if self.token and self.token != settings.web_password:
            return self.token
        eligible = _collect_ge_eligible_keys()
        if eligible and (self.lease.policy.is_admin or self.lease.policy.is_anonymous):
            return eligible[0]["key"]
        return None

    def _record_failure(
        self, status: int, body: str, code: str = "ge_upstream_error"
    ) -> None:
        if self.error:
            return
        self.status = "error"
        self.status_code = status
        self.error_code = code
        safe_body = body.replace(self.token, "***") if self.token else body
        hint = "此客户端 Key 可能尚未同步至 ge-vps。" if status == 401 else ""
        self.error = hint + (safe_body or f"GE-VPS HTTP {status}")
        dur_ms = (time.monotonic() - self.started_mono) * 1000.0
        record_error_entry(
            path=self.path,
            status=status,
            message=self.error[:500],
            code=code,
            model=self.model,
            caller=self.caller,
            account_id="GE-VPS",
            duration_ms=dur_ms,
            upstream_body=safe_body,
            source="ge-vps",
        )
        record_failure_slot(
            failure_kind="stream_error"
            if self.stream and status == 200
            else "http_error",
            caller=self.caller,
            protocol="openai",
            path=self.path,
            requested_model=str(self.raw_payload.get("model") or self.model),
            resolved_model=self.model,
            stream=self.stream,
            duration_ms=dur_ms,
            http_status=status,
            error_code=code,
            error_message=self.error,
            account_id="GE-VPS",
            request_payload=self.raw_payload,
            upstream_body=safe_body,
        )

    def _observe_event(self, event: dict[str, Any]) -> None:
        raw_usage = event.get("usage")
        if isinstance(raw_usage, dict):
            for k, v in raw_usage.items():
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    self.usage[k] = v
        if event.get("error"):
            err_obj = event["error"]
            msg = (
                str(err_obj.get("message") or err_obj)
                if isinstance(err_obj, dict)
                else str(err_obj)
            )
            self._record_failure(
                self.status_code if self.status_code >= 400 else 502,
                msg,
                "ge_stream_error",
            )
        choices = event.get("choices")
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            msg = choice.get("delta") or choice.get("message")
            if not isinstance(msg, dict):
                continue
            if msg.get("tool_calls") or msg.get("function_call"):
                self.saw_visible = True
            for field_name in ("content", "reasoning_content"):
                text = msg.get(field_name)
                if isinstance(text, str) and text:
                    call_journal.first_token()
                    self.output_bytes += len(text.encode("utf-8"))
                    if field_name == "content":
                        if text.strip():
                            self.saw_visible = True
                        sample = self._marker_tail + text
                        if any(marker in sample for marker in _GE_ERROR_MARKERS):
                            self._record_failure(
                                self.status_code, sample, "ge_content_error"
                            )
                        tail_len = max(len(m) for m in _GE_ERROR_MARKERS) - 1
                        self._marker_tail = sample[-tail_len:]

    async def _iter_sse_with_keepalive(
        self, upstream: httpx.Response
    ) -> AsyncIterator[bytes]:
        interval = heartbeat_interval("AISTUDIO_SSE_KEEPALIVE_INTERVAL", 15.0)
        pending = b""
        at_event_boundary = True
        done = False
        byte_iter = upstream.aiter_bytes().__aiter__()
        next_task: asyncio.Task[bytes] | None = None

        async def _next_chunk() -> bytes:
            return await byte_iter.__anext__()

        def _inspect_line(raw_line: bytes) -> None:
            nonlocal done
            line = raw_line.rstrip(b"\r")
            if not line.startswith(b"data:"):
                return
            data = line[5:].strip()
            if data == b"[DONE]":
                done = True
            elif data:
                try:
                    parsed = json.loads(data)
                    if isinstance(parsed, dict):
                        self._observe_event(parsed)
                except ValueError:
                    self._record_failure(
                        self.status_code,
                        "GE-VPS SSE 数据格式异常",
                        "ge_stream_error",
                    )

        try:
            while True:
                if next_task is None:
                    next_task = asyncio.create_task(_next_chunk())
                if interval > 0:
                    finished, _ = await asyncio.wait([next_task], timeout=interval)
                    if not finished:
                        # Only emit SSE heartbeat between complete `\n\n`-terminated events, NEVER mid-line!
                        if at_event_boundary and not pending:
                            yield b": keepalive\n\n"
                        continue
                else:
                    await asyncio.wait([next_task])
                try:
                    chunk = next_task.result()
                except StopAsyncIteration:
                    next_task = None
                    break
                next_task = None
                if not chunk:
                    continue

                buf = pending + chunk
                last_nl = buf.rfind(b"\n")
                if last_nl == -1:
                    pending = buf
                    at_event_boundary = False
                    continue

                complete_block = buf[: last_nl + 1]
                pending = buf[last_nl + 1 :]
                lines = complete_block.split(b"\n")[:-1]
                for raw_line in lines:
                    _inspect_line(raw_line)
                at_event_boundary = (
                    not pending and bool(lines) and lines[-1].rstrip(b"\r") == b""
                )
                yield complete_block

            if pending:
                _inspect_line(pending)
                yield pending

            if not done and not self.error:
                self._record_failure(
                    self.status_code, "GE-VPS 流在 [DONE] 前结束", "ge_incomplete"
                )
        except httpx.HTTPError as exc:
            self._record_failure(
                self.status_code, f"{type(exc).__name__}: {exc}", "ge_stream_error"
            )
        finally:
            if next_task is not None:
                with CancelScope(shield=True):
                    next_task.cancel()
                    await asyncio.gather(next_task, return_exceptions=True)

    async def _forward(self, send: Send) -> Response | None:
        base = settings.ge_base_url

        def _reject(code: int, message: str) -> Response:
            self._record_failure(code, message, "ge_request_error")
            return JSONResponse(
                {
                    "error": {
                        "message": message,
                        "type": "invalid_request_error",
                        "code": code,
                    }
                },
                status_code=code,
            )

        if not base:
            return _reject(404, "GE-VPS 通道未启用")
        if not self.bare_model:
            return _reject(400, "ge/ 后缺少模型名称")
        fwd_token = self._resolve_forward_token()
        if not fwd_token:
            return _reject(403, "GE-VPS 需要有效的客户端 API Key")

        sent = False
        try:
            async with (
                httpx.AsyncClient(
                    trust_env=False, timeout=httpx.Timeout(600.0, connect=3.0)
                ) as client,
                client.stream(
                    "POST",
                    f"{base}/v1/chat/completions",
                    json=self.payload,
                    headers={"Authorization": f"Bearer {fwd_token}"},
                ) as upstream,
            ):
                self.status_code = upstream.status_code
                if self.stream and upstream.is_success:
                    stream_resp = StreamingResponse(
                        self._iter_sse_with_keepalive(upstream),
                        status_code=self.status_code,
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-cache",
                            "X-Accel-Buffering": "no",
                        },
                    )
                    sent = True
                    await stream_resp.stream_response(send)
                    return None

                body = await upstream.aread()
                if upstream.is_success:
                    try:
                        parsed = json.loads(body)
                        if isinstance(parsed, dict):
                            self._observe_event(parsed)
                        else:
                            self._record_failure(502, "GE-VPS 返回非对象 JSON")
                    except ValueError:
                        self._record_failure(502, "GE-VPS 返回无效 JSON")
                else:
                    self._record_failure(
                        self.status_code,
                        body.decode("utf-8", errors="replace"),
                    )
                headers = {
                    k: v
                    for k, v in upstream.headers.items()
                    if k.lower() in ("content-type", "retry-after")
                }
                return Response(
                    content=body, status_code=self.status_code, headers=headers
                )
        except Exception as exc:
            if sent and isinstance(exc, (OSError, ClientDisconnect)):
                raise
            err_status = 504 if isinstance(exc, httpx.TimeoutException) else 502
            self._record_failure(
                self.status_code if sent else err_status,
                f"{type(exc).__name__}: {exc}",
            )
            if not sent:
                return JSONResponse(
                    {
                        "error": {
                            "message": "GE-VPS 上游请求失败",
                            "type": "upstream_error",
                            "code": err_status,
                        }
                    },
                    status_code=err_status,
                )
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        global _ge_inflight
        act_id: str | None = None
        inflight_inc = False

        async def _watch_disconnect() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        started_headers = False

        async def _relay_send(message: Message) -> None:
            nonlocal started_headers
            await send(message)
            if message["type"] == "http.response.start":
                started_headers = True

        try:
            act_id = begin_live_activity(
                model=self.model,
                caller=self.caller,
                account_id="GE-VPS",
                protocol="openai",
                stream=self.stream,
            )
            _ge_inflight += 1
            inflight_inc = True
            interval = (
                0.0
                if self.stream
                else heartbeat_interval("AISTUDIO_SSE_KEEPALIVE_INTERVAL", 15.0)
            )
            wait_timeout: float | None = min(10.0, interval) if interval > 0 else None
            relay_task = asyncio.create_task(self._forward(_relay_send))
            disc_task = asyncio.create_task(_watch_disconnect())
            try:
                while True:
                    done, pending = await asyncio.wait(
                        (relay_task, disc_task),
                        timeout=wait_timeout,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if done:
                        break
                    if not started_headers:
                        await _relay_send(
                            {
                                "type": "http.response.start",
                                "status": 200,
                                "headers": [
                                    (b"content-type", b"application/json"),
                                    (b"cache-control", b"no-cache"),
                                    (b"x-accel-buffering", b"no"),
                                ],
                            }
                        )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"\n",
                            "more_body": True,
                        }
                    )
                    wait_timeout = interval
                for p_task in pending:
                    p_task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            except BaseException:
                for t in (relay_task, disc_task):
                    if not t.done():
                        t.cancel()
                with CancelScope(shield=True):
                    await asyncio.gather(relay_task, disc_task, return_exceptions=True)
                raise

            if relay_task not in done:
                if not started_headers:
                    await Response(status_code=499)(scope, receive, send)
                return

            result_resp = relay_task.result()
            if result_resp is not None:
                if not started_headers:
                    await result_resp(scope, receive, send)
                else:
                    body_bytes = bytes(result_resp.body)
                    if not (200 <= result_resp.status_code < 300):
                        body_bytes = bytes(
                            JSONResponse(
                                {
                                    "error": {
                                        "message": self.error or "GE-VPS error",
                                        "type": "api_error",
                                        "code": result_resp.status_code,
                                    }
                                }
                            ).body
                        )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": body_bytes,
                            "more_body": False,
                        }
                    )
            if not self.error and 200 <= self.status_code < 300 and self.saw_visible:
                self.status = "ok"
            elif (
                not self.error
                and 200 <= self.status_code < 300
                and not self.saw_visible
            ):
                self._record_failure(
                    502, "GE-VPS 未返回可见正文内容", "ge_empty_output"
                )
        except (OSError, ClientDisconnect):
            pass
        finally:
            if inflight_inc:
                _ge_inflight = max(0, _ge_inflight - 1)
            succeeded = self.status == "ok" and not self.error and self.saw_visible
            self.lease.settle(succeeded)

            if act_id is not None:
                prompt_tok = self.usage.get("prompt_tokens", 0)
                messages = self.payload.get("messages")
                if not prompt_tok and isinstance(messages, list):
                    prompt_tok = _estimate_tokens(
                        sum(
                            len(str(m.get("content") or "").encode("utf-8"))
                            for m in messages
                            if isinstance(m, dict)
                        )
                    )
                comp_tok = self.usage.get("completion_tokens") or _estimate_tokens(
                    self.output_bytes
                )
                finish_live_activity(
                    act_id,
                    status=self.status,
                    http_status=499 if self.status == "aborted" else self.status_code,
                    prompt_tokens=prompt_tok,
                    completion_tokens=comp_tok,
                    reasoning_tokens=self.usage.get("reasoning_tokens", 0),
                    cached_tokens=self.usage.get("cached_tokens", 0),
                    total_tokens=self.usage.get("total_tokens", prompt_tok + comp_tok),
                    error=self.error,
                    account_id="GE-VPS",
                )


def forward_chat_completion(
    request: Request,
    payload: dict[str, Any],
    token_lease: TokenLease,
) -> Response:
    return GEChatRelayResponse(request, payload, token_lease)
