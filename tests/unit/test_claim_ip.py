"""Claim peer trust, IP history migration and low-frequency session updates."""

import sqlite3
import time
from contextlib import closing
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException, Request, WebSocket

from aistudio_api.api.app import app, main
from aistudio_api.api.dependencies import is_api_key_authorized
from aistudio_api.api.routes_claim import (
    build_claim_status,
    read_claim_cookie,
    sign_claim_cookie,
)
from aistudio_api.config import settings
from aistudio_api.distribution import enforcer, lottery, players
from aistudio_api.distribution.client_meta import (
    extract_client_metadata,
    summarize_user_agent,
)
from aistudio_api.distribution.store import (
    distribution_store as db,
    record_user_ip_in_tx,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery


def _request(peer, **headers):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/claim/status",
            "query_string": b"",
            "client": (peer, 123) if peer else None,
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
    )


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "localhost", "testclient"])
def test_loopback_header_priority_and_normalization(peer):
    headers = {
        "cf-connecting-ip": " 2001:0DB8:0:0:0::1 ",
        "x-real-ip": " 10.1.2.3 ",
        "x-forwarded-for": " , 192.168.2.1, 10.0.0.4",
    }
    headers.update({"cf-ipcountry": " ca ", "user-agent": " \tcu\x00rl\r\n/8 "})
    assert extract_client_metadata(_request(peer, **headers)) == (
        "2001:db8::1",
        "CA",
        "curl/8",
    )
    headers["cf-connecting-ip"] = " "
    assert extract_client_metadata(_request(peer, **headers)).ip == "10.1.2.3"
    del headers["x-real-ip"]
    assert extract_client_metadata(_request(peer, **headers)).ip == "192.168.2.1"
    headers["cf-connecting-ip"] = "invalid" * 15
    assert extract_client_metadata(_request(peer, **headers)).ip == "unknown"


@pytest.mark.parametrize(
    "peer, expected",
    [
        ("192.168.2.1", "192.168.2.1"),
        ("2001:db8:0::4", "2001:db8::4"),
        (None, "unknown"),
        ("example.test", "unknown"),
    ],
)
def test_direct_peer_ignores_forged_headers(peer, expected):
    headers: dict[str, str] = dict.fromkeys(
        ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"), "10.0.0.1"
    )
    headers.update({"cf-ipcountry": "CN", "user-agent": "X" * 300})
    assert extract_client_metadata(_request(peer, **headers)) == (
        expected,
        "",
        "X" * 256,
    )


@pytest.mark.parametrize("code", ["X", "xx", "1A", "ABCDEFGHI", "US!", "ß"])
def test_country_rejects_unknown_or_invalid(code):
    assert not extract_client_metadata(
        _request("::1", **{"cf-ipcountry": code})
    ).country


@pytest.mark.parametrize(
    "ua,label",
    [
        ("SillyTavern/1.3 node", "SillyTavern"),
        ("RisuAI/1.0", "Risu"),
        ("node-fetch/2", "node"),
        ("python-httpx/0.28.1", "python-httpx"),
        ("curl/8.9", "curl"),
        ("Mozilla/5.0 (iPad; CPU OS 18_1) Safari/604", "iPad (iOS 18.1) · Safari"),
        ("Mozilla/5.0 (Windows NT 10) Chrome/90 Safari/1 Edg/91", "Windows · Edge"),
        ("Mozilla/5.0 (Linux; Android 10) Chrome/80 Safari/4", "Android · Chrome"),
        ("Mozilla/5.0 (Linux) Firefox/120", "Linux · Firefox"),
        ("", ""),
    ],
)
def test_terminal_labels(ua, label):
    assert summarize_user_agent(ua) == label


