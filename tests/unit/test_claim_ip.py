"""Claim peer trust, IP history migration and low-frequency session updates."""

import sqlite3
import time
from contextlib import closing
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import Request

from aistudio_api.api.app import main
from aistudio_api.api.routes_claim import (
    _resolve_client_ip,
    build_claim_status,
    sign_claim_cookie,
)
from aistudio_api.distribution import lottery, players
from aistudio_api.distribution.store import distribution_store as db


def _request(peer, **headers):
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/claim/status",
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
    assert _resolve_client_ip(_request(peer, **headers)) == "2001:db8::1"
    headers["cf-connecting-ip"] = " "
    assert _resolve_client_ip(_request(peer, **headers)) == "10.1.2.3"
    del headers["x-real-ip"]
    assert _resolve_client_ip(_request(peer, **headers)) == "192.168.2.1"
    headers["cf-connecting-ip"] = "invalid" * 15
    assert _resolve_client_ip(_request(peer, **headers)) == "unknown"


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
    headers = dict.fromkeys(
        ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"), "10.0.0.1"
    )
    assert _resolve_client_ip(_request(peer, **headers)) == expected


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
        "X-Forwarded-For": "203.0.113.5",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server), base_url="http://test"
    ) as c:
        response = await c.get("/claim/status", headers=headers)
        assert response.json()["verified"]
        assert "203.0.113." not in response.text
    with db.connect() as conn:
        assert conn is not None
        assert (
            conn.execute("SELECT last_ip FROM verified_users").fetchone()[0]
            == "203.0.113.4"
        )


def test_old_distribution_migrates_twice_and_status_backfills_hourly():
    with closing(sqlite3.connect(db.db_path())) as conn:
        conn.executescript("""
            CREATE TABLE verified_users(discord_id TEXT PRIMARY KEY, username TEXT,
                display_name TEXT, roles_json TEXT, verified_at REAL, updated_at REAL);
            INSERT INTO verified_users VALUES('1','a','A','[]',unixepoch(),unixepoch());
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
            assert {"idx_lottery_entries_ip", "idx_user_ip_records_ip"} <= {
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
