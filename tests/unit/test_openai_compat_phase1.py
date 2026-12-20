"""Dual-protocol contracts exercised offline through FastAPI and the Wire codec."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException, Response

from aistudio_api.api import routes_openai
from aistudio_api.api.app import app
from aistudio_api.application import api_service_gemini as service, gemini_streaming
from aistudio_api.application.chat_service import normalize_gemini_request
from aistudio_api.application.openai_compat import (
    openai_annotations,
    openai_request_to_gemini,
)
from aistudio_api.config import settings
from aistudio_api.domain.errors import EmptyOutputError, RequestError, TransportError
from aistudio_api.domain.models import (
    Candidate,
    CandidatePart,
    GeneratedImage,
    ModelOutput,
    ThoughtSignatureEvent,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.session import SessionContext
from aistudio_api.infrastructure.gateway.wire_codec import encode_request_body
from aistudio_api.infrastructure.gateway.wire_parser import parse_text_output
from aistudio_api.infrastructure.gateway.wire_spec import (
    GenerationConfigIndex,
    PartIndex,
    TopLevelIndex,
)
from aistudio_api.infrastructure.gateway.wire_types import MISSING_SIGNATURE

CHAT = "/v1/chat/completions"
MODEL = "gemini-4-new"
USER = {"role": "user", "content": "hello"}
PAYLOAD = {"model": "models/" + MODEL, "messages": [USER]}
USAGE = {
    "prompt_tokens": 4,
    "completion_tokens": 6,
    "completion_tokens_details": {"reasoning_tokens": 3},
    "total_tokens": 10,
}
META = {
    "groundingChunks": [{"web": {"uri": "https://example.test", "title": "资料"}}],
    "groundingSupports": [
        {
            "segment": {"startIndex": 4, "endIndex": 10, "text": "中文"},
            "groundingChunkIndices": [0, 0],
        }
    ],
}


def normalize(messages=None, **params):
    req = openai_request_to_gemini({"messages": messages or [USER], **params}, MODEL)
    return normalize_gemini_request(req, MODEL)


def wire(norm):
    return json.loads(
        encode_request_body(
            model=norm.model,
            contents=norm.contents,
            tools=norm.tools,
            tool_config=norm.tool_config,
            generation_config_overrides=norm.generation_config_overrides,
        )
    )


def tc(name="fn", call_id="c"):
    return {
        "type": "function",
        "id": call_id,
        "function": {"name": name, "arguments": '{"n":1}'},
    }


def test_inv01_instructions_turn_order_and_tool_boundaries():
    def msg(role, text):
        return {"role": role, "content": text}

    initial = [msg("system", "A"), msg("user", ""), msg("developer", "B")]
    norm = normalize(
        [
            *initial,
            USER,
            msg("assistant", "pre"),
            msg("system", "@D0"),
            {"role": "assistant", "tool_calls": [tc()]},
            USER,
            {"role": "tool", "tool_call_id": "c", "content": "result"},
            USER,
            msg("assistant", "tail"),
        ]
    )
    assert norm.system_instruction is not None
    assert [p.text for p in norm.system_instruction.parts] == ["A", "B"]
    assert [c.role for c in norm.contents] == [
        "user",
        "model",
        "user",
        "model",
        "user",
        "user",
        "user",
        "model",
    ]
    assert norm.contents[2].parts[0].text == "@D0"
    assert norm.contents[5].parts[0].function_response == (
        "fn",
        {"result": "result"},
        "c",
    )
    assert norm.contents[-1].parts[0].text == "tail"
    only = normalize(initial)
    assert only.system_instruction is not None
    assert only.system_instruction.parts[0].text == "A"
    assert only.contents[0].role == "user" and only.contents[0].parts[0].text == "B"


def test_inv02_first_call_only_after_merging_and_no_mutation():
    norm = normalize(
        [
            USER,
            {"role": "assistant", "tool_calls": [tc()]},
            {"role": "assistant", "tool_calls": [tc("other", "b")]},
        ]
    )
    assert len(norm.contents) == 2
    parts = wire(norm)[TopLevelIndex.CONTENTS][1][0]
    assert parts[0][PartIndex.THOUGHT_SIGNATURE] == MISSING_SIGNATURE
    assert len(parts[1]) <= PartIndex.THOUGHT_SIGNATURE
    turn = norm.contents[1]
    assert all(p.thought_signature is None for p in turn.parts)
    for model in ("models/gemini-1.5", "gemini-2.5", "gemma-4"):
        assert MISSING_SIGNATURE not in str(turn.to_wire(model))
    turn.parts[0].thought_signature = "real-sig!"
    assert MISSING_SIGNATURE not in str(turn.to_wire(MODEL))
    turn.parts[0].thought = True
    assert turn.to_wire(MODEL)[0][1][PartIndex.THOUGHT_SIGNATURE] == MISSING_SIGNATURE


def test_inv03_inv05_media_schema_and_wire():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "x"},
                {"type": "input_image", "image_url": "data:image/png;base64,AQ=="},
                {"type": "image_url", "image_url": {"url": "https://youtu.be/video"}},
                {
                    "type": "input_audio",
                    "input_audio": {"data": "Ag==", "format": "wav"},
                },
            ],
        }
    ]
    params = {
        "tools": [
            {
                "type": "function",
                "function": {"name": "foo", "parameters": {"type": "object"}},
            }
        ],
        "web_search_options": {},
        "presence_penalty": 1,
        "frequency_penalty": 0.3,
        "logprobs": True,
        "top_logprobs": 5,
        "temperature": 0.2,
        "max_completion_tokens": 30,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": {"type": "object"}},
        },
        "extra_body": {
            "google": {
                "safety_settings": [
                    {
                        "category": "HARM_CATEGORY_HATE_SPEECH",
                        "threshold": "BLOCK_ONLY_HIGH",
                    }
                ]
            }
        },
    }
    enabled = normalize(messages, **params, tool_choice="required")
    assert enabled.tools and enabled.tool_config and enabled.generation_config_overrides
    assert len(enabled.tools) == 2 and enabled.tool_config[1] == [2]
    assert enabled.safety_settings == [[None, None, 8, 3]]
    assert enabled.contents[0].parts[2].external_media_url == "https://youtu.be/video"
    assert enabled.contents[0].parts[3].inline_data == ("audio/wav", "Ag==")
    assert enabled.generation_config_overrides["response_schema"]
    norm = normalize(messages, **params, tool_choice="none")
    body = wire(norm)
    assert len(body) <= TopLevelIndex.TOOLS or body[TopLevelIndex.TOOLS] is None
    gc = body[TopLevelIndex.GENERATION_CONFIG]
    for slot in (
        GenerationConfigIndex.PRESENCE_PENALTY,
        GenerationConfigIndex.FREQUENCY_PENALTY,
        GenerationConfigIndex.RESPONSE_LOGPROBS,
        GenerationConfigIndex.LOGPROBS,
    ):
        assert len(gc) <= slot or gc[slot] is None
    assert norm.generation_config_overrides
    assert not {
        "presence_penalty",
        "frequency_penalty",
        "response_logprobs",
        "logprobs",
    }.intersection(
        norm.generation_config_overrides
    )


def test_openai_strips_dead_sentinel_params_and_gemma_penalties():
    req = openai_request_to_gemini(
        {
            "model": "gemma-4-27b-it",
            "messages": [{"role": "user", "content": "hi"}],
            "presence_penalty": 0.0,
            "frequency_penalty": 0.0,
            "logprobs": True,
            "top_logprobs": 3,
            "top_k": 0,
            "max_tokens": 0,
            "seed": -1,
            "stop": ["", "END"],
            "reasoning_effort": "min",
        },
        "gemma-4-27b-it",
    )
    norm = normalize_gemini_request(req, "gemma-4-27b-it")
    overrides = norm.generation_config_overrides or {}
    assert "presence_penalty" not in overrides
    assert "frequency_penalty" not in overrides
    assert "response_logprobs" not in overrides
    assert "logprobs" not in overrides
    assert norm.top_k is None
    assert norm.max_tokens is None
    assert "seed" not in overrides
    assert overrides.get("stop_sequences") == ["END"]

    # Large uint32 seed from JS clients folds cleanly into int32
    req2 = openai_request_to_gemini(
        {
            "model": "gemini-4-carbon",
            "messages": [{"role": "user", "content": "hi"}],
            "seed": 3849201928,
            "stop": "",
        },
        "gemini-4-carbon",
    )
    norm2 = normalize_gemini_request(req2, "gemini-4-carbon")
    ov2 = norm2.generation_config_overrides or {}
    assert 0 <= ov2["seed"] <= 0x7FFFFFFF
    assert "stop_sequences" not in ov2


@pytest.mark.parametrize(
    "options,show",
    [
        ({"reasoning_effort": "none"}, False),
        ({"reasoning_effort": "minimal"}, True),
        ({"reasoning": {"enabled": False}}, False),
        ({"thinking": {"budget_tokens": 0}}, False),
        (
            {"extra_body": {"google": {"thinking_config": {"thinking_level": "off"}}}},
            False,
        ),
    ],
)
@pytest.mark.parametrize(
    "levels,expected", [(["HIGH", "LOW"], 1), (["LOW", "MINIMAL", "HIGH"], 4)]
)
def test_strength_visibility_and_dynamic_minimum(
    monkeypatch, options, show, levels, expected
):
    monkeypatch.setattr(
        model_discovery, "get_cached_model_info", lambda _: {"thinkingLevels": levels}
    )
    norm = normalize(**options)
    assert norm.generation_config_overrides
    assert norm.include_thoughts is show
    assert norm.generation_config_overrides["thinking_config"] == [
        1,
        None,
        None,
        expected,
    ]
    hidden = normalize(reasoning_effort="high", include_thoughts=False)
    assert not hidden.include_thoughts and hidden.generation_config_overrides
    assert hidden.generation_config_overrides["thinking_config"] == [1, None, None, 3]


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setattr(settings, "api_keys", frozenset())
    monkeypatch.setattr(
        "aistudio_api.infrastructure.config.get_configured_api_keys",
        lambda: frozenset(),
    )
    monkeypatch.setattr(service, "ensure_active_account", AsyncMock())
    monkeypatch.setattr(service, "try_switch_account", AsyncMock(return_value=True))
    monkeypatch.setattr(service.runtime_state, "account_service", None)
    monkeypatch.setattr(service.runtime_state, "rotator", None)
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


async def test_catalog_alias_auth_and_errors(monkeypatch, api):
    rows = [
        {
            "id": "models/new",
            "inputTokenLimit": 1000,
            "outputTokenLimit": 300,
            "continuedOutputTokenLimit": 500,
        },
        {"id": "agent", "interactions_only": True},
    ]
    monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=rows))
    monkeypatch.setattr(
        model_discovery, "get_model_by_id", AsyncMock(side_effect=[rows[0], None])
    )
    legacy = (await api.get("/models")).json()
    assert (
        legacy["object"] == "list"
        and len(legacy["data"]) == 2
        and len(legacy["models"]) == 2
    )
    monkeypatch.setattr(settings, "api_keys", frozenset({"ok"}))
    for path in ("/models", "/v1/models", "/v1beta/models", CHAT, "/chat/completions"):
        res = await api.request(
            "POST" if path.endswith("completions") else "GET", path, json=PAYLOAD
        )
        assert res.status_code == 401
        if path != "/v1beta/models":
            assert res.json()["error"]["type"] == "authentication_error"
    for headers in (
        {"x-api-key": "ok"},
        {"x-goog-api-key": "ok"},
        {"Authorization": "Bearer ok"},
    ):
        data = (await api.get("/v1/models", headers=headers)).json()
        assert data == {"object": "list", "data": legacy["data"]}
    detail = (await api.get("/v1/models/new?key=ok")).json()
    assert (
        detail["id"] == "new"
        and detail["max_output_tokens"] == 500
        and detail["owned_by"] == "google-aistudio"
    )
    assert (await api.get("/v1beta/models?key=ok")).json() == {
        "models": legacy["models"]
    }
    missing = await api.get("/v1/models/missing?key=ok")
    assert missing.status_code == 404 and set(missing.json()["error"]) == {
        "message",
        "code",
        "param",
        "type",
    }
    bad = await api.post(CHAT + "?key=ok", json={"messages": []})
    assert bad.status_code == 400 and bad.json()["error"]["param"] is None


def events(*items):
    async def generate(**kwargs):
        for item in items:
            if isinstance(item, Exception):
                raise item
            yield item

    return MagicMock(side_effect=generate)


def frames(res):
    assert res.status_code == 200 and res.text.endswith("data: [DONE]\n\n")
    return [
        json.loads(line[6:])
        for line in res.text.splitlines()
        if line and not line.startswith(":") and line != "data: [DONE]"
    ]


@pytest.mark.parametrize("stream", [True, False])
async def test_inv02_signed_calls_round_trip(api, upstream, stream):
    call = {
        "name": "lookup",
        "call_id": "abc",
        "args": {"n": 1},
        "thought_signature": "真实+/=",
    }
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(function_calls=[call], finish_reason=1)]
        )
    )
    upstream.stream_generate_content = events(
        ("tool_calls", [call]), ("finish_reason", 1)
    )
    response = await api.post(CHAT, json={**PAYLOAD, "stream": stream})
    if stream:
        chunks = frames(response)
        assert chunks[-2]["choices"][0]["finish_reason"] == "tool_calls"
        tool = chunks[0]["choices"][0]["delta"]["tool_calls"][0]
        assert tool["index"] == 0
    else:
        choice = response.json()["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        tool = choice["message"]["tool_calls"][0]
    assert tool["id"].startswith("abc--sig-") and "=" not in tool["id"]
    assert tool.pop("extra_content") == {"google": {"thought_signature": "真实+/="}}
    for explicit in (
        {},
        {"thoughtSignature": "override"},
        {"extra_content": {"google": {"thought_signature": "override"}}},
    ):
        turn = normalize(
            [
                USER,
                {"role": "assistant", "tool_calls": [{**tool, **explicit}]},
                {"role": "tool", "tool_call_id": tool["id"], "content": "ok"},
            ]
        )
        part = turn.contents[1].parts[0]
        assert part.function_call == ("lookup", {"n": 1}, "abc")
        assert part.thought_signature == ("override" if explicit else "真实+/=")
        assert turn.contents[2].parts[0].function_response == (
            "lookup",
            {"result": "ok"},
            "abc",
        )
    assert (
        normalize([{"role": "assistant", "tool_calls": [tc("lookup", "abc")]}])
        .contents[0]
        .parts[0]
        .thought_signature
        is None
    )


@pytest.mark.parametrize("usage", [True, False])
async def test_inv07_citations_usage_hidden_thoughts_and_length(api, upstream, usage):
    body = "😀中文\u0085\u2028\u2029"
    image = GeneratedImage("image/png", b"a", 1)
    cand = Candidate(
        parts=[
            CandidatePart("thinking", text="private", thought=True),
            CandidatePart(
                "standalone_signature", thought=True, thought_signature="privateSig"
            ),
            CandidatePart("reasoning_image", image=image),
            CandidatePart("text", text=body, thought_signature="public"),
        ],
        finish_reason=2,
        grounding_metadata=META,
    )
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[cand], usage=USAGE)
    )
    upstream.stream_generate_content = events(
        ("thought_signature", ThoughtSignatureEvent("privateSig", thought=True)),
        ("thinking", "private"),
        ("reasoning_images", [image]),
        ("thought_signature", "public"),
        ("body", "😀"),
        ("body", body[1:]),
        ("grounding_metadata", META),
        ("finish_reason", 2),
        ("usage", USAGE),
    )
    req = {**PAYLOAD, "reasoning_effort": "none"}
    plain = await api.post("/chat/completions", json=req)
    assert plain.status_code == 200
    assert upstream.generate_content.await_args
    assert upstream.generate_content.await_args.kwargs["model"] == "models/" + MODEL
    choice = plain.json()["choices"][0]
    message = choice["message"]
    assert message["content"] == body and "reasoning_content" not in message
    assert choice["finish_reason"] == "length"
    assert message["annotations"] == [
        {
            "type": "url_citation",
            "url_citation": {
                "url": "https://example.test",
                "title": "资料",
                "start_index": 1,
                "end_index": 3,
            },
        }
    ]
    res = await api.post(
        CHAT, json={**req, "stream": True, "stream_options": {"include_usage": usage}}
    )
    chunks = frames(res)
    assert r"\u0085\u2028\u2029" in res.text and "private" not in res.text
    assert ("usage" in chunks[-1]) == usage
    if usage:
        assert chunks[-1]["choices"] == []
        assert (
            chunks.pop()["usage"]["completion_tokens_details"]["reasoning_tokens"] == 3
        )
    assert "".join(c["choices"][0]["delta"].get("content", "") for c in chunks) == body
    assert chunks[-1]["choices"][0]["delta"]["annotations"] == message["annotations"]
    assert chunks[-1]["choices"][0]["finish_reason"] == "length"
    native = {
        "contents": [{"parts": [{"text": "hi"}]}],
        "generationConfig": {"thinkingConfig": {"includeThoughts": False}},
    }
    for action in ("generateContent", "streamGenerateContent"):
        res = await api.post(f"/v1beta/models/{MODEL}:{action}", json=native)
        assert (
            res.status_code == 200
            and "private" not in res.text
            and "image/png" not in res.text
        )
        assert "public" in res.text and "thoughtsTokenCount" in res.text


def test_annotations_multibyte_part_offset_and_bad_boundaries():
    parts = [{"text": "a"}, {"thought": True, "text": "skip"}, {"text": "😀中文"}]
    metadata = {
        **META,
        "groundingSupports": [
            {
                "segment": {
                    "partIndex": 2,
                    "startIndex": start,
                    "endIndex": 10,
                    "text": text,
                },
                "groundingChunkIndices": [0, -1, 4],
            }
            for start, text in [(1, ""), (4, "bad"), (4, "中文")]
        ],
    }
    refs = openai_annotations(metadata, parts)
    assert (
        len(refs) == 1
        and refs[0]["url_citation"]["start_index"] == 2
        and refs[0]["url_citation"]["end_index"] == 4
    )


@pytest.mark.parametrize("reason", [3, 4, 7, 8, 9, 11, 14, 17])
@pytest.mark.parametrize("body", ["", "partial"])
async def test_content_filter_preserves_text_without_retries(
    api, upstream, reason, body
):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text=body, finish_reason=reason)]
        )
    )
    upstream.stream_generate_content = events(("body", body), ("finish_reason", reason))
    res = await api.post(CHAT, json=PAYLOAD)
    streamed = await api.post(CHAT, json={**PAYLOAD, "stream": True})
    if body:
        expected = "content_filter" if reason in (14, 17) else "stop"
        choice = res.json()["choices"][0]
        assert (
            choice["finish_reason"] == expected and choice["message"]["content"] == body
        )
        stream = frames(streamed)
        assert stream[-2]["choices"][0]["finish_reason"] == expected
        assert stream[0]["choices"][0]["delta"]["content"] == body
    else:
        for response in (res, streamed):
            assert response.status_code == 502
            assert response.json()["error"]["type"] == "upstream_empty_or_blocked"
            assert response.json()["error"]["code"] == 502
    assert (
        upstream.generate_content.await_count
        == upstream.stream_generate_content.call_count
        == 1
    )
    assert isinstance(service.try_switch_account, AsyncMock)
    service.try_switch_account.assert_not_awaited()


async def test_prompt_feedback_without_candidates_and_policy_error(api, upstream):
    output = parse_text_output(json.dumps([[[None, [4, [], "blocked"]]]]))
    upstream.generate_content = AsyncMock(
        side_effect=[
            output,
            output,
            EmptyOutputError("Upstream prompt blocked by Google policy"),
            HTTPException(429, "throttled", headers={"Retry-After": "9"}),
        ]
    )
    native = await api.post(
        "/v1/models/new:generateContent",
        json={"contents": [{"parts": [{"text": "hi"}]}]},
    )
    assert native.status_code == 502
    assert "blockReason=PROHIBITED_CONTENT" in native.json()["error"]["message"]
    for _ in range(2):
        blocked = await api.post(CHAT, json=PAYLOAD)
        assert blocked.status_code == 502
        assert blocked.json()["error"]["type"] == "upstream_empty_or_blocked"
    limited = await api.post(CHAT, json=PAYLOAD)
    assert (
        limited.status_code == 429
        and limited.json()["error"]["type"] == "rate_limit_error"
        and limited.headers["Retry-After"] == "9"
    )
    assert isinstance(service.try_switch_account, AsyncMock)
    service.try_switch_account.assert_not_awaited()


@pytest.mark.parametrize("reason", [1, 2, None])
async def test_empty_or_thinking_only_is_terminal_error(api, upstream, reason):
    candidate = Candidate(thinking="draft" if reason else "", finish_reason=reason)
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(candidates=[candidate])
    )
    upstream.stream_generate_content = events(
        ("thinking", candidate.thinking), ("finish_reason", reason)
    )
    res = await api.post(CHAT, json=PAYLOAD)
    assert res.status_code == 502 and "visible" in res.json()["error"]["message"]
    streamed = await api.post(CHAT, json={**PAYLOAD, "stream": True})
    if reason:
        assert streamed.status_code == 200
        chunks = [
            json.loads(line[6:])
            for line in streamed.text.splitlines()
            if line.startswith("data: ")
        ]
        assert chunks[0]["choices"][0]["delta"]["reasoning_content"] == "draft"
        assert chunks[-1]["error"]["code"] == 502
        assert "[DONE]" not in streamed.text
    else:
        assert streamed.status_code == 502
        assert "visible" in streamed.json()["error"]["message"]
    assert (
        upstream.generate_content.await_count
        == upstream.stream_generate_content.call_count
        == 1
    )
    assert isinstance(service.try_switch_account, AsyncMock)
    service.try_switch_account.assert_not_awaited()


@pytest.mark.parametrize(
    "first",
    [
        [("body", "hello")],
        [("thinking", "draft")],
        [("tool_calls", [{"name": "lookup"}])],
        [("thought_signature", "first"), ("thought_signature", "next")],
    ],
)
async def test_inv06_no_replay_after_business_frame(api, upstream, first):
    upstream.stream_generate_content = events(*first, TransportError("lost stream"))
    chunks = frames(await api.post(CHAT, json={**PAYLOAD, "stream": True}))
    assert "lost stream" in chunks[-1]["error"]["message"]
    assert upstream.stream_generate_content.call_count == 1
    assert isinstance(service.try_switch_account, AsyncMock)
    service.try_switch_account.assert_not_awaited()


async def test_204_no_retry_and_late_json_error(monkeypatch, api, upstream):
    monkeypatch.setattr(routes_openai, "JSON_KEEPALIVE_INTERVAL", 0.005)

    async def delayed(**kwargs):
        await asyncio.sleep(0.03)
        raise RequestError(204, "No content")

    upstream.generate_content = AsyncMock(side_effect=delayed)
    res = await api.post(CHAT, json=PAYLOAD)
    assert (
        res.text.startswith("\n")
        and res.json()["error"]["type"] == "upstream_empty_or_blocked"
    )
    assert upstream.generate_content.await_count == 1


@pytest.mark.parametrize("phase", ["early", "newline", "heartbeat", "stream"])
async def test_asgi_disconnect_closes_generation(monkeypatch, upstream, phase):
    monkeypatch.setattr(routes_openai, "JSON_KEEPALIVE_INTERVAL", 0.01)
    if phase == "heartbeat":
        monkeypatch.setattr(gemini_streaming, "SSE_KEEPALIVE_INTERVAL", 0.05)
    closed = asyncio.Event()
    disconnect = asyncio.Event()

    async def generate(**kwargs):
        if phase == "early":
            disconnect.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()

    async def stream(**kwargs):
        try:
            if phase == "stream":
                yield "body", "start"
            await asyncio.Future()
        finally:
            closed.set()

    upstream.generate_content = generate
    upstream.stream_generate_content = stream
    scope = {
        "type": "http",
        "method": "POST",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "path": CHAT,
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }
    payload = json.dumps(
        {**PAYLOAD, "stream": phase in ("stream", "heartbeat")}
    ).encode()
    sent = []

    async def receive():
        nonlocal payload
        if payload:
            data, payload = payload, b""
            return {"type": "http.request", "body": data}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body"):
            sent.append(message["body"])
            disconnect.set()

    await asyncio.wait_for(app(scope, receive, send), 1)
    await asyncio.wait_for(closed.wait(), 0.5)
    if phase == "newline":
        assert sent[0] == b"\n"
    if phase == "heartbeat":
        assert sent[0] == b": keepalive\n\n"
    if phase == "stream":
        assert b"start" in sent[0]


async def test_split_inline_thought_trailing_stop_and_unknown_model(api, upstream):
    def chunk(text, reason):
        return [[[[[[None, text]], "model"], reason]]]

    output = parse_text_output(
        json.dumps(
            [
                [
                    chunk("<thou", None),
                    chunk("ght>secret</thought>answer", 3),
                    chunk("", 1),
                ]
            ]
        )
    )
    upstream.generate_content = AsyncMock(return_value=output)
    res = await api.post(
        CHAT,
        json={**PAYLOAD, "model": "models/future-Orchid", "include_thoughts": False},
    )
    assert upstream.generate_content.await_args
    assert (
        upstream.generate_content.await_args.kwargs["model"] == "models/future-Orchid"
    )
    choice = res.json()["choices"][0]
    assert choice["finish_reason"] == "stop" and choice["message"] == {
        "role": "assistant",
        "content": "answer",
    }


async def test_stream_citations_before_and_after_boundary(api, upstream):
    metadata = {
        **META,
        "groundingSupports": [
            {
                "segment": {"startIndex": 0, "endIndex": 4, "text": "😀"},
                "groundingChunkIndices": [0],
            },
            *META["groundingSupports"],
        ],
    }
    upstream.stream_generate_content = events(
        ("body", "😀"),
        ("body", "中"),
        ("body", "文"),
        ("grounding_metadata", metadata),
        ("finish_reason", "STOP"),
    )
    chunks = frames(await api.post(CHAT, json={**PAYLOAD, "stream": True}))
    refs = chunks[-2]["choices"][0]["delta"]["annotations"]
    assert [r["url_citation"]["end_index"] for r in refs] == [1, 3]


@pytest.mark.parametrize("kind", ["text", "json_object"])
def test_functions_named_choice_and_response_formats(kind):
    names = ["a" * 70, "other"]
    norm = normalize(
        functions=[{"name": n} for n in names],
        function_call={"name": names[0]},
        response_format={"type": kind},
    )
    assert norm.generation_config_overrides
    assert norm.generation_config_overrides["response_mime_type"] == (
        "text/plain" if kind == "text" else "application/json"
    )
    declarations = wire(norm)[TopLevelIndex.TOOLS][0][1]
    assert (
        len(declarations) == 1
        and norm.function_name_map[declarations[0][0]] == names[0]
    )


async def test_search_signature_carriers_keep_raw_indices_and_visible_offsets(
    api, upstream
):
    text = "😀中文"
    metadata = {
        **META,
        "groundingSupports": [
            {"segment": segment, "groundingChunkIndices": [0]}
            for segment in [
                {"endIndex": 4},
                {"startIndex": 4, "endIndex": 10, "text": text[1:]},
                {"partIndex": 2, "startIndex": 4, "endIndex": 7},
                {"partIndex": 1, "endIndex": 4},
                {"endIndex": 2},
                {"endIndex": 4, "text": "wrong"},
            ]
        ],
    }
    cand = Candidate(
        parts=[
            CandidatePart("standalone_signature", thought_signature="a"),
            CandidatePart("standalone_signature", thought_signature="b"),
            CandidatePart("text", text=text),
            CandidatePart("standalone_signature", has_text=True, thought_signature="c"),
        ],
        finish_reason=1,
        grounding_metadata=metadata,
    )
    upstream.generate_content = AsyncMock(return_value=ModelOutput(candidates=[cand]))
    upstream.stream_generate_content = events(
        ("thought_signature", ThoughtSignatureEvent("a", standalone=True)),
        ("thought_signature", ThoughtSignatureEvent("b", standalone=True)),
        ("body", text[0]),
        ("body", text[1:]),
        (
            "thought_signature",
            ThoughtSignatureEvent("c", standalone=True, empty_text_carrier=True),
        ),
        ("grounding_metadata", metadata),
        ("finish_reason", 1),
    )
    plain = (await api.post(CHAT, json=PAYLOAD)).json()
    refs = plain["choices"][0]["message"]["annotations"]
    assert [
        (r["url_citation"]["start_index"], r["url_citation"]["end_index"]) for r in refs
    ] == [(0, 1), (1, 3), (1, 2)]
    chunks = frames(await api.post(CHAT, json={**PAYLOAD, "stream": True}))
    assert chunks[-2]["choices"][0]["delta"]["annotations"] == refs


def test_citation_fallback_requires_matching_text_for_nonempty_part():
    parts = [{"text": "a"}, {"text": "bc"}]
    metadata = {
        **META,
        "groundingSupports": [
            {"segment": seg, "groundingChunkIndices": [0]}
            for seg in [
                {"partIndex": 1, "endIndex": 1, "text": "a"},
                {"endIndex": 3},
                {"partIndex": 1, "endIndex": 1},
            ]
        ],
    }
    refs = openai_annotations(metadata, parts)
    assert [r["url_citation"]["start_index"] for r in refs] == [0, 1]


@pytest.mark.parametrize(
    "mime,fmt", [("audio/mpeg", "mp3"), ("Audio/X-WAV; rate=8000", "wav")]
)
async def test_audio_is_structured_in_both_modes(api, upstream, mime, fmt):
    audio = GeneratedImage(mime, b"a", 1)
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[
                Candidate(parts=[CandidatePart("image", image=audio)], finish_reason=1)
            ]
        )
    )
    upstream.stream_generate_content = events(("images", [audio]), ("finish_reason", 1))
    msg = (await api.post(CHAT, json=PAYLOAD)).json()["choices"][0]["message"]
    assert msg["content"] is None
    assert msg["audio"].pop("id").startswith("audio_")
    chunks = frames(await api.post(CHAT, json={**PAYLOAD, "stream": True}))
    delta = chunks[0]["choices"][0]["delta"]
    assert "content" not in delta
    assert msg["audio"] == delta["audio"] == {"data": "YQ==", "format": fmt}


@pytest.mark.parametrize("prefix", ["v1", "v1beta"])
async def test_native_clean_response_and_usage_fallback(api, upstream, prefix):
    usage = {**USAGE, "total_tokens": 0, "tool_use_prompt_tokens": 2}
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text="ok", finish_reason=1)], usage=usage
        )
    )
    response = await api.post(
        f"/{prefix}/models/{MODEL}:generateContent",
        json={"contents": [{"parts": [{"text": "hello"}]}]},
    )
    payload = response.json()
    assert payload["candidates"][0]["content"]["parts"] == [{"text": "ok"}]
    assert payload["usageMetadata"] == {
        "promptTokenCount": 4,
        "candidatesTokenCount": 3,
        "thoughtsTokenCount": 3,
        "toolUsePromptTokenCount": 2,
        "totalTokenCount": 12,
    }
    chat = (await api.post(CHAT, json=PAYLOAD)).json()
    assert chat["usage"]["completion_tokens"] == 6


async def test_native_stream_rejects_empty_contents_before_opening(api, upstream):
    res = await api.post(
        f"/v1beta/models/{MODEL}:streamGenerateContent", json={"contents": []}
    )
    assert res.status_code == 400 and "contents" in res.text
    upstream.prepare_request.assert_not_called()


async def test_unclosed_thought_is_literal_when_thoughts_hidden(api, upstream):
    text = "  <thought>  example  "
    chunk = [[[[[[None, text]], "model"], 1]]]
    output = parse_text_output(json.dumps([[chunk]]))
    upstream.generate_content = AsyncMock(return_value=output)
    res = await api.post(CHAT, json={**PAYLOAD, "include_thoughts": False})
    assert res.json()["choices"][0]["message"]["content"] == text


async def test_flash_missing_terminal_is_transport_error(monkeypatch, upstream):
    upstream.generate_content = AsyncMock(
        return_value=ModelOutput(
            candidates=[Candidate(text="partial", finish_reason=None)]
        )
    )
    monkeypatch.setattr(
        service, "handle_attempt_exception", AsyncMock(return_value=False)
    )
    model = "gemini-3.8-flash"
    with pytest.raises(TransportError, match="terminal finish_reason"):
        await service._do_generate_content(
            model, openai_request_to_gemini(PAYLOAD, model), upstream
        )


@pytest.mark.parametrize(
    "choice",
    [
        {"type": "function", "function": {"name": "missing"}},
        {"type": "wrong", "function": {"name": "fn"}},
        {"type": "function", "function": {"name": 1}},
        {"name": "fn"},
    ],
)
async def test_bad_specific_choice_is_400(api, upstream, choice):
    res = await api.post(
        CHAT,
        json={
            **PAYLOAD,
            "tool_choice": choice,
            "tools": [{"type": "function", "function": {"name": "fn"}}],
        },
    )
    assert res.status_code == 400
    upstream.prepare_request.assert_not_called()


def test_specific_choice_and_empty_safety_settings_preserved():
    norm = normalize(
        tool_choice={"type": "function", "function": {"name": "fn"}},
        tools=[{"type": "function", "function": {"name": n}} for n in ["fn", "other"]],
        safetySettings=[],
    )
    assert [fn[0] for fn in wire(norm)[TopLevelIndex.TOOLS][0][1]] == ["fn"]
    assert (
        json.loads(
            encode_request_body(
                model=norm.model,
                contents=norm.contents,
                safety_settings=norm.safety_settings,
            )
        )[2]
        == []
    )


async def test_native_disconnect_cancels_before_keepalive(monkeypatch, upstream):
    started, closed = asyncio.Event(), asyncio.Event()

    async def generate(*args):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(service, "_do_generate_content", generate)
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=True)
    res = await asyncio.wait_for(
        service.handle_gemini_generate_content(
            MODEL,
            openai_request_to_gemini(PAYLOAD, MODEL),
            upstream,
            stream=False,
            request=request,
        ),
        1,
    )
    assert isinstance(res, Response) and res.status_code == 499
    assert started.is_set() and closed.is_set()
