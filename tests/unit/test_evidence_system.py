"""Stage A contracts for the distribution store and the two HTTP surfaces."""

import json
import re
import shutil
import subprocess
import time
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from aistudio_api.api import routes_claim as claim
from aistudio_api.api.app import app
from aistudio_api.config import settings
from aistudio_api.distribution import call_journal, ge_channel, lottery, players
from aistudio_api.distribution.evidence import (
    alignment,
    archiver,
    capture,
    network,
    portal,
    query,
    retention,
    schema,
    snapshots,
    text as ev_text,
)
from aistudio_api.distribution.store import distribution_store as db
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "web_password", "evidence-admin")
    monkeypatch.setattr(network, "ptr", lambda ip: "")
    monkeypatch.setattr(ge_channel, "sync_keys_to_ge", MagicMock())
    claim.reset_claim_rate_limits()
    yield
    assert archiver.flush()
    portal.clear_pending()
    db.reset_cache()


def test_legacy_import_and_live_counts(tmp_path):
    uid = "123456"
    folder = tmp_path / "rp_samples"
    folder.mkdir()
    sample = {
        "sample_id": "old",
        "content_hash": "legacy",
        "hit_count": 3,
        "captured_at": 1,
        "updated_at": 2,
        "request_payload": {"messages": []},
    }
    path = folder / f"{uid}.json"
    path.write_text(json.dumps([sample]), encoding="utf8")
    assert call_journal.samples(uid) == [sample]
    with db.connect() as c, c:
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        c.execute(
            "INSERT INTO user_device_records(discord_id,device_id,first_seen_at,last_seen_at) VALUES('1','ipua_bad',0,0)"
        )
    db.reset_cache()
    with db.connect() as c:
        assert not c.execute("SELECT 1 FROM user_device_records").fetchone()
        assert c.execute("SELECT count(*) FROM rp_payload").fetchone()[0] == 1
        assert path.exists()


def record(
    uid, request, messages, output="", at=None, status=200, denial=None, flags=0
):
    at = at or time.time()
    event = {
        "request_id": request,
        "started_at": at,
        "finished_at": at + 0.01,
        "requested_model": "test",
        "channel": "pg",
        "protocol": "openai",
        "stream": False,
        "http_status": status,
        "deny_reason": denial,
        "_out_text": output,
        "_out_flags": flags,
    }
    if status == 429:
        call_journal.persist(
            {**event, "caller": uid, "discord_id": uid, "base_model": "test"}
        )
    call_journal.save_sample(
        uid, event, {"messages": [{"role": role, "content": s} for role, s in messages]}
    )


def passage(n=1000, seed=0):
    # Distinct, deterministic 64-grams, including astral code points and NFKC expansions.
    return "".join(chr(0x4E00 + seed + i) for i in range(n))


PARA = passage(400) + "🌙ﬁ①" + passage(500, 600)
POST = ("system", "[Post-History Instructions]")


def test_windows_and_unicode_offsets():
    assert ev_text.skeleton("🙂ﬁ①ßＡ!") == ("fi1ssa", [1, 1, 2, 3, 3, 4])
    assert (
        ev_text.skeleton("<think>Ａ</think>" + chr(96) * 3 + "py")[0] == "thinkathinkpy"
    )
    assert (ev_text.K, ev_text.W) == (64, 192)
    assert list(ev_text.winnow("a" * 63)) == []
    assert list(ev_text.winnow("a" * 64)) == [(0, schema.digest("a" * 64))]
    assert [i for i, _ in ev_text.winnow("a" * 256)] == [191, 192]
    shared = passage(255)
    assert {k for _, k in ev_text.winnow("z" * 99 + shared)} & {
        k for _, k in ev_text.winnow(shared + "a" * 98)
    }


def test_tool_code_points_agree_with_viewer():
    row = {
        "role": "assistant",
        "content": [
            "🌕",
            {"is_thought": True, "text": "hidden"},
            "",
            [{"text": "正文"}],
        ],
        "tool_calls": [
            {
                "function": {
                    "arguments": json.dumps(
                        {"2": ["乙", None], "10": "甲", "😀": "丁", "\ue000": "丙"}
                    )
                }
            }
        ],
        "function_call": {"arguments": "plain"},
        "parts": [{"functionResponse": {"response": {"z": [1, "末"], "a": "初"}}}],
        "functionCall": {"args": {"v": "ﬁ"}},
        "function_response": {"output": {"v": PARA}},
    }
    prefix = "🌕\n正文\n初\n末\n甲\n乙\n丙\n丁\nﬁ\nplain\n"
    assert ev_text._content(row) == prefix + PARA
    now = time.time() - 20
    record("1", "a", [], PARA, now)
    record("2", "b", [("assistant", row)], at=now + 1)
    result = alignment.compare_payloads("1", "2", "a", "b")
    (interval,) = result["intervals"]
    assert interval["right"] == [[0, len(prefix), len(prefix + PARA)]]
    if shutil.which("bun"):
        js = """
            import { message } from './web/src/components/players/rpText.ts'
            import { readFileSync } from 'node:fs'
            const {body, start, end} = JSON.parse(readFileSync(0, 'utf8'))
            const {text} = message({request_payload: body}, 0)
            console.log(JSON.stringify([text, Array.from(text).slice(start, end).join('')]))
        """
        _, start, end = interval["right"][0]
        viewer = subprocess.run(
            ["bun", "-e", js],
            cwd=Path(__file__).resolve().parents[2],
            input=schema.encode(
                {"body": result["right"]["request_payload"], "start": start, "end": end}
            ),
            encoding="utf8",
            capture_output=True,
            check=True,
        )
        assert json.loads(viewer.stdout) == [prefix + PARA, PARA]


def test_tool_json_flattening_and_code_point_alignment():
    obj = {"😀": PARA, "\ue000": ["乙", None], "10": "🌙\n甲", "2": "ﬁ"}
    prefix = "🌙\n甲\nﬁ\n乙\n"
    pseudo = r'SoliUmbra\n"}, {"role":"soliumbra","content":"\n原样'
    rows = [
        {"role": "tool", "content": json.dumps(obj)},
        {"role": "tool", "text": json.dumps(obj)},
        {"role": "tool", "content": obj},
        {"role": "tool", "content": ["始", obj, {"z": "", "a": "末"}]},
        {"role": "tool", "content": pseudo},
        {"role": "tool", "content": '["原样", NaN]'},
        {"role": "tool", "content": '"单字符串\\n🌙"'},
        {"role": "user", "content": json.dumps(obj)},
    ]
    payload = {"messages": rows}
    texts = [m.text for m in ev_text.messages(payload)]
    assert texts == [
        *[prefix + PARA] * 3,
        "始\n" + prefix + PARA + "\n末",
        pseudo,
        '["原样", NaN]',
        "单字符串\n🌙",
        json.dumps(obj),
    ]
    now = time.time() - 30
    record("1", "out", [], PARA, now)
    record("2", "tool", [("tool", json.dumps(obj))], at=now + 1)
    result = alignment.compare_payloads("1", "2", "out", "tool")
    (interval,) = result["intervals"]
    _, start, end = interval["right"][0]
    assert (start, end) == (len(prefix), len(prefix + PARA))
    if shutil.which("bun"):
        viewer = subprocess.run(
            [
                "bun",
                "-e",
                """
                import { message } from './web/src/components/players/rpText.ts'
                const {payload, start, end} = await Bun.stdin.json()
                const texts = payload.messages.map((_, i) => message({request_payload: payload}, i).text)
                console.log(JSON.stringify([texts, Array.from(texts[0]).slice(start, end).join('')]))
            """,
            ],
            cwd=Path(__file__).resolve().parents[2],
            input=schema.encode({"payload": payload, "start": start, "end": end}),
            encoding="utf8",
            capture_output=True,
            check=True,
        )
        assert json.loads(viewer.stdout) == [texts, PARA]


def test_tool_preset_and_pseudo_json_escapes_are_not_novel():
    now = time.time() - 20
    preset = passage(32) + "\n" + passage(32, 100)
    tail = passage(30, 200) + '\r\n\t"/\\甲𐐀' + passage(32, 300)
    # The raw input is deliberately invalid JSON. All escaped characters,
    # including the supplementary letter, are inside the only output gram.
    wrapped = r'SoliUmbra\n"}, {"role":"soliumbra","content":"\n' + (
        passage(30, 200) + r"\r\n\t\"\/\\\u7532\uD801\uDC00" + passage(32, 300)
    )
    record("1", "valid", [("tool", schema.encode({"preset": preset}))], preset, now)
    record("1", "pseudo", [("tool", wrapped)], tail, now + 1)
    record("1", "literal", [("user", wrapped)], wrapped, now + 2)
    record("2", "receiver", [("assistant", preset), ("assistant", tail)], at=now + 3)
    assert not codes()
    with schema.read_only() as c:
        assert not c.execute("SELECT 1 FROM ev_atom WHERE kind IN (210,211)").fetchone()
        rows = c.execute("SELECT meta_json FROM rp_payload").fetchall()
        assert len(rows) == 4
        assert all(not json.loads(r[0])["_evidence"]["out_anchors"] for r in rows)


