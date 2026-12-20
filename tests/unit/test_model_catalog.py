"""Discovery-backed public catalog and cross-generation thinking contracts."""

from unittest.mock import AsyncMock

import httpx
import pytest

from aistudio_api.api.app import app
from aistudio_api.api.schemas import GeminiGenerateContentRequest
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.model_catalog import (
    ModelCatalog,
    ParsedModelTarget,
    parse_model_target,
)
from aistudio_api.application.request_normalizers import (
    normalize_gemini_thinking_config,
)
from aistudio_api.config import settings
from aistudio_api.infrastructure.config import (
    get_configured_model_catalog,
    get_default_config_sections,
    save_raw_yaml_text,
    validate_config_sections,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.schema_encoder import (
    MAX_SCHEMA_DEPTH,
    MAX_SCHEMA_NODES,
    encode_schema_to_wire,
)
from aistudio_api.infrastructure.gateway.wire_spec import SchemaIndex

BASE = "gemini-4-neon"
NEON = {
    "id": BASE,
    "capabilityCodes": [1, 10, 25, 52],
    "thinkingLevels": ["LOW", "HIGH", "xhigh"],
    "inputTokenLimit": 32000,
}
VARIANTS = [BASE, BASE + "-流式", BASE + "-假流式", BASE + "-抗截断"]
ALL = VARIANTS + [name + ":xhigh" for name in VARIANTS]
FLASH = {"id": "gemini-2.5-flash", "capability_codes": [1, 10, 35]}


@pytest.mark.parametrize(
    "suffix,mode,effort",
    [
        ("-流式:xhigh", "stream", "xhigh"),
        (":XHIGH-流式", "stream", "xhigh"),
        ("-STREAM-high", "stream", "high"),
        ("-nt-XHIGH", "anti_truncation", "xhigh"),
        ("-抗截断:LOW", "anti_truncation", "low"),
        ("-minimal-NT", "anti_truncation", "minimal"),
        ("-假流式:none", "fake_stream", "none"),
        (":MeDiUm-FAKE", "fake_stream", "medium"),
        (":high", "default", "high"),
        ("-low", "default", "low"),
        ("", "default", None),
    ],
)
def test_model_targets(suffix, mode, effort):
    raw = BASE + suffix
    assert parse_model_target(f" models/{raw} ", {BASE}) == ParsedModelTarget(
        raw, BASE, mode, effort
    )


def test_real_names_and_duplicate_suffixes():
    for base in ("real-high", "real-nt", "real:low"):
        assert parse_model_target(base, {base}) == ParsedModelTarget(base, base)
        assert parse_model_target(base + "-fake", {base}).base_model == base
    for raw in ("-high", ":none", "-nt"):
        assert parse_model_target(raw).base_model == raw
    assert parse_model_target("real-nt-stream").base_model == "real-nt"
    assert parse_model_target("real:high:xhigh").base_model == "real:high"


def names(rows, **config):
    return [item["id"] for item in ModelCatalog(rows, config)]


def test_lookup_and_listing_share_visibility_and_real_id_precedence():
    row = {**NEON, "aliases": ["renamed"]}
    catalog = ModelCatalog(
        [row, row], {"enabled_variants": ["流式"], "expose_xhigh": False}
    )
    assert [item["id"] for item in catalog] == [BASE, BASE + "-流式"]
    for model in (BASE, "renamed", "models/" + BASE):
        assert catalog.lookup(model) and catalog.lookup(model + "-stream")
        for suffix in ("-fake", "-假流式", "-nt", "-抗截断", ":xhigh", "-XHIGH-stream"):
            assert catalog.lookup(model + suffix) is None
    catalog = ModelCatalog([row], {"expose_base_models": False})
    assert catalog.lookup("renamed") is None
    assert catalog.lookup(BASE + ":xhigh") is None
    assert catalog.lookup(BASE + "-stream:XHIGH")
    real = {"id": BASE + "-假流式"}
    catalog = ModelCatalog([row, real, real], {"enabled_variants": []})
    assert [item["id"] for item in catalog].count(real["id"]) == 1
    assert catalog.lookup(real["id"]) == {**real, "baseModelId": real["id"]}
    assert catalog.lookup(real["id"] + "-nt") is None


def test_discovery_matrix_and_capability_priority():
    assert names([NEON]) == ALL
    assert len(names([FLASH])) == 4
    assert names(
        [NEON], enabled_variants=["抗截断", "流式"], expose_base_models=False
    ) == [ALL[i] for i in (1, 3, 5, 7)]
    assert names([NEON], enabled_variants=[], expose_xhigh=False) == [BASE]
    assert names([{"id": "renamed", "capabilityCodes": [1]}]) == [
        "renamed",
        "renamed-流式",
        "renamed-假流式",
    ]
    for code in (20, 21, 26, 37, 53):
        assert names([{**NEON, "capabilityCodes": [1, 10, code]}]) == [BASE]
    for name in ("imagen-4", "veo-3", "x-image", "x-tts", "embedding", "aqa", "x-live"):
        row = {
            "id": name,
            "supportedGenerationMethods": ["generateContent"],
            "thinkingLevels": ["XHIGH"],
        }
        assert names([row]) == [name]
        assert names([row], expose_base_models=False) == []
    gemma = {"id": "gemma-3", "supported_generation_methods": ["generateContent"]}
    assert len(names([gemma])) == 3
    assert len(names([{**gemma, "capability_codes": [1, 10]}])) == 4
    assert names(
        [
            {
                "id": "other",
                "capabilityCodes": [10],
                "supportedGenerationMethods": ["generateContent"],
            }
        ]
    ) == ["other"]


def test_filtering_exact_wildcard_prefix_and_keyword():
    lite = {**FLASH, "id": "gemini-2.5-flash-lite"}
    rows = [NEON, FLASH, lite, {"id": "gemma-3"}, {"id": "veo-3"}]
    assert names(rows, include_models=["neON"]) == ALL
    assert names(rows, include_models=["gemma-", "VEO"]) == ["gemma-3", "veo-3"]
    assert names(rows, include_models=["Gemini-2.5-flash"]) == names([FLASH])
    assert names(
        rows, include_models=["gemini-?.5-*"], exclude_models=["GEMINI-2.5-FLASH"]
    ) == names([lite])
    assert names(
        rows, include_models=["*-NEON"], exclude_models=["*-流式", "*:xhigh"]
    ) == [BASE, BASE + "-假流式", BASE + "-抗截断"]
    assert names(rows, include_models=[BASE + "-假流式"]) == [BASE + "-假流式"]
    assert names([NEON, {"id": BASE + "-流式"}]).count(BASE + "-流式") == 1


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        False,
        {"expose_xhigh": 1},
        {"expose_base_models": "true"},
        {"enabled_variants": "流式"},
        {"enabled_variants": ["bad"]},
        {"include_models": [1]},
        {"exclude_models": {}},
    ],
)
def test_catalog_validation(bad):
    with pytest.raises(ValueError, match="model_catalog"):
        validate_config_sections({"model_catalog": bad})