@pytest.mark.asyncio
async def test_server_preserves_claim_peer_before_uvicorn_xff(monkeypatch):
    run = MagicMock()
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr("sys.argv", ["main.py"])
    main()
    assert run.call_args.kwargs["proxy_headers"] is False
    server = run.call_args.args[0]
    db.upsert_verified_user(discord_id="1", username="a", display_name="A")
    headers = {
        "Cookie": "claim_session=" + sign_claim_cookie("claim_session", "1"),
        "CF-Connecting-IP": "203.0.113.4",
        "CF-IPCountry": "US",
        "X-Forwarded-For": "203.0.113.5",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server), base_url="http://test"
    ) as c:
        response = await c.get("/claim/status", headers=headers)
        assert response.json()["verified"]
        assert "203.0.113." not in response.text
        monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=[]))
        api_headers = {
            **headers,
            "Authorization": "Bearer " + response.json()["primary_key"],
        }
        _assert_public(await c.get("/v1/models", headers=api_headers))
    with db.connect() as conn:
        assert conn is not None
        assert (
            conn.execute("SELECT last_ip FROM verified_users").fetchone()[0]
            == "203.0.113.4"
        )
        assert tuple(
            conn.execute(
                "SELECT ip,country,last_source FROM user_ip_records"
            ).fetchone()
        ) == ("203.0.113.4", "US", "api_call")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server, client=(HOME, 321)),
        base_url="http://test",
    ) as direct:
        _assert_public(await direct.get("/claim/status", headers=headers))
        assert _detail("1")["player"]["last_ip"] == HOME
        assert _detail("1")["player"]["last_ip_country"] == ""


def test_old_distribution_migrates_twice_and_status_backfills_hourly():
    with closing(sqlite3.connect(db.db_path())) as conn:
        conn.executescript("""
            CREATE TABLE verified_users(discord_id TEXT PRIMARY KEY, username TEXT,
                display_name TEXT, roles_json TEXT, verified_at REAL, updated_at REAL);
            INSERT INTO verified_users VALUES('1','a','A','[]',unixepoch(),unixepoch());
            CREATE TABLE user_ip_records(discord_id TEXT, ip TEXT, first_seen_at REAL,
                last_seen_at REAL, hit_count INTEGER DEFAULT 1, last_source TEXT,
                PRIMARY KEY(discord_id, ip));
            INSERT INTO user_ip_records VALUES('2','10.2.3.4',10,20,3,'redeem');
            CREATE TABLE lottery_entries(pool_id TEXT, discord_id TEXT, username TEXT,
                display_name TEXT, joined_at REAL, status TEXT, issued_key TEXT,
                PRIMARY KEY(pool_id,discord_id));
            INSERT INTO lottery_entries VALUES('pool','1','a','A',123,'won','old');
            CREATE TABLE redeem_claims(campaign_id TEXT, discord_id TEXT,
                PRIMARY KEY(campaign_id,discord_id));
            INSERT INTO redeem_claims VALUES('code','1');
        """)
    for _ in range(2):
        db.reset_cache()
        with db.connect() as conn:
            assert conn is not None
            assert tuple(
                conn.execute(
                    "SELECT issued_key,join_ip FROM lottery_entries"
                ).fetchone()
            ) == ("old", None)
            assert tuple(conn.execute("SELECT * FROM redeem_claims").fetchone()) == (
                "code",
                "1",
                None,
                None,
            )
            assert tuple(conn.execute("SELECT * FROM user_ip_records").fetchone()) == (
                "2",
                "10.2.3.4",
                10,
                20,
                3,
                "redeem",
                "",
                "",
            )
            assert {
                "idx_lottery_entries_ip",
                "idx_user_ip_records_ip",
                "idx_user_device_records_did",
            } <= {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                )
            }
    cookie = "claim_session=" + sign_claim_cookie("claim_session", "1")
    now = time.time()
    for delta, peer, count in [
        (0, "10.0.0.1", 1),
        (3599, "10.0.0.1", 1),
        (3600, "10.0.0.1", 2),
        (3601, "10.0.0.2", 1),
        (3602, "10.0.0.1", 3),
    ]:
        status = build_claim_status(_request(peer, cookie=cookie), now_ts=now + delta)
        assert status["verified"] and peer not in str(status)
        with db.connect() as conn:
            assert conn is not None
            row = conn.execute("""SELECT * FROM user_ip_records r JOIN verified_users u
                               ON u.discord_id=r.discord_id AND r.ip=u.last_ip""").fetchone()
            assert row["ip"] == peer and row["hit_count"] == count
            assert row["last_source"] == "claim_status"
            assert (
                row["last_ip_at"]
                == row["last_seen_at"]
                == now + (0 if delta == 3599 else delta)
            )
            if peer == "10.0.0.1":
                assert row["first_seen_at"] == now