def feed(delivered, frame, stream=True, channel="pg"):
    raw = json.dumps(frame, ensure_ascii=False).encode()
    delivered.accept(
        b"data: " + raw + b"\n\n" if stream else raw,
        stream,
        {"stream": stream, "channel": channel},
    )


def test_soliumbra_tool_stream_and_many_receivers():
    now = time.time() - 100
    opening = [("user", passage(33)), ("assistant", passage(59))]
    for i in range(1, 7):
        record(str(i), f"preset{i}", opening, at=now + i)
    assert not query.summaries("")[0]
    stream = capture.Delivered()
    args = json.dumps({"reply": PARA})
    for offset in range(0, len(args), 77):
        tool = {
            "index": 0,
            "function": {
                "name": "soliumbra_reply",
                "arguments": args[offset : offset + 77],
            },
        }
        feed(stream, {"choices": [{"index": 0, "delta": {"tool_calls": [tool]}}]})
    assert stream.text == PARA
    record("1", "source", opening, stream.text, now + 10)
    wrapped = "【光影 🌖】\n" + PARA + "\n【存档】"
    for n in range(2, 22):
        record(
            str(n),
            str(n),
            [*opening, ("tool", wrapped), ("user", "继续")],
            at=now + 10 + n,
        )
    detail = query.subject_detail("1")
    assert len(detail["evidence_peers"]["strong"]) == 20
    assert len(detail["rp_slots"][0]["pins"]) == 20
    assert query.subject_detail("21")["evidence_peers"]["strong"][0]["rule_codes"] == [
        "R3"
    ]
    assert query.summaries("")[0]["1"]["strong_peer_count"] == 20
    with schema.read_only() as c:
        assert dict(
            c.execute("SELECT kind,max(owner_count) FROM ev_atom GROUP BY kind")
        ) == {210: 1, 211: 20}
    result = alignment.compare_payloads("1", "2", "source", "2")
    (row,) = result["intervals"]
    assert row["classification"] == "gateway_echo" and row["kind"] == 210
    assert row["left"] == [[-2, 0, len(PARA)]]
    assert row["right"] == [[2, wrapped.index(PARA), wrapped.index(PARA) + len(PARA)]]
    assert {"left": -2, "right": 2, "classification": "gateway_echo"} in result[
        "alignment"
    ]
    assert result["alignment"][0]["classification"] == "static_overlap"


def test_konata_toggle_is_never_an_echo():
    preset = [("user", "泉此方" * 11), ("assistant", "确认操作" * 14), ("user", "继续")]
    for uid in ("1", "2", "3", "4"):
        for i in range(5):
            history = [("system", PARA), ("user", f"旅行{uid}{i}")]
            record(uid, f"{uid}:{i}", history + (preset if i % 2 else []), "短回复")
    assert not query.summaries("")[0]
    with schema.read_only() as c:
        assert not c.execute("SELECT 1 FROM ev_posting").fetchone()
        assert not c.execute("SELECT 1 FROM rp_flow").fetchone()


def test_capture_parallel_tools_snapshots_and_truncation(monkeypatch):
    d = capture.Delivered()
    for a, b, c in [('{"a":"光', '{"b":["并', '{"c":"乙'), ('影"}', '行"]}', '号"}')]:
        feed(
            d,
            {
                "choices": [
                    {
                        "index": 1,
                        "delta": {
                            "tool_calls": [{"index": 0, "function": {"arguments": c}}]
                        },
                    },
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": 1, "function": {"arguments": b}},
                                {"index": 0, "function": {"arguments": a}},
                            ]
                        },
                    },
                ]
            },
        )
    assert d.text == "光影\n并行\n乙号"
    full = capture.Delivered()
    feed(
        full,
        {
            "choices": [
                {
                    "message": {
                        "content": [
                            {"text": "公开"},
                            {"thought": True, "text": "隐藏"},
                        ],
                        "function_call": {"name": "old", "arguments": '{"x":"原文"}'},
                    }
                }
            ]
        },
        stream=False,
    )
    assert full.text == "公开\n原文"
    native = capture.Delivered()
    for _ in range(2):
        feed(
            native,
            {
                "candidates": [
                    {
                        "index": 0,
                        "content": {
                            "parts": [
                                {"text": "a"},
                                {"isThought": True, "text": "x"},
                                {
                                    "functionCall": {
                                        "args": {"text": ["甲", "乙"]},
                                        "id": "secret",
                                    }
                                },
                                {"function_call": {"arguments": {"result": "丙"}}},
                            ]
                        },
                    },
                    {"index": 1, "content": {"parts": [{"text": "b"}]}},
                ]
            },
        )
    assert native.text == "aa\n甲\n乙\n丙\nbb"
    ge = capture.Delivered()
    for part in ["可见[upstream", " error]错误"]:
        feed(ge, {"choices": [{"delta": {"content": part}}]}, channel="ge")
    assert ge.flags == 2 and ge.text == "可见"
    monkeypatch.setattr(capture, "LIMIT", 30)
    clipped = capture.Delivered()
    feed(
        clipped,
        {
            "choices": [
                {
                    "message": {
                        "function_call": {
                            "arguments": '{"key":"a\\nb","more":"' + "z" * 50 + '"}',
                        }
                    }
                }
            ]
        },
        stream=False,
    )
    assert clipped.flags == 1 and clipped.text.startswith("a\nb\nzzz")


API = "/api/distribution/evidence"
ADMIN = {"Authorization": "Bearer evidence-admin"}
PAIR = {"left_player_id": "1", "right_player_id": "2"}
HOME = {
    "gateway_ip": "223.5.5.5",
    "cn_direct_ip": "223.5.5.5",
    "country": "CN",
    "isp": "中国电信",
}


def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    )


def login(c, uid):
    db.upsert_verified_user(discord_id=uid, username=uid, display_name=uid)
    c.cookies.set("claim_session", claim.sign_claim_cookie("claim_session", uid))


def codes():
    return {r["rule_code"] for r in query.compare("1", "2")["summary"]["rules"]}


def latest(uid):
    return query.subject_detail(uid)["environment_snapshots"][0]["fields"]


async def test_shared_api_exit_is_not_a_device(monkeypatch):
    monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=[]))
    async with client() as c:
        for uid in ("1", "2"):
            db.upsert_verified_user(discord_id=uid, username=uid, display_name=uid)
            key = db.ensure_user_personal_token(discord_id=uid)["key"]
            result = await c.get(
                "/v1/models",
                headers={
                    "Authorization": "Bearer " + key,
                    "CF-Connecting-IP": "8.8.8.8",
                    "CF-IPCountry": "US",
                    "User-Agent": "node",
                },
            )
            assert result.status_code == 200
    peers = query.subject_detail("1")["evidence_peers"]
    assert not peers["strong"] and not peers["suspected"]
    assert peers["public_overlap"][0]["shared_gateways"] == ["8.8.8.8"]
    with schema.read_only() as conn:
        assert not conn.execute(
            "SELECT 1 FROM user_device_records WHERE device_id GLOB 'ipua_*'"
        ).fetchone()


def test_shared_card_examples_worldbook_and_self_generated_status():
    now = time.time() - 100
    intro = [("system", "冷门新卡"), ("assistant", "长长的开场白" * 30)]
    status = (
        "状态栏当前所在区域东区中央站站台人物正在等待末班列车好感度不变心情平静天气小雨"
        * 2
    )
    for uid in ("1", "2"):
        start = [*intro, ("user", "打开城门" + uid)]
        record(uid, uid + "a", start, "开门" + uid, now)
        second = [
            *start,
            ("assistant", "开门" + uid),
            ("system", "世界书城门事件" * 30),
            ("user", "<START>\n示例对话" * 15),
            ("assistant", "相同示例对白" * 20),
            ("user", "查看状态栏"),
        ]
        record(uid, uid + "b", second, status, now + int(uid))
        record(
            uid,
            uid + "c",
            [*second, ("assistant", status), ("user", "探索路线" + uid)],
            at=now + 10,
        )
    assert "R3" not in codes()
    with schema.read_only() as conn:
        assert (
            conn.execute(
                """SELECT count(*) FROM ev_posting JOIN ev_atom USING(atom_id)
          WHERE kind=? AND owner_count=2 AND out_first_at IS NOT NULL""",
                (ev_text.OUTPUT_ANCHOR,),
            ).fetchone()[0]
            == 2
        )


