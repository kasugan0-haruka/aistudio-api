"""Offline contract tests for native Wire, continuation, SSE and signer cancellation."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from aistudio_api.api.sse import (
    format_sse_error,
    format_sse_event,
    format_sse_json,
    format_sse_usage,
)
from aistudio_api.application.request_normalizers import parse_thinking_level
from aistudio_api.domain.errors import TransportError
from aistudio_api.domain.models import ThoughtSignatureEvent
from aistudio_api.infrastructure.config import is_gemini4_model
from aistudio_api.infrastructure.gateway import continuation, stream_parser
from aistudio_api.infrastructure.gateway.builtin_tools import (
    supports_long_output_capability,
)
from aistudio_api.infrastructure.gateway.client import AIStudioClient, PreparedRequest
from aistudio_api.infrastructure.gateway.model_discovery import (
    ModelDiscoveryService,
    model_discovery,
)
from aistudio_api.infrastructure.gateway.streaming import (
    StreamingGateway,
    _first_byte_timeout,
)
from aistudio_api.infrastructure.gateway.wire_parser import parse_text_output
from aistudio_api.infrastructure.gateway.wire_types import ThinkingLevel
from aistudio_api.infrastructure.waa.daemon import LocalSignerProcess


def chunk(
    text="",
    reason=None,
    *,
    token=None,
    usage=None,
    metadata=None,
    signature=None,
    thought=None,
):
    part = [thought, text, *([None] * 12), signature]
    candidate = [
        [[part], "model"],
        reason,
        None,
        None,
        None,
        None,
        None,
        metadata,
        token,
    ]
    return [[candidate], None, usage]


def bundle(*chunks):
    return (")]}'\n" + json.dumps([chunks], ensure_ascii=False)).encode()


def request(limit=None):
    return PreparedRequest(
        url="https://example.test",
        headers={},
        body='["models/next",[],null,[]]',
        max_tokens=limit,
    )


async def stream(*rounds, model="classic", limit=None, sent=None):
    responses = iter(rounds)

    async def send_streaming_request(*, body, **kwargs):
        if sent is not None:
            sent.append(json.loads(body))
        yield "status", 200
        data = next(responses)
        for i in range(0, len(data), 7):
            yield "chunk", data[i : i + 7]

    gateway = StreamingGateway(MagicMock(send_streaming_request=send_streaming_request))
    return [ev async for ev in gateway.stream_chat(request=request(limit), model=model)]


@pytest.mark.parametrize("model", ["classic", "gemini-4-neon"])
@pytest.mark.parametrize(
    "data",
    [
        b'[[[[[[[[null,"cut',
        bundle(chunk("complete", 1))[:-1],
        bundle(chunk("complete", 1))[:-2] + b',["unfinished',
        bundle(chunk("complete", 1)) + b"]",
        bundle(chunk("complete", 1))[:-1] + b",]",
        bundle(chunk("complete", 1)) + b"garbage",
        bundle(chunk("partial")),
        bundle(chunk("partial", 19)),
        bundle(chunk("partial", 0)),
        bundle([None, [0]]),
    ],
)
async def test_truncated_or_unterminated_never_succeeds(model, data):
    with pytest.raises(TransportError):
        await stream(data, model=model)


async def test_prompt_block_and_split_inline_signature():
    assert ("finish_reason", 3) in await stream(bundle([None, [1]]))
    events = await stream(
        bundle(
            chunk("<thou"),
            chunk("ght>思考</th", signature="reason"),
            chunk("ought>正文", 1, signature="answer"),
        )
    )
    assert events[:4] == [
        ("thought_signature", "reason"),
        ("thinking", "思考"),
        ("thought_signature", "answer"),
        ("body", "正文"),
    ]
    assert isinstance(events[0][1], ThoughtSignatureEvent)
    assert isinstance(events[2][1], ThoughtSignatureEvent)
    assert events[0][1].thought is True
    assert events[2][1].thought is False
    events = await stream(
        bundle(chunk("[:thought first", signature="only"), chunk(":]body", 1))
    )
    assert events[:3] == [
        ("thought_signature", "only"),
        ("thinking", "first"),
        ("body", "body"),
    ]


def test_parser_freezes_eof_and_limits_utf8_bytes_per_chunk(monkeypatch):
    parser = stream_parser.IncrementalJSONStreamParser()
    assert not list(parser.feed('[[["x\\'))
    assert not list(parser.finish())
    assert parser.opened and not parser.closed and not parser.complete
    assert (
        parser.depth == 3
        and parser.chunk_start is not None
        and parser.in_string
        and parser.escape
    )
    assert stream_parser.MAX_CHUNK_BYTES == 16 * 1024 * 1024
    monkeypatch.setattr(stream_parser, "MAX_CHUNK_BYTES", 7)
    parser = stream_parser.IncrementalJSONStreamParser()
    assert list(parser.feed('[[["你"],["好"]]]')) == [["你"], ["好"]]
    assert parser.complete
    parser = stream_parser.IncrementalJSONStreamParser()
    assert not list(parser.feed('[[["你'))
    with pytest.raises(TransportError, match="16 MiB"):
        list(parser.feed("好"))


@pytest.fixture
def cached(monkeypatch):
    info = {
        "capabilityCodes": [91, 52, 25],
        "continuedOutputTokenLimit": 48000,
        "outputTokenLimit": 32768,
    }
    monkeypatch.setattr(model_discovery, "get_cached_model_info", lambda model: info)
    return info


@pytest.mark.parametrize(
    "requested, limit", [(None, 48000), (80000, 48000), (40000, 40000)]
)
async def test_unary_and_streaming_resume_and_account_once(cached, requested, limit):
    first = bundle(
        chunk(
            "A",
            22,
            token="resume",
            usage=[100, 10, 115, 50, None, None, None, 2, None, 3],
        )
    )
    second = bundle(
        chunk("B", 1, usage=[115, 4, 126, 99, None, None, None, 5, None, 2])
    )
    candidate = parse_text_output(first.decode()).candidates[0]
    assert candidate.raw_finish_reason == 22 and candidate.finish_reason is None
    client = AIStudioClient()
    send = AsyncMock(side_effect=[(200, first), (200, second)])
    client._session.send_request = send
    output = await client.generate_content(model="next", prepared=request(requested))
    assert output.text == "AB" and output.candidates[0].finish_reason == 1
    assert not output.continuation_token
    bodies = []
    events = await stream(first, second, model="next", sent=bodies, limit=requested)
    assert [e for e in events if e[0] == "finish_reason"] == [("finish_reason", 1)]
    assert bodies == [json.loads(call.kwargs["body"]) for call in send.await_args_list]
    assert bodies[1][3][3] == limit and bodies[1][16] == "resume"
    usage = output.usage
    assert dict(events)["usage"] == usage
    assert usage["prompt_tokens"] == 100 and usage["cached_tokens"] == 50
    assert usage["completion_tokens_details"] == {
        "visible_tokens": 14,
        "reasoning_tokens": 5,
    }
    assert usage["tool_use_prompt_tokens"] == 7 and usage["total_tokens"] == 126
    assert (
        json.loads(format_sse_usage(usage)[6:])["usageMetadata"][
            "toolUsePromptTokenCount"
        ]
        == 7
    )


@pytest.mark.parametrize("token, count", [(None, 1), ("again", 2)])
async def test_checkpoint_failures_on_both_paths(cached, token, count):
    data = bundle(chunk("A", 22, token=token))
    client = AIStudioClient()
    send = AsyncMock(return_value=(200, data))
    client._session.send_request = send
    with pytest.raises(TransportError, match="continuation"):
        await client.generate_content(model="next", prepared=request())
    assert send.await_count == count
    with pytest.raises(TransportError, match="continuation"):
        await stream(*([data] * count), model="next")


def test_checkpoint_includes_limit_and_round_cap(cached, monkeypatch):
    cached.pop("continuedOutputTokenLimit")
    assert continuation.total_output_limit("next", None) == 32768
    cached["outputTokenLimit"] = 90000
    monkeypatch.setattr(continuation, "MAX_CONTINUATION_ROUNDS", 3)
    state = continuation.OutputContinuation("next", None, request().body)
    first = state.advance(2, "same")
    assert first and json.loads(first)[3][3] == 65536
    second = state.advance(22, "same")
    assert second and json.loads(second)[3][3] == 90000
    with pytest.raises(TransportError, match="rounds"):
        state.advance(22, "different")


async def test_grounding_remaps_local_sparse_duplicate_and_forward_references():
    a, b = [["a", "A"]], [["b", "B"]]
    first = [
        ["html", "blob"],
        [a, None],
        [[[0, 0, 3, "甲"], [0, 1], [0.8, 0.4]]],
        None,
        ["q"],
    ]
    detached = [None, None, [[[0, 3, 6, "乙"], [3], [0.9]]]]
    last = [None, [a, b], [[[0, 0, 6, "甲乙"], [1, 0], [0.7, 0.6]]], None, ["q", "q2"]]
    data = bundle(
        chunk("甲", metadata=first),
        chunk(metadata=detached),
        chunk("乙", 1, metadata=last),
    )
    output = parse_text_output(data.decode())
    events = await stream(data)
    assert (
        output.text
        == "".join(
            value for kind, value in events if kind == "body" and isinstance(value, str)
        )
        == "甲乙"
    )
    meta = output.candidates[0].grounding_metadata
    assert meta is not None
    assert meta == dict(events)["grounding_metadata"]
    assert meta["searchEntryPoint"] == {"renderedContent": "html", "sdkBlob": "blob"}
    assert meta["webSearchQueries"] == ["q", "q2"]
    assert meta["groundingChunks"] == [
        {"web": {"uri": "a", "title": "A"}},
        {"web": {"uri": "b", "title": "B"}},
    ]
    supports = meta["groundingSupports"]
    assert isinstance(supports, list)
    assert [item["groundingChunkIndices"] for item in supports] == [[0], [1], [1, 0]]
    assert [item["confidenceScores"] for item in supports] == [[0.8], [0.9], [0.7, 0.6]]
    assert supports[1]["segment"] == {
        "partIndex": 0,
        "startIndex": 3,
        "endIndex": 6,
        "text": "乙",
    }


def test_unicode_sse_round_trip():
    text = "汉字\u0085\u2028\u2029\\u2028🙂"
    assert json.loads(format_sse_json(text)) == text
    body = format_sse_event("body", text)
    assert body is not None
    usage = format_sse_usage({}, response_id=text)
    error = format_sse_error(TransportError(text))
    for frame in (body, usage, error):
        assert len(frame.splitlines()) == 2
        assert r"\u0085\u2028\u2029" in frame
    assert json.loads(body[6:])["candidates"][0]["content"]["parts"][0]["text"] == text
    assert json.loads(usage[6:])["responseId"] == text
    assert text in json.loads(error[6:])["error"]["message"]


@pytest.mark.parametrize("timeout", [False, True])
async def test_unary_rpc_cancel_on_cancellation_and_blocked_write(timeout):
    signer = LocalSignerProcess()
    signer.ensure_started = AsyncMock()
    written = []
    started = asyncio.Event()

    async def drain():
        started.set()
        if timeout and len(written) == 1:
            await asyncio.Future()

    signer._proc = MagicMock(
        returncode=None, stdin=SimpleNamespace(write=written.append, drain=drain)
    )
    task = asyncio.create_task(
        signer.request("rpc.send", timeout=0.02 if timeout else 5)
    )
    await started.wait()
    if not timeout:
        task.cancel()
    with pytest.raises(TransportError if timeout else asyncio.CancelledError):
        await task
    original, cancel = map(json.loads, written)
    assert cancel["method"] == "rpc.cancel" and cancel["params"] == {
        "targetId": original["id"]
    }
    assert not signer._pending


async def test_first_byte_deadline_includes_headers_and_closes_stream(monkeypatch):
    closed = asyncio.Event()

    async def stall(**kwargs):
        try:
            yield "status", 200
            yield "chunk", b""
            await asyncio.Future()
        finally:
            closed.set()

    monkeypatch.delenv("AISTUDIO_FIRST_BYTE_TIMEOUT", raising=False)
    assert _first_byte_timeout("classic") == 900
    monkeypatch.setenv("AISTUDIO_FIRST_BYTE_TIMEOUT", "0.02")
    gateway = StreamingGateway(MagicMock(send_streaming_request=stall))
    with pytest.raises(TransportError, match="first byte"):
        await anext(gateway.stream_chat(request=request(), model="classic"))
    assert closed.is_set()
    for model in ("gemini-image", "veo", "lyria", "gemini-tts"):
        assert _first_byte_timeout(model) is None
    monkeypatch.setenv("AISTUDIO_FIRST_BYTE_TIMEOUT", "0")
    assert _first_byte_timeout("classic") is None


@pytest.mark.parametrize("paid", [True, 1])
async def test_catalog_and_cached_capabilities(monkeypatch, paid):
    row: list[object] = [None] * 96
    row[0], row[6], row[7] = "models/novel", 32768, ["newMethod"]
    row[64], row[71] = [91, 25, 52], [None] * 6 + [[1, 2, 3, 4, 5, 99]]
    row[78], row[85], row[95] = [None, None, None, 1], 52000, paid
    dual = row.copy()
    dual[0], dual[7], dual[78] = (
        "models/dual",
        ["generateContent"],
        [None, None, None, 2],
    )
    embedding = ["models/vector", *([None] * 6), ["embedContent", "batchEmbedContents"]]
    svc = ModelDiscoveryService()
    models = svc._parse_raw_models(
        [[row, dual, embedding, ["invalid"], ["models/"], ["models/unknown"]]]
    )
    assert [m["id"] for m in models] == ["novel", "dual", "vector", "unknown"]
    item = models[0]
    assert item["thinkingLevels"] == ["LOW", "MEDIUM", "HIGH", "MINIMAL", "XHIGH"]
    assert item["thinkingLevelCodes"] == [1, 2, 3, 4, 5, 99]
    assert item["paid"] is item["requiresPaidPlan"] is True
    assert item["interactions_only"] and not models[1]["interactions_only"]
    assert item["continuedOutputTokenLimit"] == 52000
    monkeypatch.setattr(model_discovery, "get_cached_model_info", lambda model: item)
    assert supports_long_output_capability("novel") and is_gemini4_model("novel")
    assert parse_thinking_level("XHIGH", model="novel") == ThinkingLevel.XHIGH
    assert parse_thinking_level("MINIMAL", model="novel") == ThinkingLevel.MINIMAL
    assert parse_thinking_level("off", model="novel") is ThinkingLevel.MINIMAL
    item["capabilityCodes"] = [25]
    item["thinkingLevels"] = []
    assert not supports_long_output_capability("gemini-4-neon")
    assert parse_thinking_level("LOW", model="novel") is None
    monkeypatch.setattr(
        svc, "_fetch_via_http", AsyncMock(side_effect=[models, RuntimeError("offline")])
    )
    monkeypatch.setattr(svc, "_fetch_quota_models_via_http", AsyncMock())
    assert await svc.get_models(cookies={"SID": "synthetic"}) == models
    assert (
        await svc.get_models(cookies={"SID": "synthetic"}, force_refresh=True) == models
    )
    assert await svc.get_model_by_id("gemini-4-neon") is None


async def test_first_byte_timeout_cancels_ipc_after_status(monkeypatch):
    from aistudio_api.infrastructure.gateway.transport import HTTPStreamTransport

    signer = LocalSignerProcess()
    signer.ensure_started = AsyncMock()
    messages = []

    def write(data):
        msg = json.loads(data)
        messages.append(msg)
        if msg["method"] == "rpc.send":
            signer._streams[msg["id"]].put_nowait({"event": "response", "status": 200})

    signer._proc = MagicMock(
        returncode=None, stdin=SimpleNamespace(write=write, drain=AsyncMock())
    )
    transport = HTTPStreamTransport(ipc_process=signer)
    monkeypatch.setattr(transport, "_resolve_ipc_process", lambda *args: signer)

    def send_streaming_request(*, ctx, **kwargs):
        return transport.send_streaming_request(**kwargs, cookies={}, tier="Free")

    monkeypatch.setenv("AISTUDIO_FIRST_BYTE_TIMEOUT", "0.05")
    gateway = StreamingGateway(MagicMock(send_streaming_request=send_streaming_request))
    with pytest.raises(TransportError, match="first byte"):
        await anext(gateway.stream_chat(request=request(), model="classic"))
    assert [msg["method"] for msg in messages] == ["rpc.send", "rpc.cancel"]
    assert messages[1]["params"]["targetId"] == messages[0]["id"]
    assert not signer._streams


async def test_usage_only_frame_preserves_first_round_prompt(cached):
    first = bundle(
        chunk("part", 22, token="a", usage=[12, 1, 13, 6]), [None, None, [None, 4, 16]]
    )
    last = bundle(chunk("end", 1, usage=[16, 3, 19, 8]))
    client = AIStudioClient()
    client._session.send_request = AsyncMock(side_effect=[(200, first), (200, last)])
    output = await client.generate_content(model="next", prepared=request())
    assert output.usage == dict(await stream(first, last, model="next"))["usage"]
    assert output.usage["total_tokens"] == 19
    assert output.usage["cached_tokens"] == 6
