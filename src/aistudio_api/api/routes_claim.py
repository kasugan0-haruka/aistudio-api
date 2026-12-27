"""Public player Discord OAuth2 verification, `/claim` portal, and lottery signup endpoints."""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import html
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from aistudio_api.config import settings
from aistudio_api.distribution import (
    enforcer,
    ge_channel,
    issuance,
    lottery,
    public_pool,
)
from aistudio_api.distribution.client_meta import (
    ClientMetadata,
    extract_client_metadata,
)
from aistudio_api.distribution.evidence import portal, snapshots
from aistudio_api.distribution.store import (
    distribution_store,
    is_player_ip,
    record_user_ip_in_tx,
)

router = APIRouter(prefix="/claim", tags=["claim"])

_DISCORD_API = "https://discord.com/api/v10"
_COOKIE_STATE = "claim_state"
_COOKIE_SESSION = "claim_session"
_COOKIE_PREAUTH = "kasu_claim_preauth"
_COOKIE_DEVICE = "kasu_claim_did"
_PREAUTH_TTL = 86400
_DEVICE_TTL = 180 * 86400
_SESSION_TTL_SECONDS = 14 * 86400
_VERIFY_TTL_DAYS = lottery.DEFAULT_VERIFY_TTL_DAYS
_EPHEMERAL_SECRET = secrets.token_bytes(32)

_PORTAL_DIR = Path(__file__).resolve().parents[1] / "static" / "portal"

_PORTAL_MEDIA_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json",
}

