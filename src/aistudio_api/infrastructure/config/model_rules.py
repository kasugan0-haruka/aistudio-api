"""Shared model naming and rule-matching helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

_HYDROGEN_MODEL_RE = re.compile(
    r"^(?:models/)?gemini-4-hydrogen(?:-google)?$", re.IGNORECASE
)
_NEON_MODEL_RE = re.compile(r"^(?:models/)?gemini-4-neon(?:-google)?$", re.IGNORECASE)
_GEMINI4_MODEL_RE = re.compile(r"^(?:models/)?gemini-4(?:-|$)", re.IGNORECASE)


def normalize_model_name(model: str) -> str:
    """Normalize model string (strip, lowercase, remove 'models/' prefix)."""
    return model.strip().removeprefix("models/").lower()


def is_hydrogen_model(model: str | None) -> bool:
    return bool(model and _HYDROGEN_MODEL_RE.match(str(model).strip()))


def is_neon_model(model: str | None) -> bool:
    return bool(model and _NEON_MODEL_RE.match(str(model).strip()))


def is_gemini4_model(model: str | None) -> bool:
    """Recognize the mandatory-thinking profile, including renamed models."""
    if not model:
        return False
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    info = model_discovery.get_cached_model_info(model)
    if info is not None:
        codes = info.get("capabilityCodes")
        return (
            isinstance(codes, list)
            and 25 in codes
            and (52 in codes or 91 in codes or bool(info.get("thinkingLevels")))
        )
    return bool(_GEMINI4_MODEL_RE.match(model.strip()))


def thinking_capabilities(model: str | None) -> tuple[bool, tuple[str, ...]]:
    """Return budget support and ordered levels. The two wire modes are exclusive."""
    from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

    info = model_discovery.get_cached_model_info(model) if model else None
    levels = ("NONE", "MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH")
    if info is not None:
        codes = info.get("capabilityCodes", info.get("capability_codes"))
        raw = info.get("thinkingLevels", info.get("thinking_levels"))
        if isinstance(codes, (list, tuple)) and codes:
            if 52 not in codes and 35 in codes:
                return True, ()
            if not any(code in codes for code in (25, 52)):
                return False, ()
        if isinstance(raw, (list, tuple)) and raw:
            supported = {str(item).upper() for item in raw}
            return False, tuple(name for name in levels if name in supported)
        if isinstance(codes, (list, tuple)) and codes:
            return False, levels[2:5] if 52 in codes else ()
    name = normalize_model_name(
        str((info or {}).get("id") or (info or {}).get("name") or model or "")
    )
    if name.startswith("gemini-2.5"):
        return True, ()
    if name.startswith(("gemma-", "gemini-1.", "gemini-2.0")):
        return False, ()
    if _GEMINI4_MODEL_RE.match(name):
        return False, levels[2:] if is_neon_model(name) or is_hydrogen_model(
            name
        ) else levels[2:5]
    if name.startswith("gemini-3"):
        return False, levels[2:5] if "pro" in name else levels[1:5]
    # Unknown model without metadata: keep the existing permissive level mapping.
    return False, levels


def supports_thinking_level(model: str | None, level: str) -> bool:
    return level.upper() in thinking_capabilities(model)[1]


def matches_model_rule(
    normalized_model: str,
    *,
    exact: Sequence[str] = (),
    prefixes: Sequence[str] = (),
    contains: Sequence[str] = (),
) -> bool:
    """Match a normalized model ID against exact / prefix / substring criteria."""
    if not normalized_model:
        return False
    return bool(
        (exact and normalized_model in exact)
        or any(normalized_model.startswith(prefix) for prefix in prefixes)
        or any(token in normalized_model for token in contains)
    )


def matches_rule_mapping(
    normalized_model: str, rule_mapping: Mapping[str, object]
) -> bool:
    """Match a normalized model ID against a YAML match dict ({exact, prefixes, contains})."""
    if not normalized_model:
        return False
    raw_exact = rule_mapping.get("exact")
    raw_prefixes = rule_mapping.get("prefixes")
    raw_contains = rule_mapping.get("contains")
    exact = [
        normalize_model_name(str(e))
        for e in (raw_exact if isinstance(raw_exact, (list, tuple)) else ())
        if isinstance(e, str) and e.strip()
    ]
    prefixes = [
        normalize_model_name(str(p))
        for p in (raw_prefixes if isinstance(raw_prefixes, (list, tuple)) else ())
        if isinstance(p, str) and p.strip()
    ]
    contains = [
        str(c).strip().lower()
        for c in (raw_contains if isinstance(raw_contains, (list, tuple)) else ())
        if isinstance(c, str) and c.strip()
    ]
    return matches_model_rule(
        normalized_model,
        exact=exact,
        prefixes=prefixes,
        contains=contains,
    )