def desktop():
    return {
        "platform": "Windows",
        "user_agent": "Chrome",
        "gpu_renderer": "GPU",
        "width": 1920,
        "height": 1080,
        "dpr": 1,
        "refresh_rate": 60,
        "hardware_concurrency": 8,
        "device_memory": 8,
        "webgl": "w",
        "canvas": "c",
        "canvas_repeat": "c",
        "audio": "a",
        "audio_repeat": "a",
        "avail_width": 1920,
        "avail_height": 1040,
        "avail_left": 0,
        "avail_top": 0,
        "color_depth": 24,
        "pixel_depth": 24,
        "pointer": "fine",
        "hover": True,
        "touch_points": 0,
        "mobile": False,
        "bitness": "64",
        "architecture": "x86",
        "color_gamut": "srgb",
        "color_scheme": "light",
        "reduced_motion": False,
        "locale": "zh-CN",
        "time_zone": "Asia/Shanghai",
        "calendar": "gregory",
        "numbering_system": "latn",
        "sample_rate": 48000,
        "channels": 2,
        "max_texture": 16384,
        "languages": ["zh-CN"],
        "canvas_noise": False,
        "audio_noise": False,
        "vendor": "Google",
        "fonts": ["Arial", "SimSun", "Calibri"],
        "extensions": [],
        "wow64": False,
    }


PERSONAL = {
    "fonts": ["Source Han Mono", "JetBrains Mono", "Fira Code"],
    "extensions": ["custom-tool", "common-tool", "rare-tool"],
}


@pytest.mark.parametrize(
    ("env", "gap", "expected"),
    [
        (desktop(), 0, set()),
        (
            {
                **desktop(),
                **PERSONAL,
                "platform": "iPhone",
                "user_agent": "iPhone AppleWebKit",
                "mobile": True,
            },
            0,
            set(),
        ),
        (HOME, 86400, set()),
        (HOME, 30, {"M1"}),
        (
            {
                "gateway_ip": "120.214.135.15",
                "cn_direct_ip": "120.214.135.15",
                "country": "CN",
                "isp": "移动",
            },
            30,
            set(),
        ),
        (
            {
                "cn_direct_ip": "120.214.135.15",
                "isp": "移动",
                "ipv6": "2409:8a1e:6620:1080::1234",
            },
            30,
            {"M1"},
        ),
        ({**desktop(), **PERSONAL}, 0, {"M2"}),
        ({**desktop(), **PERSONAL, **HOME}, 30, {"M1", "M2", "R2"}),
        ({"etag_did": "etag_" + "a" * 32}, 0, {"M3"}),
    ],
)
def test_environment_rules(env, gap, expected):
    now = time.time()
    assert snapshots.submit("1", env, at=now - gap)
    assert snapshots.submit("2", env, at=now)
    assert codes() == expected
    if "cn_direct_ip" in env:
        profiles = query.subject_detail("1")["network_profiles"]
        assert profiles and all(not p["known_proxy"] for p in profiles)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("personal_quota", set()),
        ("group_quota", set()),
        ("upstream", set()),
        (None, set()),
    ],
)
def test_handoff_after_429(reason, expected):
    t = time.time() - 600
    tail = [("user", "给林汐拼好那张写着七月三日的旧车票")]
    record("1", "denied", tail, at=t, status=429, denial=reason)
    record("2", "relay", tail, at=t + 280)
    assert codes() == expected


def echo_pair():
    now = time.time() - 300
    record("1", "source", [("user", "推开窗子")], PARA, now)
    record("2", "resume", [("tool", PARA), ("user", "给我杯水")], at=now + 5)


async def test_pin_release_and_rolled_output_alignment():
    now = time.time() - 300
    record("1", "old", [("user", "时钟指向几点")], PARA, now)
    for n in range(15):
        record("1", f"new-{n}", [("user", f"新故事第{n}章")], at=now + n + 1)
    record(
        "2",
        "echo",
        [("user", "车站呢"), ("tool", PARA), ("user", "还有人吗")],
        at=now + 20,
    )
    async with client() as c:
        c.headers.update(ADMIN)
        result = (await c.get(API + "/subjects/1")).json()
        slots = result["rp_slots"]
        assert len(slots) == 11
        assert slots[-1]["has_output"] and not slots[-1]["has_body"]
        pin = slots[-1]["pins"][0]["pin_id"]
        selected = {**PAIR, "left_request_id": "old", "right_request_id": "echo"}
        one = (await c.post(API + "/compare/payloads", json=selected)).json()
        assert (
            one["left"]["request_payload"] is None and one["left"]["out_text"] == PARA
        )
        assert {"left": -2, "right": 1, "classification": "gateway_echo"} in one[
            "alignment"
        ]
        reverse = alignment.compare_payloads("2", "1", "echo", "old")
        assert {"left": 1, "right": -2, "classification": "gateway_echo"} in reverse[
            "alignment"
        ]
        release = API + f"/pins/{pin}/release"
        assert (await c.post(release)).json()["pin_id"] == pin
        assert (await c.post(release)).status_code == 404
        assert not query.subject_detail("1")["rp_slots"][-1]["pins"]


async def test_probe_contract_and_binding(monkeypatch):
    headers = {
        "CF-Connecting-IP": "8.8.8.8",
        "CF-IPCountry": "US",
        "User-Agent": "test-ua",
        "sec-ch-ua-arch": '"x86"',
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-model": '"device"',
        "sec-ch-ua-wow64": "?1",
        "sec-ch-ua-platform-version": '"14"',
        "sec-ch-ua-form-factors": '"Desktop", "Tablet"',
        "sec-ch-ua-full-version-list": '"Browser";v="123"',
    }
    data = {
        "cookie_did": "lie",
        "etag_did": "lie",
        "storage_did": "forged",
        "gateway_ip": "1.1.1.1",
        "country": "CN",
        "user_agent": "lie",
        "api_device": "lie",
        "request_text": "lie",
        "output_text": "lie",
        "architecture": "arm",
        "cn_direct_ip": "223.5.5.5",
        "province": "江苏",
        "city": "南京",
        "isp": "电信",
        "asn": "AS4134",
        "ipv6": "2606:4700:0000:0000:0000:00ff:fe00:0001",
        "webrtc_ipv4": "1.0.0.1",
        "webrtc_ipv6": "2606:4700::2",
        "host_type": "mdns",
        "dns_ip": "9.9.9.9",
        "trace_local": "8.8.4.4",
        "trace_chatgpt": "1.1.1.1",
        "trace_claude": "1.0.0.1",
        "trace_cloudflare": "8.8.8.8",
        "connection_type": "wifi",
        "effective_type": "4g",
        "downlink": 5.5,
        "rtt": 25,
        "save_data": False,
    }
    async with client() as c:
        c.headers.update(headers)
        with monkeypatch.context() as guard:
            guard.setattr(
                db,
                "connect",
                MagicMock(side_effect=AssertionError("anonymous db open")),
            )
            page = await c.get("/claim")
            assert (
                page.status_code == 200
                and len(page.headers.get_list("set-cookie")) == 2
            )
            assert "Sec-CH-UA-Form-Factors" in page.headers["accept-ch"]
            assert len(re.findall(r'src="/claim/probe\.js\?v=\d+"', page.text)) == 1
            assert (await c.get("/claim/probe.js")).status_code == 200
            first = await c.get("/claim/etag")
            etag = first.headers["etag"]
            cached = await c.get("/claim/etag", headers={"If-None-Match": "W/" + etag})
            assert (first.status_code, cached.status_code) == (200, 304)
            assert (
                cached.headers["etag"] == etag and "x-claim-sync" not in first.headers
            )
            posted = await c.post("/claim/probe", json=data)
            assert (
                await c.get("/claim/etag", headers={"If-None-Match": etag})
            ).status_code == 304
            assert posted.status_code == 204 and "etag" not in posted.headers
            assert not first.content and not cached.content and not posted.content
            assert not db.exists_on_disk()
        ticket = posted.headers["x-claim-sync"]
        storage = claim.read_claim_cookie("storage_did", ticket, claim._DEVICE_TTL)
        assert storage and storage.startswith("storage_")
        assert claim.read_claim_cookie("etag_did", ticket, claim._DEVICE_TTL) is None
        login(c, "1")
        status = await c.get("/claim/status", headers={"User-Agent": "verified-ua"})
        assert status.json()["verified"]
        assert set(status.json()) == {
            "oauth_configured",
            "authenticated",
            "verified",
            "needs_reverify",
            "server_now",
            "user",
            "base_url",
            "active_keys",
            "primary_key",
            "key_disabled",
            "pools",
            "public_pool",
        }
        assert set(status.json()["public_pool"]) == {
            "enabled",
            "models",
            "donatable",
            "claim_quota",
            "notes",
        }
        assert all(
            s not in status.text for s in ("verified-ua", "8.8.8.8", storage, "did_")
        )
        fields = latest("1")
        assert "lie" not in fields.values() and fields["cookie_did"].startswith("did_")
        assert (
            fields["user_agent"] == "verified-ua"
            and fields["country"] == "US"
            and fields["gateway_ip"] == "8.8.8.8"
        )
        assert fields["storage_did"] == storage
        assert fields["etag_did"] == claim.read_claim_cookie(
            "etag_did", etag.strip('"'), claim._DEVICE_TTL
        )
        assert (
            fields["architecture"] == "arm"
            and fields["bitness"] == "64"
            and fields["model"] == "device"
        )
        assert fields["wow64"] and fields["platform_version"] == "14"
        assert fields["form_factors"] == ["Desktop", "Tablet"] and fields[
            "full_version_list"
        ] == ['"Browser";v="123"']
        assert fields["ipv6"] == "2606:4700::ff:fe00:1" and fields["ipv6_eui64"] is True
        assert fields["ipv6_prefix"] == "2606:4700::/64"
        for key in set(schema.GROUPS["network"]) - {
            "gateway_ip",
            "country",
            "ipv6",
            "ipv6_eui64",
            "ipv6_prefix",
        }:
            assert fields[key] == data[key]
        await c.get("/claim/status")
        assert [
            row["hits"] for row in query.subject_detail("1")["environment_snapshots"]
        ] == [1]
        c.cookies.clear()
        login(c, "2")
        result = await c.post(
            "/claim/probe",
            json={
                "storage_did": ticket,
                "dns_ip": "bogus",
                "cn_direct_ip": "2606:4700::123",
                "ipv6": "1.1.1.1",
                "trace_local": "1.1.1.1%zone",
                "webrtc_ipv4": [],
            },
        )
        assert result.status_code == 204 and "x-claim-sync" not in result.headers
        assert latest("2")["storage_did"] == storage
        assert not {
            "dns_ip",
            "cn_direct_ip",
            "ipv6",
            "trace_local",
            "webrtc_ipv4",
        }.intersection(latest("2"))
        assert codes() == {"R1"}
        assert query.compare("1", "2")["summary"]["rules"][0]["field"] == "storage_did"
        other = await c.post("/claim/probe", json={"storage_did": etag.strip('"')})
        assert (
            other.headers["x-claim-sync"] != ticket
            and latest("2")["storage_did"] != storage
        )
        c.cookies.clear()
        login(c, "3")
        cached = await c.get("/claim/etag", headers={"If-None-Match": etag})
        assert cached.status_code == 304 and not cached.content
        assert not query.subject_detail("3")["environment_snapshots"]
        matches = query.compare("1", "3")["summary"]["rules"]
        assert [(hit["rule_code"], hit["field"]) for hit in matches] == [
            ("M3", "etag_did")
        ]