async def test_public_lists_and_lookup_follow_hot_reload(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(path))
    monkeypatch.setattr(settings, "api_keys", frozenset())
    rows = [NEON, {"id": "embedding-1", "supportedGenerationMethods": ["embedContent"]}]
    monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=rows))
    assert (
        get_configured_model_catalog() == get_default_config_sections()["model_catalog"]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as api:
        for route in ("/v1/models", "/models", "/v1beta/models"):
            data = (await api.get(route)).json()
            if route != "/v1beta/models":
                assert [m["id"] for m in data["data"]] == [*ALL, "embedding-1"]
            if route != "/v1/models":
                assert [m["name"] for m in data["models"]] == [
                    "models/" + name for name in [*ALL, "embedding-1"]
                ]
        for route in ("/v1/models/", "/v1beta/models/"):
            for name in [*ALL, BASE + ":low-NT", BASE + "-fake-medium"]:
                response = await api.get(route + name)
                assert response.status_code == 200
                data = response.json()
                if route == "/v1/models/":
                    assert data["id"] == name and data["context_length"] == 32000
                else:
                    assert (
                        data["name"] == "models/" + name
                        and data["inputTokenLimit"] == 32000
                        and data["baseModelId"] == BASE
                    )
            assert (await api.get(route + "absent-xhigh")).status_code == 404
        save_raw_yaml_text("model_catalog: {include_models: ['*-fake']}")
        assert [m["id"] for m in (await api.get("/v1/models")).json()["data"]] == [
            BASE + "-假流式"
        ]
        for suffix in ("-fake", "-假流式"):
            route = "/v1/models/" + BASE + suffix
            assert (await api.get(route)).status_code == 200
            assert (await api.get(route + ":xhigh")).status_code == 404
        save_raw_yaml_text(
            "model_catalog: {enabled_variants: [fake, stream, nt], expose_base_models: false, include_models: [neon], exclude_models: ['*-FAKE*']}"
        )
        assert get_configured_model_catalog()["enabled_variants"] == [
            "假流式",
            "流式",
            "抗截断",
        ]
        assert [m["id"] for m in (await api.get("/v1/models")).json()["data"]] == [
            ALL[i] for i in (1, 3, 5, 7)
        ]
        for route in ("/v1/models/", "/v1beta/models/"):
            for name in (
                "embedding-1",
                BASE,
                BASE + ":high",
                BASE + ":xhigh",
                BASE + "-假流式",
                BASE + ":low-fake",
            ):
                assert (await api.get(route + name)).status_code == 404
            assert (await api.get(route + BASE + "-流式:high")).status_code == 200
    assert NEON["id"] == BASE


@pytest.mark.parametrize(
    "budget,level",
    [
        (0, 4),
        (1, 4),
        (1024, 4),
        (1025, 1),
        (2048, 1),
        (2049, 2),
        (8192, 2),
        (8193, 3),
        (24576, 3),
        (24577, 6),
        (-1, None),
    ],
)
def test_level_model_budget_boundaries(monkeypatch, budget, level):
    info = {
        "capabilityCodes": [25, 35, 52],
        "thinkingLevels": ["high", "MINIMAL", "xHIGH", "LOW", "MEDIUM"],
    }
    monkeypatch.setattr(model_discovery, "get_cached_model_info", lambda _: info)
    actual = normalize_gemini_thinking_config({"thinking_budget": budget}, model="new")
    assert actual == ([1, None, None, level] if level else None)


@pytest.mark.parametrize(
    "level,budget",
    [
        ("NONE", 0),
        ("minimal", 1024),
        ("low", 2048),
        ("medium", 8192),
        ("high", 24576),
        ("XHIGH", 32768),
    ],
)
def test_budget_model_level_conversion(monkeypatch, level, budget):
    monkeypatch.setattr(
        model_discovery, "get_cached_model_info", lambda model: {**FLASH, "id": model}
    )
    for model, expected in (
        ("gemini-2.5-flash", min(budget, 24576)),
        ("gemini-2.5-flash-lite", min(budget, 24576)),
        ("gemini-2.5-pro", max(128, budget)),
        ("renamed", budget),
    ):
        assert normalize_gemini_thinking_config(
            {"thinkingLevel": level}, model=model
        ) == [1, expected]
    assert normalize_gemini_thinking_config([1, -1], model="renamed") == [1, -1]


def test_suffix_overrides_body_and_defaults_and_clamps(monkeypatch, tmp_path):
    monkeypatch.setenv("AISTUDIO_CONFIG_FILE", str(tmp_path / "defaults.yaml"))
    save_raw_yaml_text(
        "model_defaults: {models: {custom: {generation_config_defaults: {temperature: 0.2, thinking_config: {budget: 9}}}}}"
    )
    info = {"capability_codes": [52], "thinking_levels": ["HIGH", "LOW"]}
    monkeypatch.setattr(model_discovery, "get_cached_model_info", lambda _: info)
    req = GeminiGenerateContentRequest.model_validate(
        {
            "contents": [{"parts": [{"text": "x"}]}],
            "reasoning_effort": "low",
            "generationConfig": {
                "reasoningEffort": "low",
                "thinkingConfig": {
                    "thinkingLevel": "LOW",
                    "thinkingBudget": 22,
                    "includeThoughts": False,
                },
            },
        }
    )
    result = normalize_gemini_request(req, "models/custom:xhigh-NT")
    assert result.model == "models/custom" and result.channel_mode == "anti_truncation"
    assert result.generation_config_overrides == {
        "temperature": 0.2,
        "thinking_config": [1, None, None, 3],
    }
    assert not result.include_thoughts
    assert normalize_gemini_thinking_config(
        {"thinkingLevel": "NONE"}, model="custom"
    ) == [1, None, None, 1]
    assert normalize_gemini_thinking_config([1, None, None, 6], model="custom") == [
        1,
        None,
        None,
        3,
    ]
    assert normalize_gemini_thinking_config(
        {"thinkingLevel": "MEDIUM"}, model="custom"
    ) == [1, None, None, 1]
    info["capability_codes"] = [1, 10]
    result = normalize_gemini_request(req, "custom:high")
    assert result.generation_config_overrides == {
        "temperature": 0.2,
        "thinking_config": None,
    }
    assert (
        normalize_gemini_thinking_config({"thinkingLevel": "invalid"}, model="gemma-3")
        is None
    )


def test_fallback_thinking_without_cached_metadata(monkeypatch):
    monkeypatch.setattr(model_discovery, "get_cached_model_info", lambda _: None)
    for model in ("gemini-4-carbon", "gemini-3.8-flash"):
        assert normalize_gemini_thinking_config(
            {"thinkingLevel": "XHIGH"}, model=model
        ) == [1, None, None, 3]
    assert normalize_gemini_thinking_config(
        {"thinkingLevel": "XHIGH"}, model="gemini-2.5-pro"
    ) == [1, 32768]
    assert (
        normalize_gemini_thinking_config({"thinkingBudget": 999}, model="gemma-3-27b")
        is None
    )
    assert (
        normalize_gemini_thinking_config({"thinkingLevel": "LOW"}, model="gemma-2-9b")
        is None
    )


def test_cached_thinking_levels_and_canonical_budget_limits(monkeypatch):
    monkeypatch.setattr(model_discovery, "_cached_by_id", {})
    monkeypatch.setattr(
        model_discovery,
        "_cached_models",
        [
            {"id": "custom", "capability_codes": [], "thinking_levels": ["HIGH"]},
            {**FLASH, "aliases": ["fast"]},
            {**FLASH, "id": "gemini-2.5-pro", "aliases": ["smart"]},
        ],
    )
    assert normalize_gemini_thinking_config(
        {"thinkingLevel": "LOW"}, model="custom"
    ) == [1, None, None, 3]
    assert normalize_gemini_thinking_config(
        [1, 99999], model="models/fast-流式:xhigh"
    ) == [1, 24576]
    assert normalize_gemini_thinking_config([1, 0], model="smart") == [1, 128]


def test_schema_limits_cover_properties_combiners_and_ref_expansion():
    assert len(encode_schema_to_wire({"required": ["unknown"]})) <= SchemaIndex.REQUIRED
    deep: dict[str, object] = {"type": "string"}
    for _ in range(MAX_SCHEMA_DEPTH + 1):
        deep = {"items": deep}
    with pytest.raises(ValueError, match="depth"):
        encode_schema_to_wire(deep)
    with pytest.raises(ValueError, match="nodes"):
        encode_schema_to_wire({"oneOf": [{}] * MAX_SCHEMA_NODES})
    refs = {
        "$defs": {"item": {"properties": {str(i): {} for i in range(80)}}},
        "anyOf": [{"$ref": "#/$defs/item"}] * 80,
    }
    with pytest.raises(ValueError, match="nodes"):
        encode_schema_to_wire(refs)
