"""Background maintenance tasks for tier probing and rolling cookie rotation."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import httpx

from aistudio_api.infrastructure.account import (
    account_prober,
    credential_cache,
)
from aistudio_api.infrastructure.account.proxy_policy import (
    bind_rule_if_unset,
    resolve_effective_proxy,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.account_service import AccountService
    from aistudio_api.infrastructure.account.account_models import AccountMeta
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.gateway.client import AIStudioClient

logger = get_logger("background")


async def auto_refresh_tiers(
    account_store: AccountStore,
    client: AIStudioClient | None,
    *,
    force: bool = False,
) -> dict[str, int]:
    """Probe missing emails and stale (or all, when force=True) benefit tiers."""
    from aistudio_api.infrastructure.account.account_models import (
        CURRENT_TIER_PROBE_VERSION,
    )

    now_ts = time.time()
    accounts_to_check = [
        a
        for a in account_store.list_accounts()
        if force
        or not a.email
        or (a.tier_checked_at is None)
        or (a.tier_probe_version < CURRENT_TIER_PROBE_VERSION)
        or (now_ts - (a.tier_checked_at or 0) > 86400 * 3)
    ]
    if not accounts_to_check:
        return {"checked": 0, "updated": 0, "upgraded": 0}

    logger.info("校验账号邮箱与订阅等级: 待检测=%d", len(accounts_to_check))
    upgraded_count = 0
    updated_count = 0
    checked_count = 0
    sem = asyncio.Semaphore(4)
    clients_by_proxy: dict[str | None, httpx.AsyncClient] = {}

    def _get_probe_client(eff_proxy: str | None) -> httpx.AsyncClient:
        existing = clients_by_proxy.get(eff_proxy)
        if existing is None or existing.is_closed:
            existing = httpx.AsyncClient(
                timeout=8.0,
                proxy=eff_proxy,
                follow_redirects=True,
                http2=True,
                trust_env=False,
            )
            clients_by_proxy[eff_proxy] = existing
        return existing

    try:
        # 预先按当前各账号的生效出站代理分组创建隔离连接池
        for acc in accounts_to_check:
            _get_probe_client(resolve_effective_proxy(acc))

        async def _check_one(a: AccountMeta) -> None:
            nonlocal checked_count, updated_count, upgraded_count
            apath = account_store.get_auth_path(a.id)
            if not apath:
                return
            async with sem:
                try:
                    cdict = credential_cache.load_cookies_from_auth_file(apath)
                    if not cdict:
                        return
                    cur_acc = account_store.get_account(a.id) or a
                    probe_client = _get_probe_client(resolve_effective_proxy(cur_acc))
                    if not cur_acc.email:
                        em = await account_prober.probe_account_email(
                            cdict,
                            auth_user=cur_acc.auth_user or "0",
                            client=probe_client,
                        )
                        if em:
                            account_store.update_account_email(a.id, em)
                            cur_acc = account_store.get_account(a.id) or cur_acc
                            was_ver = cur_acc.proxy_version
                            bind_rule_if_unset(account_store, cur_acc)
                            cur_acc = account_store.get_account(a.id) or cur_acc
                            probe_client = _get_probe_client(
                                resolve_effective_proxy(cur_acc)
                            )
                            if (
                                cur_acc.proxy_version != was_ver
                                and client is not None
                                and client.session is not None
                            ):
                                active_now = account_store.get_active_account()
                                if active_now is not None and active_now.id == a.id:
                                    await client.session.switch_auth(str(apath))
                    old_tier = cur_acc.tier or "Free"
                    probed_tier = await account_prober.probe_account_benefit_tier(
                        cdict,
                        auth_user=cur_acc.auth_user or "0",
                        client=probe_client,
                        default=None,
                    )
                    if probed_tier is None:
                        logger.debug(
                            "账号 %s (u/%s) 订阅等级探测未成功，保留原等级 %s",
                            a.id,
                            cur_acc.auth_user,
                            old_tier,
                        )
                        return
                    checked_count += 1
                    resolved_tier = (
                        "Ultra_20X"
                        if old_tier == "Ultra_20X" and probed_tier == "Ultra"
                        else probed_tier
                    )
                    account_store.update_account_tier(
                        a.id, resolved_tier, checked_at=now_ts
                    )
                    active_now = account_store.get_active_account()
                    if (
                        active_now is not None
                        and active_now.id == a.id
                        and client is not None
                        and client.session is not None
                    ):
                        client.session._tier = resolved_tier
                        if client.session.active_context is not None:
                            client.session.active_context.tier = resolved_tier
                    if resolved_tier != old_tier:
                        updated_count += 1
                        if old_tier == "Free" and resolved_tier != "Free":
                            upgraded_count += 1
                        model_discovery.invalidate_cache()
                        logger.info(
                            "账号订阅等级更新: id=%s (u/%s) %s -> %s",
                            a.id,
                            cur_acc.auth_user,
                            old_tier,
                            resolved_tier,
                        )
                except Exception as e:
                    logger.debug("账号 %s 订阅检测失败: %s", a.id, e)

        await asyncio.gather(*(_check_one(a) for a in accounts_to_check))
    finally:
        for cli in clients_by_proxy.values():
            if not cli.is_closed:
                with contextlib.suppress(Exception):
                    await cli.aclose()

    logger.info(
        "账号校验完成: 已检测=%d, 等级变更=%d, 付费升级=%d",
        checked_count,
        updated_count,
        upgraded_count,
    )
    return {
        "checked": checked_count,
        "updated": updated_count,
        "upgraded": upgraded_count,
    }


async def cookie_rotation_loop(
    account_store: AccountStore,
    account_service: AccountService,
    rotator: AccountRotator,
    client: AIStudioClient,
    *,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """兼容委托至统一的空闲门控后台保活循环 `cookie_keepalive.keepalive_loop`。"""
    _ = (account_service, rotator, client)
    from aistudio_api.application.cookie_keepalive import keepalive_loop

    await keepalive_loop(account_store=account_store, sleep_fn=sleep_fn)