async def test_bad_probes_and_auth_boundaries():
    async with client() as c:
        invalid: list[dict] = [
            {"json": {"platform": "x"}, "headers": {"Sec-Fetch-Site": "cross-site"}},
            {"json": ["x"]},
            {"json": {"platform": "x" * 65536}},
            {"content": "{}"},
            {"content": "{", "headers": {"content-type": "application/json"}},
        ]
        for kw in invalid:
            result = await c.post("/claim/probe", **kw)
            assert (
                result.status_code == 204
                and not result.content
                and "x-claim-sync" not in result.headers
            )
        assert (await c.get(API + "/subjects/1")).status_code == 401
        for suffix in ("/compare", "/compare/payloads", "/reviews", "/pins/1/release"):
            assert (await c.post(API + suffix, json=PAIR)).status_code == 401
        assert not db.exists_on_disk()


async def test_pending_binds_on_action_without_preauth():
    async with client() as c:
        await c.post("/claim/probe", json={"city": "unbound"})
        await c.post(
            "/claim/probe",
            json={"locale": "zh-CN", "ipv6_prefix": "2606:4700:0:0::123/64"},
        )
        assert "kasu_claim_preauth" not in c.cookies and not db.exists_on_disk()
        login(c, "1")
        assert (await c.post("/claim/pools/missing/join")).status_code == 404
        assert "city" not in latest("1")
        assert latest("1")["locale"] == "zh-CN"
        assert latest("1")["ipv6_prefix"] == "2606:4700::/64"


async def test_pending_binds_on_callback(monkeypatch):
    for key, value in {
        "discord_client_id": "test",
        "discord_client_secret": "test",
        "discord_redirect_uri": "https://test/claim/callback",
        "discord_guild_id": "guild",
        "discord_verified_role_id": "verified",
    }.items():
        monkeypatch.setattr(settings, key, value)
    async with client() as c:
        await c.get("/claim")
        await c.get("/claim/etag")
        await c.post("/claim/probe", json={"platform": "client"})
        redirect = await c.get("/claim/login")
        state = redirect.cookies["claim_state"].split(".")[0]

        def discord(req):
            if req.method == "POST":
                return httpx.Response(200, json={"access_token": "test"})
            return httpx.Response(
                200,
                json={"user": {"id": "1", "username": "one"}, "roles": ["verified"]},
            )

        mock = httpx.AsyncClient(transport=httpx.MockTransport(discord))
        monkeypatch.setattr(claim.httpx, "AsyncClient", lambda **kw: mock)
        result = await c.get("/claim/callback", params={"code": "test", "state": state})
        assert result.status_code == 302
        fields = latest("1")
        assert fields["platform"] == "client" and fields["etag_did"].startswith("etag_")


async def test_reviewed_players_can_claim_join_draw_redeem_and_call(monkeypatch):
    monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=[]))
    echo_pair()
    for uid in ("1", "2"):
        snapshots.submit(
            uid, {**HOME, **desktop(), **PERSONAL, "cookie_did": "did_" + "1" * 24}
        )
    assert {"R1", "R2", "R3"} <= codes()
    async with client() as c:
        verdict = await c.post(
            API + "/reviews",
            headers=ADMIN,
            json={**PAIR, "verdict": "confirmed", "note": "fixture"},
        )
        assert verdict.status_code == 200
        result = await c.post(API + "/compare", headers=ADMIN, json=PAIR)
        assert result.json()["review"]["verdict"] == "confirmed"
        pid = lottery.create_pool(
            {
                "title": "审核后报名",
                "draw_at": time.time() + 600,
                "winner_count": 3,
                "reward_total_requests": 1,
            }
        )["id"]
        campaign = await c.post(
            "/api/distribution/redeem-codes",
            headers=ADMIN,
            json={
                "title": "领奖",
                "allowed_models": ["gemini-4-carbon"],
                "quota_requests": 5,
                "max_claims": 2,
            },
        )
        assert campaign.status_code == 200, campaign.text
        for uid in ("1", "2", "3"):
            c.cookies.clear()
            login(c, uid)
            status = await c.get("/claim/status")
            key = status.json()["primary_key"]
            assert key
            join = await c.post(f"/claim/pools/{pid}/join")
            assert join.status_code == 200 and "pool_evidence_peers" not in join.text
            if uid != "3":
                redeemed = await c.post(
                    "/claim/redeem", json={"code": campaign.json()["code"]}
                )
                assert redeemed.status_code == 200 and "evidence" not in redeemed.text
                models = await c.get(
                    "/v1/models", headers={"Authorization": "Bearer " + key}
                )
                assert models.status_code == 200
        with monkeypatch.context() as guard:
            lookup = MagicMock(side_effect=RuntimeError("archive down"))
            guard.setattr(query, "pool_peers", lookup)
            lottery.draw_pool_now(pid)
            lookup.assert_not_called()
            failed = lottery.get_pool_detail(pid)
            assert failed and all(
                not row["pool_evidence_peers"] for row in failed["entries"]
            )
        detail = lottery.get_pool_detail(pid)
        assert detail
        peers = {e["discord_id"]: e["pool_evidence_peers"] for e in detail["entries"]}
        assert all(e["status"] == "won" for e in detail["entries"]) and len(peers) == 3
        assert peers["3"] == []
        for uid, other in (("1", "2"), ("2", "1")):
            assert [row["player_id"] for row in peers[uid]] == [other]
            assert {"R1", "R2", "R3"} <= set(peers[uid][0]["rule_codes"])
        assert "pool_evidence_peers" not in (await c.get("/claim/status")).text


def test_tail_limits_and_nonoverlap_on_both_sides():
    now = time.time() - 100
    # Every successive window chooses another rightmost minimum.
    record("1", "long", [], "甲" * 600, now)
    record("1", "recent", [], passage(64), now + 1)
    record(
        "2", "read", [("tool", "甲" * 64)] + [("user", passage(64))] * 2048, at=now + 2
    )
    assert codes() == {"M3"}
    with schema.read_only() as c:
        rows = {
            req: json.loads(raw)["_evidence"]
            for req, raw in c.execute("SELECT request_id,meta_json FROM rp_payload")
        }
        anchors = rows["long"]["out_anchors"]
        assert len(anchors) == 128 and anchors[-1][1:] == [536, 600]
        assert rows["read"]["in_hits"] == [
            [schema.digest(passage(64)).hex(), 2048, 0, 64]
        ]
    record("2", "repeat", [("assistant", "甲" * 600)], at=now + 3)
    assert codes() == {"M3"}
    assert alignment.compare_payloads("1", "2", "long", "repeat")["intervals"][0][
        "right"
    ] == [[0, 0, 600]]


