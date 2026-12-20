"""Default YAML configuration loader backed by defaults/config.yaml."""

from __future__ import annotations

import copy
from pathlib import Path

import yaml

_DEFAULTS_FILE = Path(__file__).resolve().parents[4] / "defaults" / "config.yaml"
_cached_defaults: dict[str, object] | None = None


def _minimal_fallback_config() -> dict[str, object]:
    tiers = {
        "Free": {
            "argon_models": {
                "match": {"exact": ["gemini-4-argon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "carbon_models": {
                "match": {"exact": ["gemini-4-carbon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "neon_models": {
                "match": {"exact": ["gemini-4-neon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "hydrogen_models": {
                "match": {"exact": ["gemini-4-hydrogen", "gemini-helium"]},
                "daily_limit": 50,
                "daily_token_limit": 10000000,
            },
            "pro_preview": {
                "match": {"exact": ["gemini-3.1-pro-preview"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "flash_lite_35": {
                "match": {"exact": ["gemini-3.5-flash-lite"]},
                "daily_limit": 100,
                "daily_token_limit": 11000000,
            },
            "flash_lite_31": {
                "match": {"exact": ["gemini-3.1-flash-lite"]},
                "daily_limit": 100,
                "daily_token_limit": 5000000,
            },
            "flash_preview": {
                "match": {"exact": ["gemini-3-flash-preview"]},
                "daily_limit": 50,
                "daily_token_limit": 5000000,
            },
            "flash_models": {
                "match": {"exact": ["gemini-3.8-flash", "gemini-3.6-flash"]},
                "daily_limit": 50,
                "daily_token_limit": 5000000,
            },
            "other_flash_models": {
                "match": {"contains": ["flash"]},
                "daily_limit": 50,
                "daily_token_limit": 5000000,
            },
            "decision_models": {
                "match": {"contains": ["decision"]},
                "daily_limit": 200,
            },
            "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 10},
            "default_limit": 20,
        },
        "Plus": {
            "argon_models": {
                "match": {"exact": ["gemini-4-argon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "hydrogen_models": {
                "match": {"contains": ["hydrogen", "helium"]},
                "daily_limit": 50,
                "daily_token_limit": 10000000,
            },
            "flash_models": {
                "match": {"contains": ["flash"]},
                "daily_limit": 100,
                "daily_token_limit": 10000000,
            },
            "decision_models": {
                "match": {"contains": ["decision"]},
                "daily_limit": 300,
            },
            "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 30},
            "default_limit": 50,
        },
        "Pro": {
            "argon_models": {
                "match": {"exact": ["gemini-4-argon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "carbon_models": {
                "match": {"exact": ["gemini-4-carbon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "neon_models": {
                "match": {"exact": ["gemini-4-neon"]},
                "daily_limit": 50,
                "daily_token_limit": 15000000,
            },
            "hydrogen_models": {
                "match": {"exact": ["gemini-4-hydrogen", "gemini-helium"]},
                "daily_limit": 100,
                "daily_token_limit": 25000000,
            },
            "pro_preview": {
                "match": {"exact": ["gemini-3.1-pro-preview"]},
                "daily_limit": 50,
                "daily_token_limit": 13000000,
            },
            "flash_lite_35": {
                "match": {"exact": ["gemini-3.5-flash-lite"]},
                "daily_limit": 100,
                "daily_token_limit": 25000000,
            },
            "flash_lite_31": {
                "match": {"exact": ["gemini-3.1-flash-lite"]},
                "daily_limit": 100,
                "daily_token_limit": 11000000,
            },
            "flash_preview": {
                "match": {"exact": ["gemini-3-flash-preview"]},
                "daily_limit": 100,
                "daily_token_limit": 11000000,
            },
            "flash_models": {
                "match": {"exact": ["gemini-3.8-flash", "gemini-3.6-flash"]},
                "daily_limit": 100,
                "daily_token_limit": 25000000,
            },
            "image_models": {
                "match": {"contains": ["image", "imagen"]},
                "daily_limit": 50,
            },
            "other_flash_models": {
                "match": {"contains": ["flash"]},
                "daily_limit": 150,
                "daily_token_limit": 25000000,
            },
            "decision_models": {
                "match": {"contains": ["decision"]},
                "daily_limit": 500,
            },
            "pro_models": {
                "match": {"contains": ["pro"]},
                "daily_limit": 50,
                "daily_token_limit": 13000000,
            },
            "default_limit": 50,
        },
        "Ultra": {
            "argon_models": {
                "match": {"exact": ["gemini-4-argon"]},
                "daily_limit": 0,
                "daily_token_limit": 0,
            },
            "carbon_models": {
                "match": {"exact": ["gemini-4-carbon"]},
                "daily_limit": 150,
                "daily_token_limit": 20000000,
            },
            "neon_models": {
                "match": {"exact": ["gemini-4-neon"]},
                "daily_limit": 100,
                "daily_token_limit": 13330000,
            },
            "hydrogen_models": {
                "match": {"exact": ["gemini-4-hydrogen", "gemini-helium"]},
                "daily_limit": 150,
                "daily_token_limit": 35000000,
            },
            "pro_preview": {
                "match": {"exact": ["gemini-3.1-pro-preview"]},
                "daily_limit": 100,
                "daily_token_limit": 16000000,
            },
            "flash_lite_35": {
                "match": {"exact": ["gemini-3.5-flash-lite"]},
                "daily_limit": 150,
                "daily_token_limit": 30000000,
            },
            "flash_lite_31": {
                "match": {"exact": ["gemini-3.1-flash-lite"]},
                "daily_limit": 150,
                "daily_token_limit": 15000000,
            },
            "flash_preview": {
                "match": {"exact": ["gemini-3-flash-preview"]},
                "daily_limit": 150,
                "daily_token_limit": 15000000,
            },
            "flash_models": {
                "match": {"exact": ["gemini-3.8-flash", "gemini-3.6-flash"]},
                "daily_limit": 150,
                "daily_token_limit": 30000000,
            },
            "image_models": {
                "match": {"contains": ["image", "imagen"]},
                "daily_limit": 200,
            },
            "video_models": {"match": {"contains": ["veo"]}, "daily_limit": 50},
            "other_flash_models": {
                "match": {"contains": ["flash"]},
                "daily_limit": 200,
            },
            "decision_models": {
                "match": {"contains": ["decision"]},
                "daily_limit": 1000,
            },
            "pro_models": {"match": {"contains": ["pro"]}, "daily_limit": 100},
            "default_limit": 200,
        },
        "overrides": {},
    }
    tiers["Ultra_20X"] = copy.deepcopy(tiers["Ultra"])
    return {
        "logging": {
            "level": "INFO",
            "dump_requests": False,
            "dump_to_file": False,
            "dump_dir": "dumps",
        },
        "cookie_keepalive": {
            "enabled": True,
            "interval_minutes": 7,
            "extension_interval_minutes": 5,
            "refresh_on_expired": True,
        },
        "model_defaults": {
            "drop_unsupported_params": False,
            "profiles": [],
            "models": {},
        },
        "rotator": {
            "repeat_429_daily_lock": True,
            "enforce_tier_quotas": True,
            "quota_reset": {"timezone": "Asia/Shanghai", "hour": 16, "minute": 0},
            "network": {
                "same_account_retries": 1,
                "retry_backoff_seconds": 0.6,
                "rotate_after": 1,
                "avoid_seconds": 75.0,
            },
            "max_retries": 5,
            "strategy": "sticky",
            "stickiness_bonus": 400.0,
            "stickiness_threshold": 0.8,
            "drip_penalty": 500.0,
            "tier_weights": {
                "Free": 0.0,
                "Plus": 0.5,
                "Pro": 1.0,
                "Ultra": 2.0,
                "Ultra_20X": 3.0,
            },
            "cooldowns": {
                "rate_limited_short": 60,
                "rate_limited_drip": 300,
                "rate_limited_drip_extended": 600,
            },
        },
        "model_catalog": {
            "expose_base_models": True,
            "enabled_variants": ["流式", "假流式", "抗截断"],
            "expose_xhigh": True,
            "include_models": [],
            "exclude_models": [],
        },
        "paid_model_rules": {},
        "tier_quotas": tiers,
        "account_presets": [],
        "account_proxy_rules": {},
    }


def _load_defaults_template() -> dict[str, object]:
    global _cached_defaults
    if _cached_defaults is not None:
        return _cached_defaults
    try:
        if _DEFAULTS_FILE.is_file():
            loaded = yaml.safe_load(_DEFAULTS_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                template = dict(loaded)
                template.pop("api_keys", None)
                logging_sec = template.get("logging")
                if isinstance(logging_sec, dict):
                    logging_sec.setdefault("level", "INFO")
                    logging_sec.setdefault("dump_requests", False)
                    logging_sec["dump_to_file"] = bool(
                        logging_sec.get("dump_to_file", False)
                    )
                    logging_sec.setdefault("dump_dir", "dumps")
                else:
                    template["logging"] = {
                        "level": "INFO",
                        "dump_requests": False,
                        "dump_to_file": False,
                        "dump_dir": "dumps",
                    }
                tier_quotas = template.get("tier_quotas")
                if isinstance(tier_quotas, dict) and isinstance(
                    tier_quotas.get("Ultra"), dict
                ):
                    tier_quotas["Ultra_20X"] = copy.deepcopy(tier_quotas["Ultra"])
                template.setdefault("account_proxy_rules", {})
                keepalive_sec = template.get("cookie_keepalive")
                if isinstance(keepalive_sec, dict):
                    keepalive_sec.setdefault("enabled", True)
                    keepalive_sec.setdefault("interval_minutes", 7)
                    keepalive_sec.setdefault("extension_interval_minutes", 5)
                    keepalive_sec.setdefault("refresh_on_expired", True)
                else:
                    template["cookie_keepalive"] = {
                        "enabled": True,
                        "interval_minutes": 7,
                        "extension_interval_minutes": 5,
                        "refresh_on_expired": True,
                    }
                _cached_defaults = template
                return _cached_defaults
    except Exception:
        pass
    _cached_defaults = _minimal_fallback_config()
    return _cached_defaults


def default_config() -> dict[str, object]:
    """Return a fresh deep copy of the built-in default configuration."""
    return copy.deepcopy(_load_defaults_template())


def get_default_config_sections() -> dict[str, object]:
    """返回内置默认配置的核心可配置区块，供前端重置与表单初始化使用。"""
    defaults = default_config()
    return {
        "model_catalog": defaults.get("model_catalog", {}),
        "model_defaults": defaults.get("model_defaults", {}),
        "tier_quotas": defaults.get("tier_quotas", {}),
        "paid_model_rules": defaults.get("paid_model_rules", {}),
        "rotator": defaults.get("rotator", {}),
    }
