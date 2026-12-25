"""External donations use isolated SQLite and HTTPX transports, never a live upstream."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

from aistudio_api.api.app import app
from aistudio_api.api.state import runtime_state
from aistudio_api.config import settings
from aistudio_api.distribution import (
    call_journal,
    capacity,
    diagnostics,
    enforcer,
    external_channel as ext,
    public_pool as pool,
)
from aistudio_api.distribution.store import distribution_store as db
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

BASE = "/api/distribution/external-upstreams"
MODEL = "ark/doubao-seed-2.0-pro"
SECRET = "donor-secret-123456"
CONFIG = {
    "name": "测试捐赠",
    "model_id": MODEL,
    "target_model": "ep-1234",
    "base_url": "https://ark.cn-beijing.volces.com/api/v3",
    "api_key": SECRET,
}
CHAT = "/v1/chat/completions"
PAYLOAD = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
SUCCESS = {
    "model": "ep-1234",
    "choices": [{"message": {"content": "你好"}}],
    "usage": {"total_tokens": 14, "prompt_tokens": 12, "completion_tokens": 2},
}
EVENT = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
DONE = b"data: [DONE]\n\n"
UID = "111222333444555666"


@pytest.fixture
async def api(monkeypatch):
    monkeypatch.setattr(settings, "web_password", "test-admin")
    monkeypatch.setattr(settings, "persist_stats", True)
    monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=[]))
    monkeypatch.setattr(capacity, "_ge_admin", lambda: None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer test-admin"},
    ) as client:
        yield client
    assert ext.ext_inflight_count() == 0


@pytest.fixture
def player():
    key = db.create_managed_token(
        name="player", allowed_models=[MODEL], quota_requests=100
    )["key"]
    return {"Authorization": "Bearer " + key}


@pytest.fixture
def upstream(monkeypatch):
    """Queue responses and retain requests without patching the ASGI test client."""
    queue, seen = [], []

    def reply(request):
        seen.append(request)
        response = queue.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(
        ext,
        "_client",
        lambda *_: httpx.AsyncClient(transport=httpx.MockTransport(reply)),
    )
    return queue, seen


def create(**changes):
    return ext.create(ext.CreateSlot(**(CONFIG | changes)))


def used(player):
    return db.get_managed_token(player["Authorization"].split()[1])["used_requests"]


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://ark.cn-beijing.volces.com/api/v3", "/api/v3"),
        ("https://test/compatible-mode/v1/", "/compatible-mode/v1"),
        ("http://test/api/paas/v4", "/api/paas/v4"),
        ("https://api.deepseek.com", "/v1"),
        ("https://test/v1", "/v1"),
        ("https://test/custom/chat/completions/", "/custom"),
    ],
)
def test_url(base, expected):
    assert (
        ext.chat_url(base)
        == "/".join(base.split("/")[:3]) + expected + "/chat/completions"
    )


@pytest.mark.parametrize(
    "model",
    [
        "ge/test",
        "models/GE/test",
        "gemini-4-carbon",
        "GEMMA-3",
        "*",
        "ark/a?",
        "ark/[bad]",
        "ark//bad",
        "/ark/bad",
        "ark/bad/",
        "ark/../bad",
        "ark/has space",
        "a" * 161,
    ],
)
def test_invalid_model(model):
    with pytest.raises(ValidationError):
        create(model_id=model)


@pytest.mark.parametrize(
    ("raw_model", "canonical"),
    [
        ("Pro/deepseek-ai/DeepSeek-V3", "pro/deepseek-ai/deepseek-v3"),
        (
            "openrouter/deepseek/deepseek-r1:free",
            "openrouter/deepseek/deepseek-r1:free",
        ),
        (
            "accounts/fireworks/models/deepseek-v3",
            "accounts/fireworks/models/deepseek-v3",
        ),
        ("群友捐赠/豆包-2.0（公益）", "群友捐赠/豆包-2.0（公益）"),
    ],
)
async def test_multi_slash_tag_and_cjk_external_model_ids(api, raw_model, canonical):
    res = await api.post(
        BASE,
        json=CONFIG | {"model_id": raw_model, "public_pool_credit": 3},
    )
    assert res.status_code == 200, res.text
    slot = res.json()
    assert slot["model_id"] == canonical
    bad = await api.post(BASE, json=CONFIG | {"model_id": "ark/bad?"})
    assert bad.status_code == 400
    err_msg = bad.json()["error"]["message"]
    assert "Value error" not in err_msg and "对外模型 ID" in err_msg


async def test_admin_crud_probe_catalog_and_redaction(api, upstream, player):
    queue, seen = upstream
    assert (await api.get(BASE, headers=player)).status_code in (401, 403)
    for url in ("file:///tmp", "http://", "http://host:bad", "no scheme"):
        invalid = await api.post(BASE, json=CONFIG | {"base_url": url})
        assert invalid.status_code == 400 and SECRET not in invalid.text
    response = await api.post(
        BASE, json=CONFIG | {"model_id": "models/ARK/doubao-seed-2.0-pro:high"}
    )
    assert response.status_code == 200, response.text
    slot = response.json()
    assert slot["model_id"] == MODEL and slot["masked_key"] and "api_key" not in slot
    assert SECRET not in response.text and SECRET in diagnostics._known_secrets()
    url = BASE + "/" + slot["id"]
    assert (await api.get(BASE)).json()["items"] == [slot]
    for body in (
        {"max_requests": 10, "api_key": ""},
        {"used_requests": 7, "used_tokens": 20, "max_tokens": 100},
    ):
        result = await api.put(url, json=body)
        assert result.status_code == 200 and SECRET not in result.text
    queue.append(httpx.Response(401, text="bad " + SECRET))
    probe = await api.post(url + "/probe")
    assert probe.json()["http_status"] == 401 and probe.json()["duration_ms"] >= 0
    assert SECRET not in probe.text and json.loads(seen[0].content)["max_tokens"] == 1
    assert seen[0].headers["authorization"] == "Bearer " + SECRET
    assert ext.slots()[0]["status"] == "tripped"
    result = await api.put(url, json={"clear_trip": True, "api_key": "new-donor-key"})
    assert result.json()["status"] == "ok" and result.json()["used_requests"] == 7
    assert (
        "new-donor-key" not in result.text
        and SECRET not in diagnostics._known_secrets()
    )
    assert (await api.put(url, json={"used_requests": -1})).status_code == 400
    assert (await api.put(url, json={"enabled": False})).json()["status"] == "disabled"
    assert (
        await api.put(url, json={"enabled": True, "expires_at": time.time() - 1})
    ).json()["status"] == "expired"
    await api.put(url, json={"expires_at": None})
    for path in ("/models", "/v1/models"):
        data = (await api.get(path, headers=player)).json()
        assert [m["id"] for m in data["data"]] == [MODEL] and not data.get("models")
    assert (await api.get("/v1/models/" + MODEL, headers=player)).json()["id"] == MODEL
    catalog = (await api.get("/api/distribution/available-models")).json()
    assert catalog["external_models"][0] in catalog["items"]
    assert catalog["external_models"][0]["channel"] == "ext"
    reject = await api.post(
        "/v1beta/models/" + MODEL + ":generateContent",
        headers=player,
        json={"contents": [{"parts": [{"text": "hi"}]}]},
    )
    assert (
        reject.status_code == 400
        and reject.json()["error"]["type"] == "invalid_request_error"
    ), reject.text
    assert "外部接入模型仅支持 OpenAI /v1/chat/completions 接口" in reject.text
    assert (await api.delete(url)).status_code == 200
    assert (
        not ext.is_external_model(MODEL)
        and "new-donor-key" not in diagnostics._known_secrets()
    )


async def test_rewrite_budgets_journal_and_reset(api, upstream, player):
    slot = create(max_requests=1, max_tokens=50)
    queue, seen = upstream
    queue.extend([httpx.Response(200, json=SUCCESS) for _ in range(2)])
    extras = {
        key: {}
        for key in (
            "google",
            "safety_settings",
            "generationConfig",
            "cached_content",
            "thinking_config",
        )
    }
    response = await api.post(
        "/chat/completions", json=PAYLOAD | extras, headers=player
    )
    assert response.status_code == 200, response.text
    assert response.json()["model"] == MODEL
    assert json.loads(seen[0].content) == PAYLOAD | {"model": "ep-1234"}
    assert seen[0].url.path == "/api/v3/chat/completions"
    assert ext.slots()[0]["used_tokens"] == 14 and used(player) == 1
    assert (await api.post(CHAT, json=PAYLOAD, headers=player)).status_code == 429
    url = BASE + "/" + slot["id"]
    await api.put(url, json={"used_requests": 0, "used_tokens": 75, "max_requests": 50})
    assert (await api.post(CHAT, json=PAYLOAD, headers=player)).status_code == 429
    assert len(seen) == 1 and used(player) == 1
    await api.put(url, json={"used_tokens": 0, "max_tokens": 0, "max_requests": 0})
    assert (await api.post(CHAT, json=PAYLOAD, headers=player)).status_code == 200
    assert ext.slots()[0]["used_requests"] == 1 and used(player) == 2
    rows = (await api.get("/api/distribution/calls?channel=ext&window=all")).json()[
        "items"
    ]
    assert (
        rows[0]["account_id"] == slot["id"] and rows[0]["account_name"] == slot["name"]
    )
    assert rows[0]["base_model"] == MODEL and rows[0]["total_tokens"] == 14
    assert rows[0]["settlement_delta"] == -1 and len(rows) == 4
    assert (await api.get("/api/distribution/overview")).status_code == 200
    assert diagnostics.get_usage_analytics()["by_channel"]["ext"]["ok"] == 2


@pytest.mark.parametrize(
    ("status", "message", "tripped"),
    [
        (401, "invalid", True),
        (402, "payment", True),
        (429, "insufficient_quota", True),
        (403, "Arrearage", True),
        (400, "AccountOverdueError", True),
        (429, "余额不足", True),
        (500, "欠费", True),
        (429, "slow down", False),
        (503, "offline", False),
        (0, "connect", False),
    ],
)
async def test_trip_and_failover(api, upstream, player, status, message, tripped):
    a = create()
    b = create(name="备用", api_key="other-donor-key")
    queue, seen = upstream
    queue.extend(
        [
            httpx.Response(status, json={"error": {"code": message, "message": SECRET}})
            if status
            else httpx.ConnectError("offline"),
            httpx.Response(200, json=SUCCESS),
        ]
    )
    result = await api.post(CHAT, json=PAYLOAD, headers=player)
    retry = status in (0, 401, 402, 429, 500, 503)
    assert SECRET not in result.text and (result.status_code == 200) == retry
    assert len(seen) == 1 + int(retry)
    first, second = ext.slots()
    assert bool(first["tripped_at"]) == tripped and not first["used_requests"]
    assert second["used_requests"] == used(player) == int(retry)
    row = call_journal.events(0, time.time(), channel="ext")[0]
    assert SECRET not in json.dumps(row)
    assert [x["account_id"] for x in row["attempts"]] == (
        [a["id"], b["id"]] if retry else [a["id"]]
    )
    if tripped:
        assert ext.update(a["id"], {"clear_trip": True})["status"] == "ok"


class Slowly(httpx.AsyncByteStream):
    def __init__(self, *parts):
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            await asyncio.sleep(0.03)
            if isinstance(part, Exception):
                raise part
            yield part


@pytest.mark.parametrize("stream", [True, False])
async def test_keepalive_event_boundaries_and_usage(
    api, upstream, player, monkeypatch, stream
):
    create()
    queue, seen = upstream
    monkeypatch.setenv("AISTUDIO_SSE_KEEPALIVE_INTERVAL", "0.005")
    body = (
        Slowly(
            EVENT[:19],
            EVENT[19:],
            b'data: {"choices":[],"usage":{"total_tokens":17}}\r\n\r\n',
            DONE,
        )
        if stream
        else Slowly(json.dumps(SUCCESS).encode())
    )
    queue.append(httpx.Response(200, stream=body))
    response = await api.post(CHAT, json=PAYLOAD | {"stream": stream}, headers=player)
    assert response.status_code == 200 and used(player) == 1
    if stream:
        assert json.loads(seen[0].content)["stream_options"] == {"include_usage": True}
        assert b": keepalive\n\n" in response.content
        assert (
            response.content.replace(b": keepalive\n\n", b"")
            == EVENT + b'data: {"choices":[],"usage":{"total_tokens":17}}\n\n' + DONE
        )
        assert ext.slots()[0]["used_tokens"] == 17
    else:
        assert (
            response.content.startswith(b"\n")
            and response.json()["choices"] == SUCCESS["choices"]
        )
        assert ext.slots()[0]["used_tokens"] == 14


async def test_stream_options_fallback_and_byte_estimate(api, upstream, player):
    create(target_model="")
    queue, seen = upstream
    data = EVENT.replace(b"hello", "你好".encode()) + DONE
    queue.extend(
        [
            httpx.Response(400, text="unsupported stream_options"),
            httpx.Response(200, content=data),
            httpx.Response(200, content=data),
        ]
    )
    for options in ({}, {"stream_options": {"include_usage": False}}):
        response = await api.post(
            CHAT, json=PAYLOAD | {"stream": True} | options, headers=player
        )
        assert response.content == data
    assert json.loads(seen[0].content)["model"] == MODEL
    assert "stream_options" not in json.loads(seen[1].content)
    assert json.loads(seen[2].content)["stream_options"] == {"include_usage": False}
    assert ext.slots()[0]["used_tokens"] == 12 and used(player) == 2


@pytest.mark.parametrize(
    ("stream", "body"),
    [
        (True, EVENT),
        (True, DONE),
        (True, EVENT + b'data: {"error":{"message":"failed"}}\n\n' + DONE),
        (True, EVENT + b"data: invalid\n\n" + DONE),
        (False, b"bad json"),
        (
            False,
            b'{"choices":[{"message":{"reasoning_content":"hidden","content":" "}}]}',
        ),
        (False, b'{"error":{"message":"bad response"}}'),
    ],
)
async def test_no_charge_without_clean_visible_answer(
    api, upstream, player, stream, body
):
    create()
    queue, _ = upstream
    queue.append(httpx.Response(200, content=body))
    res = await api.post(CHAT, json=PAYLOAD | {"stream": stream}, headers=player)
    assert "error" in res.text
    assert (
        used(player)
        == ext.slots()[0]["used_requests"]
        == ext.slots()[0]["used_tokens"]
        == 0
    )
    event = call_journal.events(0, time.time())[0]
    assert event["settlement_status"] == "free_fault" and event["failure_slot_id"]


@pytest.mark.parametrize("field", ["function_call", "tool_calls"])
async def test_tool_only_output_is_visible(api, upstream, player, field):
    create()
    queue, _ = upstream
    tool = {"name": "search", "arguments": "{}"}
    queue.append(
        httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {field: [tool] if field == "tool_calls" else tool}}
                ]
            },
        )
    )
    assert (await api.post(CHAT, json=PAYLOAD, headers=player)).status_code == 200
    assert used(player) == 1 and ext.slots()[0]["used_tokens"] > 0


async def test_no_retry_after_first_event_and_limit_to_two_attempts(
    api, upstream, player
):
    for i in range(3):
        create(name=f"slot{i}")
    queue, seen = upstream
    queue.extend(
        [
            httpx.Response(200, stream=Slowly(EVENT, httpx.ReadError("reset"))),
            httpx.Response(503, text="down"),
            httpx.Response(503, text="still down"),
        ]
    )
    res = await api.post(CHAT, json=PAYLOAD | {"stream": True}, headers=player)
    assert len(seen) == 1 and EVENT in res.content and "error" in res.text
    res = await api.post(CHAT, json=PAYLOAD, headers=player)
    assert len(seen) == 3 and res.status_code == 503 and used(player) == 0
    assert len(call_journal.events(0, time.time())[0]["attempts"]) == 2


async def test_disconnect_499_and_return_reservation(upstream, player):
    create(max_requests=1)
    queue, _ = upstream
    queue.append(httpx.Response(200, stream=Slowly(EVENT, DONE)))
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": CHAT,
            "headers": [(b"authorization", player["Authorization"].encode())],
            "query_string": b"",
        }
    )
    lease = enforcer.acquire_token_lease(request, MODEL)
    relay = ext.forward_chat_completion(request, PAYLOAD | {"stream": True}, lease)
    disconnect = asyncio.Event()

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body") == EVENT:
            disconnect.set()

    await relay(request.scope, receive, send)
    assert (
        used(player) == ext.slots()[0]["used_requests"] == ext.ext_inflight_count() == 0
    )
    assert diagnostics.get_pool_activity_snapshot()["items"][0]["http_status"] == 499


@pytest.mark.parametrize("limit", ["max_requests", "max_concurrency", "rpm_limit"])
async def test_inflight_reservation_and_limits(api, upstream, player, limit):
    slot = create(**{limit: 1})
    started = asyncio.Event()
    finish = asyncio.Event()

    class Blocked(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            await finish.wait()
            yield json.dumps(SUCCESS).encode()

    queue, seen = upstream
    queue.append(httpx.Response(200, stream=Blocked()))
    task = asyncio.create_task(api.post(CHAT, json=PAYLOAD, headers=player))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        snap = capacity.snapshot(runtime_state)
        assert snap["inflight_total"] == snap["ext_inflight"] == 1
        assert (await api.post(CHAT, json=PAYLOAD, headers=player)).status_code == 429
        assert len(seen) == 1
        assert (await api.delete(BASE + "/" + slot["id"])).status_code == 409
        ext.update(slot["id"], {"used_tokens": 100})
    finally:
        finish.set()
        result = await task
    assert result.status_code == 200 and ext.slots()[0]["used_tokens"] == 114
    if limit == "rpm_limit":
        assert (await api.post(CHAT, json=PAYLOAD, headers=player)).status_code == 429


async def test_public_grants_visibility_capacity_and_atomic_creation(api, upstream):
    db.upsert_verified_user(discord_id=UID, username="test", display_name="玩家")
    token = db.ensure_user_personal_token(discord_id=UID)
    headers = {"Authorization": "Bearer " + token["key"]}
    now = time.time()
    payload = CONFIG | {
        "max_requests": 50,
        "public_pool_credit": 20,
        "public_note": "祝大家玩得开心",
    }
    bad = await api.post(BASE, json=payload | {"public_pool_expires_at": now - 1})
    assert bad.status_code == 400 and not ext.slots() and not pool.list_notes()
    res = await api.post(BASE, json=payload | {"public_pool_expires_at": now + 3600})
    assert res.status_code == 200, res.text
    assert pool.list_notes()[0]["content"] == payload["public_note"]
    assert not (await api.get("/v1/models", headers=headers)).json()["data"]
    assert (await api.get("/v1/models/" + MODEL, headers=headers)).status_code == 404
    create(max_tokens=10000, used_tokens=2000, used_requests=2)
    create(enabled=False)
    snap = capacity.snapshot(runtime_state)
    rows = [r for r in snap["models"] if r["model"] == MODEL]
    assert len(rows) == 1 and rows[0]["channel"] == "ext"
    assert rows[0]["supply"]["effective_remaining"] == 58
    assert rows[0]["liabilities"]["public_pool_unspent"] == 20
    preview = capacity.preview(
        runtime_state,
        capacity.Preview(
            allowed_models=[MODEL], quota_requests=3, recipient_count=2, ttl_hours=72
        ),
    )
    assert (
        not preview["crosses_reset"]
        and preview["targets"][0]["projected_outstanding"] == 26
    )
    with pytest.raises(ValidationError):
        pool.Claim(model=MODEL, amount=2)
    for i, n in enumerate([1, 3, 3, 3]):
        pool.claim(UID, pool.Claim(model=MODEL, amount=n), now_ts=now + i)
    with pytest.raises(HTTPException) as err:
        pool.claim(UID, pool.Claim(model=MODEL, amount=1), now_ts=now + 599)
    assert err.value.status_code == 429
    pool.claim(UID, pool.Claim(model=MODEL, amount=1), now_ts=now + 600)
    assert (await api.get("/v1/models", headers=headers)).json()["data"][0][
        "id"
    ] == MODEL
    queue, _ = upstream
    queue.append(httpx.Response(200, json=SUCCESS))
    assert (await api.post(CHAT, json=PAYLOAD, headers=headers)).status_code == 200
    assert (
        call_journal.events(0, time.time())[0]["settlement_status"]
        == "charged_public_pool"
    )
    assert db.list_active_grants_for_user(UID)[0]["used_requests"] == 1
    assert ext.slots()[0]["used_requests"] == 1
    assert ext.list_models()[0]["id"] == MODEL and len(ext.list_models()) == 1


async def test_html_error_convergence_and_donor_domain_redaction(api, upstream, player):
    slot = create(base_url="https://api.chaos-mio.cc.cd/")
    queue, _ = upstream
    cf_html = (
        '<!doctype html> <!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> '
        "<head><title>Cloudflare Tunnel error | api.chaos-mio.cc.cd | Cloudflare</title></head>"
    )
    queue.append(httpx.Response(530, text=cf_html))
    res = await api.post(CHAT, json=PAYLOAD, headers=player)
    assert res.status_code == 530
    assert res.json()["error"]["message"] == "外部捐赠上游暂时不可达 (HTTP 530)"
    assert "chaos-mio" not in res.text and "<!doctype" not in res.text.lower()
    assert used(player) == 0

    queue.append(httpx.Response(502, text="<html><head><title>502 Bad Gateway</title></head></html>"))
    probe_res = await api.post(BASE + "/" + slot["id"] + "/probe")
    assert probe_res.json()["error"] == "外部捐赠上游暂时不可达 (HTTP 502)"

    leak_msg = (
        "dial tcp: Post https://api.chaos-mio.cc.cd/v1/chat/completions "
        f"(origin chaos-mio.cc.cd, key={SECRET}) failed"
    )
    queue.append(httpx.Response(502, json={"error": {"message": leak_msg}}))
    res2 = await api.post(CHAT, json=PAYLOAD, headers=player)
    assert res2.status_code == 502
    assert "chaos-mio" not in res2.text and SECRET not in res2.text
    event = call_journal.events(0, time.time(), channel="ext")[0]
    assert "chaos-mio" not in json.dumps(event, ensure_ascii=False)
    detail = diagnostics.get_failure_slot_store().detail(event["failure_slot_id"])
    assert detail and "chaos-mio" not in json.dumps(detail, ensure_ascii=False)
    assert "chaos-mio" not in (db.db_path().parent / "errors.jsonl").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (
            f"/v1beta/models/{MODEL}:countTokens",
            {"contents": [{"parts": [{"text": "test"}]}]},
        ),
        (
            f"/v1beta/models/{MODEL}:streamGenerateContent",
            {"contents": [{"parts": [{"text": "test"}]}]},
        ),
        (f"/v1/models/{MODEL}:predict", {}),
        (f"/v1beta/models/{MODEL}:predictLongRunning", {}),
        ("/v1beta/interactions", {"model": MODEL}),
        ("/v1beta/decisions", {"model": MODEL, "input": "hi", "questions": {}}),
        ("/v1beta/cachedContents", {"model": MODEL}),
    ],
)
async def test_gemini_rejects_external_before_pg(api, player, path, body):
    create()
    response = await api.post(path, json=body, headers=player)
    assert response.status_code == 400 and "外部接入模型仅支持" in response.text
    assert used(player) == 0


async def test_outbound_policy_and_probe_is_free(api, monkeypatch):
    proxy = "http://proxy.test:8080"
    monkeypatch.setattr(settings, "proxy_url", proxy)
    options = []
    original = httpx.AsyncClient

    def factory(**kwargs):
        options.append(kwargs)
        return original(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=SUCCESS))
        )

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    for mode in ("direct", "proxy"):
        slot = create(outbound_mode=mode)
        result = await api.post(BASE + "/" + slot["id"] + "/probe")
        assert result.json()["ok"] and not ext.slots()[-1]["used_requests"]
    assert [o["proxy"] for o in options] == [None, proxy] and all(
        not o["trust_env"] for o in options
    )
    monkeypatch.setattr(settings, "proxy_url", None)
    assert not (await ext.probe(slot["id"]))["ok"]
    assert len(options) == 2


async def test_round_robin_restart_and_escaped_billing_error(api, upstream, player):
    a = create()
    b = create(api_key="second-donor-key")
    queue, seen = upstream
    queue.extend([httpx.Response(200, json=SUCCESS) for _ in range(3)])
    for _ in range(3):
        await api.post(CHAT, json=PAYLOAD, headers=player)
    assert [r.headers["authorization"] for r in seen] == [
        "Bearer " + SECRET,
        "Bearer second-donor-key",
        "Bearer " + SECRET,
    ]
    assert [s["used_requests"] for s in ext.slots()] == [2, 1]
    ext.update(b["id"], {"enabled": False})
    db.reset_cache()
    with db.connect(create=False):
        pass
    assert ext.is_external_model(MODEL) and SECRET in diagnostics._known_secrets()
    assert ext.slots()[0]["used_tokens"] == 28
    body = json.dumps({"error": {"message": "余额不足 " + SECRET}})
    queue.append(httpx.Response(403, text=body))
    res = await api.post(CHAT, json=PAYLOAD, headers=player)
    assert res.status_code == 403 and SECRET not in res.text
    assert ext.slots()[0]["status"] == "tripped"
    event = call_journal.events(0, time.time())[0]
    detail = diagnostics.get_failure_slot_store().detail(event["failure_slot_id"])
    assert detail and SECRET not in json.dumps(detail)
    assert SECRET not in (db.db_path().parent / "errors.jsonl").read_text(
        encoding="utf-8"
    )
    assert event["account_id"] == a["id"] and used(player) == 3


async def test_admin_consumes_donor_budget_without_player(api, upstream):
    slot = create(model_id="deepseek-chat", target_model="")
    queue, _ = upstream
    queue.append(httpx.Response(200, json=SUCCESS))
    res = await api.post(CHAT, json=PAYLOAD | {"model": "deepseek-chat"})
    assert res.status_code == 200
    assert ext.slots()[0]["used_requests"] == 1
    assert ext.slots()[0]["used_tokens"] == 14
    preview = capacity.preview(
        runtime_state,
        capacity.Preview(
            allowed_models=["deepseek-chat"], quota_requests=1000, recipient_count=100
        ),
    )
    assert preview["targets"][0]["unlimited"] and not preview["warnings"]
    ext.update(slot["id"], {"model_id": "new-model"})
    assert ext.is_external_model("new-model") and not ext.is_external_model(
        "deepseek-chat"
    )


async def test_streaming_billing_error_with_json_content_type(api, upstream, player):
    create()
    queue, _ = upstream
    queue.append(
        httpx.Response(200, json={"error": {"code": "Arrearage", "message": SECRET}})
    )
    response = await api.post(CHAT, headers=player, json=PAYLOAD | {"stream": True})
    assert response.status_code == 502 and SECRET not in response.text
    assert ext.slots()[0]["status"] == "tripped" and used(player) == 0


def test_player_and_donor_counters_roll_back_together(player):
    slot = create()
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": CHAT,
            "headers": [(b"authorization", player["Authorization"].encode())],
            "query_string": b"",
        }
    )
    lease = enforcer.acquire_token_lease(request, MODEL)
    with db.connect() as conn, conn:
        conn.execute("""CREATE TRIGGER fail_player_charge BEFORE UPDATE ON managed_tokens
                        BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        lease.settle(success=True, external_usage=(slot["id"], 15))
    assert used(player) == 0 and ext.slots()[0]["used_requests"] == 0
    with db.connect() as conn:
        assert tuple(
            conn.execute(
                "SELECT used_requests,used_tokens FROM external_upstreams"
            ).fetchone()
        ) == (0, 0)