def test_full_input_exclusion_and_message_boundaries():
    now = time.time() - 10
    x, y, pivot = passage(350), passage(350, 900), passage(85, 600)
    reordered = x + pivot + y
    # All grams, including the join, occur in one of these messages.
    template = [("system", pivot + y), ("developer", x + pivot)]
    record("1", "copy", template, reordered, now)
    record("1", "fragment", template, x[37:101], now + 1)
    record("2", "repeat", [("assistant", reordered), ("tool", x[37:101])], at=now + 2)
    assert not codes()
    with schema.read_only() as c:
        assert not c.execute("SELECT 1 FROM ev_atom WHERE kind IN (210,211)").fetchone()
    record("1", "split", [("user", x[:32]), ("tool", x[32:64])], x[:64], now + 3)
    record("2", "reuse", [("system", x[:64])], at=now + 4)
    assert codes() == {"M3"}


def test_expanded_cache_deducted_but_never_archived(monkeypatch):
    from aistudio_api.api import routes_gemini

    now = time.time() - 10
    event = {
        "request_id": "cached",
        "discord_id": "1",
        "started_at": now,
        "finished_at": now + 1,
        "http_status": 200,
        "requested_model": "gemini",
        "protocol": "gemini",
        "channel": "pg",
        "stream": True,
        "_out_text": PARA,
    }
    original = {
        "cachedContent": "cachedContents/abc",
        "contents": [{"parts": [{"text": "继续"}]}],
    }
    obj = MagicMock()
    obj.model_dump.return_value = {
        "system_instruction": {"parts": [{"text": PARA}]},
        "contents": original["contents"],
    }
    monkeypatch.setattr(
        routes_gemini.cached_content_store,
        "expand_into_request",
        lambda req: (obj, 123),
    )
    token = call_journal._current.set(event)
    try:
        routes_gemini._expand_cached_request(
            MagicMock(cachedContent="cachedContents/abc")
        )
    finally:
        call_journal._current.reset(token)
    call_journal.save_sample("1", event, original)
    assert call_journal.samples("1")[0]["request_payload"] == original
    with schema.read_only() as c:
        raw = c.execute("SELECT meta_json FROM rp_payload").fetchone()[0]
        assert PARA not in raw and not json.loads(raw)["_evidence"]["out_anchors"]


def test_post_history_echo_and_repeated_alignment():
    now = time.time() - 60
    user = ("user", "把车票还给我")
    record("1", "source", [user, POST], PARA, now)
    record(
        "2",
        "echo",
        [user, ("assistant", PARA), ("user", PARA), ("assistant", PARA), POST],
        at=now + 2,
    )
    assert codes() == {"R3"}
    result = alignment.compare_payloads("1", "2", "source", "echo")
    matches = [r for r in result["intervals"] if r["classification"] == "gateway_echo"]
    assert {v[0] for r in matches for v in r["right"]} == {1, 2, 3}
    assert all(v[0] == -2 for r in matches for v in r["left"])


@pytest.mark.parametrize(
    "status,denied,delta,flags",
    [(500, None, 5, 0), (200, "blocked", 5, 0), (200, None, -5, 0), (200, None, 5, 2)],
)
def test_failed_and_out_of_order_outputs(status, denied, delta, flags):
    now = time.time() - 60
    record("1", "a", [], PARA, now, status, denied, flags)
    record("2", "b", [("assistant", PARA)], at=now + delta)
    assert not codes()
    with schema.read_only() as c:
        assert not c.execute("SELECT 1 FROM ev_atom WHERE kind=211").fetchone()


def test_two_echoes_must_use_same_reply():
    now = time.time() - 60
    one, two = passage(64), passage(64, 100)
    record("1", "one", [("user", "东")], one, now)
    record("1", "two", [("user", "西")], two, now + 1)
    record("2", "both", [("assistant", one), ("user", two)], at=now + 2)
    assert codes() == {"M3"}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"ipv6": "2606:4700::1234"}, set()),
        ({"ipv6": "2409:8a1e:6620:1080::1234"}, {"M1"}),
        (
            {
                "ipv6": "2409:8a1e:6620:1080::1234",
                "trace_chatgpt": "2409:8a1e:6620:1080::55",
            },
            set(),
        ),
        (
            {
                "ipv6": "2409:8a1e:6620:1080::1234",
                "gateway_ip": "2409:8a1e:6620:1080::55",
                "country": "US",
            },
            set(),
        ),
        ({**HOME, "user_agent": "Mozilla iPhone Safari"}, set()),
        ({**HOME, "country": "HK"}, set()),
        ({**HOME, "asn": "AS13335 cloud"}, {"M1"}),
        (
            {
                **desktop(),
                "fonts": [
                    "DengXian",
                    "Microsoft JhengHei",
                    "SF Pro Text",
                    "Heiti SC",
                    "Songti SC",
                ],
                "avail_height": 950,
                "avail_top": 38,
                "extensions": PERSONAL["extensions"],
            },
            set(),
        ),
    ],
)
def test_endpoint_and_desktop_false_positives(fields, expected):
    for uid in ("1", "2"):
        assert snapshots.submit(uid, fields)
    assert codes() == expected


@pytest.mark.parametrize("verified", [True, False])
def test_static_card_does_not_upgrade_unverified_home(verified):
    for uid in ("1", "2"):
        fields = HOME.copy()
        if uid == "2" and not verified:
            fields.pop("gateway_ip")
        snapshots.submit(uid, fields)
        record(uid, uid, [("assistant", "踏上旅程"), ("user", "迎向晨曦")])
    assert codes() == ({"M1"} if verified else set())


def test_failed_relay_and_internal_journal_privacy():
    now = time.time() - 60
    for i in ("1", "2"):
        record(
            i,
            i,
            [("user", "给林汐拼好那张七月的旧车票")],
            "private",
            now + int(i),
            429,
            "personal_quota",
        )
    assert not codes()
    with schema.read_only() as c:
        rows = c.execute("SELECT event_json FROM call_events").fetchall()
        assert len(rows) == 2
        assert all(not any(k.startswith("_") for k in json.loads(r[0])) for r in rows)


@pytest.mark.parametrize("kind", ["cookie_did", "storage_did"])
def test_five_signed_owners_and_old_device(kind):
    now = time.time()
    for i in range(5):
        snapshots.submit(str(i), {kind: "same"}, at=now)
    for i in range(5):
        peers = query.subject_detail(str(i))["evidence_peers"]["strong"]
        assert len(peers) == 4
        assert all(r["rule_codes"] == ["R1"] and r["rules"][0]["k"] == 5 for r in peers)
    snapshots.submit("old", {kind: "same"}, at=now - 31 * schema.DAY)
    hit = query.compare("old", "1")["summary"]["rules"]
    assert (
        len(hit) == 1
        and hit[0]["rule_code"] == "M3"
        and hit[0]["note"] == "跨月无交叉·疑似旧机流转"
    )


def test_pin_protects_both_outputs_after_155_and_age_limit():
    now = time.time() - 600
    user = ("user", "那张车票呢")
    record("1", "origin", [user, POST], PARA, now)
    record("2", "receiver", [user, ("assistant", PARA), POST], "保存这段回复", now + 1)
    assert codes() == {"R3"}
    for i in range(155):
        record("1", f"later{i}", [("user", f"其他故事{i}")], "普通回复", now + 2 + i)
    assert archiver.flush(10)
    with db.connect() as c, c:
        c.execute("BEGIN IMMEDIATE")
        assert (
            c.execute(
                "SELECT count(*) FROM rp_payload WHERE out_z IS NOT NULL"
            ).fetchone()[0]
            == 152
        )
        c.execute(
            "UPDATE rp_payload SET created_at=created_at-? WHERE request_id IN ('origin','receiver')",
            (31 * schema.DAY,),
        )
        for sid, uid in c.execute("SELECT subject_id,account_uid FROM ev_subject"):
            retention.trim(c, sid, time.time())
            slot = next(r for r in query.slots(c, sid) if r["pins"])
            assert slot["pins"][0]["peer_player_id"] != uid
            assert slot["has_body"] and slot["has_output"]
        for body, out in c.execute(
            "SELECT body_z,out_z FROM rp_payload WHERE request_id IN ('origin','receiver')"
        ):
            assert (
                json.loads(zlib.decompress(body))["messages"][-1]["content"] == POST[1]
            )
            assert zlib.decompress(out).decode() in (PARA, "保存这段回复")
    result = alignment.compare_payloads("1", "2", "origin", "receiver")
    assert (
        result["left"]["out_text"] == PARA
        and result["right"]["out_text"] == "保存这段回复"
    )


