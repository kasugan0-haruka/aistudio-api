"""Offline ASGI contracts for generation, counting, and INV-04."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from aistudio_api.api import routes_openai
from aistudio_api.api.app import app
from aistudio_api.application import api_service_gemini as service, gemini_streaming
from aistudio_api.config import settings
from aistudio_api.domain.models import (
    Candidate,
    CandidatePart,
    GeneratedImage,
    ModelOutput,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_codec import encode_request_body
from aistudio_api.infrastructure.gateway.wire_spec import (
    GenerationConfigIndex,
    SchemaIndex,
    TopLevelIndex,
)

MODEL = "gemini-4-carbon"
TEXT = "原样发送，不追加指令。"
NATIVE = {"contents": [{"role": "user", "parts": [{"text": TEXT}]}]}
CHAT = "/v1/chat/completions"


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(service, "ensure_active_account", AsyncMock())
    monkeypatch.setattr(service, "try_switch_account", AsyncMock(return_value=True))
    monkeypatch.setattr(service.runtime_state, "account_service", None)
    monkeypatch.setattr(service.runtime_state, "rotator", None)
    monkeypatch.setattr(
        model_discovery,
        "_cached_models",
        [
            {
                "id": MODEL,
                "capabilityCodes": [1, 10, 52],
                "thinkingLevels": ["LOW", "HIGH"],
            },
            {"id": "real-high", "capabilityCodes": [1]},
        ],
    )
    monkeypatch.setattr(model_discovery, "_cached_by_id", {})
    client = MagicMock(spec=AIStudioClient)
    client.prepare_request = AsyncMock(
        return_value=PreparedRequest(
            url="https://example.test",
            body="[]",
            headers={},
            ctx=SessionContext(cookies={}),
        )
    )
    monkeypatch.setattr(service.runtime_state, "client", client)
    return client


@pytest.fixture
async def api(upstream):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


def events(*items):
    async def stream(**kwargs):
        for event in items:
            yield event

    return MagicMock(side_effect=stream)


def post(api, native, suffix, stream, **params):
    model = MODEL + suffix
    if native:
        action = "streamGenerateContent" if stream else "generateContent"
        return api.post(f"/v1beta/models/{model}:{action}", json={**NATIVE, **params})
    return api.post(
        CHAT,
        json={
            "model": model,
            "messages": [{"role": "user", "content": TEXT}],
            "stream": stream,
            **params,
        },
    )


def frames(response):
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


def last_model(mock):
    assert isinstance(mock, AsyncMock) and mock.await_args is not None
    return mock.await_args.kwargs["model"]


def assert_no_rotation():
    assert isinstance(service.try_switch_account, AsyncMock)
    service.try_switch_account.assert_not_awaited()


@pytest.mark.parametrize("native", [False, True])
async def test_structured_preflight_rejects_conflicts_before_generation(
    api, upstream, native
):
    cases = [
        {"tools": [{}]},
        {"toolConfig": {"functionCallingConfig": {"mode": "ANY"}}},
        *(
            {"generationConfig": {field: {}}}
            for field in (
                "responseSchema",
                "response_json_schema",
                "speechConfig",
                "image_config",
                "videoConfig",
            )
        ),
        {"generationConfig": {"responseMimeType": "application/json"}},
        {"generationConfig": {"responseModalities": ["TEXT", "AUDIO"]}},
        {"generationConfig": {"candidateCount": 2}},
    ]
    if native:
        cases += [
            {"functions": [{"name": "f"}]},
            {"tool_choice": "required"},
            {"n": 2},
            {
                "contents": [
                    {"role": "model", "parts": [{"text": "x"}], "tool_calls": [{}]}
                ]
            },
            {"contents": [{"role": "tool", "parts": [{"text": "value"}]}]},
            *(
                {"contents": [{"role": "model", "parts": [part]}]}
                for part in (
                    {"functionCall": {"name": "f"}},
                    {"functionResponse": {"name": "f"}},
                    {"executableCode": {"code": "x"}},
                    {"codeExecutionResult": {"outcome": "OK", "output": "x"}},
                )
            ),
        ]
    else:
        cases += [
            {"tool_choice": {"type": "function", "function": {"name": "f"}}},
            {"function_call": {"name": "f"}},
            {"functions": [{"name": "f"}]},
            {"response_format": {"type": "json_schema"}},
            {"response_format": "json_object"},
            {"modalities": ["image"]},
            {"n": "2"},
            {"messages": [{"role": "assistant", "tool_calls": [{}]}]},
            {"messages": [{"role": "assistant", "function_call": {}}]},
            {"messages": [{"role": "function", "content": "value"}]},
        ]
        for invalid in (None, "text", {"role": "user"}):
            response = await post(api, False, "-nt", True, messages=invalid)
            assert response.status_code == 400
            assert (
                response.json()["error"]["message"] == "请求参数 messages 必须是数组。"
            )
    for params in cases:
        response = await post(api, native, "-nt", True, **params)
        assert response.status_code == 400, params
        assert "抗截断" in response.json()["error"]["message"], params
    for base in ("gemma-3-27b-it", "real-high"):
        if native:
            response = await api.post(
                f"/v1beta/models/{base}-nt:generateContent", json=NATIVE
            )
        else:
            response = await post(api, False, "", False, model=base + "-nt")
        assert response.status_code == 400
        assert "不支持结构化输出" in response.json()["error"]["message"]
    upstream.prepare_request.assert_not_awaited()


@pytest.mark.parametrize("native", [False, True])
async def test_short_prefill_with_image_keeps_input_and_adds_a_separate_turn(
    api, upstream, native
):
    prefix = "<thinking>\n"
    if native:
        params = {
            "systemInstruction": {"parts": [{"text": TEXT}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": TEXT},
                        {"inlineData": {"mimeType": "image/png", "data": "eA=="}},
                    ],
                },
                {"role": "model", "parts": [{"text": prefix}]},
            ],
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
        }
    else:
        params = {
            "messages": [
                {"role": "system", "content": TEXT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": TEXT},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,eA=="},
                        },
                    ],
                },
                {"role": "assistant", "content": prefix},
            ],
            "tool_choice": "none",
            "function_call": "auto",
        }
    upstream.stream_generate_content = events(
        ("body", '{"content":"ok"}'), ("finish_reason", 1)
    )
    response = await post(api, native, "-nt", True, **params, tools=[])
    assert response.status_code == 200
    prep = upstream.prepare_request.await_args.kwargs
    assert prep["system_instruction_content"].parts[0].text == TEXT
    user, instruction = prep["contents"]
    assert user.role == instruction.role == "user"
    assert user.parts[0].text == TEXT and user.parts[1].inline_data
    assert instruction.parts[0].text.endswith("\n" + prefix)
    assert prep["tools"] is prep["tool_config"] is None
    assert (
        prep["generation_config_overrides"]["response_mime_type"] == "application/json"
    )
    upstream.generate_content.assert_not_called()


@pytest.mark.parametrize("native", [False, True])
async def test_antitrunc_allows_closed_tool_history_and_disabled_pseudo_tools(
    api, upstream, native
):
    upstream.stream_generate_content = events(
        ("body", '{"content":"伪工具抗截断正文"}'), ("finish_reason", 1)
    )
    if native:
        # 1) tools=0 且历史含已闭合 functionCall + functionResponse
        resp_hist = await post(
            api,
            True,
            "-抗截断",
            True,
            contents=[
                {"role": "user", "parts": [{"text": "前文"}]},
                {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "soliumbra_reply", "args": {}}}],
                },
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": "soliumbra_reply",
                                "response": {"result": "ok"},
                            }
                        }
                    ],
                },
                {"role": "user", "parts": [{"text": TEXT}]},
            ],
        )
        assert resp_hist.status_code == 200, resp_hist.text
        prep = upstream.prepare_request.await_args.kwargs
        assert prep["tools"] is prep["tool_config"] is None
        assert (
            prep["generation_config_overrides"]["response_mime_type"]
            == "application/json"
        )
        assert len(prep["contents"]) == 4

        # 2) tools > 0 但 mode=NONE（末尾伪工具包裹）
        upstream.stream_generate_content = events(
            ("body", '{"content":"蓝图抗截断"}'), ("finish_reason", 1)
        )
        resp_pseudo = await post(
            api,
            True,
            "-抗截断",
            True,
            contents=[
                {"role": "user", "parts": [{"text": "设定"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "blueprint_read_input", "args": {}}}
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": "blueprint_read_input",
                                "response": {"result": TEXT},
                            }
                        }
                    ],
                },
            ],
            tools=[{"functionDeclarations": [{"name": "blueprint_read_input"}]}],
            toolConfig={"functionCallingConfig": {"mode": "NONE"}},
        )
        assert resp_pseudo.status_code == 200, resp_pseudo.text
        assert "蓝图抗截断" in resp_pseudo.text

        # 内置非函数工具（如 googleSearch）即使 mode=NONE 仍须拒绝
        resp_search = await post(
            api,
            True,
            "-抗截断",
            True,
            tools=[{"googleSearch": {}}],
            toolConfig={"functionCallingConfig": {"mode": "NONE"}},
        )
        assert resp_search.status_code == 400
    else:
        # 1) tools=0（未传 tools）且历史含多组已闭合 assistant(tool_calls) -> tool
        resp_hist = await post(
            api,
            False,
            "-抗截断",
            True,
            messages=[
                {"role": "system", "content": "系统设定"},
                {"role": "user", "content": "开场"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "soliumbra_reply", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
                {"role": "assistant", "content": "上一轮正文"},
                {"role": "user", "content": TEXT},
            ],
        )
        assert resp_hist.status_code == 200, resp_hist.text
        chunks = "".join(
            f["choices"][0]["delta"].get("content") or ""
            for f in frames(resp_hist)
            if f.get("choices")
        )
        assert chunks == "伪工具抗截断正文"
        prep = upstream.prepare_request.await_args.kwargs
        assert prep["tools"] is prep["tool_config"] is None
        assert (
            prep["generation_config_overrides"]["response_mime_type"]
            == "application/json"
        )

        # 2) tools > 0 且 tool_choice="none"（末尾伪工具输入包裹）
        upstream.stream_generate_content = events(
            ("body", '{"content":"蓝图抗截断"}'), ("finish_reason", 1)
        )
        pseudo_tools = [
            {
                "type": "function",
                "function": {
                    "name": "blueprint_read_input",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        pseudo_msgs = [
            {"role": "system", "content": "系统设定"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_bp",
                        "type": "function",
                        "function": {"name": "blueprint_read_input", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_bp", "content": TEXT},
        ]
        resp_pseudo = await post(
            api,
            False,
            "-抗截断",
            True,
            messages=pseudo_msgs,
            tools=pseudo_tools,
            tool_choice="none",
        )
        assert resp_pseudo.status_code == 200, resp_pseudo.text
        chunks2 = "".join(
            f["choices"][0]["delta"].get("content") or ""
            for f in frames(resp_pseudo)
            if f.get("choices")
        )
        assert chunks2 == "蓝图抗截断"

        # 3) 伪工具 tool_choice="none" 同时携带客户端 response_format: json_schema -> 仍须 400 报结构化输出冲突
        resp_schema_conflict = await post(
            api,
            False,
            "-抗截断",
            True,
            messages=pseudo_msgs,
            tools=pseudo_tools,
            tool_choice="none",
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "mvu", "schema": {"type": "object"}},
            },
        )
        assert resp_schema_conflict.status_code == 400
        assert "客户端已指定结构化输出" in resp_schema_conflict.json()["error"]["message"]

        # 4) web_search 工具即使配 tool_choice="none" 仍须拒绝
        resp_ws = await post(
            api,
            False,
            "-抗截断",
            True,
            tools=[{"type": "web_search"}],
            tool_choice="none",
        )
        assert resp_ws.status_code == 400


@pytest.mark.parametrize("base", [MODEL, "gemini-2.5-flash"])
@pytest.mark.parametrize(
    "tail,params",
    [
        ("x" * 161, {}),
        ("<think>x</think>正文", {}),
        ("短句", {"type": "CONTINUE"}),
        (
            "短句",
            {
                "systemInstruction": {
                    "parts": [{"text": "Continue the story seamlessly"}]
                }
            },
        ),
    ],
)
async def test_continue_keeps_model_tail_when_supported(
    api, upstream, base, tail, params
):
    plain = '{"content":"literal"}'
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[Candidate(text=plain, finish_reason=1)])
    )
    response = await api.post(
        f"/v1beta/models/{base}-nt:generateContent",
        json={
            "contents": [
                *NATIVE["contents"],
                {"role": "assistant", "parts": [{"text": tail}]},
            ],
            "generationConfig": {
                "responseMimeType": "text/plain",
                "maxOutputTokens": 10,
            },
            **params,
        },
    )
    assert response.json()["candidates"][0]["content"]["parts"] == [{"text": plain}]
    prep = upstream.prepare_request.await_args.kwargs
    config = prep["generation_config_overrides"]
    assert "response_mime_type" not in config and "response_schema" not in config
    assert prep["max_tokens"] is config.get("max_tokens") is None
    turns = prep["contents"]
    assert turns[1].role == "model" and turns[1].parts[0].text == tail
    if base == MODEL:
        assert turns[-1].role == "user"
        assert (
            turns[-1].parts[0].text
            == "请紧接上文末尾字符无缝继续输出，不要重复已输出的内容。"
        )
    else:
        assert len(turns) == 2


async def test_system_only_request_gets_a_user_turn(api, upstream):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text='{"content":"ok"}', finish_reason=1)]
        )
    )
    response = await api.post(
        f"/v1beta/models/{MODEL}-nt:generateContent",
        json={"systemInstruction": {"parts": [{"text": TEXT}]}},
    )
    assert response.status_code == 200
    [turn] = upstream.prepare_request.await_args.kwargs["contents"]
    assert turn.role == "user" and turn.parts[0].text


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "shell",
    [
        "{}",
        "bad",
        '{"content":""}',
        '{"content":"  \\n"}',
        '{"other":{"content":"no"}}',
    ],
)
async def test_bad_or_empty_content_returns_502(api, upstream, native, stream, shell):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[Candidate(text=shell, finish_reason=1)])
    )
    upstream.stream_generate_content = events(("body", shell), ("finish_reason", 1))
    response = await post(api, native, "-nt", stream)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == 502
    assert_no_rotation()


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_only_whitespace_is_empty_but_indentation_survives(
    api, upstream, native, stream
):
    for body in ("", "正文"):
        upstream.generate_content = AsyncMock(
            return_value=ModelOutput(
                candidates=[Candidate(text="\n\t" + body, finish_reason=1)]
            )
        )
        upstream.stream_generate_content = events(
            ("body", "\n\t"), ("body", body), ("finish_reason", 1)
        )
        response = await post(api, native, "", stream)
        if body:
            assert response.status_code == 200 and "\\n\\t" in response.text
        else:
            assert response.status_code == 502
    assert_no_rotation()


def check_target(upstream, *, anti=False):
    prepared = upstream.prepare_request.await_args.kwargs
    assert prepared["model"] == "models/" + MODEL
    assert last_model(service.ensure_active_account) == MODEL
    assert prepared["system_instruction_content"] is None
    assert [part.text for turn in prepared["contents"] for part in turn.parts] == [TEXT]
    config = prepared["generation_config_overrides"]
    if anti:
        assert (
            prepared["tool_config"]
            is prepared["tools"]
            is prepared["max_tokens"]
            is None
        )
        assert config.get("max_tokens") is None
        assert config["response_mime_type"] == "application/json"
        wire = json.loads(
            encode_request_body(
                model=prepared["model"],
                contents=prepared["contents"],
                generation_config_overrides=config,
            )
        )
        gc = wire[TopLevelIndex.GENERATION_CONFIG]
        assert gc[GenerationConfigIndex.RESPONSE_MIME_TYPE] == "application/json"
        schema = gc[GenerationConfigIndex.RESPONSE_SCHEMA]
        assert schema[SchemaIndex.REQUIRED] == ["content"]
        assert schema[SchemaIndex.MAX_PROPERTIES] == 1
        [(key, field)] = schema[SchemaIndex.PROPERTIES]
        assert key == "content" and field[SchemaIndex.DESCRIPTION] == (
            "Complete response text preserving all required formatting and tags verbatim."
        )
    else:
        assert "response_schema" not in config
    assert prepared["generation_config_overrides"]["thinking_config"] == [
        1,
        None,
        None,
        3,
    ]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("suffix", ["-流式:xhigh", ":xhigh-FAKE", "-nt-XHIGH"])
async def test_json_contract_and_base_routing(api, upstream, native, suffix):
    anti = suffix == "-nt-XHIGH"
    candidate = Candidate(text='{"content":"ok"}' if anti else "ok", finish_reason=1)
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[candidate])
    )
    res = await post(
        api,
        native,
        suffix,
        False,
        reasoning_effort="low",
        generationConfig={
            "thinkingConfig": {"thinkingBudget": 100},
            "maxOutputTokens": 24,
        },
    )
    assert res.status_code == 200 and res.headers["content-type"].startswith(
        "application/json"
    )
    assert '"ok"' in res.text
    check_target(upstream, anti=anti)
    assert last_model(upstream.generate_content) == "models/" + MODEL
    upstream.stream_generate_content.assert_not_called()


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("available", [True, False])
async def test_cold_start_disambiguates_real_model_or_falls_back(
    api, upstream, monkeypatch, native, available
):
    monkeypatch.setattr(model_discovery, "_cached_models", [])
    upstream.session.is_ready = True
    model = MODEL + "-high"

    async def discover(**kwargs):
        if not available:
            raise TimeoutError
        model_discovery._cached_models.append({"id": model, "capabilityCodes": [1]})
        return model_discovery._cached_models

    fetch = AsyncMock(side_effect=discover)
    monkeypatch.setattr(model_discovery, "get_models", fetch)
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[Candidate(text="ok", finish_reason=1)])
    )
    response = await post(api, native, "-high", False)
    assert response.status_code == 200
    assert last_model(upstream.generate_content) == "models/" + (
        model if available else MODEL
    )
    fetch.assert_awaited_once_with(session=upstream.session)


async def test_default_json_alias_and_real_suffix_protection(api, upstream):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[Candidate(text="ok", finish_reason=1)])
    )
    for model, base in ((MODEL + "-流式", MODEL), ("real-high", "real-high")):
        res = await api.post(
            "/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": TEXT}]},
        )
        assert res.json()["model"] == model
        assert last_model(upstream.generate_content) == "models/" + base


async def test_count_tokens_uses_base_and_normalizes_native_roles(api, upstream):
    upstream.count_tokens = AsyncMock(return_value={"totalTokens": 40})

    def turn(role, text):
        return {"role": role, "parts": [{"text": text}]}

    turns = [
        turn("system", "A"),
        turn("developer", "B"),
        turn("user", "question"),
        {
            "role": "assistant",
            "parts": [
                {"functionCall": {"name": name, "args": {}}} for name in ("a", "b")
            ],
        },
        *[
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"name": name, "response": {"ok": True}}}
                ],
            }
            for name in ("a", "b")
        ],
        turn("user", "ordinary"),
        turn("developer", "later"),
        turn("assistant", "answer"),
        turn("system", "end"),
    ]
    path = f"/v1beta/models/{MODEL}-抗截断:xhigh:countTokens"
    for explicit in (False, True):
        req: dict[str, object] = {"contents": turns}
        if explicit:
            req["system_instruction"] = turn("system", "top")
        res = await api.post(path, json={"generateContentRequest": req})
        assert res.status_code == 200 and res.json()["totalTokens"] == 40
        assert upstream.count_tokens.await_args is not None
        kwargs = upstream.count_tokens.await_args.kwargs
        assert kwargs["model"] == "models/" + MODEL
        assert (
            last_model(service.ensure_active_account).removeprefix("models/") == MODEL
        )
        assert [p.text for p in kwargs["system_instruction"].parts] == (
            ["top"] if explicit else ["A", "B"]
        )
        contents = kwargs["contents"]
        assert [turn.role for turn in contents] == [
            "user",
            "model",
            "user",
            "user",
            "model",
            "user",
        ]
        assert [p.text for p in contents[0].parts] == (
            ["A", "B", "question"] if explicit else ["question"]
        )
        assert [p.function_response[0] for p in contents[2].parts] == ["a", "b"]
        assert [p.text for p in contents[3].parts] == ["ordinary", "later"]
        assert contents[5].parts[0].text == "end"


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("reason", ["empty", "thought", "SAFETY", "BLOCKLIST"])
@pytest.mark.parametrize("stream", [True, False])
async def test_zero_visible_before_headers(api, upstream, native, reason, stream):
    feedback: dict[str, object] | None = (
        {"blockReason": reason} if reason == "BLOCKLIST" else None
    )
    code = 3 if reason == "SAFETY" else 1
    thought = "internal" if reason == "thought" else ""
    candidate = Candidate(
        thinking=thought, finish_reason=code, prompt_feedback=feedback
    )
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[candidate])
    )
    upstream.stream_generate_content = events(
        ("thinking", thought), ("prompt_feedback", feedback), ("finish_reason", code)
    )
    res = await post(
        api,
        native,
        "-stream",
        stream,
        generationConfig={"thinkingConfig": {"includeThoughts": False}},
    )
    assert res.status_code == 502 and res.headers["content-type"].startswith(
        "application/json"
    )
    error = res.json()["error"]
    assert error["code"] == 502
    if native:
        assert error["status"] == "UNAVAILABLE"
    else:
        assert error["type"] == "upstream_empty_or_blocked"
    if reason in ("SAFETY", "BLOCKLIST"):
        assert reason in error["message"]
    assert "internal" not in res.text
    assert_no_rotation()
    assert upstream.prepare_request.await_count == 1


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("suffix", ["-流式", "-假流式", "-nt"])
async def test_after_heartbeat_error_is_final_frame(api, upstream, native, suffix):
    upstream.stream_generate_content = events(
        ("_keepalive", None),
        ("body", '{"content":"   "}' if suffix == "-nt" else ""),
        ("prompt_feedback", {"blockReason": "SAFETY"}),
    )
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(thinking="draft", finish_reason=3)]
        )
    )
    res = await post(api, native, suffix, True)
    assert res.status_code == 200 and res.text.startswith(": keepalive\n\n")
    data = frames(res)
    assert len(data) == 1 and set(data[0]) == {"error"}
    assert data[0]["error"]["code"] == 502
    assert data[0]["error"]["type"] == "upstream_empty_or_blocked"
    assert "SAFETY" in data[0]["error"]["message"]
    assert "[DONE]" not in res.text and "draft" not in res.text
    assert upstream.prepare_request.await_count == 1
    assert_no_rotation()


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_tail_block_preserves_output_and_records_original_reason(
    api, upstream, native, stream, monkeypatch
):
    history = MagicMock()
    monkeypatch.setattr(
        gemini_streaming if stream else service, "record_call_history", history
    )
    upstream.stream_generate_content = events(
        ("body", "first"), ("body", "second"), ("finish_reason", "SAFETY")
    )
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text="firstsecond", finish_reason=3)]
        )
    )
    res = await post(api, native, ":xhigh-流式", stream)
    assert res.status_code == 200
    check_target(upstream)
    data = frames(res) if stream else [res.json()]
    if native:
        candidates = [item["candidates"][0] for item in data]
        texts = [p["text"] for c in candidates for p in c["content"]["parts"]]
        assert candidates[-1]["finishReason"] == "STOP"
    else:
        choices = [item["choices"][0] for item in data if item["choices"]]
        texts = [
            c["delta" if stream else "message"]["content"]
            for c in choices
            if "content" in c["delta" if stream else "message"]
        ]
        assert choices[-1]["finish_reason"] == "stop"
    assert texts == (["first", "second"] if stream else ["firstsecond"])
    assert history.call_args.kwargs["finish_reason"] == "SAFETY"
    assert_no_rotation()


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("show", [True, False])
async def test_fake_stream_slices_thoughts_text_tool_and_usage(
    api, upstream, native, show, monkeypatch
):
    # Trigger one timeout, then complete the generation during the next wait.
    complete = asyncio.Event()
    waits = 0
    real_wait = asyncio.wait

    async def controlled_wait(tasks, **kwargs):
        nonlocal waits
        if kwargs.get("timeout") == gemini_streaming.SSE_KEEPALIVE_INTERVAL:
            waits += 1
            if waits == 1:
                return set(), set(tasks)
            complete.set()
        return await real_wait(tasks, **kwargs)

    monkeypatch.setattr(asyncio, "wait", controlled_wait)
    body = "正文🌠" * 20
    thought = "思考" * 16

    async def generate(**kwargs):
        await complete.wait()
        return ModelOutput(
            candidates=[
                Candidate(
                    text=body,
                    thinking=thought,
                    function_calls=[
                        {"name": "lookup", "args": {"k": 1}, "call_id": "c"}
                    ],
                    finish_reason=3,
                )
            ],
            usage={"prompt_tokens": 2, "completion_tokens": 6, "total_tokens": 8},
        )

    upstream.generate_content = AsyncMock(side_effect=generate)
    res = await post(
        api,
        native,
        "-假流式:xhigh",
        True,
        generationConfig={
            "thinkingConfig": {"thinkingLevel": "low", "includeThoughts": show}
        },
    )
    assert res.headers["content-type"].startswith("text/event-stream")
    assert res.text.startswith(": keepalive\n\n") and res.text.count(": keepalive") == 2
    assert waits == 2
    check_target(upstream)
    upstream.stream_generate_content.assert_not_called()
    data = frames(res)
    if native:
        parts = [p for d in data for p in d["candidates"][0]["content"]["parts"]]
        texts = [p["text"] for p in parts if p.get("text") and not p.get("thought")]
        thoughts = [p["text"] for p in parts if p.get("thought")]
        assert parts[-1]["functionCall"]["name"] == "lookup"
        assert data[-1]["candidates"][0]["finishReason"] == "STOP"
        assert data[-1]["usageMetadata"]["totalTokenCount"] == 8
    else:
        assert res.text.endswith("data: [DONE]\n\n")
        deltas = [d["choices"][0]["delta"] for d in data if d["choices"]]
        texts = [d["content"] for d in deltas if "content" in d]
        thoughts = [d["reasoning_content"] for d in deltas if "reasoning_content" in d]
        assert deltas[-2]["tool_calls"][0]["function"]["name"] == "lookup"
        assert data[-2]["choices"][0]["finish_reason"] == "stop"
        assert data[-1]["usage"]["total_tokens"] == 8
    assert list(map(len, texts)) == [24, 24, 12] and "".join(texts) == body
    assert "".join(thoughts) == (thought if show else "")
    assert len(thoughts) == (2 if show else 0)


@pytest.mark.parametrize("native", [True, False])
async def test_delayed_empty_json_after_keepalive(api, upstream, native, monkeypatch):
    released = asyncio.Event()
    real_wait_for = asyncio.wait_for
    real_wait = asyncio.wait

    async def expire_first_wait(aw, timeout):
        if timeout == 10.0 and not released.is_set():
            released.set()
            return await real_wait_for(aw, timeout=0)
        return await real_wait_for(aw, timeout)

    async def expire_first_poll(tasks, **kwargs):
        if (
            kwargs.get("timeout") == routes_openai.JSON_KEEPALIVE_INTERVAL
            and not released.is_set()
        ):
            released.set()
            return set(), set(tasks)
        return await real_wait(tasks, **kwargs)

    monkeypatch.setattr(asyncio, "wait_for", expire_first_wait)
    monkeypatch.setattr(asyncio, "wait", expire_first_poll)

    async def delayed(**kwargs):
        await released.wait()
        return ModelOutput(candidates=[])

    upstream.generate_content = AsyncMock(side_effect=delayed)
    res = await post(api, native, "-fake", False)
    assert res.status_code == 200 and res.text.startswith("\n")
    assert list(res.json()) == ["error"] and res.json()["error"]["code"] == 502
    assert_no_rotation()


@pytest.mark.parametrize(
    "part",
    [
        CandidatePart("image", image=GeneratedImage("image/png", b"x", 1)),
        CandidatePart("file_data", payload={"fileUri": "https://example.test/file"}),
        CandidatePart("function_call", payload={"name": "f"}),
        CandidatePart("function_call", thought=True, payload={"name": "f"}),
    ],
)
async def test_non_text_parts_are_visible(api, upstream, part):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[Candidate(parts=[part], finish_reason=3)])
    )
    res = await post(api, True, ":none", False)
    assert res.json()["candidates"][0]["finishReason"] == "STOP"
    assert res.json()["candidates"][0]["content"]["parts"]
    upstream.stream_generate_content = events(
        ("candidate_part", part), ("finish_reason", 3)
    )
    streamed = await post(api, True, ":none", True)
    assert frames(streamed)[-1]["candidates"][0]["finishReason"] == "STOP"
    assert frames(streamed)[0]["candidates"][0]["content"]["parts"]


@pytest.mark.parametrize(
    "event", [("finish_reason", 3), ("prompt_feedback", {"blockReason": "SAFETY"})]
)
async def test_block_stops_reading_before_another_event(api, upstream, event):
    closed = asyncio.Event()

    async def stream(**kwargs):
        try:
            yield event
            pytest.fail("blocked stream must terminate immediately")
        finally:
            closed.set()

    upstream.stream_generate_content = stream
    res = await post(api, True, "-stream", True)
    assert res.status_code == 502 and "SAFETY" in res.json()["error"]["message"]
    assert closed.is_set()
    assert_no_rotation()


@pytest.mark.parametrize(
    "part",
    [
        CandidatePart(
            "image", thought=True, image=GeneratedImage("image/png", b"x", 1)
        ),
        CandidatePart(
            "file_data", thought=True, payload={"fileUri": "https://example.test/file"}
        ),
    ],
)
async def test_thought_media_alone_is_not_visible(api, upstream, part):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[Candidate(parts=[part], finish_reason=1)])
    )
    res = await post(api, True, "", False)
    assert res.status_code == 502 and "visible" in res.json()["error"]["message"]
    assert_no_rotation()
