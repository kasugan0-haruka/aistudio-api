"""Model names exposed to clients and their upstream generation targets."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Literal, cast

from aistudio_api.infrastructure.config import get_configured_model_catalog
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

ChannelMode = Literal["default", "stream", "fake_stream", "anti_truncation"]
ThinkingEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh"]
ModelInfo = Mapping[str, object]
_CHANNELS: dict[str, ChannelMode] = {
    "流式": "stream",
    "stream": "stream",
    "假流式": "fake_stream",
    "fake": "fake_stream",
    "抗截断": "anti_truncation",
    "nt": "anti_truncation",
}
_VARIANTS = {"stream": "流式", "fake_stream": "假流式", "anti_truncation": "抗截断"}
_SUFFIX = re.compile(
    r"-(流式|假流式|抗截断|stream|fake|nt)$|[:-](none|minimal|low|medium|high|xhigh)$",
    re.I | re.ASCII,
)
_SPECIAL_CODES = {20, 21, 26, 37, 53}
_SPECIAL_NAMES = ("imagen", "veo", "-image", "-tts", "embedding", "aqa", "live")


@dataclass(frozen=True)
class ParsedModelTarget:
    raw_model: str
    base_model: str
    channel_mode: ChannelMode = "default"
    thinking_effort: ThinkingEffort | None = None


def parse_model_target(
    raw_model: str, known_base_models: Collection[str] | None = None
) -> ParsedModelTarget:
    raw = base = raw_model.strip().removeprefix("models/").strip()
    channel: ChannelMode = "default"
    effort: ThinkingEffort | None = None
    for _ in range(2):
        if known_base_models is not None and base in known_base_models:
            break
        match = _SUFFIX.search(base)
        if not match or not match.start():
            break
        if match[1] and channel == "default":
            channel = _CHANNELS[match[1].lower()]
        elif match[2] and effort is None:
            effort = cast(ThinkingEffort, match[2].lower())
        else:
            break
        base = base[: match.start()]
    return ParsedModelTarget(raw, base, channel, effort)


def resolve_generation_target(model: str) -> ParsedModelTarget:
    return parse_model_target(model, model_discovery.cached_model_ids())


def _values(row: ModelInfo, key: str, alternate: str = "") -> Sequence[object]:
    value = row.get(key, row.get(alternate))
    return value if isinstance(value, (list, tuple)) else ()


def _model_id(row: ModelInfo) -> str:
    return str(row.get("id") or row.get("name") or "").removeprefix("models/")


def _display_row(row: ModelInfo, display_id: str) -> ModelInfo:
    return {
        **row,
        "id": display_id,
        "baseModelId": row.get("baseModelId") or _model_id(row),
    }


def _channels(row: ModelInfo) -> Iterator[str]:
    base = _model_id(row).lower()
    codes = _values(row, "capabilityCodes", "capability_codes")
    if codes:
        if 1 not in codes or not _SPECIAL_CODES.isdisjoint(codes):
            return
    elif "generateContent" not in _values(
        row, "supportedGenerationMethods", "supported_generation_methods"
    ) or any(name in base for name in _SPECIAL_NAMES):
        return
    yield "流式"
    yield "假流式"
    if supports_structured_output(row, base):
        yield "抗截断"


def supports_structured_output(row: ModelInfo, base: str) -> bool:
    codes = _values(row, "capabilityCodes", "capability_codes")
    return 10 in codes if codes else not base.lower().startswith("gemma-")


def _matches(pattern: str, display: str, base: str) -> bool:
    pat = pattern.strip().lower()
    if not pat:
        return False
    # A trailing * explicitly includes effort variants such as :xhigh.
    target = parse_model_target(pat.removesuffix("*"), {base})
    if target.channel_mode != "default":
        suffix = ":" + target.thinking_effort if target.thinking_effort else ""
        wildcard = "*" if pat.endswith("*") else ""
        pat = f"{target.base_model}-{_VARIANTS[target.channel_mode]}{suffix}{wildcard}"
    if "*" in pat or "?" in pat:
        return fnmatchcase(display, pat) or (
            not _SUFFIX.search(pat) and fnmatchcase(base, pat)
        )
    if pat.endswith("-"):
        return display.startswith(pat)
    if any(c in pat for c in "-.:"):
        return display == pat or base == pat
    return pat in display


class ModelCatalog:
    """A request-local view. Never add display variants to the discovery cache."""

    def __init__(self, rows: Sequence[ModelInfo], config: ModelInfo | None = None):
        self.rows = rows
        self.config = get_configured_model_catalog() if config is None else config
        self.index: dict[str, ModelInfo] = {}
        for row in rows:
            self.index.setdefault(_model_id(row), row)
        for row in rows:
            for alias in _values(row, "aliases"):
                self.index.setdefault(str(alias).removeprefix("models/"), row)

    def _allowed(self, base: str, display: str) -> bool:
        def matches(key: str) -> bool:
            return any(
                _matches(str(rule), display.lower(), base.lower())
                for rule in _values(self.config, key)
            )

        return (
            not self.config.get("include_models") or matches("include_models")
        ) and not matches("exclude_models")

    def _display_ids(self, row: ModelInfo) -> list[str]:
        base = _model_id(row)
        channels = list(_channels(row))
        names = [base] if self.config.get("expose_base_models", True) else []
        enabled = self.config.get("enabled_variants", list(_VARIANTS.values()))
        if isinstance(enabled, list):
            names.extend(
                f"{base}-{variant}" for variant in channels if variant in enabled
            )
        levels = _values(row, "thinkingLevels", "thinking_levels")
        if (
            channels
            and self.config.get("expose_xhigh", True)
            and any(str(level).upper() == "XHIGH" for level in levels)
        ):
            names += [f"{name}:xhigh" for name in names]
        return names

    def __iter__(self) -> Iterator[ModelInfo]:
        seen: set[str] = set()
        for row in self.rows:
            base = _model_id(row)
            for name in self._display_ids(row):
                if name in seen or (name != base and name in self.index):
                    continue
                if self._allowed(base, name):
                    seen.add(name)
                    yield _display_row(row, name)

    def lookup(self, model: str) -> ModelInfo | None:
        target = parse_model_target(model, self.index)
        row = self.index.get(target.base_model)
        if row is None:
            return None
        base = canonical = _model_id(row)
        if target.channel_mode != "default":
            canonical += "-" + _VARIANTS[target.channel_mode]
        if target.thinking_effort == "xhigh":
            canonical += ":xhigh"
        if canonical not in self._display_ids(row):
            return None
        if target.thinking_effort and target.thinking_effort != "xhigh":
            canonical += ":" + target.thinking_effort
        if not self._allowed(base, canonical):
            return None
        return _display_row(row, target.raw_model)