@pytest.mark.parametrize(
    "ip", ["", "unknown", "127.0.0.1", "::1", "::ffff:127.0.0.1", "0.0.0.0"]
)
def test_placeholder_ips_never_link_players_or_instant_entries(ip):
    pool = lottery.create_pool(
        {
            "title": "instant",
            "mode": "instant",
            "winner_count": 2,
            "win_probability": 1,
            "draw_at": time.time() + 600,
            "reward_total_requests": 1,
            "allowed_models": ["gemini-4-carbon"],
        }
    )
    for uid in ("1", "2"):
        db.upsert_verified_user(
            discord_id=uid, username=uid, display_name=uid, client_ip=ip
        )
        entry = lottery.join_pool(pool["id"], uid, client_ip=ip)
        assert "join_ip" not in entry and "same_ip_in_pool" not in entry
    assert players.players("", "shared_ip", 10, 0)["total"] == 0
    assert not players.detail(players.token_for("1"), [])["shared_ip_accounts"]
    detail = lottery.get_pool_detail(pool["id"])
    assert detail is not None and len(detail["entries"]) == 2
    assert all(e["same_ip_in_pool"] == 0 and e["join_ip"] for e in detail["entries"])


HOME = "123.157.194.110"
PROXY = "65.49.230.27"
IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3_1 like Mac OS X) Version/18.3 Safari/604.1"
)
MAC = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0 Safari/537.36"


def _headers(ip, country, ua=IPHONE):
    return {"CF-Connecting-IP": ip, "CF-IPCountry": country, "User-Agent": ua}


def _assert_public(response):
    assert response.status_code == 200
    for private in (
        HOME,
        PROXY,
        IPHONE,
        MAC,
        '"ip"',
        "last_ip",
        "country",
        "last_ua",
        "user_agent",
        "ua_summary",
        "device_id",
        "did_",
        "pre_auth",
        "ip_records",
    ):
        assert private not in response.text


@pytest.fixture
def discord(monkeypatch):
    for key, value in {
        "discord_client_id": "test",
        "discord_client_secret": "secret",
        "discord_redirect_uri": "https://test/claim/callback",
        "discord_guild_id": "guild",
        "discord_verified_role_id": "verified",
    }.items():
        monkeypatch.setattr(settings, key, value)
    member = {"user": {"id": "101", "username": "one"}, "roles": ["verified"]}

    def mock(req):
        if req.url.path.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "test"})
        return httpx.Response(200, json=member)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "aistudio_api.api.routes_claim.httpx.AsyncClient",
        lambda **kw: (
            client(**kw)
            if "transport" in kw
            else client(transport=httpx.MockTransport(mock))
        ),
    )
    return member


async def _login(client, headers):
    login = await client.get("/claim/login", headers=headers)
    assert login.status_code == 302
    state = login.cookies["claim_state"].split(".")[0]
    result = await client.get(
        "/claim/callback", params={"code": "ok", "state": state}, headers=headers
    )
    assert result.status_code == 302
    assert "kasu_claim_preauth" not in client.cookies


def _detail(uid):
    return players.detail(players.token_for(uid), [])