async def test_late_etag_history_and_probe_limits():
    async with client() as c:
        login(c, "1")
        assert (
            await c.post(
                "/claim/probe",
                json={**desktop(), "voices": ["a"] * 140, "model": "x" * 33000},
            )
        ).status_code == 204
        await c.get("/claim/etag")
        for _ in range(6):
            await c.get("/claim/etag")
        detail = query.subject_detail("1")
        assert len(detail["environment_snapshots"]) == 1
        assert len(latest("1")["voices"]) == 128
        with db.connect() as conn, conn:
            schema.basic(conn, "1", "", "api_abc", time.time())
            assert (
                conn.execute(
                    "SELECT sum(hits) FROM ev_posting JOIN ev_atom USING(atom_id) WHERE kind=?",
                    (schema.KINDS["etag_did"],),
                ).fetchone()[0]
                == 5
            )
        snapshots.submit("2", desktop())
        rows = {
            r["field"]: r["left"]
            for g in query.compare("1", "2")["groups"]
            for r in g["fields"]
        }
        assert rows["etag_did"]["source"] == rows["api_device"]["source"] == "history"
        assert rows["platform"]["value"] == "Windows"


def test_gateway_candidates_noise_search_and_flush(monkeypatch):
    for i in range(7):
        for rtt in (1, 2):
            snapshots.submit(
                str(i),
                {
                    "gateway_ip": "8.8.8.8",
                    "rtt": rtt,
                    "platform": "Win32",
                    "languages": ["zh-CN"],
                },
            )
    assert archiver.flush()
    with schema.read_only() as c:
        index = query.Index(c)
        assert not index.pairs and not any(p.snapshots for p in index.players.values())
    detail = query.subject_detail("1")
    assert len(detail["environment_snapshots"]) == 1 and latest("1")["rtt"] == 2
    assert len(detail["evidence_peers"]["public_overlap"]) == 6
    with monkeypatch.context() as guard:
        guard.setattr(archiver, "flush", lambda timeout: False)
        assert query.summaries("")[0]["1"]["shared_gateway_peer_count"] == 6
        assert not query.summaries("platform")[1]
        assert len(query.summaries("zh-cn")[1]) == 7
        assert query.compare("1", "2")["summary"]["rules"] == []


def test_capture_big_sse_and_split_array(monkeypatch):
    monkeypatch.setattr(capture, "MAX_FRAME", 128)
    event = {"channel": "pg", "stream": True}
    item = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": "有效"}]}}]}
    ).encode()
    stream = capture.Delivered()
    stream.accept(b"data: " + b"x" * 200, True, event)
    stream.accept(b"xx\ndata: " + item + b"\n", False, event)
    assert stream.text == "有效"
    array = capture.Delivered()
    for ch in b"[\n" + item + b",\n" + item + b"]":
        array.accept(bytes([ch]), True, event)
    assert array.text == "有效有效"


def test_ring_preserves_previous_evening_and_limits_bursts():
    now = time.time() - 2 * schema.DAY
    for uid, times in (("1", [0, 40000, 100000]), ("2", [15000, 40060, 140000])):
        for offset in times:
            snapshots.submit(uid, HOME, at=now + offset)
    assert codes() == {"M1"}
    with db.connect() as c, c:
        sid = schema.subject(c, "x", now)
        for i in range(80):
            schema.observe(c, sid, 0, '"x"', now + 300 * i)
        for j in range(1, 100):
            schema.observe(c, sid, 0, '"x"', now + 300 * 79 + j)
        stamps = schema.times(
            c.execute(
                "SELECT hour_ring FROM ev_posting WHERE subject_id=?", (sid,)
            ).fetchone()[0]
        )
        assert len(stamps) == 64 and stamps[0] == now + 16 * 300
        assert stamps[-1] == now + 79 * 300 + 99


@pytest.mark.parametrize("gap,expected", [(7200, {"M1"}), (7201, set())])
def test_verified_fixed_window(gap, expected):
    now = time.time()
    snapshots.submit("1", HOME, at=now - gap)
    snapshots.submit("2", HOME, at=now)
    assert codes() == expected


def test_seven_day_intersection_and_older_signed_observations():
    now = time.time()
    for uid in ("1", "2"):
        snapshots.submit(uid, HOME, at=now - 8 * schema.DAY)
        snapshots.submit(uid, {"etag_did": "same"}, at=now)
    assert codes() == {"M1", "M3"}
    snapshots.submit("1", HOME, at=now - 7 * schema.DAY)
    snapshots.submit("2", HOME, at=now - 7 * schema.DAY)
    assert codes() == {"M1", "M3", "R2"}
    assert network.classify({}, "2a09:bac4:1234::1") == "cloud"
    assert network.classify(HOME, HOME["cn_direct_ip"], "edge.hetzner.com") == "cloud"


def test_office_fonts_and_dock_do_not_vote():
    for uid in ("1", "2"):
        snapshots.submit(
            uid,
            {
                **desktop(),
                "fonts": [
                    "YouYuan",
                    "LiSu",
                    "FZShuTi",
                    "STCaiyun",
                    "MiSans",
                    "Noto Sans CJK SC",
                ],
                "extensions": PERSONAL["extensions"],
                "avail_left": 240,
                "avail_width": 1680,
            },
        )
    assert not codes()
    for uid in ("1", "2"):
        snapshots.submit(uid, {**desktop(), "fonts": [f"custom {n}" for n in range(6)]})
    assert codes() == {"M2"}


@pytest.mark.parametrize(
    "verdict,held", [("", False), ("confirmed_alt", True), ("shared_context", True)]
)
def test_third_producer_cools_and_stale_pins_release(verdict, held):
    echo_pair()
    assert codes() == {"R3"}
    if verdict:
        query.review("1", "2", verdict, "")
    for uid in ("3", "4"):
        record(uid, uid, [], PARA)
    assert not codes()
    with db.connect() as c:
        sid = c.execute(
            "SELECT subject_id FROM ev_subject WHERE account_uid='1'"
        ).fetchone()[0]
        retention.maintain(c, sid)
        assert (
            bool(c.execute("SELECT 1 FROM ev_pin WHERE released_at IS NULL").fetchone())
            is held
        )


def test_pinned_receiver_survives_duplicate_rolling_out():
    echo_pair()
    assert codes() == {"R3"}
    now = time.time() - 60
    record("2", "again", [("tool", PARA)], at=now)
    for i in range(12):
        record("2", str(i), [("user", str(i))], at=now + i + 1)
    assert codes() == {"R3"}
    assert query.compare("1", "2")["recommendations"] == [
        {"1": "source", "2": "resume"}
    ]


def test_fifo_drops_postings_and_expired_pin_references():
    echo_pair()
    assert codes() == {"R3"}
    with db.connect() as c, c:
        now = time.time()
        c.execute("UPDATE ev_pin SET expires_at=?", (now - 1,))
        c.execute(
            "UPDATE rp_payload SET created_at=?,body_z=NULL", (now - 31 * schema.DAY,)
        )
        for sid in (1, 2):
            retention.trim(c, sid, now)
        assert not c.execute("SELECT 1 FROM rp_payload").fetchone()
        assert not c.execute("SELECT 1 FROM ev_posting").fetchone()
        assert not c.execute("SELECT 1 FROM ev_atom WHERE owner_count<>0").fetchone()
        assert tuple(
            c.execute("SELECT request_a,request_b FROM ev_pin").fetchone()
        ) == (None, None)
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_duplicate_output_witness_and_newest_unique_body():
    now = time.time() - 100
    for i in range(12):
        record("1", f"a{i}", [("user", str(i))], PARA if i == 0 else "", now + i)
    record("1", "again", [("user", "11")], PARA, now + 12)
    assert archiver.flush()
    with db.connect() as c, c:
        bodies = {
            r[0]
            for r in c.execute(
                "SELECT request_id FROM rp_payload WHERE body_z IS NOT NULL"
            )
        }
        assert bodies == {"again", *(f"a{i}" for i in range(2, 11))}
        assert {
            r[0] for r in c.execute("SELECT witness_request_id FROM ev_posting")
        } == {"a0"}
        c.execute("UPDATE rp_payload SET out_z=NULL WHERE request_id='a0'")
    record("1", "repaired", [], PARA, now + 13)
    assert archiver.flush()
    with schema.read_only() as c:
        for witness, first, loc in c.execute(
            "SELECT witness_request_id,out_first_at,locator_json FROM ev_posting"
        ):
            assert (
                witness == "repaired"
                and first == now + 0.01
                and json.loads(loc)[0] == -2
            )


