"""Public player Discord OAuth2 verification, `/claim` portal, and lottery signup endpoints."""

from __future__ import annotations

import hmac
import html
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
from aistudio_api.distribution import enforcer, ge_channel, issuance, lottery
from aistudio_api.distribution.store import distribution_store, normalize_client_ip

router = APIRouter(prefix="/claim", tags=["claim"])

_DISCORD_API = "https://discord.com/api/v10"
_COOKIE_STATE = "claim_state"
_COOKIE_SESSION = "claim_session"
_SESSION_TTL_SECONDS = 14 * 86400
_VERIFY_TTL_DAYS = 14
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
    if not token or not token.isascii() or len(token) > 512:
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


def _problem_html(message: str, status_code: int) -> HTMLResponse:
    safe_msg = html.escape(message)
    resp = HTMLResponse(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<p>{safe_msg}</p><a href="/claim">返回领卡中心</a>',
        status_code=status_code,
    )
    resp.delete_cookie(_COOKIE_STATE, path="/claim")
    return resp


def _resolve_client_ip(request: Request) -> str:
    host = str(request.client.host).strip().lower() if request.client else ""
    peer = normalize_client_ip(host)
    if peer in ("127.0.0.1", "::1") or host in ("localhost", "testclient"):
        for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
            for value in request.headers.get(header, "").split(","):
                if value.strip():
                    return normalize_client_ip(value)
    return peer


_join_attempts: OrderedDict[tuple[str, str], tuple[float, int]] = OrderedDict()
_rate_lock = threading.Lock()


def reset_claim_rate_limits() -> None:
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


def _serve_portal_static(relative_path: str) -> FileResponse:
    root = _PORTAL_DIR.resolve()
    candidate = (root / relative_path).resolve()
    if (
        not candidate.is_relative_to(root)
        or not candidate.is_file()
        or candidate.is_symlink()
    ):
        raise HTTPException(status_code=404, detail="Static resource not found")
    media_type = _PORTAL_MEDIA_TYPES.get(candidate.suffix.lower())
    resp = FileResponse(candidate, media_type=media_type)
    resp.headers["Cache-Control"] = "public, max-age=86400"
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
    request: Request, *, now_ts: float | None = None
) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    # Advance due scheduled draws FIRST so `active_keys`, `primary_key`, and `pools` reflect due draws immediately!
    lottery.tick_lottery_scheduler(now_ts=now)
    uid = get_session_discord_id(request)
    has_cookie = _COOKIE_SESSION in request.cookies
    user_record = (
        distribution_store.get_verified_user(
            uid, verify_ttl_days=_VERIFY_TTL_DAYS, now_ts=now
        )
        if uid
        else None
    )
    authenticated = uid is not None
    verified = user_record is not None
    needs_reverify = bool((uid and not verified) or (has_cookie and not verified))

    active_keys: list[dict[str, Any]] = []
    primary_key: str | None = None
    key_disabled = False
    user_info: dict[str, str] | None = None
    user_roles: list[str] = []

    if user_record is not None and uid is not None:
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
            status_ip=_resolve_client_ip(request),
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
    }


@router.get("", response_model=None)
@router.get("/", include_in_schema=False, response_model=None)
async def claim_portal_page() -> Response:
    index_file = _PORTAL_DIR / "index.html"
    if index_file.is_file() and not index_file.is_symlink():
        resp = FileResponse(index_file, media_type="text/html; charset=utf-8")
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp
    return HTMLResponse(_PLACEHOLDER_HTML)


@router.get("/rain.js", include_in_schema=False)
async def claim_rain_js() -> FileResponse:
    return _serve_portal_static("rain.js")


@router.get("/assets/{asset_path:path}", include_in_schema=False)
async def claim_portal_asset(asset_path: str) -> FileResponse:
    if not asset_path or "\\" in asset_path:
        raise HTTPException(status_code=404, detail="Static resource not found")
    if (_PORTAL_DIR / "assets" / asset_path).is_file():
        return _serve_portal_static(f"assets/{asset_path}")
    return _serve_portal_static(asset_path)


@router.get("/login")
async def claim_discord_login(request: Request) -> Response:
    if not is_discord_oauth_configured():
        return _problem_html("Discord 认证暂未配置开放，请稍后再来。", 503)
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
    return response


@router.get("/callback")
async def claim_discord_callback(
    request: Request, state: str = "", code: str = ""
) -> Response:
    if not is_discord_oauth_configured():
        return _problem_html("Discord 认证暂未配置开放。", 503)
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
        return _problem_html("授权已取消或验证状态已过期，请重新登录。", 400)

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
                    "未检测到指定服务器成员身份或缺少【已验证】身份组。", 403
                )
                denied.delete_cookie(_COOKIE_SESSION, path="/claim")
                return denied
            username = str(user_obj["username"])
            display_name = str(
                member.get("nick") or user_obj.get("global_name") or username
            )
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return _problem_html("Discord 验证暂时失败，请稍后重试。", 502)

    distribution_store.upsert_verified_user(
        discord_id=uid,
        username=username,
        display_name=display_name,
        roles=roles_list,
        client_ip=_resolve_client_ip(request),
    )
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
    redirect = RedirectResponse("/claim", status_code=302)
    redirect.delete_cookie(_COOKIE_STATE, path="/claim")
    _set_claim_cookie(redirect, request, _COOKIE_SESSION, uid, _SESSION_TTL_SECONDS)
    return redirect


@router.post("/logout")
async def claim_logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(_COOKIE_SESSION, path="/claim")
    response.delete_cookie(_COOKIE_STATE, path="/claim")
    return {"ok": True}


@router.get("/status")
async def claim_status(request: Request) -> dict[str, Any]:
    return build_claim_status(request)


@router.post("/pools/{pool_id}/join")
async def claim_join_pool(pool_id: str, request: Request) -> dict[str, Any]:
    uid = get_session_discord_id(request)
    client_ip = _resolve_client_ip(request)
    _check_join_rate_limit(client_ip, uid)
    if not uid:
        raise HTTPException(status_code=401, detail="请先通过 Discord 登录认证")
    entry = lottery.join_pool(
        pool_id, uid, verify_ttl_days=_VERIFY_TTL_DAYS, client_ip=client_ip
    )
    return {
        "ok": True,
        "entry": entry,
        "status": build_claim_status(request),
    }


@router.post("/redeem")
def claim_redeem(request: Request, payload: dict[str, str]) -> dict[str, Any]:
    uid = get_session_discord_id(request)
    client_ip = _resolve_client_ip(request)
    _check_join_rate_limit(client_ip, uid)
    if not uid:
        raise HTTPException(401, "请先通过 Discord 登录认证")
    return issuance.redeem(
        uid, payload.get("code", ""), _VERIFY_TTL_DAYS, client_ip=client_ip
    )