async def test_iphone_preauth_to_proxy_then_mac_home(discord):
    home = _headers(HOME, "cn")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as phone:
        first = await phone.get("/claim", headers=home)
        cookies = first.headers.get_list("set-cookie")
        assert len(cookies) == 2
        assert all(
            "HttpOnly" in c
            and "SameSite=lax" in c
            and "Secure" in c
            and "Path=/claim" in c
            for c in cookies
        )
        assert any("Max-Age=86400;" in c for c in cookies)
        assert any("Max-Age=15552000;" in c for c in cookies)
        _assert_public(await phone.get("/claim/status", headers=home))
        assert not db.exists_on_disk()
        before_login = time.time()
        await _login(phone, _headers(PROXY, "CA"))
        status = await phone.get("/claim/status", headers=_headers(PROXY, "CA"))
        _assert_public(status)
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
    one = _detail("101")
    current, old = one["ip_records"]
    assert (old["ip"], old["country"], old["last_source"], old["hit_count"]) == (
        HOME,
        "CN",
        "pre_auth",
        1,
    )
    assert old["last_seen_at"] <= before_login
    assert old["ua_summary"] == "iPhone (iOS 18.3) · Safari"
    assert (current["ip"], current["country"], current["last_source"]) == (
        PROXY,
        "CA",
        "oauth_callback",
    )
    assert current["hit_count"] == 2  # 登录跳转与回调分别观测，回调后的心跳被节流。
    assert one["player"]["last_ip_country"] == "CA"
    assert one["device_records"][0]["hit_count"] == 1
    assert one["device_records"][0]["last_source"] == "oauth_callback"
    assert players.players("CN", "all", 10, 0)["total"] == 1

    discord["user"] = {"id": "202", "username": "two"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as mac:
        await _login(mac, _headers("192.0.2.8", "JP", MAC))
        _assert_public(
            await mac.get("/claim/status", headers=_headers(HOME, "CN", MAC))
        )
    for uid, other in (("101", "202"), ("202", "101")):
        detail = _detail(uid)
        (peer,) = detail["shared_ip_accounts"]
        assert peer["discord_id"] == other and peer["shared_ip_countries"] == {
            HOME: "CN"
        }
        assert detail["player"]["related_user_count"] == 1
        assert detail["shared_device_accounts"] == []
    assert _detail("202")["player"]["last_ua_summary"] == "macOS · Chrome"


async def test_device_survives_logout_and_distinct_ip_logins(discord):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as c:
        await _login(c, _headers(PROXY, "CA"))
        cookie = c.cookies["kasu_claim_did"]
        did = read_claim_cookie("kasu_claim_did", cookie, 180 * 86400)
        assert did and did.startswith("did_")
        assert (await c.post("/claim/logout")).json() == {"ok": True}
        assert (
            "claim_session" not in c.cookies and c.cookies["kasu_claim_did"] == cookie
        )
        discord["user"] = {"id": "202", "username": "two"}
        await _login(c, _headers(HOME, "CN"))
        assert c.cookies["kasu_claim_did"] == cookie
        for uid, other in (("101", "202"), ("202", "101")):
            detail = _detail(uid)
            assert not detail["shared_ip_accounts"]
            (peer,) = detail["shared_device_accounts"]
            assert (
                peer["discord_id"] == other
                and peer["shared_devices"][0]["device_id"] == did
            )
            assert peer["shared_devices"][0]["last_seen_at"] > 0
            assert (
                detail["player"]["device_count"]
                == detail["player"]["shared_device_user_count"]
                == 1
            )
        assert players.players(did, "shared_ip", 10, 0)["total"] == 2
        _assert_public(await c.get("/claim/status", headers=_headers(PROXY, "CA")))
        assert _detail("202")["player"]["related_user_count"] == 1
        assert _detail("202")["player"]["shared_ip_user_count"] == 1


async def test_preauth_readonly_recent_five_and_verified_status_consumption(
    monkeypatch,
):
    db.upsert_verified_user(discord_id="1", username="a", display_name="A")
    db.reset_cache()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as c:
        c.cookies.set("claim_session", sign_claim_cookie("claim_session", "unverified"))
        with monkeypatch.context() as readonly:
            readonly.setattr(
                db,
                "connect",
                MagicMock(side_effect=AssertionError("guest write connection")),
            )
            for i in [1, 2, 3, 4, 5, 1, 6]:
                response = await c.get(
                    "/claim/", headers=_headers(f"10.0.0.{i}", "JP", "a" * 300)
                )
                assert response.status_code == 200
            assert (await c.get("/claim/status")).json()["needs_reverify"]
        assert 512 < len(c.cookies["kasu_claim_preauth"]) < 3800
        c.cookies.set("claim_session", sign_claim_cookie("claim_session", "1"))
        for _ in range(2):
            _assert_public(await c.get("/claim/status", headers=_headers(HOME, "CN")))
            assert "kasu_claim_preauth" not in c.cookies
    records = _detail("1")["ip_records"]
    archived = [r for r in records if r["last_source"] == "pre_auth"]
    assert {r["ip"] for r in archived} == {f"10.0.0.{i}" for i in (1, 3, 4, 5, 6)}
    assert all(r["last_ua"] == "a" * 160 and r["hit_count"] == 1 for r in archived)


async def test_invalid_cookies_and_failed_action_do_not_replay():
    db.upsert_verified_user(discord_id="1", username="a", display_name="A")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as c:
        denied = await c.post("/claim/redeem", json={"code": "missing"})
        assert denied.status_code == 401 and "kasu_claim_did" in denied.cookies
        await c.get("/claim", headers=_headers(PROXY, "CA"))
        c.cookies.set("claim_session", sign_claim_cookie("claim_session", "1"))
        failed = await c.post("/claim/pools/missing/join")
        assert failed.status_code == 404 and "kasu_claim_preauth" not in c.cookies
        c.cookies.clear()
        await c.get("/claim", headers=_headers(HOME, "CN"))
        spoof = c.cookies["kasu_claim_preauth"] + "x"
        invalid_device = c.cookies["kasu_claim_did"] + "x"
        headers = {
            "Cookie": f"claim_session={sign_claim_cookie('claim_session', '1')}; kasu_claim_preauth={spoof}; kasu_claim_did={invalid_device}"
        }
        response = await c.get("/claim/status", headers=headers)
        _assert_public(response)
        assert read_claim_cookie(
            "kasu_claim_did", response.cookies["kasu_claim_did"], 180 * 86400
        )
    (record,) = _detail("1")["ip_records"]
    assert (record["ip"], record["hit_count"]) == (PROXY, 1)


def test_status_metadata_backfill_and_device_throttle():
    db.upsert_verified_user(discord_id="1", username="a", display_name="A")
    with db.connect() as conn, conn:
        record_user_ip_in_tx(conn, "1", HOME, "claim_status", 100, device_id="did_a")
        for now in (101, 102, 3699, 3700):
            record_user_ip_in_tx(
                conn,
                "1",
                HOME,
                "claim_status",
                now,
                country="CN",
                user_agent=MAC,
                device_id="did_a",
            )
        ip = conn.execute("SELECT * FROM user_ip_records").fetchone()
        device = conn.execute("SELECT * FROM user_device_records").fetchone()
        assert (ip["country"], ip["last_ua"], ip["last_seen_at"], ip["hit_count"]) == (
            "CN",
            MAC,
            101,
            2,
        )
        assert (
            device["last_country"],
            device["last_ua"],
            device["last_seen_at"],
            device["hit_count"],
        ) == ("CN", MAC, 3700, 2)


async def test_api_ip_cache_ws_and_simulation(monkeypatch):
    db.upsert_verified_user(discord_id="1", username="one", display_name="One")
    token = db.ensure_user_personal_token(discord_id="1")
    assert token["key"].startswith("sk-kasu-")
    auth = {"Authorization": "Bearer " + token["key"]}
    monkeypatch.setattr(model_discovery, "get_models", AsyncMock(return_value=[]))
    spy = MagicMock(wraps=record_user_ip_in_tx)
    monkeypatch.setattr(enforcer, "record_user_ip_in_tx", spy)
    players.simulate(token, "gemini-test")
    req = _request(HOME, authorization=auth["Authorization"])
    with pytest.raises(HTTPException) as denied:
        enforcer.acquire_token_lease(req, "gemini-test", simulate=True)
    assert denied.value.status_code in (403, 429)
    spy.assert_not_called()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        for path in ("/v1/models", "/v1/models", "/v1beta/models"):
            _assert_public(
                await c.get(
                    path, headers={**auth, **_headers(HOME, "CN", "SillyTavern/1.3")}
                )
            )
        spy.assert_called_once()
        (record,) = _detail("1")["ip_records"]
        assert (
            record["ip"],
            record["country"],
            record["last_source"],
            record["hit_count"],
        ) == (HOME, "CN", "api_call", 1)
        assert record["ua_summary"] == "SillyTavern"
        with monkeypatch.context() as cached:
            cached.setattr(
                db,
                "connect",
                MagicMock(side_effect=AssertionError("cached footprint opened SQLite")),
            )
            enforcer._record_api_ip(req, "1", record["last_seen_at"] + 3599)
        _assert_public(
            await c.get(
                "/v1beta/models", headers={**auth, **_headers(PROXY, "CA", "node")}
            )
        )
        assert spy.call_count == 2
        enforcer.authenticate_connection(req, now_ts=record["last_seen_at"] + 3600)
        assert spy.call_count == 3
        ws = WebSocket(
            {**req.scope, "type": "websocket", "client": ("192.0.2.1", 123)},
            AsyncMock(),
            AsyncMock(),
        )
        assert is_api_key_authorized(ws)
        assert spy.call_count == 4
        assert _detail("1")["player"]["distinct_ip_count"] == 3
        spy.side_effect = sqlite3.OperationalError("busy")
        _assert_public(
            await c.get("/v1/models", headers={**auth, **_headers("192.0.2.2", "US")})
        )
        assert spy.call_count == 5


def test_out_of_order_backfill_and_empty_values():
    db.upsert_verified_user(
        discord_id="1", username="a", display_name="A", now_ts=200, client_ip=HOME
    )
    with db.connect() as conn, conn:
        record_user_ip_in_tx(conn, "1", PROXY, "pre_auth", 100)
        record_user_ip_in_tx(
            conn, "1", HOME, "pre_auth", 90, country="CN", user_agent="curl/8"
        )
        record_user_ip_in_tx(conn, "1", HOME, "api_call", 150)
        assert tuple(
            conn.execute("SELECT last_ip,last_ip_at FROM verified_users").fetchone()
        ) == (HOME, 200)
        row = conn.execute(
            "SELECT * FROM user_ip_records WHERE ip=?", (HOME,)
        ).fetchone()
        assert (row["first_seen_at"], row["last_seen_at"], row["last_source"]) == (
            90,
            200,
            "oauth_callback",
        )
        assert (row["country"], row["last_ua"]) == ("CN", "curl/8")


def test_shared_exit_keeps_every_peer_and_deduplicates_overlapping_devices():
    for uid in map(str, range(20)):
        db.upsert_verified_user(
            discord_id=uid,
            username=uid,
            display_name=uid,
            client_ip=PROXY,
            country="CA",
            device_id="did_shared" if uid in ("1", "2") else "",
        )
    result = players.players("CA", "shared_ip", 30, 0)
    assert result["total"] == 20
    assert all(
        p["related_user_count"] == p["shared_ip_user_count"] == 19
        for p in result["items"]
    )
    detail = _detail("1")
    assert len(detail["shared_ip_accounts"]) == 19
    assert detail["player"]["shared_device_user_count"] == 1
