"""Account outbound proxy validation, credential redaction, and rule resolution."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from aistudio_api.infrastructure.account.account_models import AccountMeta

DEFAULT_DESKTOP = "http://127.0.0.1:7894"
LAX_DESKTOP = "http://127.0.0.1:7895"

_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5"})
_STANDARD_SCHEME_PORTS: dict[str, int] = {
    "http": 80,
    "https": 443,
    "socks5": 1080,
}

_USERINFO = re.compile(
    r"""(?i)\b((?:https?|socks5)://)([^/:\s?#"'@]*)(?::([^/\s?#"']*))?@"""
)


class _ProxyUpdatableStore(Protocol):
    def update_account_proxy(
        self,
        account_id: str,
        outbound_proxy: str,
        *,
        apply_to_siblings: bool = True,
    ) -> AccountMeta | None: ...


def mask_proxy_url(value: str | None) -> str:
    """同时支持单个 URL 和包含 URL 的异常信息，不对凭据做解码。"""
    return _USERINFO.sub(
        lambda m: f"{m[1]}{m[2]}:***@" if m[2] and m[3] is not None else f"{m[1]}***@",
        value or "",
    )


def validate_proxy_url(value: str | None) -> str:
    """校验并规范化出站代理配置（"" 继承全局，"direct" 显式直连，或 http/https/socks5 URL）。"""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    if raw.lower() == "direct":
        return "direct"
    if any(c.isspace() for c in raw) or "\\" in raw:
        raise ValueError("代理地址格式无效：不能包含空白字符或反斜杠")

    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        raise ValueError(
            "代理地址协议不受支持：仅支持 http://、https://、socks5:// 或 direct"
        )

    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValueError("代理地址格式无效：不能包含路径、查询参数或片段")

    netloc = parsed.netloc
    if not netloc or netloc.count("@") > 1:
        raise ValueError("代理地址缺少有效主机名或认证格式错误")

    if "@" in netloc and not parsed.username and not parsed.password:
        raise ValueError("代理地址认证信息不能为空")

    hostpart = netloc.rsplit("@", 1)[-1]
    if hostpart.endswith(":"):
        raise ValueError("代理地址端口不能为空")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("代理地址缺少有效主机名")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理地址端口无效：必须在 1~65535 之间") from exc

    if port is not None:
        if not (1 <= port <= 65535):
            raise ValueError("代理地址端口无效：必须在 1~65535 之间")
    elif scheme not in _STANDARD_SCHEME_PORTS:
        raise ValueError("代理地址缺少有效端口")

    return urlunsplit((scheme, netloc, "", "", ""))


def merge_proxy_input(submitted: str | None, existing: str = "") -> str:
    """校验前端或 API 提交的代理值；若与既有代理脱敏形式完全一致，保留原未脱敏凭据。"""
    if submitted is None:
        return ""
    cleaned = str(submitted).strip()
    if not cleaned:
        return ""
    clean_existing = (existing or "").strip()
    if clean_existing and cleaned == mask_proxy_url(clean_existing):
        return clean_existing
    validated = validate_proxy_url(cleaned)
    if validated and validated != "direct":
        parsed = urlsplit(validated)
        if parsed.password == "***" or (
            parsed.username == "***" and parsed.password is None
        ):
            raise ValueError("代理地址包含已脱敏的密码占位符 ***，请填写完整代理密码")
    return validated


def format_ipc_proxy_url(proxy_url: str | None) -> str | None:
    """规范化传递给 Go waa-signer IPC 的代理地址（None/direct 返回 None，省略端口的 socks5 补齐 1080）。"""
    if proxy_url is None:
        return None
    cleaned = str(proxy_url).strip()
    if not cleaned or cleaned.lower() == "direct":
        return None
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme == "socks5":
        try:
            has_port = parsed.port is not None
        except ValueError:
            has_port = True
        if not has_port and parsed.hostname:
            host_str = (
                f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            )
            userinfo = f"{parsed.netloc.rsplit('@', 1)[0]}@" if "@" in parsed.netloc else ""
            return urlunsplit((scheme, f"{userinfo}{host_str}:1080", "", "", ""))
    return cleaned


