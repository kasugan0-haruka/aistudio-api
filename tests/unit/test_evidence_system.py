"""Stage A contracts for the distribution store and the two HTTP surfaces."""

import json
import re
import time
import zlib
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from aistudio_api.api import routes_claim as claim
from aistudio_api.api.app import app
from aistudio_api.config import settings
from aistudio_api.distribution import call_journal, ge_channel, lottery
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


def record(uid, request, messages, output="", at=None, status=200, denial=None):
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
    }
    if status == 429:
        call_journal.persist(
            {**event, "caller": uid, "discord_id": uid, "base_model": "test"}
        )
    call_journal.save_sample(
        uid, event, {"messages": [{"role": role, "content": s} for role, s in messages]}
    )


def test_windows_and_growth():
    opening = [
        ("system", "三万字设定" * 6000),
        ("assistant", "开场白" * 40),
        ("user", "摸摸林汐"),
    ]
    record("1", "a", opening, "早安阿澈")
    record("1", "b", [*opening, ("assistant", "早安阿澈"), ("user", "继续")])
    assert archiver.flush()
    with schema.read_only() as c:
        assert c.execute("SELECT turn_count FROM rp_flow").fetchone()[0] == 2
        assert (
            c.execute("SELECT count(*) FROM ev_posting WHERE flags&2").fetchone()[0]
            >= 2
        )
        assert c.execute("SELECT length(msg_digests) FROM rp_flow").fetchone()[0] == 40
    assert len(call_journal.samples("1")) == 2