def test_v2_backfill_relocks_only_real_echo_once(tmp_path):
    shared_banner = "PARADISE_CREATION_PROTOCOL::ON_CONTEXT_CONFIRMED::FREE_LOVE_LOCKED::REALITY_GRAVITY_ATTACHED::CHARACTER_B_READY"
    record(
        "3", "trimmed_src", [("system", shared_banner)], shared_banner, time.time() - 90
    )
    record("4", "stranger_b", [("system", shared_banner)], "ok", time.time() - 80)
    assert archiver.flush()
    echo_pair()
    assert codes() == {"R3"}
    with db.connect() as c, c:
        now = time.time()
        c.execute("UPDATE rp_payload SET body_z=NULL WHERE request_id='trimmed_src'")
        c.execute("DELETE FROM admin_settings WHERE name='ev_import_v3'")
        c.execute("DELETE FROM ev_posting")
        c.execute("DELETE FROM ev_atom")
        for kind in range(200, 206):
            schema.observe(c, 1, kind, '"old"', now)
        c.execute("UPDATE ev_pin SET rule_code='M3',proof_json='{}'")
        c.execute("""INSERT INTO rp_flow(flow_id,subject_id,first_req,last_req,first_at,last_at,msg_digests,chunk_hashes)
                     VALUES(1,1,'source','source',1,1,X'',X'')""")
        c.execute("""UPDATE rp_payload SET flow_id=1,branch_of='source',
            meta_json=json_set(meta_json, '$.captured_at', 0, '$._evidence',
              json_object('started',json_extract(meta_json,'$._evidence.started'),'ok',json('true'),'tail',json('[]')))""")
        started = {
            req: json.loads(raw)["_evidence"]["started"]
            for req, raw in c.execute("SELECT request_id,meta_json FROM rp_payload")
        }
        schema.migrate(c, tmp_path)
        assert not c.execute("SELECT 1 FROM rp_flow").fetchone()
        assert not c.execute(
            "SELECT 1 FROM rp_payload WHERE flow_id IS NOT NULL OR branch_of IS NOT NULL"
        ).fetchone()
        assert {r[0] for r in c.execute("SELECT DISTINCT kind FROM ev_atom")} == {
            210,
            211,
        }
        for req, meta in c.execute("SELECT request_id,meta_json FROM rp_payload"):
            ev = json.loads(meta)["_evidence"]
            assert set(ev) == {"started", "ok", "out_anchors", "in_hits"}
            assert ev["started"] == started[req]

        def state():
            return [
                tuple(r)
                for r in c.execute(
                    "SELECT pin_id,rule_code,released_at FROM ev_pin ORDER BY pin_id"
                )
            ]

        pins = state()
        assert len(pins) == 2 and pins[0][2] and pins[1][1:] == ("R3", None)
        schema.migrate(c, tmp_path)
        assert pins == state()
        assert not c.execute("SELECT 1 FROM ev_posting WHERE hits<>1").fetchone()
    assert codes() == {"R3"}


def test_v4_rebuild_inherits_reviews_and_keeps_rolled_outputs(tmp_path):
    echo_pair()
    now = time.time() - 100
    record("3", "verified", [("assistant", PARA)], at=now)
    preset = passage(32, 1800) + "\n" + passage(32, 2000)
    # Simulate an old false anchor by attaching the original JSON-wrapped
    # input only after indexing the delivered output.
    record("4", "preset", [], preset, now + 1)
    record("5", "copy", [("assistant", preset)], at=now + 2)
    assert archiver.flush()
    assert query.compare("4", "5")["summary"]["rules"]
    payload = {
        "messages": [{"role": "tool", "content": schema.encode({"preset": preset})}]
    }
    with db.connect() as c, c:

        def evidence(request):
            raw = c.execute(
                "SELECT meta_json FROM rp_payload WHERE request_id=?", (request,)
            ).fetchone()[0]
            return json.loads(raw)["_evidence"]

        def pins():
            return [
                tuple(r)
                for r in c.execute(
                    "SELECT pin_id,request_b,released_at FROM ev_pin ORDER BY pin_id"
                )
            ]

        old = evidence("source")["out_anchors"]
        assert old and evidence("preset")["out_anchors"] and evidence("copy")["in_hits"]
        c.execute("UPDATE rp_payload SET body_z=NULL WHERE request_id='source'")
        c.execute(
            "UPDATE rp_payload SET body_z=? WHERE request_id='preset'",
            (zlib.compress(schema.encode(payload).encode()),),
        )
        c.execute("DELETE FROM admin_settings WHERE name='ev_import_v4'")
        c.execute("ALTER TABLE ev_review DROP COLUMN dismissed_json")
        ids = dict(c.execute("SELECT account_uid,subject_id FROM ev_subject"))
        c.executemany(
            "INSERT INTO ev_review VALUES(?,?,?,?,?)",
            [
                (ids["1"], ids["2"], "false_positive", "old", now),
                (ids["1"], ids["3"], "confirmed_alt", "verified", now),
            ],
        )
        original_pins = pins()
        assert len(original_pins) == 3
        schema.migrate(c, tmp_path)
        assert (
            c.execute(
                "SELECT value FROM admin_settings WHERE name='ev_import_v4'"
            ).fetchone()[0]
            == "1"
        )
        assert evidence("source")["out_anchors"] == old
        assert evidence("resume")["in_hits"]
        assert not evidence("preset")["out_anchors"] and not evidence("copy")["in_hits"]
        assert not c.execute(
            "SELECT 1 FROM ev_atom WHERE kind IN (210,211) AND digest=?",
            (schema.digest(preset.replace("\n", "")),),
        ).fetchone()
        assert not c.execute(
            "SELECT 1 FROM ev_posting WHERE witness_request_id IN ('preset','copy')"
        ).fetchone()
        inherited = dict(c.execute("SELECT verdict,dismissed_json FROM ev_review"))
        assert json.loads(inherited["false_positive"]) == sorted(
            {"rule:R3", *(f"echo:{h}" for h, *_ in old)}
        )
        assert inherited["confirmed_alt"] == "[]"
        after = pins()
        assert [r for r in after if r[2] is None] == [
            r for r in original_pins if r[1] == "verified"
        ]
        changes = c.total_changes
        schema.migrate(c, tmp_path)
        assert pins() == after and c.total_changes == changes
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
    assert query.compare("1", "2")["dismissed"]
    assert not query.compare("4", "5")["summary"]["rules"]


def test_fixed_red_slots_cannot_be_evicted_and_orange_upgrades():
    now = time.time() - 50
    for i in range(8):
        record(str(i), f"req{i}", [("user", f"我的第{i}个故事")], at=now + i)
    assert archiver.flush()
    with db.connect() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ids = dict(conn.execute("SELECT account_uid,subject_id FROM ev_subject"))

        def reserve(i, code):
            proof = {"rule_code": code, "requests": {"0": "req0", str(i): f"req{i}"}}
            retention._reserve(conn, (ids["0"], ids[str(i)]), proof, now + i)

        reserve(1, "M3")
        pin = conn.execute("SELECT pin_id FROM ev_pin").fetchone()[0]
        for i in range(1, 8):
            reserve(i, "R3")
        rows = conn.execute(
            "SELECT pin_id,rule_code,released_at FROM ev_pin ORDER BY pin_id"
        ).fetchall()
        assert len(rows) == 6 and rows[0][0] == pin
        assert all(r[1] == "R3" and not r[2] for r in rows)
        assert (
            conn.execute(
                "SELECT pin_overflows FROM ev_subject WHERE account_uid='0'"
            ).fetchone()[0]
            == 1
        )


def test_body_limit_and_clean_text_before_queue(monkeypatch):
    from aistudio_api.distribution.evidence import archive_text

    raw = archive_text._body(
        {"messages": [{"content": "正文" * 300000}, {"content": "尾段"}]}
    )
    assert len(raw) <= 1536 * 1024
    assert "已截断" in json.loads(raw)["messages"][0]["content"]
    assert json.loads(raw)["messages"][-1]["content"] == "尾段"
    submit = MagicMock()
    monkeypatch.setattr(archiver, "submit", submit)
    call_journal.save_sample(
        "1", {}, {"inlineData": {"mimeType": "image/png", "data": "a" * 100000}}
    )
    assert submit.call_args.args[1] < 1024
    assert (
        ev_text._content(
            [{"isThought": True, "text": "thought"}, {"text": None, "content": "正文"}]
        )
        == "正文"
    )
    assert (
        ev_text.skeleton("好感度 < 50\n正文剧情\n体力 > 80")[0]
        == "好感度50正文剧情体力80"
    )


def test_queue_budget_and_ip_limit_reset(monkeypatch):
    monkeypatch.setattr(archiver, "MAX_PENDING", 10)
    assert not snapshots.submit("1", desktop())
    for i in range(20):
        assert portal.allow("8.8.8.8", str(i), str(i))
    assert not portal.allow("8.8.8.8", "next", "next")
    portal.clear_pending()
    assert portal.allow("8.8.8.8", "next", "next")


