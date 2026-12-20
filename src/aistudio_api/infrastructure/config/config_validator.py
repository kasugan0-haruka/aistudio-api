"""Validation helpers for config.yaml sections."""

from __future__ import annotations

import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aistudio_api.infrastructure.account.proxy_policy import validate_proxy_url

VARIANT_ALIASES = {
    "流式": "流式",
    "stream": "流式",
    "假流式": "假流式",
    "fake_stream": "假流式",
    "fake": "假流式",
    "抗截断": "抗截断",
    "anti_truncation": "抗截断",
    "nt": "抗截断",
}


def normalize_model_catalog(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("model_catalog 必须是字典结构")
    result = dict(value)
    for key in ("expose_base_models", "expose_xhigh"):
        if key in value and not isinstance(value[key], bool):
            raise ValueError(f"model_catalog.{key} 必须是布尔值")
    for key in ("enabled_variants", "include_models", "exclude_models"):
        if key not in value:
            continue
        items = value[key]
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            raise ValueError(f"model_catalog.{key} 必须是字符串列表")
        if key == "enabled_variants":
            try:
                result[key] = list(
                    dict.fromkeys(VARIANT_ALIASES[x.lower()] for x in items)
                )
            except KeyError as exc:
                raise ValueError(
                    f"model_catalog.enabled_variants 不支持 {exc}"
                ) from exc
    return result


def normalize_cookie_keepalive(value: object) -> dict[str, object]:
    """校验并规范化 cookie_keepalive 配置段。"""
    defaults: dict[str, object] = {
        "enabled": True,
        "interval_minutes": 7,
        "extension_interval_minutes": 5,
        "refresh_on_expired": True,
    }
    if value is None:
        return dict(defaults)
    if not isinstance(value, dict):
        raise ValueError("cookie_keepalive 必须是字典结构")

    allowed_fields = {
        "enabled",
        "interval_minutes",
        "extension_interval_minutes",
        "refresh_on_expired",
    }
    unknown_keys = set(value.keys()) - allowed_fields
    if unknown_keys:
        bad_key = sorted(str(k) for k in unknown_keys)[0]
        raise ValueError(f"cookie_keepalive 包含不支持的字段: {bad_key}")

    result = dict(defaults)
    for flag in ("enabled", "refresh_on_expired"):
        if flag in value:
            if not isinstance(value[flag], bool):
                raise ValueError(f"cookie_keepalive.{flag} 必须是布尔值")
            result[flag] = value[flag]

    for num_key in ("interval_minutes", "extension_interval_minutes"):
        if num_key in value:
            raw_num = value[num_key]
            if (
                not isinstance(raw_num, (int, float))
                or isinstance(raw_num, bool)
                or not math.isfinite(float(raw_num))
                or not (1.0 <= float(raw_num) <= 240.0)
            ):
                raise ValueError(
                    f"cookie_keepalive.{num_key} 必须是 1 到 240 之间的数字（分钟）"
                )
            fval = float(raw_num)
            result[num_key] = int(fval) if fval.is_integer() else fval

    return result


def normalize_account_proxy_rules(
    value: object,
) -> dict[str, dict[str, str]]:
    """校验并规范化 account_proxy_rules（小写邮箱键 -> {name, outbound_proxy, desktop_proxy_url}）。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("account_proxy_rules 必须是字典结构")

    allowed_fields = {"name", "outbound_proxy", "desktop_proxy_url"}
    normalized: dict[str, dict[str, str]] = {}
    for raw_email, raw_rule in value.items():
        if not isinstance(raw_email, str) or not raw_email.strip():
            raise ValueError("account_proxy_rules 的键必须是非空邮箱字符串")
        email_key = raw_email.strip().lower()
        if raw_rule is None:
            raw_rule = {}
        if not isinstance(raw_rule, dict):
            raise ValueError(f"account_proxy_rules.{email_key} 必须是字典结构")
        unknown_keys = set(raw_rule.keys()) - allowed_fields
        if unknown_keys:
            bad_key = sorted(str(k) for k in unknown_keys)[0]
            raise ValueError(
                f"account_proxy_rules.{email_key} 包含不支持的字段: {bad_key}"
            )
        for field_name in ("name", "outbound_proxy", "desktop_proxy_url"):
            if (
                field_name in raw_rule
                and raw_rule[field_name] is not None
                and not isinstance(raw_rule[field_name], str)
            ):
                raise ValueError(
                    f"account_proxy_rules.{email_key}.{field_name} 必须是字符串"
                )
        try:
            outbound = validate_proxy_url(raw_rule.get("outbound_proxy"))
        except ValueError as exc:
            raise ValueError(
                f"account_proxy_rules.{email_key}.outbound_proxy 无效: {exc}"
            ) from exc
        try:
            desktop = validate_proxy_url(raw_rule.get("desktop_proxy_url"))
        except ValueError as exc:
            raise ValueError(
                f"account_proxy_rules.{email_key}.desktop_proxy_url 无效: {exc}"
            ) from exc
        normalized[email_key] = {
            "name": str(raw_rule.get("name") or "").strip(),
            "outbound_proxy": outbound,
            "desktop_proxy_url": desktop,
        }
    return normalized


def validate_config_sections(parsed: dict[str, object]) -> None:
    """校验关键配置段结构合法性，防止非法数值或类型写入 config.yaml。"""

    if "model_catalog" in parsed:
        normalize_model_catalog(parsed["model_catalog"])

    if "account_proxy_rules" in parsed and parsed["account_proxy_rules"] is not None:
        normalize_account_proxy_rules(parsed["account_proxy_rules"])

    if "cookie_keepalive" in parsed and parsed["cookie_keepalive"] is not None:
        normalize_cookie_keepalive(parsed["cookie_keepalive"])

    if "api_keys" in parsed and parsed["api_keys"] is not None:
        raw_ak = parsed["api_keys"]
        if not isinstance(raw_ak, (list, str)):
            raise ValueError("api_keys 必须是列表或字符串")
        if isinstance(raw_ak, list):
            for idx, entry in enumerate(raw_ak):
                if isinstance(entry, str):
                    continue
                if not isinstance(entry, dict):
                    raise ValueError(f"api_keys[{idx}] 必须是字符串或字典对象")
                if "allowed_models" in entry and entry["allowed_models"] is not None:
                    am = entry["allowed_models"]
                    if not isinstance(am, list) or not all(
                        isinstance(m, str) for m in am
                    ):
                        raise ValueError(
                            f"api_keys[{idx}].allowed_models 必须是字符串列表"
                        )
                if (
                    "enabled" in entry
                    and entry["enabled"] is not None
                    and not isinstance(entry["enabled"], bool)
                ):
                    raise ValueError(f"api_keys[{idx}].enabled 必须是布尔值")
                for int_field in ("rpm_limit", "max_concurrency", "quota_requests"):
                    if int_field in entry and entry[int_field] is not None:
                        val = entry[int_field]
                        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                            raise ValueError(
                                f"api_keys[{idx}].{int_field} 必须是非负整数"
                            )
                if "model_quotas" in entry and entry["model_quotas"] is not None:
                    mq = entry["model_quotas"]
                    if not isinstance(mq, dict) or not all(
                        isinstance(k, str)
                        and isinstance(v, int)
                        and not isinstance(v, bool)
                        and v >= 0
                        for k, v in mq.items()
                    ):
                        raise ValueError(
                            f"api_keys[{idx}].model_quotas 必须是非负整数字典"
                        )

    def _is_quota(v: object) -> bool:
        return type(v) is int and v >= 0

    def _is_pos_int(v: object) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v > 0

    def _is_nonneg_num(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0

    if "tier_quotas" in parsed and parsed["tier_quotas"] is not None:
        tq = parsed["tier_quotas"]
        if not isinstance(tq, dict):
            raise ValueError("tier_quotas 必须是字典结构")
        for tier_key, tier_val in tq.items():
            if tier_key == "overrides":
                if tier_val is None:
                    continue
                if not isinstance(tier_val, dict):
                    raise ValueError("tier_quotas.overrides 必须是字典结构")
                for ov_k, ov_v in tier_val.items():
                    if isinstance(ov_v, dict):
                        if (
                            "daily_limit" in ov_v
                            and ov_v["daily_limit"] is not None
                            and not _is_pos_int(ov_v["daily_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_limit 必须是正整数"
                            )
                        if (
                            "daily_token_limit" in ov_v
                            and ov_v["daily_token_limit"] is not None
                            and not _is_pos_int(ov_v["daily_token_limit"])
                        ):
                            raise ValueError(
                                f"tier_quotas.overrides.{ov_k}.daily_token_limit 必须是正整数或 null"
                            )
                    elif not _is_pos_int(ov_v):
                        raise ValueError(
                            f"tier_quotas.overrides.{ov_k} 必须是正整数或包含 daily_limit 的对象"
                        )
                continue
            if not isinstance(tier_val, dict):
                raise ValueError(f"tier_quotas.{tier_key} 必须是字典结构")
            if (
                "default_limit" in tier_val
                and tier_val["default_limit"] is not None
                and not _is_pos_int(tier_val["default_limit"])
            ):
                raise ValueError(f"tier_quotas.{tier_key}.default_limit 必须是正整数")
            if (
                "default_token_limit" in tier_val
                and tier_val["default_token_limit"] is not None
                and not _is_pos_int(tier_val["default_token_limit"])
            ):
                raise ValueError(
                    f"tier_quotas.{tier_key}.default_token_limit 必须是正整数或 null"
                )
            for rule_key, rule_val in tier_val.items():
                if rule_key in ("default_limit", "default_token_limit"):
                    continue
                if not isinstance(rule_val, dict):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key} 必须是规则对象"
                    )
                if "daily_limit" in rule_val and not _is_quota(rule_val["daily_limit"]):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_limit 必须是非负整数"
                    )
                if (
                    "daily_token_limit" in rule_val
                    and rule_val["daily_token_limit"] is not None
                    and not _is_quota(rule_val["daily_token_limit"])
                ):
                    raise ValueError(
                        f"tier_quotas.{tier_key}.{rule_key}.daily_token_limit 必须是非负整数或 null"
                    )

    if "paid_model_rules" in parsed and parsed["paid_model_rules"] is not None:
        pmr = parsed["paid_model_rules"]
        if not isinstance(pmr, dict):
            raise ValueError("paid_model_rules 必须是字典结构")
        for r_key, r_val in pmr.items():
            if not isinstance(r_val, dict):
                raise ValueError(f"paid_model_rules.{r_key} 必须是字典结构")
            req_tiers = r_val.get("required_tiers")
            if not isinstance(req_tiers, list) or not all(
                isinstance(t, str) and t.strip() for t in req_tiers
            ):
                raise ValueError(
                    f"paid_model_rules.{r_key}.required_tiers 必须是非空字符串列表"
                )

    if "rotator" in parsed and parsed["rotator"] is not None:
        rot = parsed["rotator"]
        if not isinstance(rot, dict):
            raise ValueError("rotator 必须是字典结构")
        for flag in ("repeat_429_daily_lock", "enforce_tier_quotas"):
            if flag in rot and not isinstance(rot[flag], bool):
                raise ValueError(f"rotator.{flag} 必须是布尔值")
        reset = rot.get("quota_reset", {})
        if not isinstance(reset, dict):
            raise ValueError("rotator.quota_reset 必须是字典结构")
        tz = reset.get("timezone", "Asia/Shanghai")
        try:
            if not isinstance(tz, str):
                raise ValueError
            ZoneInfo(tz)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError(
                "rotator.quota_reset.timezone 必须是有效的 IANA 时区"
            ) from exc
        for key, maximum in (("hour", 23), ("minute", 59)):
            value = reset.get(key, 0)
            if type(value) is not int or not 0 <= value <= maximum:
                raise ValueError(
                    f"rotator.quota_reset.{key} 必须是 0 到 {maximum} 的整数"
                )
        network = rot.get("network", {})
        if not isinstance(network, dict):
            raise ValueError("rotator.network 必须是字典结构")
        for key, lower in (("same_account_retries", 0), ("rotate_after", 1)):
            value = network.get(key, lower)
            if type(value) is not int or value < lower:
                raise ValueError(f"rotator.network.{key} 必须是大于等于 {lower} 的整数")
        for key in ("retry_backoff_seconds", "avoid_seconds"):
            value = network.get(key, 0)
            if not _is_nonneg_num(value) or not math.isfinite(value):
                raise ValueError(f"rotator.network.{key} 必须是非负有限数字")
        for num_field in (
            "max_retries",
            "stickiness_bonus",
            "stickiness_threshold",
            "drip_penalty",
        ):
            if num_field in rot and not _is_nonneg_num(rot[num_field]):
                raise ValueError(f"rotator.{num_field} 必须是非负数字")
        if "stickiness_threshold" in rot:
            thresh = float(str(rot["stickiness_threshold"]))
            if thresh > 1.0:
                raise ValueError("rotator.stickiness_threshold 必须在 0.0 ~ 1.0 之间")
        if "tier_weights" in rot:
            tw = rot["tier_weights"]
            if not isinstance(tw, dict) or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in tw.values()
            ):
                raise ValueError("rotator.tier_weights 必须是数字映射字典")
        if "cooldowns" in rot:
            cds = rot["cooldowns"]
            if not isinstance(cds, dict) or not all(
                _is_nonneg_num(v) for v in cds.values()
            ):
                raise ValueError("rotator.cooldowns 必须是非负数字映射字典")
