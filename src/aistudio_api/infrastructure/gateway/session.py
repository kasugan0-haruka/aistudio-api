"""Gateway session management for authentication and request signing."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

from aistudio_api.config import settings
from aistudio_api.domain.errors import StaleSessionError
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.cookie_codec import (
    ROTATING_SESSION_COOKIE_NAMES,
    build_makersuite_headers,
    parse_raw_cookies,
)
from aistudio_api.infrastructure.account.credential_cache import (
    get_auth_user_from_meta,
    get_cookie_id_from_meta,
    get_email_from_meta,
    get_outbound_proxy_from_meta,
    get_proxy_version_from_meta,
    get_tier_from_meta,
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.account.proxy_policy import (
    mask_proxy_url,
    resolve_effective_proxy,
)
from aistudio_api.infrastructure.gateway.headers import (
    merge_header_case_insensitive,
)
from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport
from aistudio_api.infrastructure.gateway.wire_types import AistudioContent
from aistudio_api.infrastructure.utils.logger import get_logger
from aistudio_api.infrastructure.waa.signer import WaaSigner

log = get_logger("session")


def _lookup_runtime_account(
    account_id: str, auth_file: str | None
) -> AccountMeta | None:
    if not account_id:
        return None
    try:
        from aistudio_api.api.state import runtime_state

        account_svc = runtime_state.account_service
        if account_svc is None:
            return None
        cand = account_svc.get_account(account_id)
        if not isinstance(cand, AccountMeta):
            return None
        if auth_file:
            svc_path = account_svc.get_account_auth_path(account_id)
            if (
                svc_path is not None
                and Path(svc_path).resolve() != Path(auth_file).resolve()
            ):
                return None
        return cand
    except Exception:
        return None


@dataclass
class SessionContext:
    """Encapsulates active authentication context and metadata for AI Studio gateway."""

    auth_user: str = "0"
    auth_file: str | None = None
    tier: str = "Free"
    cookies: dict[str, str] = field(default_factory=dict)
    cookie_id: str = ""
    account_id: str = ""
    proxy_url: str | None = None
    proxy_version: int = 0
    context_id: int = field(default_factory=itertools.count(1).__next__)
    created_at: float = field(default_factory=time.time)

    def is_usable(self) -> bool:
        return bool(self.auth_file or self.cookies)


GENERATE_CONTENT_URL = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/GenerateContent"
CREATE_DECISION_URL = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/CreateDecision"
COUNT_TOKENS_URL = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/CountTokens"

DEFAULT_UPSTREAM_HEADERS: dict[str, str] = build_makersuite_headers()


class GatewaySession:
    """Manages authentication state, WAA request signing, and transport routing."""

    def __init__(self):
        self._auth_file: str | None = settings.auth_file or None
        self._auth_user: str | None = None
        self._tier: str | None = None
        self._active_context: SessionContext | None = None
        self._signing_locks: dict[str, asyncio.Lock] = {}
        self._context_signer_headers: dict[str, dict[str, str]] = {}
        self._transport = HTTPStreamTransport(proxy_url=settings.proxy_url)
        self._signer = WaaSigner()

    @property
    def is_ready(self) -> bool:
        return self._active_context is not None and self._active_context.is_usable()

    @property
    def active_context(self) -> SessionContext | None:
        return self._active_context

    def is_context_current(self, context: SessionContext) -> bool:
        """凭据代际或代理版本变化后，旧快照不得再次进入签名服务或回写。"""
        acc_id = context.account_id or (
            Path(context.auth_file).parent.name if context.auth_file else ""
        )
        acc = _lookup_runtime_account(acc_id, context.auth_file)
        if acc is not None:
            return (acc.cookie_id or "") == context.cookie_id and (
                acc.proxy_version == context.proxy_version
            )
        if not context.auth_file:
            return True
        return (
            get_cookie_id_from_meta(context.auth_file) == context.cookie_id
            and get_proxy_version_from_meta(context.auth_file)
            == context.proxy_version
        )

    @staticmethod
    def _context_header_key(ctx: SessionContext) -> str:
        base = ctx.auth_file or f"auth-user:{ctx.auth_user}"
        return f"{base}|pv:{ctx.proxy_version}|px:{ctx.proxy_url or 'direct'}"

    @property
    def last_signer_headers(self) -> dict[str, str]:
        """Get dynamic protocol headers returned by the underlying signer."""
        return self._signer.last_headers

    def get_signer_headers(self, ctx: SessionContext | None = None) -> dict[str, str]:
        """Get dynamic protocol headers isolated to the given account context."""
        if ctx is not None:
            key = self._context_header_key(ctx)
            if key in self._context_signer_headers:
                return dict(self._context_signer_headers[key])
            if not self._context_signer_headers:
                raw = getattr(self._signer, "last_headers", None)
                return dict(raw) if isinstance(raw, dict) else {}
            return {}
        raw = getattr(self._signer, "last_headers", None)
        return dict(raw) if isinstance(raw, dict) else {}

    def set_ready_context(self, context: SessionContext) -> None:
        """Set active ready context (used by transitions and test fixtures)."""
        self._auth_file = context.auth_file
        self._auth_user = context.auth_user
        self._tier = context.tier
        self._active_context = context

    def get_current_auth_user(self) -> str:
        """Get auth_user index of active account."""
        if self._auth_user is not None:
            return self._auth_user
        if self._active_context is not None:
            return self._active_context.auth_user
        return get_auth_user_from_meta(self._auth_file)

    def get_current_tier(self) -> str:
        """Get benefit tier of active account."""
        if self._active_context is not None and self._active_context.tier:
            return self._active_context.tier
        if self._tier is not None:
            return self._tier
        return get_tier_from_meta(self._auth_file)

    async def ensure_ready(self) -> SessionContext:
        """Ensure session context is initialized and ready."""
        if self.is_ready and self._active_context is not None:
            return self._active_context
        return await self.transition_to_account(self._auth_file, force_refresh=False)

    async def switch_auth(self, auth_file: str | None) -> None:
        """Atomic account switch."""
        await self.transition_to_account(auth_file, force_refresh=True)

    async def transition_to_account(
        self, auth_file: str | None, force_refresh: bool = False
    ) -> SessionContext:
        """Execute instantaneous in-memory session transition."""
        if (
            not force_refresh
            and self.is_ready
            and self._active_context is not None
            and self._active_context.auth_file == auth_file
            and self.is_context_current(self._active_context)
        ):
            return self._active_context

        target_auth_user = get_auth_user_from_meta(auth_file)
        target_tier = get_tier_from_meta(auth_file)
        cookies = load_cookies_from_auth_file(auth_file)
        account_id = Path(auth_file).parent.name if auth_file else ""
        cookie_id = get_cookie_id_from_meta(auth_file)
        proxy_version = get_proxy_version_from_meta(auth_file)

        resolved_acc = _lookup_runtime_account(account_id, auth_file)

        if resolved_acc is not None:
            target_auth_user = resolved_acc.auth_user or target_auth_user
            target_tier = resolved_acc.tier or target_tier
            cookie_id = resolved_acc.cookie_id or cookie_id
            proxy_version = resolved_acc.proxy_version
            proxy_url = resolve_effective_proxy(resolved_acc)
        elif auth_file:
            meta_stub = AccountMeta(
                id=account_id,
                name="",
                email=get_email_from_meta(auth_file),
                created_at="",
                auth_user=target_auth_user,
                tier=target_tier,
                outbound_proxy=get_outbound_proxy_from_meta(auth_file),
                proxy_version=proxy_version,
            )
            proxy_url = resolve_effective_proxy(meta_stub)
        else:
            proxy_url = resolve_effective_proxy(None)

        self._auth_file = auth_file
        self._auth_user = target_auth_user
        self._tier = target_tier

        new_context = SessionContext(
            auth_user=target_auth_user,
            auth_file=auth_file,
            tier=target_tier,
            cookies=cookies,
            cookie_id=cookie_id,
            account_id=account_id,
            proxy_url=proxy_url,
            proxy_version=proxy_version,
        )
        self._active_context = new_context
        log.info(
            "会话已切换: auth_file=%s, u/%s, tier=%s, proxy=%s",
            auth_file,
            target_auth_user,
            target_tier,
            mask_proxy_url(proxy_url) or "direct",
        )
        return new_context

    async def generate_snapshot(
        self,
        contents: list[AistudioContent],
        ctx: SessionContext | None = None,
        model: str = "models/gemini-3.7-flash",
        force_recreate: bool = False,
    ) -> str:
        """同一账号串行签名，防止迟到的旧凭据重建并回滚新 Worker。"""
        active_ctx = ctx or await self.ensure_ready()
        key = active_ctx.auth_file or f"auth-user:{active_ctx.auth_user}"
        lock = self._signing_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not self.is_context_current(active_ctx):
                raise StaleSessionError("签名快照已被新导入凭据替换")
            try:
                proof = await self._generate_snapshot_current(
                    contents, active_ctx, model, force_recreate=force_recreate
                )
            except Exception as exc:
                if not self.is_context_current(active_ctx):
                    raise StaleSessionError("旧代际签名失败，凭据已更新") from exc
                raise
            if not self.is_context_current(active_ctx):
                raise StaleSessionError("签名期间凭据已更新，请重新准备请求")
            return proof

    async def _generate_snapshot_current(
        self,
        contents: list[AistudioContent],
        active_ctx: SessionContext,
        model: str,
        force_recreate: bool = False,
    ) -> str:
        """仅供已持有账号签名锁的当前代际调用。"""
        if not self.is_context_current(active_ctx):
            raise StaleSessionError("签名前凭据代际已更新")
        if active_ctx.auth_file:
            disk_cookies = load_cookies_from_auth_file(active_ctx.auth_file)
            if disk_cookies:
                active_ctx.cookies.update(disk_cookies)
        cookies = active_ctx.cookies
        auth_user = active_ctx.auth_user or "0"
        tier = active_ctx.tier or "Free"
        has_account_ctx = bool(
            active_ctx.account_id
            or active_ctx.auth_file
            or active_ctx.proxy_url is not None
        )
        effective_proxy = (
            active_ctx.proxy_url
            if has_account_ctx
            else resolve_effective_proxy(None)
        )
        sig_kwargs: dict[str, object] = {}
        try:
            import inspect

            sig = inspect.signature(self._signer.generate_snapshot)
            if "proxy_url" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            ):
                sig_kwargs["proxy_url"] = effective_proxy
        except (TypeError, ValueError):
            sig_kwargs["proxy_url"] = effective_proxy

        if force_recreate:
            proof = await self._signer.generate_snapshot(
                contents=contents,
                cookies=cookies,
                auth_user=auth_user,
                tier=tier,
                model=model,
                force_recreate=True,
                **sig_kwargs,  # type: ignore[arg-type]
            )
        else:
            proof = await self._signer.generate_snapshot(
                contents=contents,
                cookies=cookies,
                auth_user=auth_user,
                tier=tier,
                model=model,
                **sig_kwargs,  # type: ignore[arg-type]
            )
        dyn_headers = getattr(self._signer, "last_headers", None)
        pool_state = getattr(self._signer, "last_pool_state", None)
        if isinstance(dyn_headers, dict) and dyn_headers:
            self._context_signer_headers[self._context_header_key(active_ctx)] = {
                str(k): str(v) for k, v in dyn_headers.items()
            }
        self._sync_signer_cookies(
            active_ctx,
            dyn_headers=dyn_headers if isinstance(dyn_headers, dict) else None,
            pool_state=str(pool_state) if pool_state is not None else None,
        )
        return proof

    def _sync_signer_cookies(
        self,
        active_ctx: SessionContext,
        *,
        dyn_headers: dict[str, str] | None = None,
        pool_state: str | None = None,
    ) -> None:
        """仅当 WAA 签名服务冷启动 (cold) 访问官网产生新 SIDCC 时同步回本地；严禁热复用 (hot) 用旧 PSIDTS 反向覆盖。"""
        if not self.is_context_current(active_ctx):
            return
        effective_pool = (
            pool_state
            if pool_state is not None
            else getattr(self._signer, "last_pool_state", None)
        )
        if effective_pool == "hot":
            return
        effective_headers = (
            dyn_headers
            if dyn_headers is not None
            else getattr(self._signer, "last_headers", None)
        )
        if not isinstance(effective_headers, dict):
            return
        raw_cookie = effective_headers.get("Cookie") or effective_headers.get("cookie")
        if not raw_cookie or not isinstance(raw_cookie, str):
            return
        parsed = parse_raw_cookies(raw_cookie)
        if not parsed:
            return
        sync_names = (
            ("SIDCC", "__Secure-1PSIDCC", "__Secure-3PSIDCC")
            if effective_pool == "cold"
            else ROTATING_SESSION_COOKIE_NAMES
        )
        changed = False
        for k in sync_names:
            val = parsed.get(k)
            if val and active_ctx.cookies.get(k) != val:
                active_ctx.cookies[k] = val
                changed = True
        if changed and active_ctx.auth_file:
            try:
                from aistudio_api.infrastructure.account.account_store import (
                    AccountStore,
                )

                AccountStore().update_account_cookies(
                    auth_file=active_ctx.auth_file,
                    new_cookies=active_ctx.cookies,
                    expected_cookie_id=active_ctx.cookie_id,
                    expected_proxy_version=active_ctx.proxy_version,
                )
            except Exception as e:
                log.debug("回写签名服务 Cookie 失败: %s", e)

    async def generate_snapshot_with_headers(
        self,
        contents: list[AistudioContent],
        ctx: SessionContext | None = None,
        model: str = "models/gemini-3.7-flash",
        force_recreate: bool = False,
    ) -> tuple[str, dict[str, str]]:
        """Generate fresh WAA proof token and dynamic session headers."""
        active_ctx = ctx or await self.ensure_ready()
        proof = await self.generate_snapshot(
            contents=contents,
            ctx=active_ctx,
            model=model,
            force_recreate=force_recreate,
        )
        return proof, self.get_signer_headers(active_ctx)

    @staticmethod
    def build_request_headers(
        headers: dict[str, str] | None, auth_user: str
    ) -> dict[str, str]:
        """合并默认上游头、鉴权用户与调用方覆盖头，全程大小写不敏感去重。"""
        merged: dict[str, str] = {}
        for name, value in DEFAULT_UPSTREAM_HEADERS.items():
            merge_header_case_insensitive(merged, str(name), str(value))
        merge_header_case_insensitive(merged, "X-Goog-AuthUser", str(auth_user or "0"))
        for name, value in (headers or {}).items():
            merge_header_case_insensitive(merged, str(name), str(value))
        return merged

    async def send_request(
        self,
        *,
        body: str,
        url: str | None = None,
        headers: dict[str, str] | None = None,
        ctx: object | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        active_ctx = (
            ctx if isinstance(ctx, SessionContext) else await self.ensure_ready()
        )
        target_url = url or GENERATE_CONTENT_URL
        req_headers = self.build_request_headers(
            headers, auth_user=active_ctx.auth_user
        )
        return await self._transport.send_request(
            url=target_url,
            headers=req_headers,
            body=body,
            response_headers=response_headers,
            auth_user=active_ctx.auth_user,
            tier=active_ctx.tier,
            auth_file=active_ctx.auth_file,
            cookies=active_ctx.cookies,
            expected_cookie_id=active_ctx.cookie_id,
            expected_proxy_version=active_ctx.proxy_version,
            ctx=active_ctx,
        )

    async def send_streaming_request(
        self,
        *,
        body: str,
        url: str | None = None,
        headers: dict[str, str] | None = None,
        ctx: object | None = None,
    ) -> AsyncGenerator[tuple[str, object], None]:
        active_ctx = (
            ctx if isinstance(ctx, SessionContext) else await self.ensure_ready()
        )
        target_url = url or GENERATE_CONTENT_URL
        req_headers = self.build_request_headers(
            headers, auth_user=active_ctx.auth_user
        )
        async with aclosing(
            self._transport.send_streaming_request(
                url=target_url,
                headers=req_headers,
                body=body,
                auth_user=active_ctx.auth_user,
                tier=active_ctx.tier,
                auth_file=active_ctx.auth_file,
                cookies=active_ctx.cookies,
                expected_cookie_id=active_ctx.cookie_id,
                expected_proxy_version=active_ctx.proxy_version,
                ctx=active_ctx,
            )
        ) as events:
            async for event in events:
                yield event

    async def close(self) -> None:
        """Close transport, signer, and reset active context."""
        await self._transport.close()
        await self._signer.close()
        self._active_context = None


__all__ = [
    "COUNT_TOKENS_URL",
    "CREATE_DECISION_URL",
    "DEFAULT_UPSTREAM_HEADERS",
    "GENERATE_CONTENT_URL",
    "GatewaySession",
    "SessionContext",
]