_PLACEHOLDER_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>公益分发与抽奖中心</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; display: grid; place-items: center; min-height: 100vh; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 14px; padding: 28px 32px; max-width: 460px; box-shadow: 0 12px 32px rgba(0,0,0,.35); }
    h1 { font-size: 1.25rem; margin: 0 0 10px; }
    p { color: #94a3b8; line-height: 1.6; margin: 0 0 18px; font-size: .95rem; }
    a { display: inline-block; background: #3b82f6; color: #fff; text-decoration: none; padding: 9px 16px; border-radius: 8px; font-weight: 600; font-size: .9rem; }
  </style>
</head>
<body>
  <div class="card">
    <h1>公益分发与定时抽奖中心</h1>
    <p>后端接口已就绪（<code>/claim/status</code>）。当前未自动创建任何默认抽奖任务，请等待管理员发布奖池。</p>
    <a href="/claim/login">使用 Discord 登录认证</a>
  </div>
</body>
</html>
"""


def is_discord_oauth_configured() -> bool:
    return all(
        val.strip()
        for val in (
            settings.discord_client_id,
            settings.discord_client_secret,
            settings.discord_redirect_uri,
            settings.discord_guild_id,
            settings.discord_verified_role_id,
        )
    )


def _session_secret() -> bytes:
    if settings.claim_session_secret and settings.claim_session_secret.strip():
        return settings.claim_session_secret.strip().encode("utf-8")
    if settings.web_password and settings.web_password.strip():
        return hmac.digest(
            settings.web_password.encode("utf-8"),
            b"aistudio-claim-session-v4",
            "sha256",
        )
    return _EPHEMERAL_SECRET


def sign_claim_cookie(purpose: str, value: str, ts: float | None = None) -> str:
    now = time.time() if ts is None else ts
    payload = f"{value}.{int(now * 1000)}"
    sig = hmac.digest(
        _session_secret(), f"{purpose}:{payload}".encode(), "sha256"
    ).hex()
    return f"{payload}.{sig}"


def read_claim_cookie(
    purpose: str, token: str, ttl_seconds: int, *, now_ts: float | None = None
) -> str | None:
    limit = 3800 if purpose == _COOKIE_PREAUTH else 512
    if not token or not token.isascii() or len(token) > limit:
        return None
    payload, _, signature = token.rpartition(".")
    value, _, ts_str = payload.rpartition(".")
    if not value or not ts_str.isdecimal():
        return None
    expected = hmac.digest(
        _session_secret(), f"{purpose}:{payload}".encode(), "sha256"
    ).hex()
    if not hmac.compare_digest(signature, expected):
        return None
    now = time.time() if now_ts is None else now_ts
    age_ms = int(now * 1000) - int(ts_str)
    if 0 <= age_ms < ttl_seconds * 1000:
        return value
    return None


def _set_claim_cookie(
    response: Response,
    request: Request,
    name: str,
    value: str,
    ttl_seconds: int,
) -> None:
    secure = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip()
        == "https"
    )
    response.set_cookie(
        key=name,
        value=sign_claim_cookie(name, value),
        max_age=ttl_seconds,
        path="/claim",
        httponly=True,
        secure=secure,
        samesite="lax",
    )


def get_session_discord_id(request: Request) -> str | None:
    raw = request.cookies.get(_COOKIE_SESSION, "")
    return read_claim_cookie(_COOKIE_SESSION, raw, _SESSION_TTL_SECONDS)


def _problem_html(request: Request, message: str, status_code: int) -> Response:
    safe_msg = html.escape(message)
    resp = HTMLResponse(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<p>{safe_msg}</p><a href="/claim">返回领卡中心</a>',
        status_code=status_code,
    )
    resp.delete_cookie(_COOKIE_STATE, path="/claim")
    if request.url.path == "/claim/login":
        return _portal_response(request, resp)
    _device_id(request, resp)
    return resp


def _device_id(request: Request, response: Response) -> str:
    did = read_claim_cookie(
        _COOKIE_DEVICE, request.cookies.get(_COOKIE_DEVICE, ""), _DEVICE_TTL
    )
    if not did or not re.fullmatch(r"did_[0-9a-f]{24}", did):
        did = "did_" + secrets.token_hex(12)
        _set_claim_cookie(response, request, _COOKIE_DEVICE, did, _DEVICE_TTL)
    return did


def add_observation_metadata(
    request: Request, did: str, meta: ClientMetadata, fields: dict
) -> None:
    fields.update(
        cookie_did=did,
        gateway_ip=meta.ip,
        country=meta.country,
        user_agent=meta.user_agent,
    )
    for hint, key in (
        ("arch", "architecture"),
        ("bitness", "bitness"),
        ("model", "model"),
        ("platform-version", "platform_version"),
        ("wow64", "wow64"),
        ("form-factors", "form_factors"),
        ("full-version-list", "full_version_list"),
    ):
        raw = request.headers.get("sec-ch-ua-" + hint, "").strip()
        if not raw or key in fields:
            continue
        if key == "wow64":
            if raw in {"?0", "?1"}:
                fields[key] = raw == "?1"
        elif key in {"form_factors", "full_version_list"}:
            fields[key] = [
                part.strip().strip('"') if key == "form_factors" else part.strip()
                for part in raw.split(",")
                if part.strip()
            ]
        else:
            fields[key] = raw.strip('"')


def _bind_pending(request: Request, uid: str, did: str, meta: ClientMetadata) -> None:
    if fields := portal.pending(did):
        add_observation_metadata(request, did, meta, fields)
        snapshots.submit(uid, fields)


def _preauth_points(request: Request, now: float) -> list[dict[str, Any]]:
    raw = read_claim_cookie(
        _COOKIE_PREAUTH,
        request.cookies.get(_COOKIE_PREAUTH, ""),
        _PREAUTH_TTL,
        now_ts=now,
    )
    if not raw:
        return []
    try:
        points = json.loads(base64.urlsafe_b64decode(raw))
    except ValueError:
        return []
    if not isinstance(points, list):
        return []
    # Cookie 每次合并都会续期，单个观测点仍以原始时间为准。
    return [
        p
        for p in points[-5:]
        if isinstance(p, dict)
        and isinstance(p.get("ip"), str)
        and is_player_ip(p["ip"])
        and isinstance(p.get("ts"), (int, float))
        and 0 <= now - p["ts"] < _PREAUTH_TTL
        and isinstance(p.get("country"), str)
        and isinstance(p.get("ua"), str)
    ]


def _update_preauth(
    request: Request,
    response: Response,
    uid: str | None,
    meta: ClientMetadata,
    now: float,
) -> None:
    if uid:
        if _COOKIE_PREAUTH not in request.cookies:
            return
        points = _preauth_points(request, now)
        if points:
            with distribution_store.connect() as conn, conn:
                for p in points:
                    record_user_ip_in_tx(
                        conn,
                        uid,
                        p["ip"],
                        "pre_auth",
                        p["ts"],
                        country=p["country"],
                        user_agent=p["ua"],
                    )
        response.delete_cookie(_COOKIE_PREAUTH, path="/claim")
    elif is_player_ip(meta.ip):
        by_ip = {p["ip"]: p for p in _preauth_points(request, now)}
        previous = by_ip.pop(meta.ip, {})
        points = list(by_ip.values())
        points.append(
            {
                "ip": meta.ip,
                "country": meta.country or previous.get("country", ""),
                "ua": meta.user_agent[:160] or previous.get("ua", ""),
                "ts": now,
            }
        )
        data = json.dumps(
            points[-5:], ensure_ascii=False, separators=(",", ":")
        ).encode()
        value = base64.urlsafe_b64encode(data).decode("ascii")
        _set_claim_cookie(response, request, _COOKIE_PREAUTH, value, _PREAUTH_TTL)


def _portal_response(request: Request, response: Response) -> Response:
    _device_id(request, response)
    uid = get_session_discord_id(request)
    now = time.time()
    if uid and not distribution_store.get_verified_user(
        uid, verify_ttl_days=_VERIFY_TTL_DAYS, now_ts=now, read_only=True
    ):
        uid = None
    _update_preauth(request, response, uid, extract_client_metadata(request), now)
    return response


_join_attempts: OrderedDict[tuple[str, str], tuple[float, int]] = OrderedDict()
_rate_lock = threading.Lock()


def reset_claim_rate_limits() -> None:
    portal.clear_pending()
    with _rate_lock:
        _join_attempts.clear()


def _check_join_rate_limit(client_ip: str, uid: str | None) -> None:
    now = time.time()
    checks: list[tuple[str, str, int]] = [("ip", client_ip, 60)]
    if uid:
        checks.append(("user", uid, 10))
    with _rate_lock:
        for kind, identifier, limit in checks:
            key = (kind, identifier)
            start, count = _join_attempts.pop(key, (now, 0))
            if now - start >= 10.0 or now < start:
                start, count = now, 0
            _join_attempts[key] = (start, count + 1)
            if len(_join_attempts) > 8192:
                _join_attempts.popitem(last=False)
            if count >= limit:
                raise HTTPException(status_code=429, detail="操作过于频繁，请稍后再试")


_PORTAL_GZIP_EXTS = {".html", ".js", ".css", ".svg"}
_VERSION_PARAM_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_portal_gzip_cache: dict[str, tuple[int, int, str, bytes]] = {}
_portal_gzip_lock = threading.Lock()


def _negotiate_portal_encoding(accept_enc: str | None) -> str | None:
    if accept_enc is None or not accept_enc.strip():
        return "identity"
    gzip_q: float | None = None
    ident_q: float | None = None
    star_q: float | None = None
    for part in accept_enc.split(","):
        item = part.strip()
        if not item:
            continue
        segs = [s.strip() for s in item.split(";")]
        coding = segs[0].lower()
        q = 1.0
        for param in segs[1:]:
            if param.lower().startswith("q="):
                try:
                    q = max(0.0, min(1.0, float(param[2:].strip())))
                except ValueError:
                    q = 0.0
        if coding in ("gzip", "x-gzip"):
            gzip_q = q if gzip_q is None else max(gzip_q, q)
        elif coding == "identity":
            ident_q = q if ident_q is None else max(ident_q, q)
        elif coding == "*":
            star_q = q if star_q is None else max(star_q, q)
    eff_gzip = gzip_q if gzip_q is not None else (star_q if star_q is not None else 0.0)
    eff_ident = (
        ident_q if ident_q is not None else (star_q if star_q is not None else 1.0)
    )
    if eff_gzip <= 0.0 and eff_ident <= 0.0:
        return None
    if eff_gzip > 0.0 and eff_gzip >= eff_ident:
        return "gzip"
    return "identity"


def _etag_matches(header_val: str | None, etag: str) -> bool:
    if not header_val or not etag:
        return False
    raw = header_val.strip()
    if raw == "*":
        return True
    target = etag[2:] if etag.startswith("W/") else etag
    for item in raw.split(","):
        tok = item.strip()
        if tok.startswith("W/"):
            tok = tok[2:]
        if tok == target:
            return True
    return False


def _cached_portal_text_gzip(
    candidate: Path, st_mtime_ns: int, st_size: int
) -> tuple[str, bytes]:
    key = str(candidate)
    with _portal_gzip_lock:
        hit = _portal_gzip_cache.get(key)
        if hit and hit[0] == st_mtime_ns and hit[1] == st_size:
            return hit[2], hit[3]
    raw = candidate.read_bytes()
    gz = gzip.compress(raw, compresslevel=6, mtime=0)
    etag = f'"{hashlib.sha256(gz).hexdigest()[:32]}-gz"'
    with _portal_gzip_lock:
        if len(_portal_gzip_cache) >= 32:
            _portal_gzip_cache.clear()
        _portal_gzip_cache[key] = (st_mtime_ns, st_size, etag, gz)
    return etag, gz


def _serve_portal_static(
    relative_path: str, request: Request | None = None
) -> Response:
    root = _PORTAL_DIR.resolve()
    candidate = (root / relative_path).resolve()
    suffix = candidate.suffix.lower()
    if (
        not candidate.is_relative_to(root)
        or not candidate.is_file()
        or candidate.is_symlink()
        or suffix == ".html"
    ):
        raise HTTPException(status_code=404, detail="Static resource not found")
    st = candidate.stat()
    media_type = _PORTAL_MEDIA_TYPES.get(suffix)
    v_param = request.query_params.get("v", "") if request is not None else ""
    cache_control = (
        "public, max-age=31536000, immutable"
        if _VERSION_PARAM_RE.match(v_param)
        else "public, max-age=86400"
    )
    if request is not None and suffix in _PORTAL_GZIP_EXTS:
        if "range" in request.headers:
            resp = FileResponse(candidate, media_type=media_type, stat_result=st)
            resp.headers["Cache-Control"] = cache_control
            resp.headers["Vary"] = "Accept-Encoding"
            return resp
        chosen = _negotiate_portal_encoding(request.headers.get("accept-encoding"))
        if chosen is None:
            return Response(status_code=406, headers={"Vary": "Accept-Encoding"})
        if chosen == "gzip":
            etag, gz = _cached_portal_text_gzip(candidate, st.st_mtime_ns, st.st_size)
            if _etag_matches(request.headers.get("if-none-match"), etag):
                return Response(
                    status_code=304,
                    headers={
                        "Cache-Control": cache_control,
                        "ETag": etag,
                        "Vary": "Accept-Encoding",
                    },
                )
            return Response(
                content=gz,
                media_type=media_type,
                headers={
                    "Cache-Control": cache_control,
                    "Content-Encoding": "gzip",
                    "ETag": etag,
                    "Vary": "Accept-Encoding",
                },
            )
        resp = FileResponse(candidate, media_type=media_type, stat_result=st)
        resp.headers["Cache-Control"] = cache_control
        resp.headers["Vary"] = "Accept-Encoding"
        if _etag_matches(
            request.headers.get("if-none-match"), resp.headers.get("etag", "")
        ):
            return Response(
                status_code=304,
                headers={
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower()
                    in ("cache-control", "etag", "last-modified", "expires", "vary")
                },
            )
        return resp
    resp = FileResponse(candidate, media_type=media_type, stat_result=st)
    resp.headers["Cache-Control"] = cache_control
    if request is not None and _etag_matches(
        request.headers.get("if-none-match"), resp.headers.get("etag", "")
    ):
        return Response(
            status_code=304,
            headers={
                k: v
                for k, v in resp.headers.items()
                if k.lower()
                in ("cache-control", "etag", "last-modified", "expires", "vary")
            },
        )
    return resp


def _derive_public_v1_base_url(request: Request) -> str:
    proto = (
        (request.headers.get("x-forwarded-proto") or request.url.scheme or "http")
        .split(",", 1)[0]
        .strip()
    )
    host = (
        (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
            or f"localhost:{settings.port}"
        )
        .split(",", 1)[0]
        .strip()
    )
    return f"{proto}://{host}/v1"


def build_claim_status(
    request: Request, response: Response | None = None, *, now_ts: float | None = None
) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    uid = get_session_discord_id(request)
    has_cookie = _COOKIE_SESSION in request.cookies
    user_record = (
        distribution_store.get_verified_user(
            uid, verify_ttl_days=_VERIFY_TTL_DAYS, now_ts=now, read_only=True
        )
        if uid
        else None
    )
    authenticated = uid is not None
    verified = user_record is not None
    needs_reverify = bool((uid and not verified) or (has_cookie and not verified))
    meta = extract_client_metadata(request)
    device_id = ""
    if response is not None:
        device_id = _device_id(request, response)
        _update_preauth(request, response, uid if verified else None, meta, now)
        if uid and verified:
            _bind_pending(request, uid, device_id, meta)

    active_keys: list[dict[str, Any]] = []
    primary_key: str | None = None
    key_disabled = False
    user_info: dict[str, str] | None = None
    user_roles: list[str] = []

    public_pool.tick_public_pool_scheduler(now_ts=now)
    if user_record is not None and uid is not None:
        # Only verified requests advance lottery draws before loading keys.
        lottery.tick_lottery_scheduler(now_ts=now)
        user_info = {
            "discord_id": user_record["discord_id"],
            "username": user_record["username"],
            "display_name": user_record["display_name"],
        }
        user_roles = list(user_record["roles"])
        personal_tok = distribution_store.ensure_user_personal_token(
            discord_id=uid,
            username=user_record["username"],
            display_name=user_record["display_name"],
            roles=user_roles,
            now_ts=now,
            client_ip=meta.ip,
            country=meta.country,
            user_agent=meta.user_agent,
            device_id=device_id,
        )
        if personal_tok["enabled"] and not personal_tok["is_expired"]:
            primary_key = str(personal_tok["key"])
            key_disabled = False
            raw_keys = distribution_store.list_user_active_keys(uid, now_ts=now)
            for item in raw_keys:
                active_keys.append(
                    {
                        "key": item["key"],
                        "masked_key": item["masked_key"],
                        "name": item["name"],
                        "source": item["source"],
                        "pool_id": item["pool_id"],
                        "pool_title": item["pool_title"],
                        "allowed_models": item["allowed_models"] or ["*"],
                        "unlimited_quota": item["unlimited_quota"],
                        "quota_requests": item["quota_requests"],
                        "used_requests": item["used_requests"],
                        "model_quotas": item["model_quotas"],
                        "used_model_quotas": item["used_model_quotas"],
                        "rpm_limit": item["rpm_limit"],
                        "max_concurrency": item["max_concurrency"],
                        "created_at": item["created_at"],
                        "expires_at": item["expires_at"],
                        "active_grants": item["active_grants"],
                    }
                )
        else:
            primary_key = None
            key_disabled = True

    pools = lottery.list_public_pools(
        discord_id=uid if verified else None,
        user_verified=verified,
        user_roles=user_roles,
        now_ts=now,
    )

    return {
        "oauth_configured": is_discord_oauth_configured(),
        "authenticated": authenticated,
        "verified": verified,
        "needs_reverify": needs_reverify,
        "server_now": now,
        "user": user_info,
        "base_url": _derive_public_v1_base_url(request),
        "active_keys": active_keys,
        "primary_key": primary_key,
        "key_disabled": key_disabled,
        "pools": pools,
        "public_pool": public_pool.snapshot(uid if verified else None, now_ts=now),
    }


@router.get("", response_model=None)
@router.get("/", include_in_schema=False, response_model=None)
async def claim_portal_page(request: Request) -> Response:
    index_file = _PORTAL_DIR / "index.html"
    if index_file.is_file() and not index_file.is_symlink():
        st = index_file.stat()
        chosen = (
            "identity"
            if "range" in request.headers
            else _negotiate_portal_encoding(request.headers.get("accept-encoding"))
        )
        if chosen == "gzip":
            _, gz = _cached_portal_text_gzip(index_file, st.st_mtime_ns, st.st_size)
            resp = Response(
                content=gz,
                media_type="text/html; charset=utf-8",
                headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
            )
        else:
            resp = FileResponse(
                index_file, media_type="text/html; charset=utf-8", stat_result=st
            )
            resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    else:
        resp = HTMLResponse(_PLACEHOLDER_HTML)
    resp.headers["Accept-CH"] = (
        "Sec-CH-UA, Sec-CH-UA-Mobile, Sec-CH-UA-Platform, Sec-CH-UA-Arch, "
        "Sec-CH-UA-Bitness, Sec-CH-UA-Full-Version-List, Sec-CH-UA-Model, "
        "Sec-CH-UA-Platform-Version, Sec-CH-UA-WoW64, Sec-CH-UA-Form-Factors"
    )
    return _portal_response(request, resp)


@router.get("/probe.js", include_in_schema=False)
async def claim_probe_js(request: Request) -> Response:
    return _serve_portal_static("probe.js", request)


@router.get("/rain.js", include_in_schema=False)
async def claim_rain_js(request: Request) -> Response:
    return _serve_portal_static("rain.js", request)


@router.get("/assets/{asset_path:path}", include_in_schema=False)
async def claim_portal_asset(asset_path: str, request: Request) -> Response:
    if not asset_path or "\\" in asset_path:
        raise HTTPException(status_code=404, detail="Static resource not found")
    if (_PORTAL_DIR / "assets" / asset_path).is_file():
        return _serve_portal_static(f"assets/{asset_path}", request)
    return _serve_portal_static(asset_path, request)


@router.get("/login")
async def claim_discord_login(request: Request) -> Response:
    if not is_discord_oauth_configured():
        return _problem_html(request, "Discord 认证暂未配置开放，请稍后再来。", 503)
    state = secrets.token_urlsafe(32)
    params = urlencode(
        {
            "client_id": settings.discord_client_id,
            "response_type": "code",
            "redirect_uri": settings.discord_redirect_uri,
            "scope": "identify guilds.members.read",
            "state": state,
        },
        quote_via=quote,
    )
    response = RedirectResponse(
        f"https://discord.com/oauth2/authorize?{params}", status_code=302
    )
    _set_claim_cookie(response, request, _COOKIE_STATE, state, 600)
    return _portal_response(request, response)


@router.get("/callback")
async def claim_discord_callback(
    request: Request, state: str = "", code: str = ""
) -> Response:
    if not is_discord_oauth_configured():
        return _problem_html(request, "Discord 认证暂未配置开放。", 503)
    expected_state = read_claim_cookie(
        _COOKIE_STATE, request.cookies.get(_COOKIE_STATE, ""), 600
    )
    if (
        not expected_state
        or not state
        or not state.isascii()
        or not hmac.compare_digest(state, expected_state)
        or not code
    ):
        return _problem_html(request, "授权已取消或验证状态已过期，请重新登录。", 400)

    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            proxy=settings.proxy_url,
            trust_env=False,
        ) as client:
            token_resp = await client.post(
                f"{_DISCORD_API}/oauth2/token",
                data={
                    "client_id": settings.discord_client_id,
                    "client_secret": settings.discord_client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": settings.discord_redirect_uri,
                },
            )
            access_token = token_resp.raise_for_status().json()["access_token"]
            auth_headers = {"Authorization": f"Bearer {access_token}"}
            member_resp = await client.get(
                f"{_DISCORD_API}/users/@me/guilds/{settings.discord_guild_id}/member",
                headers=auth_headers,
            )
            member = (
                {}
                if member_resp.status_code == 404
                else member_resp.raise_for_status().json()
            )
            if not isinstance(member, dict):
                raise ValueError("Invalid Discord member payload")
            user_obj = member.get("user")
            if not isinstance(user_obj, dict) or not user_obj.get("id"):
                prof_resp = await client.get(
                    f"{_DISCORD_API}/users/@me", headers=auth_headers
                )
                user_obj = prof_resp.raise_for_status().json()
            uid = str(user_obj["id"])
            if not uid.isascii() or not uid.isdecimal():
                raise ValueError("Invalid Discord user id")
            raw_roles = member.get("roles")
            roles_list = (
                [str(r) for r in raw_roles if str(r).strip()]
                if isinstance(raw_roles, list)
                else []
            )
            if settings.discord_verified_role_id not in roles_list:
                distribution_store.revoke_verified_user(uid)
                denied = _problem_html(
                    request, "未检测到指定服务器成员身份或缺少【已验证】身份组。", 403
                )
                denied.delete_cookie(_COOKIE_SESSION, path="/claim")
                return denied
            username = str(user_obj["username"])
            display_name = str(
                member.get("nick") or user_obj.get("global_name") or username
            )
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return _problem_html(request, "Discord 验证暂时失败，请稍后重试。", 502)

    redirect = RedirectResponse("/claim", status_code=302)
    meta = extract_client_metadata(request)
    _update_preauth(request, redirect, uid, meta, time.time())
    device_id = _device_id(request, redirect)
    distribution_store.upsert_verified_user(
        discord_id=uid,
        username=username,
        display_name=display_name,
        roles=roles_list,
        client_ip=meta.ip,
        country=meta.country,
        user_agent=meta.user_agent,
        device_id=device_id,
    )
    _bind_pending(request, uid, device_id, meta)
    personal_tok = distribution_store.ensure_user_personal_token(
        discord_id=uid,
        username=username,
        display_name=display_name,
        roles=roles_list,
    )
    grp = distribution_store.get_group(str(personal_tok.get("group_id") or "default"))
    eff_am = personal_tok.get("allowed_models") or grp["allowed_models"]
    if enforcer.allows_any_ge_model(eff_am):
        ge_channel.sync_keys_to_ge()
    redirect.delete_cookie(_COOKIE_STATE, path="/claim")
    _set_claim_cookie(redirect, request, _COOKIE_SESSION, uid, _SESSION_TTL_SECONDS)
    return redirect


@router.post("/logout")
async def claim_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(_COOKIE_SESSION, path="/claim")
    response.delete_cookie(_COOKIE_STATE, path="/claim")
    return {"ok": True}


@router.get("/status")
async def claim_status(request: Request, response: Response) -> dict[str, Any]:
    return build_claim_status(request, response)


def _claim_action(
    request: Request, response: Response
) -> tuple[str, ClientMetadata, str]:
    uid = get_session_discord_id(request)
    meta = extract_client_metadata(request)
    _check_join_rate_limit(meta.ip, uid)
    if not uid:
        raise HTTPException(status_code=401, detail="请先通过 Discord 登录认证")
    device_id = _device_id(request, response)
    if distribution_store.get_verified_user(
        uid, verify_ttl_days=_VERIFY_TTL_DAYS, read_only=True
    ):
        _bind_pending(request, uid, device_id, meta)
        if _COOKIE_PREAUTH in request.cookies:
            _update_preauth(request, response, uid, meta, time.time())
            request.state.preauth_consumed = True
    return uid, meta, device_id


def set_claim_error_cookies(request: Request, response: Response) -> None:
    # FastAPI replaces the injected Response on HTTP / validation errors.
    if request.scope.get("endpoint") in (
        claim_join_pool,
        claim_redeem,
        claim_donate,
        claim_public_pool,
    ):
        _device_id(request, response)
        if getattr(request.state, "preauth_consumed", False):
            response.delete_cookie(_COOKIE_PREAUTH, path="/claim")


@router.post("/pools/{pool_id}/join")
async def claim_join_pool(
    pool_id: str, request: Request, response: Response
) -> dict[str, Any]:
    uid, meta, device_id = _claim_action(request, response)
    entry = lottery.join_pool(
        pool_id,
        uid,
        verify_ttl_days=_VERIFY_TTL_DAYS,
        client_ip=meta.ip,
        country=meta.country,
        user_agent=meta.user_agent,
        device_id=device_id,
    )
    return {
        "ok": True,
        "entry": entry,
        "status": build_claim_status(request),
    }


@router.post("/public-pool/claim")
def claim_public_pool(request: Request, response: Response, payload: public_pool.Claim):
    uid, meta, _ = _claim_action(request, response)
    public_pool.claim(uid, payload, client_ip=meta.ip)
    return {"ok": True, "status": build_claim_status(request)}


@router.post("/public-pool/donate")
def claim_donate(request: Request, response: Response, payload: public_pool.Donation):
    uid, _, _ = _claim_action(request, response)
    public_pool.donate(uid, payload)
    return {"ok": True, "status": build_claim_status(request)}


@router.post("/redeem")
def claim_redeem(
    request: Request, response: Response, payload: dict[str, str]
) -> dict[str, Any]:
    uid, meta, device_id = _claim_action(request, response)
    return issuance.redeem(
        uid,
        payload.get("code", ""),
        _VERIFY_TTL_DAYS,
        client_ip=meta.ip,
        country=meta.country,
        user_agent=meta.user_agent,
        device_id=device_id,
    )