def _load_default_rules() -> dict[str, dict[str, str]]:
    try:
        from aistudio_api.infrastructure.config import (
            get_configured_account_proxy_rules,
        )

        return get_configured_account_proxy_rules()
    except Exception:
        return {}


def resolve_account_proxy_source(
    account: AccountMeta | None,
    *,
    rules: dict[str, dict[str, str]] | None = None,
) -> tuple[str, str]:
    """返回 (configured_proxy, source)，source 取值为 'account' | 'rule' | ''。"""
    if account is not None:
        explicit = (account.outbound_proxy or "").strip()
        if explicit:
            return explicit, "account"
        email_key = (account.email or "").strip().lower()
        if email_key:
            eff_rules = rules if rules is not None else _load_default_rules()
            rule = eff_rules.get(email_key)
            if isinstance(rule, dict):
                rule_proxy = str(rule.get("outbound_proxy") or "").strip()
                if rule_proxy:
                    return rule_proxy, "rule"
    return "", ""


def resolve_effective_proxy(
    account: AccountMeta | None,
    *,
    rules: dict[str, dict[str, str]] | None = None,
    default_proxy: str | None = None,
) -> str | None:
    """按 account.outbound_proxy -> account_proxy_rules[email] -> default_proxy(settings.proxy_url) 解析生效代理。

    当解析结果为空串或 "direct" 时返回 None（直连），否则返回规范化代理 URL。
    """
    raw_selected, _ = resolve_account_proxy_source(account, rules=rules)
    if not raw_selected:
        if default_proxy is None:
            from aistudio_api.config import settings

            raw_selected = (settings.proxy_url or "").strip()
        else:
            raw_selected = str(default_proxy).strip()

    if not raw_selected or raw_selected.lower() == "direct":
        return None
    try:
        normalized = validate_proxy_url(raw_selected)
    except ValueError:
        return raw_selected
    return None if (not normalized or normalized == "direct") else normalized


def bind_rule_if_unset(
    account_store_or_service: _ProxyUpdatableStore,
    account: AccountMeta,
    *,
    rules: dict[str, dict[str, str]] | None = None,
) -> str:
    """若账号未显式绑定 outbound_proxy 且邮箱命中 account_proxy_rules，则自动持久化绑定并返回。"""
    existing = (account.outbound_proxy or "").strip()
    if existing:
        return existing
    email_key = (account.email or "").strip().lower()
    if not email_key:
        return ""
    eff_rules = rules if rules is not None else _load_default_rules()
    rule = eff_rules.get(email_key)
    if not isinstance(rule, dict):
        return ""
    rule_proxy = validate_proxy_url(rule.get("outbound_proxy"))
    if not rule_proxy:
        return ""
    updated = account_store_or_service.update_account_proxy(
        account.id, rule_proxy, apply_to_siblings=True
    )
    final_proxy = updated.outbound_proxy if updated is not None else rule_proxy
    account.outbound_proxy = final_proxy
    if updated is not None:
        account.proxy_version = updated.proxy_version
    return final_proxy


class _AccountLookupProvider(Protocol):
    def list_accounts(self) -> list[AccountMeta]: ...


def _is_local_http_proxy(url: str | None) -> bool:
    cleaned = (url or "").strip()
    match = re.fullmatch(r"http://127[.]0[.]0[.]1:([1-9][0-9]{0,4})", cleaned)
    return bool(match and int(match[1]) <= 65535)


def _account_email_key(account: AccountMeta) -> str:
    return (account.email or "").strip().lower()


def _resolve_auth_path(
    provider: _AccountLookupProvider, account_id: str
) -> Path | None:
    svc_getter = getattr(provider, "get_account_auth_path", None)
    if callable(svc_getter):
        res = svc_getter(account_id)
        return res if isinstance(res, Path) else None
    store_getter = getattr(provider, "get_auth_path", None)
    if callable(store_getter):
        res = store_getter(account_id)
        return res if isinstance(res, Path) else None
    return None