def test_copy_last_pool_params_matches_history_after_vue_watch():
    web = Path(__file__).resolve().parents[2] / "web"
    if not shutil.which("node") or not (web / "node_modules/vue").is_dir():
        pytest.skip("Node and Vue required for the frontend test")
    script = """
    import assert from 'node:assert/strict'
    import {readFileSync} from 'node:fs'
    import {stripTypeScriptTypes} from 'node:module'
    import {reactive, ref, watch, nextTick} from 'vue'
    import * as b from './src/utils/beijingTime.ts'
    const source = readFileSync('./src/views/IssuanceHubView.vue','utf8')
    const composable = readFileSync('./src/composables/useLotteryExpiry.ts','utf8')
    const functions = source.slice(source.indexOf('function copyLastPoolParams'), source.indexOf('function loadPoolForEdit'))
    const expirySource = composable.slice(composable.indexOf('export function')).replace('export ', '')
    const setup = new Function('ref','watch','lotteryForm','pools','editingPoolId','toast','time', stripTypeScriptTypes(
      'const {getHoursUntilBeijing16,lotteryEffectiveTime,unixToBeijingDatetimeLocal} = time\\n' +
      expirySource + '\\nconst expiry=useLotteryExpiry(lotteryForm)\\n' + functions
    ) + '\\nreturn {copyLastPoolParams,expiry}')
    const form = reactive({mode:'scheduled',drawAtLocal:'',signupStartLocal:''})
    const editing = ref('old')
    const last = {title:'原题',description:'原描述',mode:'instant',draw_at:1893456000,signup_start_at:1893448800,
      winner_count:12,win_probability:0.25,allowed_models:['ark/pro','deepseek-chat'],reward_total_requests:0,
      reward_model_quotas:{'ark/pro':4},reward_quota_day:false,reward_key_ttl_hours:5.5,reward_rpm:0,
      reward_max_concurrency:0,allowed_role_ids:['42','88']}
    const {copyLastPoolParams,expiry} = setup(ref,watch,form,{value:[last]},editing,{success(){}},b)
    copyLastPoolParams()
    await nextTick()
    assert.equal(editing.value,null)
    assert.equal(expiry.automatic.value,false)
    assert.deepEqual({...form},{title:'原题',description:'原描述',mode:'instant',drawAtLocal:'2030-01-01T08:00',
      signupStartLocal:'2030-01-01T06:00',winnerCount:12,winProbabilityText:'0.25',allowedModels:last.allowed_models,
      rewardTotalRequests:0,rewardModelQuotas:last.reward_model_quotas,rewardKeyTtlHours:5.5,
      rewardRpm:0,rewardMaxConcurrency:0,allowedRoleIdsText:'42, 88'})
    form.allowedModels.pop()
    form.rewardModelQuotas['ark/pro']=1
    assert.equal(last.allowed_models.length,2)
    assert.equal(last.reward_model_quotas['ark/pro'],4)
    Object.assign(last,{mode:'scheduled',reward_quota_day:true,allowed_models:[],signup_start_at:null,win_probability:null})
    copyLastPoolParams()
    await nextTick()
    assert.equal(expiry.automatic.value,true)
    assert.equal(form.rewardKeyTtlHours,8)
    assert.equal(form.signupStartLocal,'')
    assert.equal(form.winProbabilityText,'')
    assert.deepEqual(form.allowedModels,['*'])
    """
    subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", script],
        cwd=web,
        check=True,
    )
