"""Equivalent official API USD valuation for unified call journal events."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from aistudio_api.config import resolve_config_file
from aistudio_api.infrastructure.config.yaml_store import load_yaml_config

from .store import distribution_store as db

RATES: dict[str, tuple[float, float, float, float]] = {
    "carbon": (2.0, 4.0, 0.5, 12.0),
    "pro": (1.25, 2.5, 0.3125, 10.0),
    "flash": (0.30, 0.30, 0.075, 2.50),
}
FIELDS = ("input", "long_input", "cached", "output")
_ALIAS_4C = re.compile(r"(?<![a-z0-9])4c(?![a-z0-9])")
_ALIAS_4N = re.compile(r"(?<![a-z0-9])4n(?![a-z0-9])")


def _strip_prefix(model: str) -> str:
    return model.strip().removeprefix("models/").removeprefix("ge/")


def _resolve_target_model(raw_model: str) -> str:
    slots = db.external_upstreams.get(raw_model)
    if slots:
        for slot in slots:
            target = str(slot.get("target_model") or "").strip()
            if target:
                return target
    return ""


def _classify_tier(name_lower: str) -> str:
    if "carbon" in name_lower or _ALIAS_4C.search(name_lower):
        return "carbon"
    if "flash" in name_lower or "neon" in name_lower or _ALIAS_4N.search(name_lower):
        return "flash"
    return "pro"


def model_rates(
    model: str, overrides: Mapping[str, Any] | None = None
) -> tuple[float, float, float, float]:
    """Resolve (input, long_input, cached, output) USD per 1M tokens for a model."""
    raw = (model or "").strip()
    target = _resolve_target_model(raw)
    name = _strip_prefix(raw).lower()
    target_name = _strip_prefix(target).lower() if target else ""
    tier = _classify_tier(target_name or name)

    result = dict(zip(FIELDS, RATES[tier], strict=True))
    if isinstance(overrides, Mapping) and overrides:
        keys: list[str] = [tier]
        for candidate in (target_name, target, name, raw):
            if candidate and candidate not in keys:
                keys.append(candidate)
        for key in keys:
            ov = overrides.get(key)
            if isinstance(ov, Mapping):
                for field in FIELDS:
                    val = ov.get(field)
                    if (
                        isinstance(val, (int, float))
                        and not isinstance(val, bool)
                        and 0 <= val <= 1e9
                    ):
                        result[field] = float(val)
    return (
        result["input"],
        result["long_input"],
        result["cached"],
        result["output"],
    )


def event_cost_usd(
    row: Mapping[str, Any], price: tuple[float, float, float, float]
) -> float:
    """Compute equivalent official API USD value for a single journal row."""
    if row.get("status") != "ok":
        return 0.0
    regular, long_in, cached_rate, out_rate = price
    prompt = max(0, int(row.get("prompt_tokens") or 0))
    cached = min(prompt, max(0, int(row.get("cached_tokens") or 0)))
    output = max(0, int(row.get("completion_tokens") or 0)) + max(
        0, int(row.get("reasoning_tokens") or 0)
    )
    if prompt == 0 and output == 0:
        total = max(0, int(row.get("total_tokens") or 0))
        if total == 0:
            return 0.0
        prompt = total
    in_rate = long_in if prompt > 200_000 else regular
    return (
        (prompt - cached) * in_rate + cached * cached_rate + output * out_rate
    ) / 1_000_000


def summarize_window_costs(
    rows: Iterable[Mapping[str, Any]],
    overrides: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Aggregate equivalent USD costs across channels for an overview window."""
    if overrides is None:
        raw_cfg = load_yaml_config(resolve_config_file()).get("analytics_pricing")
        cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}
    else:
        cfg = overrides

    cache: dict[str, tuple[float, float, float, float]] = {}
    by_channel = {"pg": 0.0, "ge": 0.0, "ext": 0.0}
    total = 0.0

    for row in rows:
        if row.get("status") != "ok":
            continue
        model = str(row.get("base_model") or row.get("requested_model") or "")
        price = cache.get(model)
        if price is None:
            price = model_rates(model, cfg)
            cache[model] = price
        usd = event_cost_usd(row, price)
        total += usd
        ch = str(row.get("channel") or "pg")
        if ch in by_channel:
            by_channel[ch] += usd

    return {
        "equivalent_cost_usd": round(total, 6),
        "pg_cost_usd": round(by_channel["pg"], 6),
        "ge_cost_usd": round(by_channel["ge"], 6),
        "ext_cost_usd": round(by_channel["ext"], 6),
    }