def probe_egress(
    service: _AccountLookupProvider,
    cookies: dict[str, str],
    reported: str | None = None,
    *,
    email: str | None = None,
    account_id: str | None = None,
    rules: dict[str, dict[str, str]] | None = None,
) -> str:
    """按已知登录态或本机预设规则解析探活出口；扩展上报的 URL 不能充当任意外部代理。"""
    from aistudio_api.infrastructure.account.cookie_codec import compute_session_anchor
    from aistudio_api.infrastructure.account.credential_cache import (
        load_cookies_from_auth_file,
    )

    eff_rules = rules if rules is not None else _load_default_rules()
    accounts = service.list_accounts()
    anchor = compute_session_anchor(cookies)
    norm_email = email.strip().lower() if email else ""

    known: list[AccountMeta] = []
    for account in accounts:
        path = _resolve_auth_path(service, account.id) if anchor else None
        if (
            (account_id and account.id == account_id)
            or (norm_email and _account_email_key(account) == norm_email)
            or (
                path is not None
                and compute_session_anchor(load_cookies_from_auth_file(path)) == anchor
            )
        ):
            known.append(account)
    if known:
        for account in known:
            proxy = (account.outbound_proxy or "").strip() or str(
                eff_rules.get(_account_email_key(account), {}).get("outbound_proxy")
                or ""
            ).strip()
            if proxy:
                return proxy
        return ""

    if norm_email and norm_email in eff_rules:
        return str(eff_rules[norm_email].get("outbound_proxy") or "").strip()

    # 只接受服务端已知的回环端口；桌面默认 7894 在服务端对应全局默认出口。
    clean_reported = (reported or "").strip()
    if (
        clean_reported
        and clean_reported != DEFAULT_DESKTOP
        and _is_local_http_proxy(clean_reported)
    ):
        for rule in eff_rules.values():
            if clean_reported in (
                rule.get("desktop_proxy_url", ""),
                rule.get("outbound_proxy", ""),
            ):
                return str(rule.get("outbound_proxy") or clean_reported).strip()
        if clean_reported == LAX_DESKTOP or any(
            (a.outbound_proxy or "").strip() == clean_reported for a in accounts
        ):
            return clean_reported

    present = {_account_email_key(a) for a in accounts if a.email}
    for address, rule in eff_rules.items():
        if address not in present and rule.get("outbound_proxy"):
            return str(rule["outbound_proxy"]).strip()

    isolated = {
        str(rule["outbound_proxy"]).strip()
        for rule in eff_rules.values()
        if str(rule.get("outbound_proxy") or "").strip()
    }
    if reported is None and len(isolated) == 1:
        return next(iter(isolated))
    return ""


def recommendation(
    accounts: Sequence[AccountMeta],
    *,
    rules: dict[str, dict[str, str]] | None = None,
) -> dict[str, str | bool]:
    """为桌面浏览器扩展计算推荐的本地隔离代理端口与浏览器配置别名。"""
    eff_rules = rules if rules is not None else _load_default_rules()
    for account in accounts:
        rule = eff_rules.get(_account_email_key(account), {})
        desktop = str(rule.get("desktop_proxy_url") or "").strip()
        acc_outbound = (account.outbound_proxy or "").strip()
        rule_outbound = str(rule.get("outbound_proxy") or "").strip()
        if _is_local_http_proxy(acc_outbound) and (
            not desktop or (rule_outbound and rule_outbound != acc_outbound)
        ):
            desktop = acc_outbound
        if _is_local_http_proxy(desktop):
            return {
                "recommended_proxy_url": desktop,
                "recommended_browser_label": str(
                    rule.get("name") or account.name or ""
                ),
                "enforce_recommended_proxy": True,
            }
    return {
        "recommended_proxy_url": DEFAULT_DESKTOP,
        "recommended_browser_label": accounts[0].name if accounts else "",
        "enforce_recommended_proxy": False,
    }


__all__ = [
    "DEFAULT_DESKTOP",
    "LAX_DESKTOP",
    "bind_rule_if_unset",
    "format_ipc_proxy_url",
    "mask_proxy_url",
    "merge_proxy_input",
    "probe_egress",
    "recommendation",
    "resolve_account_proxy_source",
    "resolve_effective_proxy",
    "validate_proxy_url",
]
