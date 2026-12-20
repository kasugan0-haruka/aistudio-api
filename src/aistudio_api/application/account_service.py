"""账号管理应用服务，协调 account_store 与 Cookie 导入。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

    from aistudio_api.infrastructure.account.account_models import (
        AccountMeta,
        AccountPreset,
    )
    from aistudio_api.infrastructure.account.account_store import AccountStore
    from aistudio_api.infrastructure.gateway.session import GatewaySession

from aistudio_api.infrastructure.account.proxy_policy import (
    bind_rule_if_unset,
    mask_proxy_url,
    merge_proxy_input,
    resolve_effective_proxy,
    validate_proxy_url,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("account")


class AccountService:
    """账号管理服务。"""

    def __init__(
        self,
        account_store: AccountStore,
    ) -> None:
        self._store = account_store
        self._rotate_429_until: dict[str, float] = {}
        self._rotate_recent_ok_until: dict[str, float] = {}
        self._rotate_locks: dict[
            str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]
        ] = {}

    def list_accounts(self) -> list[AccountMeta]:
        """列出所有账号。"""
        return self._store.list_accounts()

    def get_account(self, account_id: str) -> AccountMeta | None:
        """获取单个账号。"""
        return self._store.get_account(account_id)

    def get_active_account(self) -> AccountMeta | None:
        """获取当前活跃账号。"""
        return self._store.get_active_account()

    def is_cookie_generation_current(
        self, account_id: str, cookie_id: str | None
    ) -> bool:
        """旧请求或探活结果不得影响已重新导入的当前凭据。"""
        return self._store.is_cookie_generation_current(account_id, cookie_id)

    def is_proxy_version_current(self, account_id: str, proxy_version: int) -> bool:
        """旧代理版本的在途请求不得回写或重放到新代理。"""
        return self._store.is_proxy_version_current(account_id, proxy_version)

    def set_active_account(self, account_id: str) -> None:
        """设置当前活跃账号。"""
        self._store.set_active_account(account_id)

    async def activate_account(
        self,
        account_id: str,
        session: GatewaySession,
    ) -> AccountMeta | None:
        """切换到指定账号。"""
        account = self._store.get_account(account_id)
        if account is None or account.needs_verification:
            return None

        auth_path = self._store.get_auth_path_optional(account_id, require_exists=False)
        if auth_path is None:
            logger.error("账号目录不存在: %s", account_id)
            return None

        self._store.set_active_account(account_id)
        await session.switch_auth(str(auth_path))
        ctx = await session.ensure_ready()
        if ctx is not None:
            ctx.account_id = account.id
            ctx.proxy_url = resolve_effective_proxy(account)
            ctx.proxy_version = account.proxy_version
        logger.debug("激活账号会话: %s (%s)", account_id, account.name)
        return account

    def delete_account(self, account_id: str) -> bool:
        """删除账号。"""
        return self._store.delete_account(account_id)

    def update_account(self, account_id: str, name: str) -> AccountMeta | None:
        """更新账号名称。"""
        return self._store.update_account(account_id, name)

    def update_account_email(self, account_id: str, email: str) -> bool:
        """更新账号的登录邮箱。"""
        return self._store.update_account_email(account_id, email)

    def update_account_tier(
        self, account_id: str, tier: str, checked_at: float | None = None
    ) -> bool:
        """更新账号的订阅权益等级 (Free / Pro / Ultra / Plus)。"""
        return self._store.update_account_tier(account_id, tier, checked_at=checked_at)

    def update_account_cookies(
        self,
        account_id: str | None = None,
        *,
        auth_file: str | Path | None = None,
        new_cookies: dict[str, str],
        rotated_at: float | None = None,
        expected_cookie_id: str | None = None,
        expected_proxy_version: int | None = None,
        expected_anchor: str | None = None,
    ) -> list[str]:
        """更新账号及其同源兄弟账号的 Cookie 凭据。"""
        return self._store.update_account_cookies(
            account_id=account_id,
            auth_file=auth_file,
            new_cookies=new_cookies,
            rotated_at=rotated_at,
            expected_cookie_id=expected_cookie_id,
            expected_proxy_version=expected_proxy_version,
            expected_anchor=expected_anchor,
        )

    async def rotate_account_cookies(
        self,
        account_id: str,
        session: GatewaySession | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        respect_backoff: bool = False,
    ) -> dict[str, object]:
        """调用 Google RotateCookies 刷新指定账号的滚动 Cookie，并同步更新同源子账号与内存会话。"""
        from aistudio_api.infrastructure.account.account_prober import (
            rotate_google_cookies,
        )
        from aistudio_api.infrastructure.account.cookie_codec import (
            compute_session_anchor,
        )
        from aistudio_api.infrastructure.account.credential_cache import (
            load_cookies_from_auth_file,
        )

        auth_path = self._store.get_auth_path(account_id)
        if not auth_path:
            return {"ok": False, "status": 0, "updated": []}

        account = self._store.get_account(account_id)
        if account is None:
            return {"ok": False, "status": 0, "updated": []}
        expected_cookie_id = account.cookie_id or ""
        expected_proxy_version = account.proxy_version
        eff_proxy = resolve_effective_proxy(account)
        backoff_key = f"{expected_cookie_id or account_id}::{eff_proxy or 'direct'}"

        def _sync_active_session(
            delta_or_fresh: dict[str, str], target_ids: set[str]
        ) -> None:
            if session is None or session.active_context is None or not delta_or_fresh:
                return
            active_ctx = session.active_context
            active_file = active_ctx.auth_file
            is_current_ctx = (
                session.is_context_current(active_ctx)
                if hasattr(session, "is_context_current")
                else True
            )
            if (
                active_file
                and is_current_ctx
                and (
                    str(auth_path) == str(active_file)
                    or Path(str(active_file)).parent.name in target_ids
                )
            ):
                active_ctx.cookies.update(delta_or_fresh)

        # 获取锁前非阻塞检查退避与近期成功缓存，避免高频 401/403 排队等待
        if respect_backoff:
            now_pre = time.monotonic()
            if now_pre < self._rotate_429_until.get(backoff_key, 0.0):
                return {
                    "ok": False,
                    "status": 429,
                    "updated": [],
                    "skipped": "rate_limit_backoff",
                }
            if now_pre < self._rotate_recent_ok_until.get(backoff_key, 0.0):
                fresh_cookies = load_cookies_from_auth_file(auth_path)
                _sync_active_session(fresh_cookies, {account_id})
                return {
                    "ok": True,
                    "status": 200,
                    "updated": [],
                    "skipped": "recent_rotation_reused",
                    "cookies": fresh_cookies,
                }

        loop = asyncio.get_running_loop()
        cached_lock = self._rotate_locks.get(backoff_key)
        if cached_lock is None or cached_lock[0] is not loop:
            lock = asyncio.Lock()
            self._rotate_locks[backoff_key] = (loop, lock)
        else:
            lock = cached_lock[1]

        pre_wait_cookies = (
            dict(load_cookies_from_auth_file(auth_path))
            if (respect_backoff and lock.locked())
            else None
        )

        async with lock:
            cur_acc = self._store.get_account(account_id)
            if (
                cur_acc is None
                or not self.is_cookie_generation_current(account_id, expected_cookie_id)
                or not self.is_proxy_version_current(account_id, expected_proxy_version)
                or resolve_effective_proxy(cur_acc) != eff_proxy
            ):
                return {"ok": False, "status": 0, "stale": True, "updated": []}
            now_mono = time.monotonic()
            if respect_backoff:
                if now_mono < self._rotate_429_until.get(backoff_key, 0.0):
                    return {
                        "ok": False,
                        "status": 429,
                        "updated": [],
                        "skipped": "rate_limit_backoff",
                    }
                fresh_cookies = load_cookies_from_auth_file(auth_path)
                coalesced_updated = (
                    [
                        k
                        for k, v in fresh_cookies.items()
                        if v and pre_wait_cookies.get(k) != v
                    ]
                    if pre_wait_cookies is not None
                    else []
                )
                if (
                    now_mono < self._rotate_recent_ok_until.get(backoff_key, 0.0)
                    or bool(coalesced_updated)
                ):
                    _sync_active_session(fresh_cookies, {account_id})
                    return {
                        "ok": True,
                        "status": 200,
                        "updated": coalesced_updated,
                        "skipped": "recent_rotation_reused",
                        "cookies": fresh_cookies,
                    }

            initial_cdict = load_cookies_from_auth_file(auth_path)
            if not initial_cdict:
                return {"ok": False, "status": 0, "updated": []}
            initial_anchor = compute_session_anchor(initial_cdict)
            working_cookies = dict(initial_cdict)

            result = await rotate_google_cookies(
                working_cookies, client=client, proxy_url=eff_proxy
            )
            cur_acc = self._store.get_account(account_id)
            if (
                cur_acc is None
                or not self.is_cookie_generation_current(account_id, expected_cookie_id)
                or not self.is_proxy_version_current(account_id, expected_proxy_version)
                or resolve_effective_proxy(cur_acc) != eff_proxy
            ):
                return {**result, "ok": False, "stale": True, "updated": []}
            hit_rate_limit = result.get("status") == 429

            raw_changed = result.get("changed_cookies")
            if isinstance(raw_changed, dict):
                changed_cookies = {
                    str(k): str(v)
                    for k, v in raw_changed.items()
                    if k and v and initial_cdict.get(str(k)) != str(v)
                }
            else:
                changed_cookies = {
                    k: v
                    for k, v in working_cookies.items()
                    if v and initial_cdict.get(k) != v
                }

            if not result.get("ok") and not hit_rate_limit:
                # 若当前子账号缺少最新滚动种子，尝试合并同会话同代理兄弟账号的 Cookie 重试
                target_cid = cur_acc.cookie_id
                for sib in self._store.list_accounts():
                    if (
                        sib.id == account_id
                        or (sib.cookie_id or "") != expected_cookie_id
                        or resolve_effective_proxy(sib) != eff_proxy
                    ):
                        continue
                    sib_path = self._store.get_auth_path(sib.id)
                    if not sib_path:
                        continue
                    sib_cookies = load_cookies_from_auth_file(sib_path)
                    if not sib_cookies:
                        continue
                    same_anchor = bool(
                        initial_anchor
                        and compute_session_anchor(sib_cookies) == initial_anchor
                    )
                    same_cid = bool(target_cid and sib.cookie_id == target_cid)
                    if not (same_anchor or same_cid):
                        continue
                    merged_sib = {**initial_cdict, **sib_cookies}
                    initial_sib = dict(merged_sib)
                    sib_res = await rotate_google_cookies(
                        merged_sib, client=client, proxy_url=eff_proxy
                    )
                    cur_acc = self._store.get_account(account_id)
                    if (
                        cur_acc is None
                        or not self.is_cookie_generation_current(
                            account_id, expected_cookie_id
                        )
                        or not self.is_proxy_version_current(
                            account_id, expected_proxy_version
                        )
                        or resolve_effective_proxy(cur_acc) != eff_proxy
                    ):
                        return {**sib_res, "ok": False, "stale": True, "updated": []}
                    if sib_res.get("status") == 429:
                        hit_rate_limit = True
                        result = sib_res
                        break
                    if sib_res.get("ok"):
                        working_cookies = merged_sib
                        result = sib_res
                        raw_sib_changed = sib_res.get("changed_cookies")
                        if isinstance(raw_sib_changed, dict):
                            changed_cookies = {
                                str(k): str(v)
                                for k, v in raw_sib_changed.items()
                                if k and v and initial_sib.get(str(k)) != str(v)
                            }
                        else:
                            changed_cookies = {
                                k: v
                                for k, v in merged_sib.items()
                                if v and initial_sib.get(k) != v
                            }
                        for k, v in sib_cookies.items():
                            if v and k not in initial_cdict:
                                changed_cookies.setdefault(k, v)
                        break

            if hit_rate_limit:
                self._rotate_429_until[backoff_key] = time.monotonic() + 120.0

            if result.get("ok"):
                if initial_anchor:
                    cur_disk_anchor = compute_session_anchor(
                        load_cookies_from_auth_file(auth_path)
                    )
                    if cur_disk_anchor != initial_anchor:
                        return {**result, "ok": False, "stale": True, "updated": []}
                self._rotate_429_until.pop(backoff_key, None)
                self._rotate_recent_ok_until[backoff_key] = time.monotonic() + 15.0
                now_ts = time.time()
                updated_ids = self._store.update_account_cookies(
                    account_id=account_id,
                    new_cookies=changed_cookies,
                    rotated_at=now_ts,
                    expected_cookie_id=expected_cookie_id,
                    expected_proxy_version=expected_proxy_version,
                    expected_anchor=initial_anchor or None,
                )
                _sync_active_session(changed_cookies, {account_id, *updated_ids})
                updated_names = result.get("updated")
                if isinstance(updated_names, list) and updated_names:
                    logger.debug(
                        "Cookie 轮换成功: account=%s, 更新项=%s, 同步账号数=%d",
                        account_id,
                        updated_names,
                        len(updated_ids),
                    )
                latest_cookies = load_cookies_from_auth_file(auth_path) or {
                    **working_cookies,
                    **changed_cookies,
                }
                return {**result, "cookies": latest_cookies}
            return {**result, "cookies": working_cookies}

    def save_account_from_cookies(
        self,
        *,
        name: str,
        email: str | None,
        storage_state: dict[str, object],
        account_id: str | None = None,
        auth_user: str = "0",
        cookie_id: str | None = None,
        tier: str | None = None,
        tier_checked_at: float | None = None,
        enabled: bool = True,
        group: str = "default",
        notes: str = "",
        outbound_proxy: str | None = None,
    ) -> AccountMeta:
        """从 Cookie 存储状态保存新账号。"""
        account = self._store.save_account(
            name=name,
            email=email,
            storage_state=storage_state,
            account_id=account_id,
            auth_user=auth_user,
            cookie_id=cookie_id,
            tier=tier,
            tier_checked_at=tier_checked_at,
            enabled=enabled,
            group=group,
            notes=notes,
            outbound_proxy=outbound_proxy,
        )
        bind_rule_if_unset(self._store, account)
        return account

    def batch_import_accounts(
        self,
        probed_list: list[dict[str, object]],
        storage_state: dict[str, object],
        prefix: str = "Google Account",
        cookie_id: str | None = None,
        outbound_proxy: str | None = None,
    ) -> list[AccountMeta]:
        """批量导入探活到的账号列表（写入前预校验同源会话所有子账号的生效出站代理一致性，冲突时零部分落盘）。"""
        from aistudio_api.infrastructure.account.account_models import (
            AccountMeta as _AccountMeta,
        )
        from aistudio_api.infrastructure.account.cookie_codec import (
            compute_session_anchor,
        )
        from aistudio_api.infrastructure.account.credential_cache import (
            load_cookies_from_auth_file,
        )
        from aistudio_api.infrastructure.config import (
            get_configured_account_proxy_rules,
        )

        try:
            rules = get_configured_account_proxy_rules()
        except Exception:
            rules = {}

        raw_cookies_list = storage_state.get("cookies")
        incoming_cookies: dict[str, str] = {}
        if isinstance(raw_cookies_list, list):
            incoming_cookies = {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in raw_cookies_list
                if isinstance(c, dict) and c.get("name")
            }
        elif isinstance(raw_cookies_list, dict):
            incoming_cookies = {
                str(k): str(v) for k, v in raw_cookies_list.items() if k
            }
        incoming_anchor = compute_session_anchor(incoming_cookies)

        existing_accounts = self._store.list_accounts()
        existing_by_email_u: dict[tuple[str, str], AccountMeta] = {
            ((a.email or "").strip().lower(), str(a.auth_user or "0")): a
            for a in existing_accounts
            if a.email
        }
        same_anchor_existing: list[AccountMeta] = []
        if incoming_anchor:
            for a in existing_accounts:
                apath = self._store.get_auth_path(a.id)
                if (
                    apath is not None
                    and compute_session_anchor(load_cookies_from_auth_file(apath))
                    == incoming_anchor
                ):
                    same_anchor_existing.append(a)

        resolved_batch_proxy = outbound_proxy
        if not (resolved_batch_proxy and str(resolved_batch_proxy).strip()):
            candidate_explicit_proxies: set[str] = set()
            for a in same_anchor_existing:
                if (a.outbound_proxy or "").strip():
                    candidate_explicit_proxies.add(
                        validate_proxy_url(a.outbound_proxy)
                    )
            for p in probed_list:
                em = str(p.get("email") or "").strip().lower()
                u_idx = str(p.get("auth_user") or "0")
                matched_ex = existing_by_email_u.get((em, u_idx)) if em else None
                if matched_ex is not None and (matched_ex.outbound_proxy or "").strip():
                    candidate_explicit_proxies.add(
                        validate_proxy_url(matched_ex.outbound_proxy)
                    )
                elif em and em in rules:
                    rule_px = str(rules[em].get("outbound_proxy") or "").strip()
                    if rule_px:
                        candidate_explicit_proxies.add(validate_proxy_url(rule_px))
            if len(candidate_explicit_proxies) > 1:
                masked_list = ", ".join(
                    sorted(mask_proxy_url(px) or "direct" for px in candidate_explicit_proxies)
                )
                raise ValueError(
                    f"同一登录会话的子账号命中了多个冲突的出站代理 ({masked_list})，"
                    "共享同一浏览器会话的多登账号必须使用相同的出站代理"
                )
            if len(candidate_explicit_proxies) == 1:
                resolved_batch_proxy = next(iter(candidate_explicit_proxies))

        # 写入前模拟核对所有即将导入的子账号及同锚点存量账号的最终生效代理
        overwritten_ids: set[str] = set()
        resolved_eff_proxies: set[str | None] = set()
        for p in probed_list:
            u_idx = str(p.get("auth_user") or "0")
            email_val = str(p["email"]) if p.get("email") else None
            em_key = (email_val or "").strip().lower()
            matched_ex = existing_by_email_u.get((em_key, u_idx)) if em_key else None
            if matched_ex is not None:
                overwritten_ids.add(matched_ex.id)
            prev_proxy = matched_ex.outbound_proxy if matched_ex is not None else ""
            if resolved_batch_proxy is not None and str(resolved_batch_proxy).strip():
                sim_proxy = merge_proxy_input(resolved_batch_proxy, prev_proxy)
            elif prev_proxy:
                sim_proxy = prev_proxy
            elif em_key and em_key in rules and rules[em_key].get("outbound_proxy"):
                sim_proxy = validate_proxy_url(rules[em_key]["outbound_proxy"])
            else:
                sim_proxy = ""
            sim_meta = _AccountMeta(
                id=matched_ex.id if matched_ex is not None else "",
                name="",
                email=email_val,
                created_at="",
                auth_user=u_idx,
                outbound_proxy=sim_proxy,
            )
            resolved_eff_proxies.add(resolve_effective_proxy(sim_meta, rules=rules))

        for other in same_anchor_existing:
            if other.id not in overwritten_ids:
                resolved_eff_proxies.add(resolve_effective_proxy(other, rules=rules))

        if len(resolved_eff_proxies) > 1:
            masked_eff = ", ".join(
                sorted(mask_proxy_url(px) or "direct" for px in resolved_eff_proxies)
            )
            raise ValueError(
                f"同源登录会话的子账号解析到冲突的出站代理 ({masked_eff})；"
                "共享同一浏览器会话的多登账号必须使用相同的出站代理"
            )

        imported: list[AccountMeta] = []
        now_ts = time.time()
        for p in probed_list:
            u_idx = str(p.get("auth_user") or "0")
            raw_tier = p.get("tier")
            tier = str(raw_tier) if raw_tier is not None else None
            checked_at = (
                now_ts if (p.get("tier_probed") or raw_tier is not None) else None
            )
            email_val = str(p["email"]) if p.get("email") else None
            acc_name = (
                f"{prefix} (u/{u_idx})"
                if len(probed_list) > 1 or u_idx != "0"
                else prefix
            )
            account = self._store.save_account(
                name=acc_name,
                email=email_val,
                storage_state=storage_state,
                auth_user=u_idx,
                cookie_id=cookie_id,
                tier=tier,
                tier_checked_at=checked_at,
                outbound_proxy=resolved_batch_proxy,
            )
            bind_rule_if_unset(self._store, account)
            imported.append(account)

        if not self.get_active_account() and imported:
            self.set_active_account(imported[0].id)
        return imported

    def get_account_auth_path(self, account_id: str) -> Path | None:
        """获取指定账号的 auth.json 路径。"""
        return self._store.get_auth_path(account_id)

    def mark_needs_verification(
        self, account_id: str, reason: str | None
    ) -> AccountMeta | None:
        return self._store.mark_needs_verification(account_id, reason)

    def clear_needs_verification(self, account_id: str) -> AccountMeta | None:
        return self._store.clear_needs_verification(account_id)

    def toggle_account_enabled(
        self, account_id: str, enabled: bool | None = None
    ) -> AccountMeta | None:
        """切换账号的启用/禁用状态。"""
        return self._store.toggle_account_enabled(account_id, enabled)

    def update_account_group(self, account_id: str, group: str) -> AccountMeta | None:
        """更新账号所属分组。"""
        return self._store.update_account_group(account_id, group)

    def update_account_notes(self, account_id: str, notes: str) -> AccountMeta | None:
        """更新账号运维备注。"""
        return self._store.update_account_notes(account_id, notes)

    def update_account_proxy(
        self,
        account_id: str,
        outbound_proxy: str,
        *,
        apply_to_siblings: bool = True,
    ) -> AccountMeta | None:
        """更新账号出站代理。"""
        return self._store.update_account_proxy(
            account_id, outbound_proxy, apply_to_siblings=apply_to_siblings
        )

    def list_groups(self) -> list[str]:
        """列出当前存在的所有分组。"""
        return self._store.list_groups()

    def batch_toggle_group(self, group: str, enabled: bool) -> list[AccountMeta]:
        """按分组批量切换使能状态。"""
        return self._store.batch_toggle_group(group, enabled)

    def list_presets(self) -> list[AccountPreset]:
        """列出所有预设方案。"""
        return self._store.list_presets()

    def get_preset(self, preset_id: str) -> AccountPreset | None:
        """获取单个预设方案。"""
        return self._store.get_preset(preset_id)

    def save_preset(self, preset: AccountPreset) -> AccountPreset:
        """保存或更新预设方案。"""
        return self._store.save_preset(preset)

    def delete_preset(self, preset_id: str) -> bool:
        """删除自定义预设。"""
        return self._store.delete_preset(preset_id)

    def create_snapshot_preset(self, name: str, description: str = "") -> AccountPreset:
        """快照保存当前所有已启用账号。"""
        return self._store.create_snapshot_preset(name, description)

    def apply_preset(
        self, preset_id: str
    ) -> tuple[AccountPreset, list[str], list[str]]:
        """一键应用预设方案。"""
        return self._store.apply_preset(preset_id)
