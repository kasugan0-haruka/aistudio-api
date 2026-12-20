"""Quota period helpers and per-account daily statistics models."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aistudio_api.domain.errors import QuotaErrorInfo
from aistudio_api.infrastructure.config import (
    get_configured_rotator_settings,
    normalize_model_name,
    resolve_tier_quota_limits,
)
from aistudio_api.infrastructure.utils.logger import get_logger

logger = get_logger("rotator")


def quota_window(ts: float | None = None) -> tuple[str, float]:
    """返回配额周期起始日期与下次重置时间戳。按本地日历取边界，夏令时回拨只重置一次。"""
    reset = get_configured_rotator_settings()["quota_reset"]
    if not isinstance(reset, dict):
        raise ValueError("rotator.quota_reset 必须是字典")
    now = time.time() if ts is None else ts
    local = datetime.fromtimestamp(now, ZoneInfo(reset["timezone"]))
    boundary = local.replace(
        hour=reset["hour"], minute=reset["minute"], second=0, microsecond=0, fold=0
    )
    if now < boundary.timestamp():
        return (local.date() - timedelta(days=1)).isoformat(), boundary.timestamp()
    return local.date().isoformat(), (boundary + timedelta(days=1)).timestamp()


def get_quota_date_key(ts: float | None = None) -> str:
    return quota_window(ts)[0]


def seconds_until_reset(ts: float | None = None) -> float:
    now = time.time() if ts is None else ts
    return max(0.0, quota_window(now)[1] - now)


def network_settings() -> dict[str, int | float]:
    settings = get_configured_rotator_settings()["network"]
    if not isinstance(settings, dict):
        raise ValueError("rotator.network 必须是字典")
    return settings


def normalize_model_key(model: str | None) -> str | None:
    """统一模型标识（去除 models/ 前缀并转小写），确保单模型统计准确隔离。"""
    if not model:
        return None
    return normalize_model_name(model)


def _as_int(v: object) -> int:
    try:
        return int(str(v)) if v is not None else 0
    except (ValueError, TypeError):
        return 0


def _as_float(v: object) -> float:
    try:
        return float(str(v)) if v is not None else 0.0
    except (ValueError, TypeError):
        return 0.0


@dataclass(slots=True)
class AccountModelDailyStats:
    """单账号在特定模型当天的统计数据。"""

    requests: int = 0
    success: int = 0
    rate_limited: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    last_used: float = 0.0
    cooldown_until: float = 0.0
    last_rate_limited: float = 0.0
    last_short_cooldown_until: float = 0.0
    ambiguous_429_streak: int = 0
    burst_started_at: float = 0.0
    burst_cooldown_until: float = 0.0
    drip_mode: bool = False
    last_limit_metric: str = ""
    last_limit_value: int | None = None
    last_limit_unit: str = ""
    last_limit_dimension: str = ""
    last_limit_reason: str = ""
    last_limit_retry_after: float | None = None

    def reset_limit(self) -> None:
        self.cooldown_until = 0.0
        self.last_short_cooldown_until = 0.0
        self.ambiguous_429_streak = 0
        self.burst_started_at = 0.0
        self.burst_cooldown_until = 0.0
        self.last_rate_limited = 0.0
        self.rate_limited = 0
        self.drip_mode = False
        self.last_limit_reason = ""
        self.last_limit_retry_after = None
        self.last_limit_metric = self.last_limit_unit = self.last_limit_dimension = ""
        self.last_limit_value = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountModelDailyStats:
        legacy_short_until = _as_float(data.get("last_short_cooldown_until"))
        raw_burst_until = _as_float(data.get("burst_cooldown_until"))
        return cls(
            requests=_as_int(data.get("requests")),
            success=_as_int(data.get("success")),
            rate_limited=_as_int(data.get("rate_limited")),
            errors=_as_int(data.get("errors")),
            prompt_tokens=_as_int(data.get("prompt_tokens")),
            completion_tokens=_as_int(data.get("completion_tokens")),
            reasoning_tokens=_as_int(data.get("reasoning_tokens")),
            cached_tokens=_as_int(data.get("cached_tokens")),
            total_tokens=_as_int(data.get("total_tokens")),
            last_used=_as_float(data.get("last_used")),
            cooldown_until=_as_float(data.get("cooldown_until")),
            last_rate_limited=_as_float(data.get("last_rate_limited")),
            last_short_cooldown_until=legacy_short_until,
            ambiguous_429_streak=_as_int(data.get("ambiguous_429_streak")),
            burst_started_at=_as_float(data.get("burst_started_at")),
            burst_cooldown_until=raw_burst_until or legacy_short_until,
            drip_mode=bool(data.get("drip_mode")),
            last_limit_metric=str(data.get("last_limit_metric") or ""),
            last_limit_value=_as_int(data["last_limit_value"])
            if data.get("last_limit_value") is not None
            else None,
            last_limit_unit=str(data.get("last_limit_unit") or ""),
            last_limit_dimension=str(data.get("last_limit_dimension") or ""),
            last_limit_reason=str(data.get("last_limit_reason") or ""),
            last_limit_retry_after=_as_float(data["last_limit_retry_after"])
            if data.get("last_limit_retry_after") is not None
            else None,
        )


@dataclass
class AccountStats:
    """账号多维透视与运行调度统计（按 Account x Model x Date 原生划分）。"""

    account_id: str
    total_requests: int = 0
    total_success: int = 0
    total_rate_limited: int = 0
    total_errors: int = 0
    auth_errors: int = 0
    last_used: float = 0.0
    last_rate_limited: float = 0.0
    last_auth_error: float = 0.0
    session_expired: bool = False
    last_session_expired: float = 0.0
    network_faults: int = 0
    last_network_fault: float = 0.0
    network_avoid_until: float = 0.0
    daily_date_la: str = ""  # 持久化字段沿用旧名称，值为配置时区的配额日期
    daily_models: dict[str, AccountModelDailyStats] = field(default_factory=dict)

    # 快捷属性，保持调用方代码简洁
    @property
    def requests(self) -> int:
        return self.total_requests

    @requests.setter
    def requests(self, val: int) -> None:
        self.total_requests = val

    @property
    def success(self) -> int:
        return self.total_success

    @success.setter
    def success(self, val: int) -> None:
        self.total_success = val

    @property
    def rate_limited(self) -> int:
        return self.total_rate_limited

    @rate_limited.setter
    def rate_limited(self, val: int) -> None:
        self.total_rate_limited = val

    @property
    def errors(self) -> int:
        return self.total_errors

    @errors.setter
    def errors(self, val: int) -> None:
        self.total_errors = val

    def _check_date_reset(self, current_la: str) -> None:
        """若跨入新的配额周期，自动清零今日模型统计，但保留未到期的显式 429 冷却锁定。"""
        if not self.daily_date_la:
            self.daily_date_la = current_la
            return
        if self.daily_date_la != current_la:
            now = time.time()
            preserved: dict[str, AccountModelDailyStats] = {}
            for m_key, m_stats in self.daily_models.items():
                if (
                    m_stats.last_limit_retry_after is not None
                    and m_stats.last_limit_retry_after > 0
                    and m_stats.cooldown_until > now
                ):
                    preserved[m_key] = AccountModelDailyStats(
                        cooldown_until=m_stats.cooldown_until,
                        last_rate_limited=m_stats.last_rate_limited,
                        drip_mode=m_stats.drip_mode,
                        last_limit_metric=m_stats.last_limit_metric,
                        last_limit_value=m_stats.last_limit_value,
                        last_limit_unit=m_stats.last_limit_unit,
                        last_limit_dimension=m_stats.last_limit_dimension,
                        last_limit_reason=m_stats.last_limit_reason,
                        last_limit_retry_after=m_stats.last_limit_retry_after,
                    )
            self.daily_models = preserved
            self.daily_date_la = current_la

    def get_model_daily(self, model: str | None) -> AccountModelDailyStats:
        """获取或创建指定模型在当天的统计对象。"""
        current_la = get_quota_date_key()
        self._check_date_reset(current_la)
        norm_m = normalize_model_key(model) or "general"
        if norm_m not in self.daily_models:
            self.daily_models[norm_m] = AccountModelDailyStats()
        return self.daily_models[norm_m]

    def _quota_siblings(self, model: str | None) -> tuple[str, ...]:
        if not model:
            return ()
        norm_m = normalize_model_key(model)
        if not norm_m:
            return ()
        try:
            from aistudio_api.infrastructure.gateway.model_discovery import (
                model_discovery,
            )

            siblings = model_discovery.get_quota_family_siblings(norm_m)
            if siblings:
                return siblings
        except Exception:
            pass
        return (norm_m,)

    def is_network_avoided(self, now: float) -> bool:
        return self.network_avoid_until > now

    def tier_quota_reached(self, model: str, tier: str) -> bool:
        if not get_configured_rotator_settings()["enforce_tier_quotas"]:
            return False
        limits = resolve_tier_quota_limits(tier, model)
        family = [
            self.daily_models[k]
            for k in self._quota_siblings(model)
            if k in self.daily_models
        ]
        token_limit = limits.daily_token_limit or 0
        return sum(s.requests for s in family) >= limits.daily_limit or (
            token_limit > 0 and sum(s.total_tokens for s in family) >= token_limit
        )

    def is_available(self, model: str | None = None, *, tier: str = "Free") -> bool:
        """只用已结算的请求和 token 判断硬上限。"""
        now = time.time()
        if self.session_expired:
            return False
        current_la = get_quota_date_key(now)
        self._check_date_reset(current_la)

        global_stats = self.daily_models.get("general")
        if global_stats and global_stats.cooldown_until > now:
            return False
        if model:
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    return False
            if self.tier_quota_reached(model, tier):
                return False

        return True

    def get_cooldown_remaining(self, model: str | None = None) -> float:
        """获取距离配额刷新的剩余秒数。"""
        now = time.time()
        current_la = get_quota_date_key(now)
        self._check_date_reset(current_la)
        if self.session_expired:
            return 0.0
        global_cd = 0.0
        global_stats = self.daily_models.get("general")
        if global_stats and global_stats.cooldown_until > now:
            global_cd = global_stats.cooldown_until - now
        if model:
            max_cd = global_cd
            for key in self._quota_siblings(model):
                m_stats = self.daily_models.get(key)
                if m_stats and m_stats.cooldown_until > now:
                    max_cd = max(max_cd, m_stats.cooldown_until - now)
            return max_cd
        return max(
            (
                m_stats.cooldown_until - now
                for m_stats in self.daily_models.values()
                if m_stats.cooldown_until > now
            ),
            default=0.0,
        )

    def record_success(
        self,
        model: str | None = None,
        usage: dict[str, object] | None = None,
        *,
        started_at: float | None = None,
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_success += 1
        self.last_used = now
        self.auth_errors = 0

        m_stats = self.get_model_daily(model)
        m_stats.requests += 1
        m_stats.success += 1
        m_stats.last_used = now
        if not self.is_network_avoided(now) and (
            started_at is None
            or self.last_network_fault == 0.0
            or started_at >= self.last_network_fault
        ):
            self.network_faults = 0
            self.network_avoid_until = 0.0

        families = [self._quota_siblings(model)] if model else []
        families.append(("general",))
        for keys in families:
            family = [self.daily_models[k] for k in keys if k in self.daily_models]
            if not family or any(st.cooldown_until > now for st in family):
                continue
            last_limit = max(st.last_rate_limited for st in family)
            if started_at is None or not last_limit or started_at >= last_limit:
                for st in family:
                    st.reset_limit()

        if usage:
            pt = int(str(usage.get("prompt_tokens") or 0))
            ct = int(str(usage.get("completion_tokens") or 0))
            tt = int(str(usage.get("total_tokens") or 0))
            details = usage.get("completion_tokens_details")
            rt = 0
            if isinstance(details, dict):
                rt = int(str(details.get("reasoning_tokens") or 0))
            cached = int(str(usage.get("cached_tokens") or 0))
            m_stats.prompt_tokens += pt
            m_stats.completion_tokens += ct
            m_stats.reasoning_tokens += rt
            m_stats.cached_tokens += cached
            m_stats.total_tokens += tt if tt else (pt + ct)

    def record_rate_limited(
        self,
        model: str | None = None,
        *,
        daily: bool = False,
        started_at: float | None = None,
        quota_info: QuotaErrorInfo | None = None,
    ) -> None:
        now = time.time()
        self.total_requests += 1
        self.total_rate_limited += 1
        self.last_rate_limited = now
        cooldown_seconds = seconds_until_reset(now)

        target_key = (
            "general" if (quota_info is not None and quota_info.is_global) else model
        )
        m_stats = self.get_model_daily(target_key)
        m_stats.requests += 1
        keys = (
            self._quota_siblings(model)
            if target_key and target_key != "general"
            else ("general",)
        )
        family = [
            self.daily_models.setdefault(key, AccountModelDailyStats()) for key in keys
        ]
        m_stats.rate_limited = max(st.rate_limited for st in family) + 1
        prior_until = max(st.cooldown_until for st in family)
        prior_explicit_retry = next(
            (
                st.last_limit_retry_after
                for st in family
                if st.cooldown_until == prior_until
                and st.last_limit_retry_after is not None
                and st.last_limit_retry_after > 0
            ),
            None,
        )
        ambiguous_streak = max(st.ambiguous_429_streak for st in family)
        burst_started = max(st.burst_started_at for st in family)
        burst_until = max(st.burst_cooldown_until for st in family)
        if any(st.drip_mode for st in family):
            m_stats.drip_mode = True
        m_stats.last_used = now
        rot_cfg = get_configured_rotator_settings()
        cooldowns = rot_cfg["cooldowns"]
        if not isinstance(cooldowns, dict):
            raise RuntimeError("rotator 配置缺少 cooldowns 配置块")
        cd_short = float(str(cooldowns["rate_limited_short"]))
        cd_drip = float(str(cooldowns["rate_limited_drip"]))
        cd_drip_ext = float(str(cooldowns["rate_limited_drip_extended"]))

        explicit_retry = (
            quota_info.retry_after_seconds
            if quota_info is not None
            and quota_info.retry_after_seconds is not None
            and quota_info.retry_after_seconds > 0
            else None
        )
        effective_daily = daily or (quota_info is not None and quota_info.is_daily)
        unit = quota_info.unit if quota_info else ""
        if rot_cfg["repeat_429_daily_lock"]:
            if (
                effective_daily
                or unit in ("day", "zero")
                or (explicit_retry or 0) > 120
            ):
                effective_cooldown = (
                    max(1.0, explicit_retry)
                    if explicit_retry is not None
                    else max(60.0, cooldown_seconds)
                )
                m_stats.drip_mode = True
            elif unit == "minute" or explicit_retry is not None:
                # 显式分钟级 RPM 或短 Retry-After (<=120s)：不递增日配额歧义连击，且显式 Retry-After 不受配额重置边界截断
                if explicit_retry is not None:
                    effective_cooldown = min(max(1.0, explicit_retry + 0.5), 120.0)
                else:
                    effective_cooldown = min(
                        max(1.0, cd_short), 120.0, max(1.0, cooldown_seconds)
                    )
            elif ambiguous_streak == 0:
                ambiguous_streak = 1
                burst_started = now
                effective_cooldown = min(cd_short, max(60.0, cooldown_seconds))
                burst_until = max(prior_until, now + effective_cooldown)
            elif (
                started_at is not None and started_at < burst_until
            ) or (started_at is None and now < burst_until):
                # 同一轮并发突发（在 burst #1 冷却到期前已派发）：保持 streak=1，且滞后旧请求不推迟 burst_cooldown_until
                effective_cooldown = min(cd_short, max(60.0, cooldown_seconds))
                if started_at is not None and started_at >= burst_started:
                    burst_until = max(burst_until, now + effective_cooldown)
            else:
                ambiguous_streak += 1
                effective_cooldown = max(60.0, cooldown_seconds)
                m_stats.drip_mode = True
                logger.warning(
                    "账号 %s 模型 %s 短冷却后再次触发 429，锁定至配额重置",
                    self.account_id,
                    target_key,
                )
        elif explicit_retry is not None and (
            effective_daily
            or explicit_retry > 120.0
            or (quota_info is not None and quota_info.unit in ("day", "zero"))
        ):
            # 上游已返回明确重置时长（如 "resets in 8 hours, 56 minutes"），严格按该时长禁用。
            if effective_daily or explicit_retry >= 300.0:
                m_stats.drip_mode = True
            effective_cooldown = max(1.0, explicit_retry)
        elif effective_daily:
            m_stats.drip_mode = True
            effective_cooldown = max(1.0, cooldown_seconds)
        elif quota_info is not None and quota_info.unit == "minute":
            if explicit_retry is not None:
                effective_cooldown = min(max(1.0, explicit_retry + 0.5), 120.0)
            else:
                effective_cooldown = min(
                    max(1.0, cd_short), 120.0, max(1.0, cooldown_seconds)
                )
        elif quota_info is not None and quota_info.unit == "zero":
            effective_cooldown = min(max(60.0, cd_drip_ext), max(1.0, cooldown_seconds))
        elif quota_info is not None and quota_info.unit == "unknown":
            escalate_steps = (60.0, 300.0, 900.0, 1800.0, 3600.0)
            idx = min(max(0, m_stats.rate_limited - 1), len(escalate_steps) - 1)
            base_cd = escalate_steps[idx]
            if idx >= 2:
                m_stats.drip_mode = True
            if explicit_retry is not None:
                effective_cooldown = max(
                    min(base_cd, max(1.0, cooldown_seconds)),
                    explicit_retry + 0.5,
                )
            else:
                effective_cooldown = min(base_cd, max(1.0, cooldown_seconds))
        else:
            is_drip = m_stats.drip_mode
            limit_count = m_stats.rate_limited
            if is_drip:
                cooldown_duration = cd_drip if limit_count <= 4 else cd_drip_ext
            elif limit_count <= 2:
                cooldown_duration = cd_short
            else:
                m_stats.drip_mode = True
                cooldown_duration = cd_drip
            if explicit_retry is not None:
                effective_cooldown = max(1.0, explicit_retry)
            else:
                effective_cooldown = min(cooldown_duration, max(1.0, cooldown_seconds))
        reset_boundary = now + cooldown_seconds
        # 共享限制状态，不重复累计兄弟模型的已结算请求或 token。
        for st in family:
            st.cooldown_until = max(prior_until, now + effective_cooldown)
            st.last_rate_limited = now
            st.ambiguous_429_streak = ambiguous_streak
            st.burst_started_at = burst_started
            st.burst_cooldown_until = burst_until
            st.last_short_cooldown_until = burst_until
            st.rate_limited = m_stats.rate_limited
            st.drip_mode = m_stats.drip_mode
            if now + effective_cooldown >= prior_until:
                if (
                    explicit_retry is None
                    and prior_explicit_retry is not None
                    and prior_until > reset_boundary
                ):
                    st.last_limit_retry_after = prior_explicit_retry
                else:
                    st.last_limit_retry_after = explicit_retry
                st.last_limit_reason = (
                    (quota_info.description or quota_info.raw_message).strip()[:240]
                    if quota_info
                    else ""
                )
                st.last_limit_unit = unit
                st.last_limit_metric = quota_info.metric if quota_info else ""
                st.last_limit_value = quota_info.limit if quota_info else None
                st.last_limit_dimension = quota_info.dimension if quota_info else ""

    def record_error(self, model: str | None = None) -> None:
        self.total_requests += 1
        self.total_errors += 1
        self.last_used = time.time()
        m_stats = self.get_model_daily(model)
        m_stats.errors += 1
        m_stats.last_used = self.last_used

    def record_auth_error(self, model: str | None = None) -> None:
        self.record_error(model)
        self.auth_errors += 1
        self.last_auth_error = self.last_used

    def record_session_expired(self, model: str | None = None) -> None:
        self.record_auth_error(model)
        self.session_expired = True
        self.last_session_expired = self.last_used

    def record_network_fault(self, model: str | None = None) -> None:
        self.record_error(model)
        self.network_faults += 1
        self.last_network_fault = self.last_used
        cfg = network_settings()
        if self.network_faults >= cfg["rotate_after"]:
            self.network_avoid_until = max(
                self.network_avoid_until, self.last_used + cfg["avoid_seconds"]
            )

    def clear_session_expired(self) -> None:
        self.auth_errors = 0
        self.session_expired = False
        self.last_session_expired = 0.0

    def clear_auth_errors(self) -> None:
        """仅清除 403 认证错误惩罚，保留按模型的 429 冷却与登录失效标记。"""
        self.auth_errors = 0

    def clear_cooldown(self, model: str | None = None) -> None:
        """清除冷却锁定；仅在全账户重置 (model=None) 时清除认证惩罚与失效锁定。"""
        if model is None:
            self.clear_session_expired()
        keys = self._quota_siblings(model) if model else self.daily_models
        for key in keys:
            if key in self.daily_models:
                self.daily_models[key].reset_limit()

    def to_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "total_requests": self.total_requests,
            "total_success": self.total_success,
            "total_rate_limited": self.total_rate_limited,
            "total_errors": self.total_errors,
            "auth_errors": self.auth_errors,
            "last_used": self.last_used,
            "last_rate_limited": self.last_rate_limited,
            "last_auth_error": self.last_auth_error,
            "session_expired": self.session_expired,
            "last_session_expired": self.last_session_expired,
            "network_faults": self.network_faults,
            "last_network_fault": self.last_network_fault,
            "network_avoid_until": self.network_avoid_until,
            "daily_date_la": self.daily_date_la,
            "daily_models": {
                m: m_stats.to_dict() for m, m_stats in self.daily_models.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> AccountStats:
        raw_daily = data.get("daily_models")
        daily_models: dict[str, AccountModelDailyStats] = {}
        if isinstance(raw_daily, dict):
            for m, m_data in raw_daily.items():
                if isinstance(m_data, dict):
                    daily_models[str(m)] = AccountModelDailyStats.from_dict(m_data)

        # 兼容旧版本保存的扁平字段
        tot_req = _as_int(data.get("total_requests") or data.get("requests"))
        tot_succ = _as_int(data.get("total_success") or data.get("success"))
        tot_limit = _as_int(data.get("total_rate_limited") or data.get("rate_limited"))
        tot_err = _as_int(data.get("total_errors") or data.get("errors"))

        old_model_reqs = data.get("model_requests")
        old_model_cds = data.get("model_cooldowns")
        old_model_rates = data.get("model_rate_limited")
        old_model_drips = data.get("model_drip_mode")
        if not daily_models and (
            isinstance(old_model_reqs, dict)
            or isinstance(old_model_cds, dict)
            or isinstance(old_model_rates, dict)
            or isinstance(old_model_drips, dict)
        ):
            all_keys: set[str] = set()
            for source in (
                old_model_reqs,
                old_model_cds,
                old_model_rates,
                old_model_drips,
            ):
                if isinstance(source, dict):
                    all_keys.update(str(k) for k in source)
            for m_k in all_keys:
                daily_models[str(m_k)] = AccountModelDailyStats(
                    requests=_as_int(old_model_reqs.get(m_k))
                    if isinstance(old_model_reqs, dict)
                    else 0,
                    rate_limited=_as_int(old_model_rates.get(m_k))
                    if isinstance(old_model_rates, dict)
                    else 0,
                    cooldown_until=_as_float(old_model_cds.get(m_k))
                    if isinstance(old_model_cds, dict)
                    else 0.0,
                    drip_mode=bool(old_model_drips.get(m_k))
                    if isinstance(old_model_drips, dict)
                    else False,
                )
        return cls(
            account_id=str(data.get("account_id") or ""),
            total_requests=tot_req,
            total_success=tot_succ,
            total_rate_limited=tot_limit,
            total_errors=tot_err,
            auth_errors=_as_int(data.get("auth_errors")),
            last_used=_as_float(data.get("last_used")),
            last_rate_limited=_as_float(data.get("last_rate_limited")),
            last_auth_error=_as_float(data.get("last_auth_error")),
            session_expired=bool(data.get("session_expired")),
            last_session_expired=_as_float(data.get("last_session_expired")),
            network_faults=_as_int(data.get("network_faults")),
            last_network_fault=_as_float(data.get("last_network_fault")),
            network_avoid_until=_as_float(data.get("network_avoid_until")),
            daily_date_la=str(data.get("daily_date_la") or get_quota_date_key()),
            daily_models=daily_models,
        )
