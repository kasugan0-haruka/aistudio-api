"""Direct HTTP streaming and non-streaming transport layer.

Provides high-performance, browserless HTTP communication with Google AI Studio
using connection pooling and chunk streaming.
"""

from __future__ import annotations

import base64
import contextlib
import os
import time
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

import httpx

from aistudio_api.config import settings
from aistudio_api.domain.errors import LocalWaaError, TransportError
from aistudio_api.infrastructure.account.benefit_tier import get_tier_header_value
from aistudio_api.infrastructure.account.cookie_codec import filter_minimal_cookies
from aistudio_api.infrastructure.account.credential_cache import (
    get_cookie_id_from_meta,
    get_proxy_version_from_meta,
)
from aistudio_api.infrastructure.account.proxy_policy import (
    format_ipc_proxy_url,
    mask_proxy_url,
)
from aistudio_api.infrastructure.gateway.headers import (
    merge_header_case_insensitive,
)
from aistudio_api.infrastructure.utils.logger import get_logger
from aistudio_api.infrastructure.waa.daemon import (
    LocalSignerProcess,
    get_signer_process,
)

if TYPE_CHECKING:
    from .session import SessionContext

from .h2_keepalive import (
    _build_keepalive_socket_options,
    _install_http2_ping_keepalive,
)
from .transport_auth import (
    _DROPPED_HEADER_NAMES,
    _ensure_authorization_header,
    _extract_proof_from_body,
    _get_active_account_tier,
    _get_auth_cookies,
    _sync_raw_set_cookies,
    _sync_response_cookies,
)

logger = get_logger("transport")

MAX_PROXY_POOLS = 32
_DEFAULT_PROXY: Any = object()


def _normalize_proxy_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned or cleaned.lower() == "direct":
        return None
    return cleaned


def _response_headers(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).lower(): str(v)
        for k, v in raw.items()
        if str(k).lower() in {"retry-after", "content-type"}
    }


__all__ = [
    "HTTPStreamTransport",
]