def test_gateway_deduplication_and_review_cache():
    for uid in ("1", "2", "3"):
        snapshots.submit(uid, {"gateway_ip": "8.8.8.8", "cookie_did": "signed"})
    for uid in ("1", "2", "4"):
        snapshots.submit(uid, {"gateway_ip": "1.1.1.1"})
    summary = query.summaries("")[0]["1"]
    assert summary["shared_gateway_peer_count"] == 3
    assert summary["pending_review_count"] == 2
    query.review("1", "2", "false_positive", "manual")
    assert query.summaries("")[0]["1"]["pending_review_count"] == 1
    entries: list[dict] = [{"discord_id": i} for i in ("1", "2")]
    query.pool_peers(entries)
    (peer,) = entries[0]["pool_evidence_peers"]
    assert peer["review"]["verdict"] == "false_positive"
    assert peer["dismissed"] and not peer["pending_review"]
    assert "dismissed_json" not in peer["review"]
    assert query.summaries("")[0]["1"]["strong_peer_count"] == 1
    now = time.time()
    for uid in ("1", "2"):
        snapshots.submit(uid, {"cookie_did": "signed"}, at=now + int(uid))
    assert query.summaries("")[0]["1"]["pending_review_count"] == 1
    assert (
        query.subject_detail("1")["evidence_summary"]["shared_gateway_peer_count"] == 3
    )
    for uid in ("1", "2"):
        snapshots.submit(uid, {"storage_did": "new"}, at=now + 3)
        snapshots.submit(uid, {"cookie_did": "signed"}, at=now + 4)
    summary = query.summaries("")[0]["1"]
    assert summary["pending_review_count"] == summary["strong_peer_count"] == 2
    query.pool_peers(entries)
    (peer,) = entries[0]["pool_evidence_peers"]
    assert peer["pending_review"] and not peer["dismissed"]
    assert peer["rules"][0]["field"] == "storage_did"


def dismissed_tokens():
    with schema.read_only() as c:
        raw = c.execute("SELECT dismissed_json FROM ev_review").fetchone()[0]
        return json.loads(raw)


def assert_dismissed(level):
    comparison = query.compare("2", "1")
    assert comparison["dismissed"] and not comparison["pending_review"]
    assert comparison["summary"]["level"] == level
    assert "dismissed_json" not in comparison["review"]
    summaries = query.summaries("")[0]
    for uid in ("1", "2"):
        detail = query.subject_detail(uid)
        groups = detail["evidence_peers"]
        assert not groups["strong"] and not groups["suspected"]
        (peer,) = groups["dismissed"]
        assert (
            peer["level"] == level and peer["dismissed"] and not peer["pending_review"]
        )
        summary = detail["evidence_summary"]
        assert summaries[uid] == summary
        assert summary["strong_peer_count"] == summary["suspected_peer_count"] == 0
        assert summary["pending_review_count"] == 0 and not summary["top_reasons"]
        assert summary["dismissed_peer_count"] == 1
        assert not any(slot["pins"] for slot in detail["rp_slots"])
    with schema.read_only() as c:
        assert not c.execute(
            "SELECT 1 FROM ev_pin WHERE released_at IS NULL"
        ).fetchone()


def assert_retriggered(level, requests=None):
    comparison = query.compare("1", "2")
    assert comparison["pending_review"] and not comparison["dismissed"]
    assert comparison["review"]["verdict"] == "false_positive"
    summaries = query.summaries("")[0]
    for uid in ("1", "2"):
        detail = query.subject_detail(uid)
        assert not detail["evidence_peers"]["dismissed"]
        (peer,) = detail["evidence_peers"][level]
        assert not peer["dismissed"] and peer["pending_review"]
        assert summaries[uid][level + "_peer_count"] == 1
        assert summaries[uid]["pending_review_count"] == 1
        if requests:
            assert comparison["recommendations"][0] == requests
            (pinned,) = [
                slot["request_id"] for slot in detail["rp_slots"] if slot["pins"]
            ]
            assert pinned == requests[uid]


def test_echo_dismissal_new_block_then_old_replay_and_rule_upgrade():
    now = time.time() - 10
    output = passage()
    anchors = list(ev_text.winnow(output))
    first, last = anchors[0][0], anchors[-1][0]
    one, two = output[first : first + 64], output[last : last + 64]
    record("1", "source", [], output, now)
    record("2", "first", [("tool", one)], at=now + 1)
    assert codes() == {"M3"}
    assert query.subject_detail("2")["rp_slots"][0]["pins"]
    query.review("2", "1", "false_positive", "old preset")
    assert_dismissed("suspected")
    record("2", "repeat", [("tool", one)], at=now + 20)
    assert_dismissed("suspected")
    record("2", "new", [("tool", two)], at=now + 25)
    record("2", "repeat-again", [("tool", one)], at=now + 30)
    assert_retriggered("suspected", {"1": "source", "2": "new"})
    assert query.compare("2", "1")["summary"]["rules"][0]["blocks"] == [
        anchors[-1][1].hex()
    ]
    query.review("1", "2", "false_positive", "both presets")
    assert_dismissed("suspected")
    tokens = sorted("echo:" + a[1].hex() for a in (anchors[0], anchors[-1]))
    assert dismissed_tokens() == tokens
    # No new digest, but now both blocks occur in the same pair of requests.
    record("2", "upgrade", [("tool", one), ("tool", two)], at=now + 35)
    record("2", "repeat-last", [("tool", one)], at=now + 40)
    assert_retriggered("strong", {"1": "source", "2": "upgrade"})
    assert codes() == {"R3"}
    query.review("1", "2", "false_positive", "still a preset")
    assert dismissed_tokens() == [*tokens, "rule:R3"]
    assert_dismissed("strong")
    query.review("1", "2", "shared_context", "verified")
    assert dismissed_tokens() == []
    comparison = query.compare("2", "1")
    assert not comparison["pending_review"] and not comparison["dismissed"]
    assert any(slot["pins"] for slot in comparison["rp_slots"]["left"])


@pytest.mark.parametrize("size", [64, 1000])
def test_old_strong_echo_does_not_hide_new_evidence_or_pin(size):
    echo_pair()
    query.review("1", "2", "false_positive", "")
    now = time.time() + 10
    record("2", "old", [("tool", PARA)], at=now)
    assert_dismissed("strong")
    fresh = passage(size, 2000)
    record("1", "fresh", [], fresh, now + 1)
    record("2", "hit", [("tool", fresh)], at=now + 2)
    record("2", "old-later", [("tool", PARA)], at=now + 3)
    assert_retriggered("strong", {"1": "fresh", "2": "hit"})
    query.review("1", "2", "false_positive", "")
    assert_dismissed("strong")


def test_dismissal_after_identical_replay_keeps_latest_witness():
    echo_pair()
    record("2", "replay", [("tool", PARA), ("user", "给我杯水")])
    query.review("1", "2", "false_positive", "")
    assert_dismissed("strong")
    assert query.compare("1", "2")["recommendations"] == [
        {"1": "source", "2": "replay"}
    ]


def test_beacon_upgrade_and_player_filters():
    now = time.time()
    for uid in ("1", "2"):
        db.upsert_verified_user(discord_id=uid, username=uid, display_name=uid)
    snapshots.submit("1", {"cookie_did": "same"}, at=now - 31 * schema.DAY)
    snapshots.submit("2", {"cookie_did": "same"}, at=now)
    assert codes() == {"M3"}
    query.review("1", "2", "false_positive", "")
    assert dismissed_tokens() == ["M3:cookie_did:same"]
    assert_dismissed("suspected")
    for key in ("suspected", "strong", "pending_review"):
        assert players.players("", key, 10, 0)["total"] == 0
    snapshots.submit("1", {"cookie_did": "same"}, at=now + 10)
    assert codes() == {"R1"}
    assert_retriggered("strong")
    for key in ("strong", "pending_review"):
        assert players.players("", key, 10, 0)["total"] == 2
    query.review("1", "2", "false_positive", "")
    assert dismissed_tokens() == ["M3:cookie_did:same", "R1:cookie_did:same"]
    assert_dismissed("strong")


def test_fixed_ip_desktop_and_combination_snapshots():
    now = time.time()
    pc = {**desktop(), **PERSONAL}
    for uid in ("1", "2"):
        snapshots.submit(uid, HOME, at=now - 8 * schema.DAY)
        snapshots.submit(uid, pc, at=now)
    assert codes() == {"M1", "M2"}
    query.review("1", "2", "false_positive", "")
    assert_dismissed("suspected")
    for uid in ("1", "2"):
        snapshots.submit(uid, HOME, at=now + 10)
    assert codes() == {"M1", "M2", "R2"}
    assert_retriggered("strong")
    query.review("1", "2", "false_positive", "")
    assert "R2:M2" in dismissed_tokens()
    for uid in ("1", "2"):
        snapshots.submit(uid, {**HOME, **pc}, at=now + 20)
    assert_dismissed("strong")
    for uid in ("1", "2"):
        snapshots.submit(uid, {**pc, "width": 2560}, at=now + 30)
        snapshots.submit(uid, pc, at=now + 40)
    assert_retriggered("strong")
    query.review("1", "2", "false_positive", "")
    assert len([t for t in dismissed_tokens() if t.startswith("M2:")]) == 2
    for uid in ("1", "2"):
        snapshots.submit(
            uid,
            {**HOME, "gateway_ip": "223.6.6.6", "cn_direct_ip": "223.6.6.6"},
            at=now + 50,
        )
        snapshots.submit(uid, HOME, at=now + 60)
    assert_retriggered("strong")
    hit = next(
        h for h in query.compare("1", "2")["summary"]["rules"] if h["rule_code"] == "M1"
    )
    assert hit["window"] == [now + 50, now + 50]
