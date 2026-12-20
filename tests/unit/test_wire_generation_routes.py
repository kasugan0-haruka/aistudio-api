"""Decode real upstream wire bytes through the public ASGI endpoints, offline."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.application import account_orchestrator, api_service_gemini as service
from aistudio_api.application.auth_retry import Auth403RetryManager
from aistudio_api.application.structured_antitrunc import ContentDecoder
from aistudio_api.domain.errors import (
    AccountRestrictedError,
    AccountVerificationRequiredError,
    EmptyOutputError,
    classify_error,
)
from aistudio_api.domain.models import BLOCKED_FINISH_CODES
from aistudio_api.infrastructure.gateway.client import AIStudioClient
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.gateway.wire_parser import (
    WIRE_CHUNK_PROMPT_FEEDBACK_INDEX,
)
from tests.unit.test_gateway_fidelity import bundle, chunk
from tests.unit.test_generation_channels import (
    api as api,
    frames,
    post,
    upstream as upstream,
)


@pytest.fixture
def wire(monkeypatch, upstream):
    client = AIStudioClient()
    monkeypatch.setattr(client, "prepare_request", upstream.prepare_request)
    monkeypatch.setattr(service.runtime_state, "client", client)
    switch = AsyncMock(return_value=False)
    monkeypatch.setattr(account_orchestrator, "try_switch_account", switch)
    monkeypatch.setattr(service, "try_switch_account", switch)
    auth = AsyncMock(return_value=False)
    monkeypatch.setattr(Auth403RetryManager, "handle_403", auth)
    unary_send, stream_send = AsyncMock(), MagicMock()
    monkeypatch.setattr(client.session, "send_request", unary_send)
    monkeypatch.setattr(client.session, "send_streaming_request", stream_send)

    def reply(data, status=200, *, interrupted=False):
        async def stream(**kwargs):
            yield "status", status
            for offset in range(0, len(data), 7):
                yield "chunk", data[offset : offset + 7]
            if interrupted:
                yield "error", "connection closed"

        stream_send.side_effect = stream
        unary_send.return_value = status, data

    yield reply
    auth.assert_not_called()
    switch.assert_not_called()
    assert upstream.prepare_request.await_count == 1
    assert unary_send.call_count + stream_send.call_count == 1


def blocked(text, reason, *, token=None):
    frame = chunk(text, reason, token=token)
    frame[WIRE_CHUNK_PROMPT_FEEDBACK_INDEX] = [1]
    return frame


def assert_empty(response):
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["type"] == "upstream_empty_or_blocked"
    assert error["code"] == 502


def test_content_is_decoded_incrementally_before_the_next_fragment():
    decoder = ContentDecoder()
    assert decoder.feed('{"con') == ""
    assert decoder.feed('tent":"  first\\') == "  first"
    assert decoder.feed("nline\\uD83") == "\nline"
    assert decoder.feed('C\\uDF20"') == "🌠"
    assert decoder.feed(' inside" quote') == '" inside" quote'
    assert decoder.feed('"   ') == ""
    assert decoder.feed("} trailing") == ""


@pytest.mark.parametrize(
    "raw,expected",
    [
        (r'{"content":"\"\\\/\b\f\n\r\t\u4e2d\uD83C\uDF20"}', '"\\/\b\f\n\r\t中🌠'),
        (r'{"content":"\uDC00\uD800x\uDFFF\uD800', "��x��"),
        (
            ' {"content": "before "word", after", "other": "ignored"}',
            'before "word", after',
        ),
        ('{"content":"excerpt"   ', "excerpt"),
        ('{"content":"excerpt\\uD8', "excerpt"),
        ('{"wrong":{"content":"bad"}}', ""),
    ],
)
def test_content_decoder_handles_every_split(raw, expected):
    for index in range(len(raw) + 1):
        decoder = ContentDecoder()
        assert (
            decoder.feed(raw[:index]) + decoder.feed(raw[index:], final=True)
            == expected
        )


def read_output(response, native, stream):
    assert response.status_code == 200
    data = frames(response) if stream else [response.json()]
    assert not any("error" in item for item in data)
    if native:
        candidates = [item["candidates"][0] for item in data]
        assert candidates[-1]["finishReason"] == "STOP"
        parts = [part for c in candidates for part in c["content"]["parts"]]
        return tuple(
            "".join(
                p.get("text", "") for p in parts if bool(p.get("thought")) == thinking
            )
            for thinking in (False, True)
        )
    choices = [c for item in data for c in item["choices"]]
    assert choices[-1]["finish_reason"] == "stop"
    if stream:
        assert response.text.endswith("data: [DONE]\n\n")
    messages = [c["delta" if stream else "message"] for c in choices]
    return tuple(
        "".join(m.get(key, "") for m in messages)
        for key in ("content", "reasoning_content")
    )


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize(
    "reason", [*sorted(BLOCKED_FINISH_CODES), "PROHIBITED_CONTENT", "feedback"]
)
@pytest.mark.parametrize("text", ["", "FIRST"])
@pytest.mark.parametrize("stream", [True, False])
async def test_truncated_blocked_wire(api, wire, native, reason, text, stream):
    frame = blocked(text, 1) if reason == "feedback" else chunk(text, reason)
    wire(bundle(frame)[:-1], interrupted=reason == "feedback")
    response = await post(api, native, "-流式", stream)
    if text:
        assert read_output(response, native, stream)[0] == text
    else:
        assert_empty(response)


@pytest.mark.parametrize("reason", [14, 17])
async def test_complete_image_block_preserves_existing_finish(api, wire, reason):
    wire(bundle(chunk("partial", reason)))
    response = await post(api, False, "-流式", True)
    choices = [item for frame in frames(response) for item in frame["choices"]]
    assert choices[-1]["finish_reason"] == "content_filter"


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("suffix", ["-流式", "-抗截断"])
@pytest.mark.parametrize("prefix", ["", "FIRST"])
async def test_same_frame_text_precedes_feedback(api, wire, native, suffix, prefix):
    head = '{"content":"' if suffix == "-抗截断" else ""
    wire(bundle(chunk(head + prefix), blocked("SECOND", 3)))
    response = await post(api, native, suffix, True)
    assert read_output(response, native, True)[0] == prefix + "SECOND"


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("reason", [2, 22])
async def test_block_cancels_checkpoint(api, wire, native, stream, reason):
    model_discovery._cached_models[0]["capabilityCodes"] = [1, 10, 52, 91]
    wire(bundle(blocked("FIRST", reason, token="resume")))
    response = await post(api, native, "-流式", stream)
    assert read_output(response, native, stream)[0] == "FIRST"


@pytest.mark.parametrize("count", [1, 2])
async def test_only_empty_signature_carriers(api, wire, count):
    wire(bundle(*(chunk("", signature=str(i)) for i in range(count)), chunk("", 1)))
    assert_empty(await post(api, True, "-流式", True))


async def test_carriers_stay_in_order_when_body_arrives(api, wire):
    wire(bundle(chunk("", signature="a"), chunk("", signature="b"), chunk("OK", 1)))
    response = await post(api, True, "-流式", True)
    parts = [
        p
        for frame in frames(response)
        for p in frame["candidates"][0]["content"]["parts"]
    ]
    assert [p.get("thoughtSignature") for p in parts] == ["a", "b", None]
    assert [p["text"] for p in parts] == ["", "", "OK"]


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_lone_surrogate_in_wire_string(api, wire, native, stream):
    shell = '{"content":"OK\ud83c"}'
    wire(json.dumps([[chunk(shell, 1)]]).encode())
    response = await post(api, native, "-抗截断", stream)
    assert read_output(response, native, stream)[0] == "OK\ufffd"


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("reason", [3, "PROHIBITED_CONTENT", 2])
async def test_interrupted_content_keeps_the_decoded_prefix(
    api, wire, native, stream, reason
):
    wire(bundle(chunk('{"content":"  前'), chunk(r"缀\n\"one\"\uD800", reason)))
    response = await post(api, native, "-nt", stream)
    if reason == 2:
        assert response.status_code == 200
        assert 'content\\"' not in response.text
        assert (
            "  前" in response.text
            and "缀" in response.text
            and "\ufffd" in response.text
        )
        assert ("MAX_TOKENS" if native else "length") in response.text
    else:
        assert read_output(response, native, stream)[0] == '  前缀\n"one"\ufffd'


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("mode", ["json", "stream", "heartbeat"])
@pytest.mark.parametrize(
    "status,message",
    [
        (403, "The prompt could not be submitted. Prohibited use policy"),
        (403, "Your prompt was blocked by our safety system."),
        (400, "Request blocked due to safety concerns."),
        (400, "prompt blocked by Google policy"),
    ],
)
async def test_policy_errors(api, wire, native, mode, status, message):
    wire(json.dumps({"error": {"message": message}}).encode(), status)
    suffix = "-假流式" if mode == "heartbeat" else "-流式"
    response = await post(api, native, suffix, mode != "json")
    if mode == "heartbeat":
        assert response.status_code == 200 and response.text.startswith(": keepalive")
        [frame] = frames(response)
        assert frame["error"]["type"] == "upstream_empty_or_blocked"
        assert frame["error"]["code"] == 502 and "[DONE]" not in response.text
    else:
        assert_empty(response)


@pytest.mark.parametrize(
    "message",
    [
        "prompt blocked",
        "blocked by Google policy",
        "prohibited use policy",
        "prompt could not be submitted",
        "violates Google's policy",
        "content policy",
        "blocked by our safety filters",
        "safety system",
        "violates our policy",
        "blocked due to safety",
    ],
)
def test_policy_classification_preserves_account_errors(message):
    assert isinstance(classify_error(403, message), EmptyOutputError)
    assert isinstance(
        classify_error(403, "servicerestricted " + message), AccountRestrictedError
    )
    assert isinstance(
        classify_error(403, "aistudio.google.com/verify-account " + message),
        AccountVerificationRequiredError,
    )


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("continuation", [True, False])
async def test_output_boundaries(api, wire, native, stream, continuation):
    shell = '  ```json\n{ "content" : "OK\\uD83C\\uDF20\\n\\uDE00" }\n```'
    thought = 'plan: {"content":"idea"}'
    wire(
        bundle(
            *(chunk(c, thought=True) for c in thought),
            *(chunk(c) for c in shell),
            chunk("", 1),
        )
    )
    response = await post(
        api,
        native,
        "-抗截断",
        stream,
        type="Continue" if continuation else "normal",
        generationConfig={"thinkingConfig": {"includeThoughts": True}},
    )
    assert read_output(response, native, stream) == (
        shell if continuation else "OK🌠\n\ufffd",
        thought,
    )