def test_gateway_echo_cools_without_releasing_proof():
    text = "天色渐暗，林汐握着背包带站在站台前，最后一班列车正缓缓驶来。远处隐约传来小贩的吆喝声，雨点落满长椅。"
    t = time.time() - 100
    record("1", "a", [("user", "摸摸林汐")], text, t)
    for n in range(2, 4):
        record(
            str(n),
            str(n),
            [
                ("user", "摸 摸，林汐！"),
                ("assistant", text.replace("，", " ")),
                ("user", "继续"),
            ],
            at=t + n,
        )
    peers = query.subject_detail("1")["evidence_peers"]
    assert len(peers["strong"]) == 2
    assert "R3" in peers["strong"][0]["rule_codes"]
    for n in range(4, 7):
        record(
            str(n),
            str(n),
            [("user", "摸摸林汐"), ("assistant", text), ("user", "继续")],
            at=t + n,
        )
    detail = query.subject_detail("1")
    assert not detail["evidence_peers"]["strong"]
    assert not detail["evidence_peers"]["suspected"]
    assert detail["rp_slots"][0]["pins"]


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
          WHERE kind=? AND owner_count=2 AND out_first_at IS NOT NULL AND digest=?""",
                (ev_text.PARAGRAPH, schema.digest(status)),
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
        ("personal_quota", {"M4"}),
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


def growth():
    now = time.time() - 300
    initial = [("user", "推开窗子")]
    chain = [
        *initial,
        ("assistant", "天亮了"),
        ("user", "摸摸林汐"),
        ("assistant", "早安阿澈"),
    ]
    record("1", "start", initial, at=now)
    record("1", "grown", [*chain, ("user", "给我杯水")], at=now + 5)
    record("2", "resume", [*chain, ("user", "去厨房")], at=now + 10)


async def test_growth_pin_release_and_rolled_output_alignment():
    growth()
    assert codes() == {"R3"}
    detail = query.subject_detail("1")
    proof = next(slot for slot in detail["rp_slots"] if slot["request_id"] == "grown")
    pin = proof["pins"][0]["pin_id"]
    output = "车站大钟已经敲过午夜十二点我拿着票走向站台尽头只有路灯还亮着四周安静得能听到鞋跟敲打地面的声音"
    record("1", "old", [("user", "时钟指向几点")], output)
    for n in range(15):
        record("1", f"new-{n}", [("user", f"新故事第{n}章")])
    async with client() as c:
        c.headers.update(ADMIN)
        result = (await c.get(API + "/subjects/1")).json()
        assert any(
            s["request_id"] == "grown"
            and s["has_body"]
            and s["pins"][0]["pin_id"] == pin
            for s in result["rp_slots"]
        )
        assert len(result["rp_slots"]) <= 12
        assert any(
            s["request_id"] == "old" and s["has_output"] and not s["has_body"]
            for s in result["rp_slots"]
        )
        selected = {**PAIR, "left_request_id": "grown", "right_request_id": "resume"}
        aligned = (await c.post(API + "/compare/payloads", json=selected)).json()
        assert any(
            row["classification"] == "dynamic_growth" for row in aligned["alignment"]
        )
        record(
            "2",
            "echo",
            [("user", "车站呢"), ("assistant", output), ("user", "还有人吗")],
        )
        selected.update(left_request_id="old", right_request_id="echo")
        one = (await c.post(API + "/compare/payloads", json=selected)).json()
        assert (
            one["left"]["request_payload"] is None and one["left"]["out_text"] == output
        )
        assert any(row["classification"] == "gateway_echo" for row in one["intervals"])
        release = API + f"/pins/{pin}/release"
        assert (await c.post(release)).json()["pin_id"] == pin
        assert (await c.post(release)).status_code == 404
        assert not any(
            s["request_id"] == "grown" for s in query.subject_detail("1")["rp_slots"]
        )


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
    growth()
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


POST = ("system", "[Post-History Instructions]")
PARA = "林汐把那张泛黄的车票夹进书里，转过头去看雨幕深处那盏路灯。最后一班列车从空空荡荡的站台缓慢驶过。"


@pytest.mark.parametrize(
    ("reply", "question", "expected"),
    [("嗯。", "走吧！", set()), ("摸摸林汐", "早安阿澈", {"R3"})],
)
def test_post_history_growth_threshold(reply, question, expected):
    now = time.time() - 60
    initial = [("assistant", "微风"), ("user", "等我")]
    chain = [
        *initial,
        ("assistant", reply),
        ("developer", "旁白"),
        ("user", question),
        POST,
    ]
    record("1", "first", [*initial, POST], at=now)
    record("1", "new", chain, at=now + 1)
    record("2", "resume", chain, at=now + 2)
    assert codes() == expected
    with schema.read_only() as c:
        assert not c.execute(
            "SELECT 1 FROM ev_posting JOIN ev_atom USING(atom_id) WHERE kind=?",
            (ev_text.WINDOW,),
        ).fetchone()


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
    assert {v[0] for r in matches for v in r["right"]} == {1, 3}
    assert all(v[0] == -2 for r in matches for v in r["left"])


@pytest.mark.parametrize(
    ("role", "delta", "template"),
    [("user", 5, False), ("assistant", -5, False), ("assistant", 5, True)],
)
def test_echo_requires_new_output_and_later_assistant(role, delta, template):
    now = time.time() - 60
    status = "人物状态当前区域中央车站天气小雨好感度保持不变" * 3
    record(
        "1",
        "out",
        [("system", status if template else "旁白"), ("user", "出发")],
        status,
        now,
    )
    record("2", "in", [(role, status), ("user", "下一站")], at=now + delta)
    assert not codes()
    result = alignment.compare_payloads("1", "2", "out", "in")
    assert result["intervals"] and all(
        r["classification"] == "static_overlap" for r in result["intervals"]
    )


def test_two_echoes_must_use_same_reply():
    now = time.time() - 60
    other = "码头上的乘客正沿着石阶排队等候渡船" * 4
    record("1", "one", [("user", "东")], PARA, now)
    record("1", "two", [("user", "西")], other, now + 1)
    record("2", "both", [("assistant", PARA + "\n" + other)], at=now + 2)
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
    hits = {r["rule_code"]: r for r in query.compare("1", "2")["summary"]["rules"]}
    assert hits["M1"]["verified_direct"] is verified
    assert hits["M3"]["reason"] == "static_overlap"
    assert ("R2" in hits) is verified
    if verified:
        assert [item["k"] for item in hits["R2"]["component_details"]] == [2, 2]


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


def test_pin_protects_both_outputs_after_125_and_age_limit():
    now = time.time() - 600
    user = ("user", "那张车票呢")
    record("1", "origin", [user, POST], PARA, now)
    record("2", "receiver", [user, ("assistant", PARA), POST], "保存这段回复", now + 1)
    assert codes() == {"R3"}
    for i in range(125):
        record("1", f"later{i}", [("user", f"其他故事{i}")], "普通回复", now + 2 + i)
    assert archiver.flush(10)
    with db.connect() as c, c:
        c.execute("BEGIN IMMEDIATE")
        assert (
            c.execute(
                "SELECT count(*) FROM rp_payload WHERE out_z IS NOT NULL"
            ).fetchone()[0]
            == 122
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


def test_multiflow_preset_and_separate_growth_turns():
    now = time.time() - 90
    opening = [("user", "推门")]
    answer = ("assistant", "林汐起身迎接阿澈")
    command = ("user", "打开晚餐食谱看看")
    record("1", "first", opening, at=now)
    record("1", "answer", [*opening, answer], at=now + 1)
    record("1", "command", [*opening, answer, command], at=now + 2)
    record("2", "other", [answer, command], at=now + 3)
    assert "R3" not in codes()
    assert not query.subject_detail("1")["evidence_peers"]["public_overlap"]


def test_multiflow_presets_do_not_count_as_growth_or_relay():
    now = time.time() - 90
    opening = [("user", f"车站入口{i}") for i in range(12)]
    preset = [("assistant", "自动打印状态信息"), ("user", "请继续介绍人物状态")]
    record("1", "one", opening, at=now)
    record("1", "two", [*opening, *preset], at=now + 1)
    record(
        "1",
        "third",
        [*[("user", f"餐厅前台{i}") for i in range(12)], *preset],
        at=now + 2,
        status=429,
        denial="personal_quota",
    )
    record("2", "follow", preset, at=now + 3)
    assert not codes()
    with schema.read_only() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM ev_posting JOIN ev_atom USING(atom_id) WHERE kind=? AND flags & ?",
                (ev_text.SHORT, schema.MULTI_FLOW),
            ).fetchone()[0]
            >= 2
        )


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
        == "\n正文"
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
    assert entries[0]["pool_evidence_peers"][0]["review"]["verdict"] == "false_positive"