class HTTPStreamTransport:
    """Direct HTTP streaming and non-streaming transport layer."""

    def __init__(
        self,
        proxy_url: str | None = None,
        timeout: float = 900.0,
        *,
        ipc_process: LocalSignerProcess | None = None,
        use_ipc: bool = True,
    ) -> None:
        raw_proxy = proxy_url if proxy_url is not None else settings.proxy_url
        self.proxy_url: str | None = _normalize_proxy_key(raw_proxy)
        self.timeout = timeout
        self._ipc_process = ipc_process
        self._use_ipc = use_ipc and not bool(
            os.getenv("AISTUDIO_DISABLE_IPC_TRANSPORT")
        )
        self._override_client: httpx.AsyncClient | None = None
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._inflight: dict[int, int] = {}
        self._stale_clients: dict[int, httpx.AsyncClient] = {}

    @property
    def _client(self) -> httpx.AsyncClient | None:
        if self._override_client is not None:
            return self._override_client
        return self._clients.get(_normalize_proxy_key(self.proxy_url))

    @_client.setter
    def _client(self, value: httpx.AsyncClient | None) -> None:
        self._override_client = value
        key = _normalize_proxy_key(self.proxy_url)
        if value is None:
            self._clients.pop(key, None)
        else:
            self._clients[key] = value

    def _resolve_effective_proxy(
        self,
        *,
        ctx: SessionContext | None = None,
        proxy_url: Any = _DEFAULT_PROXY,
    ) -> str | None:
        if proxy_url is not _DEFAULT_PROXY:
            return _normalize_proxy_key(
                proxy_url if isinstance(proxy_url, str) else None
            )
        if ctx is not None and (
            ctx.account_id or ctx.auth_file or ctx.proxy_url is not None
        ):
            return _normalize_proxy_key(ctx.proxy_url)
        return _normalize_proxy_key(self.proxy_url)

    def _has_injected_mock_client(self, effective_proxy: str | None) -> bool:
        existing = self._override_client or self._clients.get(effective_proxy)
        if existing is None:
            return False
        transport = getattr(existing, "_transport", None)
        return not isinstance(transport, httpx.AsyncHTTPTransport)

    def _resolve_ipc_process(
        self,
        url: str,
        request_cookies: dict[str, str],
        effective_proxy: str | None = None,
    ) -> LocalSignerProcess | None:
        if (
            not self._use_ipc
            or self._has_injected_mock_client(effective_proxy)
            or not url.startswith(
                "https://alkalimakersuite-pa.clients6.google.com/$rpc/"
            )
        ):
            return None
        min_cookies = filter_minimal_cookies(request_cookies)
        if not min_cookies:
            return None
        if self._ipc_process is not None:
            return self._ipc_process
        proc = get_signer_process()
        return proc if proc.is_running else None

    async def close(self) -> None:
        override = self._override_client
        self._override_client = None
        active_clients = list(self._clients.values())
        self._clients.clear()
        stale = list(self._stale_clients.values())
        self._stale_clients.clear()
        self._inflight.clear()
        seen: set[int] = set()
        all_clients = (
            (override, *active_clients, *stale)
            if override is not None
            else (*active_clients, *stale)
        )
        for cli in all_clients:
            cid = id(cli)
            if cid in seen:
                continue
            seen.add(cid)
            if not cli.is_closed:
                with contextlib.suppress(Exception):
                    await cli.aclose()

    def _acquire_inflight(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        self._inflight[cid] = self._inflight.get(cid, 0) + 1

    async def _release_inflight(self, client: httpx.AsyncClient) -> None:
        cid = id(client)
        remaining = self._inflight.get(cid, 1) - 1
        if remaining <= 0:
            self._inflight.pop(cid, None)
            stale = self._stale_clients.pop(cid, None)
            if stale is not None and not stale.is_closed:
                with contextlib.suppress(Exception):
                    await stale.aclose()
        else:
            self._inflight[cid] = remaining

    async def _retire_client(
        self, client: httpx.AsyncClient, *, min_inflight_to_defer: int
    ) -> None:
        cid = id(client)
        if self._inflight.get(cid, 0) >= min_inflight_to_defer:
            self._stale_clients[cid] = client
            return
        self._stale_clients.pop(cid, None)
        if not client.is_closed:
            with contextlib.suppress(Exception):
                await client.aclose()

    async def _reset_stale_client(self, client: httpx.AsyncClient) -> None:
        """Detach a real pooled transport client after connection-level failure; close once in-flight requests drain."""
        transport = getattr(client, "_transport", None)
        if not isinstance(transport, httpx.AsyncHTTPTransport):
            return
        if self._override_client is client:
            self._override_client = None
        for key, existing in list(self._clients.items()):
            if existing is client:
                self._clients.pop(key, None)
        await self._retire_client(client, min_inflight_to_defer=2)

    async def _get_client(
        self,
        *,
        ctx: SessionContext | None = None,
        proxy_url: Any = _DEFAULT_PROXY,
        acquire_inflight: bool = False,
    ) -> httpx.AsyncClient:
        if self._override_client is not None and not self._override_client.is_closed:
            if acquire_inflight:
                self._acquire_inflight(self._override_client)
            return self._override_client
        key = self._resolve_effective_proxy(ctx=ctx, proxy_url=proxy_url)
        existing = self._clients.get(key)
        if existing is not None:
            if not existing.is_closed:
                # Refresh LRU insertion order
                self._clients[key] = self._clients.pop(key)
                if acquire_inflight:
                    self._acquire_inflight(existing)
                return existing
            self._clients.pop(key, None)

        evicted: httpx.AsyncClient | None = None
        if len(self._clients) >= MAX_PROXY_POOLS:
            evict_key = next(
                (
                    k
                    for k, c in self._clients.items()
                    if self._inflight.get(id(c), 0) <= 0
                ),
                next(iter(self._clients)),
            )
            evicted = self._clients.pop(evict_key)

        _install_http2_ping_keepalive()
        transport = httpx.AsyncHTTPTransport(
            proxy=key,
            http2=True,
            trust_env=False,
            limits=httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=60.0,
            ),
            socket_options=_build_keepalive_socket_options(),
        )
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                timeout=None,
                connect=20.0,
                read=self.timeout,
                write=60.0,
                pool=20.0,
            ),
            transport=transport,
            trust_env=False,
        )
        # 在 await 被驱逐连接池关闭前同步写入新 client 并登记 inflight，彻底杜绝并发重复建池与句柄泄漏
        self._clients[key] = client
        if acquire_inflight:
            self._acquire_inflight(client)

        if evicted is not None:
            try:
                await self._retire_client(evicted, min_inflight_to_defer=1)
            except BaseException:
                if acquire_inflight:
                    await self._release_inflight(client)
                raise
        return client

    def _build_ipc_send_params(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str,
        tier: str | None,
        request_cookies: dict[str, str],
        stream: bool,
        proxy_url: str | None = None,
    ) -> dict[str, object]:
        min_cookies = filter_minimal_cookies(request_cookies)
        cookie_header = "; ".join(f"{k}={v}" for k, v in min_cookies.items() if v)
        effective_tier = tier if tier is not None else _get_active_account_tier()
        g1_tier = get_tier_header_value(effective_tier) or ""
        embedded_proof = _extract_proof_from_body(url, body)
        caller_headers: dict[str, str] = {}
        for k, v in headers.items():
            if k.lower() in _DROPPED_HEADER_NAMES or k.lower() == "cookie":
                continue
            merge_header_case_insensitive(caller_headers, str(k), str(v))
        merge_header_case_insensitive(
            caller_headers, "X-Goog-AuthUser", str(auth_user or "0")
        )
        if g1_tier:
            merge_header_case_insensitive(caller_headers, "X-AIStudio-G1-Tier", g1_tier)
        ipc_params: dict[str, object] = {
            "cookies": cookie_header,
            "authUser": int(auth_user) if str(auth_user).isdigit() else 0,
            "g1Tier": g1_tier,
            "url": url,
            "headers": caller_headers,
            "body": body,
            "proofField": 0,
            "proof": embedded_proof,
            "stream": stream,
            "timeoutMs": int(self.timeout * 1000),
        }
        ipc_proxy = format_ipc_proxy_url(proxy_url)
        if ipc_proxy:
            ipc_params["proxy"] = ipc_proxy
        return ipc_params

    async def send_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str = "0",
        tier: str | None = None,
        auth_file: str | None = None,
        cookies: dict[str, str] | None = None,
        expected_cookie_id: str | None = None,
        expected_proxy_version: int | None = None,
        ctx: SessionContext | None = None,
        proxy_url: str | None = _DEFAULT_PROXY,
        response_headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        """Execute non-streaming HTTP request directly."""
        t0 = time.perf_counter()
        effective_proxy = self._resolve_effective_proxy(ctx=ctx, proxy_url=proxy_url)
        # 必须在网络等待前捕获 Cookie、代际与代理版本，不能用响应到达后的新凭据回填。
        request_cookies = (
            cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
        )
        cookie_id = (
            expected_cookie_id
            if expected_cookie_id is not None
            else (ctx.cookie_id if ctx is not None else get_cookie_id_from_meta(auth_file))
        )
        proxy_version = (
            expected_proxy_version
            if expected_proxy_version is not None
            else (
                ctx.proxy_version
                if ctx is not None
                else (get_proxy_version_from_meta(auth_file) if auth_file else None)
            )
        )
        ipc_proc = self._resolve_ipc_process(url, request_cookies, effective_proxy)
        if ipc_proc is not None:
            ipc_params = self._build_ipc_send_params(
                url=url,
                headers=headers,
                body=body,
                auth_user=auth_user,
                tier=tier,
                request_cookies=request_cookies,
                stream=False,
                proxy_url=effective_proxy,
            )
            data = await ipc_proc.request(
                "rpc.send", ipc_params, timeout=self.timeout + 5.0
            )
            if not data.get("ok"):
                err_msg = str(data.get("error") or "IPC rpc.send failed")
                if data.get("localWaa"):
                    raise LocalWaaError(err_msg)
                raise TransportError(f"HTTP request failed: {err_msg}")
            raw_sc = data.get("setCookie")
            if isinstance(raw_sc, list):
                _sync_raw_set_cookies(
                    [str(x) for x in raw_sc if x],
                    auth_file=auth_file,
                    cookies=request_cookies,
                    expected_cookie_id=cookie_id,
                    expected_proxy_version=proxy_version,
                )
            status_code = int(str(data.get("status") or 200))
            b64_body = str(data.get("body") or "")
            raw_bytes = base64.b64decode(b64_body) if b64_body else b""
            if response_headers is not None:
                response_headers.update(_response_headers(data.get("headers")))
            return status_code, raw_bytes

        clean_headers = await _ensure_authorization_header(
            headers,
            auth_user=auth_user,
            tier=tier,
            auth_file=auth_file,
            cookies=request_cookies,
        )
        logger.debug(
            "发送请求: url=%s, body_len=%d, u/%s",
            url,
            len(body),
            auth_user,
        )

        client = await self._get_client(
            ctx=ctx, proxy_url=proxy_url, acquire_inflight=True
        )
        try:
            resp = await client.post(
                url,
                headers=clean_headers,
                content=body.encode("utf-8", errors="replace"),
            )
            _sync_response_cookies(
                resp,
                auth_file=auth_file,
                cookies=request_cookies,
                expected_cookie_id=cookie_id,
                expected_proxy_version=proxy_version,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            logger.debug(
                "请求完成: status=%d, 耗时=%.1fms, 响应长度=%d",
                resp.status_code,
                elapsed_ms,
                len(resp.content),
            )
            if response_headers is not None:
                response_headers.update(_response_headers(dict(resp.headers)))
            return resp.status_code, resp.content
        except Exception as exc:
            err_detail = (
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            )
            if isinstance(
                exc,
                (
                    httpx.ConnectTimeout,
                    httpx.ConnectError,
                    httpx.PoolTimeout,
                    httpx.RemoteProtocolError,
                ),
            ):
                await self._reset_stale_client(client)
            logger.error(
                "HTTP 请求失败: url=%s, proxy=%s, error=%s",
                url,
                mask_proxy_url(effective_proxy) or "direct",
                mask_proxy_url(err_detail),
            )
            raise TransportError(
                f"HTTP request failed: {mask_proxy_url(err_detail)}"
            ) from exc
        finally:
            await self._release_inflight(client)

    async def send_streaming_request(
        self,
        *,
        url: str,
        headers: dict[str, str],
        body: str,
        auth_user: str = "0",
        tier: str | None = None,
        auth_file: str | None = None,
        cookies: dict[str, str] | None = None,
        expected_cookie_id: str | None = None,
        expected_proxy_version: int | None = None,
        ctx: SessionContext | None = None,
        proxy_url: str | None = _DEFAULT_PROXY,
    ) -> AsyncGenerator[tuple[str, object], None]:
        """Stream HTTP response chunks directly."""
        effective_proxy = self._resolve_effective_proxy(ctx=ctx, proxy_url=proxy_url)
        # 必须在网络等待前捕获 Cookie、代际与代理版本，不能用响应到达后的新凭据回填。
        request_cookies = (
            cookies if cookies is not None else (_get_auth_cookies(auth_file) or {})
        )
        cookie_id = (
            expected_cookie_id
            if expected_cookie_id is not None
            else (ctx.cookie_id if ctx is not None else get_cookie_id_from_meta(auth_file))
        )
        proxy_version = (
            expected_proxy_version
            if expected_proxy_version is not None
            else (
                ctx.proxy_version
                if ctx is not None
                else (get_proxy_version_from_meta(auth_file) if auth_file else None)
            )
        )
        ipc_proc = self._resolve_ipc_process(url, request_cookies, effective_proxy)
        if ipc_proc is not None:
            ipc_params = self._build_ipc_send_params(
                url=url,
                headers=headers,
                body=body,
                auth_user=auth_user,
                tier=tier,
                request_cookies=request_cookies,
                stream=True,
                proxy_url=effective_proxy,
            )
            try:
                async with contextlib.aclosing(
                    ipc_proc.stream_request(
                        "rpc.send", ipc_params, timeout=self.timeout + 5.0
                    )
                ) as stream:
                    async for ev in stream:
                        ev_type = str(ev.get("event") or "")
                        if ev_type == "response":
                            raw_sc = ev.get("setCookie")
                            if isinstance(raw_sc, list):
                                _sync_raw_set_cookies(
                                    [str(x) for x in raw_sc if x],
                                    auth_file=auth_file,
                                    cookies=request_cookies,
                                    expected_cookie_id=cookie_id,
                                    expected_proxy_version=proxy_version,
                                )
                            yield ("status", int(str(ev.get("status") or 200)))
                            if response_meta := _response_headers(ev.get("headers")):
                                yield ("headers", response_meta)
                        elif ev_type == "chunk":
                            raw_chunk = ev.get("data")
                            if isinstance(raw_chunk, str) and raw_chunk:
                                if ev.get("encoding") == "utf8":
                                    yield ("chunk", raw_chunk.encode("utf-8"))
                                else:
                                    yield ("chunk", base64.b64decode(raw_chunk))
                        elif ev_type == "error" or not ev.get("ok", True):
                            err_msg = str(ev.get("error") or "IPC stream failed")
                            if ev.get("localWaa"):
                                raise LocalWaaError(err_msg)
                            yield ("error", err_msg)
                            return
                        elif ev_type == "done":
                            return
            except LocalWaaError:
                raise
            except Exception as exc:
                err_detail = (
                    f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                )
                yield ("error", err_detail)
            return

        clean_headers = await _ensure_authorization_header(
            headers,
            auth_user=auth_user,
            tier=tier,
            auth_file=auth_file,
            cookies=request_cookies,
        )
        logger.debug("建立流式请求: url=%s, u/%s", url, auth_user)

        client = await self._get_client(
            ctx=ctx, proxy_url=proxy_url, acquire_inflight=True
        )

        resp = None
        try:
            req = client.build_request(
                "POST",
                url,
                headers=clean_headers,
                content=body.encode("utf-8", errors="replace"),
            )
            resp = await client.send(req, stream=True)
            _sync_response_cookies(
                resp,
                auth_file=auth_file,
                cookies=request_cookies,
                expected_cookie_id=cookie_id,
                expected_proxy_version=proxy_version,
            )
            yield ("status", resp.status_code)
            if response_meta := _response_headers(dict(resp.headers)):
                yield ("headers", response_meta)

            if resp.status_code != 200:
                err_body = await resp.aread()
                yield ("chunk", err_body)
                return

            async for chunk in resp.aiter_bytes():
                if chunk:
                    yield ("chunk", chunk)

        except Exception as exc:
            err_detail = (
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            )
            if isinstance(
                exc,
                (
                    httpx.ConnectTimeout,
                    httpx.ConnectError,
                    httpx.PoolTimeout,
                    httpx.RemoteProtocolError,
                ),
            ):
                await self._reset_stale_client(client)
            logger.warning(
                "流式传输异常 (proxy=%s): %s",
                mask_proxy_url(effective_proxy) or "direct",
                mask_proxy_url(err_detail),
            )
            yield ("error", mask_proxy_url(err_detail))
        finally:
            try:
                if resp is not None:
                    await resp.aclose()
            finally:
                await self._release_inflight(client)
