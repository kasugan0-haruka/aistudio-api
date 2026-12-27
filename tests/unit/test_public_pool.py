"""Public pool tests use a temporary store, generated identities and no upstream calls."""

from __future__ import annotations

import itertools
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

from aistudio_api.api import routes_claim, routes_distribution
from aistudio_api.api.app import app
from aistudio_api.api.state import runtime_state
from aistudio_api.application import model_catalog
from aistudio_api.distribution import (
    call_journal,
    capacity,
    enforcer,
    ge_channel,
    issuance,
    lottery,
    players,
    public_pool as pool,
)
from aistudio_api.distribution.store import distribution_store as db
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery

C = "gemini-4-carbon"
H = "gemini-4-hydrogen"
UID = "111222333444555666"


@pytest.fixture()
def player(tmp_path, monkeypatch):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ge_channel, "sync_keys_to_ge", lambda: None)
    monkeypatch.setattr(capacity, "_ge_admin", lambda: None)
    monkeypatch.setattr(routes_claim, "get_session_discord_id", lambda _: UID)
    enforcer.reset_enforcer_state()
    db.upsert_verified_user(
        discord_id=UID, username="player", display_name="<b>玩家</b>"
    )
    token = db.ensure_user_personal_token(discord_id=UID)
    yield token["key"]
    enforcer.reset_enforcer_state()


def req(player, method="POST"):
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/v1/models",
            "query_string": b"",
            "headers": [(b"x-goog-api-key", player.encode())],
        }
    )


def acquire(player, model=C, **kwargs):
    return enforcer.acquire_token_lease(req(player), model, **kwargs)


def gift(n=1, model=C, note=""):
    pool.donate(UID, pool.Donation(amount=n, model=model, note=note))


def claim(n=1, model=C, **kwargs):
    pool.claim(UID, pool.Claim(model=model, amount=n), **kwargs)


@pytest.fixture()
def helium_catalog(monkeypatch):
    monkeypatch.setattr(
        model_discovery,
        "_cached_models",
        [
            {"id": "gemini-helium", "aliases": ["featured-helium", "omni"]},
            {"id": "gemini-robotics-er-2-preview", "aliases": ["featured-robotics"]},
            {"id": "omni", "aliases": ["omni-featured"]},
        ],
    )
    monkeypatch.setattr(model_discovery, "_cached_by_id", {})
    model_discovery._rebuild_model_index()
    monkeypatch.setattr(
        model_catalog,
        "get_configured_model_catalog",
        lambda: {"include_models": ["gemini-*"], "exclude_models": ["*robotics*"]},
    )
    monkeypatch.setattr(ge_channel, "cached_model_ids", set)


@pytest.mark.parametrize("pattern", ["*helium*", "*"])
def test_donatable_uses_exposed_primary_models(player, helium_catalog, pattern):
    db.update_unified_token(player, {"quota_requests": 4, "allowed_models": [pattern]})
    assert "featured-helium" in model_discovery.cached_model_ids()
    assert model_discovery.canonical_model_id("omni") == "omni"  # Primary ID wins.
    assert pool.snapshot(UID)["donatable"] == [
        {"model": "gemini-helium", "max": 4, "public_max": 0, "own_max": 4}
    ]
    assert pool._candidates(
        [{"allowed_models": ["featured-helium"], "model_quotas": {"omni": 1}}],
        ["featured-robotics", "gemini-robotics-er-2-preview"],
    ) == ["gemini-helium"]


def test_pool_alias_writes_use_primary_model(player, helium_catalog):
    alias, model = "featured-helium", "gemini-helium"
    db.update_unified_token(player, {"quota_requests": 2, "allowed_models": [model]})
    gift(model=alias, note="加油")
    pool.add(pool.Credit(model=alias, amount=2))
    claim(3, alias)
    assert pool.Claim(model="models/FEATURED-HELIUM-流式", amount=1).model == model
    assert balance(model)["used"] == 3
    assert pool.snapshot()["notes"][0]["model"] == model
    grants = db.list_active_grants_for_user(UID)
    assert grants and all(g["allowed_models"] == [model] for g in grants)
    with db.connect() as conn:
        for table in ("public_donations", "public_claims", "public_batches"):
            rows = conn.execute(f"SELECT DISTINCT model FROM {table}")
            assert [r[0] for r in rows] == [model]


def configure_window():
    pool.configure(
        pool.Settings(
            ungrouped_policy=pool.ClaimPolicy(window_minutes=10, window_limit=7)
        )
    )


def test_legacy_pool_defaults_and_disabled_limits(player):
    issuance.save_setting(
        "public_pool",
        {"enabled": True, "rpm_limit": 0, "max_concurrency": 14, "model_limits": {}},
    )
    data = pool.snapshot(admin=True)
    assert data["groups"] == [] and data["max_concurrency"] == 14
    assert data["ungrouped_policy"] == {
        "window_minutes": 10,
        "window_limit": 7,
        "hold_limit": 10,
    }
    pool.add(pool.Credit(model=C, amount=30, expires_at=time.time() + 3600))
    claim(3)
    item = pool.snapshot(UID)["models"][0]
    assert item["group_id"] is None and item["group_name"] == "未分组"
    assert (
        item["claim_quota"]["limit"] == 7
        and item["claim_quota"]["remaining"] == 4
        and item["holding"]["limit"] == 10
        and item["holding"]["held"] == 3
    )
    pool.configure(pool.Settings(ungrouped_policy=pool.ClaimPolicy()))
    for _ in range(7):
        claim(3)
    item = pool.snapshot(UID)["models"][0]
    assert item["claim_quota"] is item["holding"] is None
    for minutes, limit in [(0, 1), (10, 0)]:
        pool.configure(
            pool.Settings(
                groups=[
                    pool.PublicPoolGroup(
                        name="不限",
                        models=[C],
                        window_minutes=minutes,
                        window_limit=limit,
                    )
                ]
            )
        )
        claim(3)
        assert pool.snapshot(UID)["models"][0]["claim_quota"] is None


async def test_group_claim_status_and_shared_limits(player):
    now = time.time()
    group = pool.PublicPoolGroup(
        name="双模型", models=[C, H, C], window_minutes=4, window_limit=4, hold_limit=5
    )
    assert group.models == [C, H] and group.id.startswith("pgrp_")
    pool.configure(pool.Settings(groups=[group]))
    other = "gemini-4-neon"
    for model in [C, H, other]:
        pool.add(pool.Credit(model=model, amount=12, expires_at=now + 3600))
    claim(3, C, now_ts=now)
    claim(1, H, now_ts=now)
    claim(3, other, now_ts=now)
    with pytest.raises(
        HTTPException, match=r"双模型.*4 分钟内最多领取 4 次.*还可领 0 次.*约 1 秒"
    ) as exc:
        claim(1, C, now_ts=now + 239)
    assert exc.value.status_code == 429
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        status = (await client.get("/claim/status")).json()["public_pool"]
    items = {r["model"]: r for r in status["models"]}
    for model in [C, H]:
        item = items[model]
        assert (item["group_id"], item["group_name"]) == (group.id, group.name)
        quota = item["claim_quota"]
        assert 0 < quota.pop("reset_in_seconds") <= 240
        assert quota == {
            "window_minutes": 4,
            "window_seconds": 240,
            "limit": 4,
            "used": 4,
            "remaining": 0,
        }
        assert item["holding"] == {
            "bucket": group.name,
            "limit": 5,
            "held": 4,
            "remaining": 1,
        }
    assert (
        items[other]["claim_quota"]["limit"] == 7
        and items[other]["claim_quota"]["used"] == 3
        and items[other]["holding"]["limit"] == 10
        and items[other]["holding"]["held"] == 3
    )
    with pytest.raises(
        HTTPException, match=r"双模型.*最多持有 5 次.*已持有 4 次.*还可领 1 次"
    ) as exc:
        claim(3, H, now_ts=now + 240)
    assert exc.value.status_code == 400
    claim(1, H, now_ts=now + 240)


def test_scheduled_topup_and_no_retroactive_drop(player, monkeypatch):
    reset = lottery.quota_day_end(time.time())
    drop = reset + 60
    ge = "ge/" + C
    synced = []
    monkeypatch.setattr(ge_channel, "sync_keys_to_ge", lambda: synced.append(True))
    group = pool.PublicPoolGroup(
        name="每日",
        models=[C, H, ge],
        daily_amount=8,
        model_amounts={H: 4, ge: 2},
        auto_drop_enabled=True,
    )
    settings = pool.Settings(groups=[group])
    pool.configure(settings, now_ts=reset - 600)
    pool.add(pool.Credit(model=C, amount=3, expires_at=None))
    pool.add(pool.Credit(model=H, amount=2, expires_at=reset))
    assert pool.tick_public_pool_scheduler(drop - 1) == []
    status = routes_claim.build_claim_status(req(player), now_ts=drop)["public_pool"]
    assert {r["model"]: r["remaining"] for r in status["models"]} == {C: 8, H: 4, ge: 2}
    assert synced == [True]
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM public_batches WHERE created_at=?", (drop,)
        ).fetchall()
        assert {r["model"]: r["amount"] for r in rows} == {C: 5, H: 4, ge: 2}
        assert all(r["expires_at"] == reset + 86400 for r in rows)
    claim(3, now_ts=drop + 1)
    pool.configure(settings, now_ts=drop + 2)
    assert pool.tick_public_pool_scheduler(drop + 3) == []
    stock = pool.snapshot(admin=True, now_ts=drop + 3)["models"]
    assert next(r for r in stock if r["model"] == C)["remaining"] == 5
    # Changing the hour or enabling an overdue group never backfills that evening.
    late = reset + 9000
    new = pool.PublicPoolGroup(
        name="晚场", models=["gemini-4-neon"], daily_amount=9, auto_drop_enabled=True
    )
    settings.groups.append(new)
    pool.configure(settings, now_ts=late)
    assert pool.tick_public_pool_scheduler(late) == []
    assert all(g["last_drop_date"] for g in pool.limits()["groups"])
    new.drop_time_bjt = "18:00"
    pool.configure(settings, now_ts=late + 86400)
    assert pool.tick_public_pool_scheduler(late + 86400) == [group.id]
    assert pool.tick_public_pool_scheduler(late + 2 * 86400) == [group.id, new.id]


def test_claim_split_merge_rolling_quota_and_return(player):
    configure_window()
    now = lottery.quota_day_end(time.time())
    end = now + 86400
    early = now + 3600
    pool.add(pool.Credit(model=C, amount=16, expires_at=None))
    pool.add(pool.Credit(model=C, amount=2, expires_at=early))
    claim(1, now_ts=now)
    claim(3, now_ts=now + 1)
    grants = db.list_active_grants_for_user(UID, now_ts=now + 1)
    assert len(grants) == 2
    assert not issuance.batches(10)["items"]
    assert all(
        g["source_type"] == g["source_id"] == "public_pool"
        and g["batch_id"] == "batch_public_pool"
        and g["allowed_models"] == [C]
        for g in grants
    )
    assert {g["expires_at"]: g["quota_requests"] for g in grants} == {early: 2, end: 2}
    assert pool.snapshot(UID)["donatable"] == [
        {"model": C, "max": 4, "public_max": 4, "own_max": 0}
    ]
    with pytest.raises(HTTPException, match="纯放回公共池额度") as err:
        gift(note="不能循环留言")
    assert err.value.status_code == 400
    assert balance()["remaining"] == 14
    gift(3)
    (remaining,) = db.list_active_grants_for_user(UID)
    assert remaining["expires_at"] == end and remaining["quota_requests"] == 1
    with db.connect() as conn:
        returned = conn.execute(
            "SELECT amount,expires_at,donation_id FROM public_batches WHERE grant_id IS NOT NULL ORDER BY id"
        )
        assert [tuple(r) for r in returned] == [(2, early, None), (1, end, None)]
        assert not conn.execute("SELECT 1 FROM public_donations").fetchone()
        assert not conn.execute("SELECT 1 FROM public_notes").fetchone()
    claim(3, now_ts=now + 2)
    with pytest.raises(HTTPException, match="10 分钟内最多领取 7 次") as err:
        claim(now_ts=now + 599)
    assert err.value.status_code == 429 and "约 1 秒" in err.value.detail
    assert balance()["remaining"] == 14
    assert pool.snapshot(UID, now_ts=now + 600)["models"][0]["claim_quota"] == {
        "limit": 7,
        "window_seconds": 600,
        "window_minutes": 10,
        "used": 6,
        "remaining": 1,
        "reset_in_seconds": 1,
    }
    claim(now_ts=now + 600)
    assert (
        pool.snapshot(UID, now_ts=now + 1200)["models"][0]["claim_quota"]["remaining"]
        == 7
    )


def test_claim_after_revocation_uses_new_grant_and_records_ip(player):
    pool.add(pool.Credit(model=C, amount=4))
    claim(client_ip="192.0.2.8")
    (old,) = db.list_active_grants_for_user(UID)
    assert db.delete_grant(old["id"])
    claim(3)
    (new,) = db.list_active_grants_for_user(UID)
    assert new["id"] != old["id"] and new["quota_requests"] == 3
    assert pool.snapshot(UID)["models"][0]["claim_quota"]["used"] == 4
    assert pool.list_claims("all")["total_amount"] == 4
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT claim_ip FROM public_claims ORDER BY id LIMIT 1"
            ).fetchone()[0]
            == "192.0.2.8"
        )


def balance(model=C):
    return next(
        row for row in pool.snapshot(admin=True)["models"] if row["model"] == model
    )


def test_main_holding_shared_across_pg_ge_including_reservations(player):
    now = time.time()
    models = [
        prefix + name
        for prefix in ("", "ge/")
        for name in (C, H, "gemini-4-neon", "gemini-helium")
    ]
    pool.configure(
        pool.Settings(
            groups=[pool.PublicPoolGroup(name="主力模型", models=models, hold_limit=10)]
        )
    )
    for model in models:
        pool.add(pool.Credit(model=model, amount=10, expires_at=now + 3600))
    claim(3, C, now_ts=now)
    for i, model in enumerate(models[1:]):
        claim(1, model, now_ts=now if i < 4 else now + 600)

    lease = acquire(player, C)
    status = pool.snapshot(UID, now_ts=now + 600)
    assert all(
        row["holding"]
        == {"bucket": "主力模型", "held": 10, "limit": 10, "remaining": 0}
        for row in status["models"]
    )
    assert next(r for r in status["donatable"] if r["model"] == C)["public_max"] == 2
    with pytest.raises(
        HTTPException, match=r"主力模型.*10 次.*已持有 10 次.*还可领 0 次.*放回"
    ) as err:
        claim(1, "ge/" + H, now_ts=now + 600)
    assert err.value.status_code == 400
    with pytest.raises(HTTPException, match="额度不足"):
        gift(3)
    gift(2)
    with pytest.raises(HTTPException, match=r"已持有 8 次.*还可领 2 次"):
        claim(3, H, now_ts=now + 600)
    lease.settle(True)
    claim(3, H, now_ts=now + 600)
    assert balance(H)["remaining"] == 6


def test_other_holding_shared_with_custom_models_and_independent_of_main(player):
    now = time.time()
    pg, ge, custom = "gemini-4-argon", "ge/gemini-4-argon", "donor/gemini-4-carbon"
    pool.configure(
        pool.Settings(
            groups=[pool.PublicPoolGroup(name="主力模型", models=[C], hold_limit=10)],
            ungrouped_policy=pool.ClaimPolicy(hold_limit=20),
        )
    )
    for model in (pg, ge, custom, C):
        pool.add(pool.Credit(model=model, amount=25, expires_at=now + 7200))
    for offset, model in [(0, pg), (600, ge)]:
        for n in (3, 3, 1):
            claim(n, model, now_ts=now + offset)
    for n in (3, 1, 1):
        claim(n, custom, now_ts=now + 1200)
    now += 1800
    with pytest.raises(
        HTTPException, match=r"未分组.*20 次.*已持有 19 次.*还可领 1 次"
    ) as err:
        claim(3, ge, now_ts=now)
    assert err.value.status_code == 400
    claim(1, custom, now_ts=now)
    with pytest.raises(HTTPException, match=r"已持有 20 次.*还可领 0 次"):
        claim(1, pg, now_ts=now)
    claim(3, C, now_ts=now)
    space = {
        r["model"]: r["holding"]["remaining"]
        for r in pool.snapshot(UID, now_ts=now)["models"]
    }
    assert space == {pg: 0, ge: 0, custom: 0, C: 7}
    gift(3, custom)
    claim(3, ge, now_ts=now)
    assert balance(custom)["remaining"] == 22


def test_holding_excludes_expired_revoked_and_personal_grants(player):
    pool.configure(pool.Settings(ungrouped_policy=pool.ClaimPolicy(hold_limit=10)))
    now = time.time()
    issuance.direct(
        issuance.Direct(player_identifiers=[UID], quota_requests=50, allowed_models=[C])
    )
    pool.add(pool.Credit(model=C, amount=3, expires_at=now + 600))
    pool.add(pool.Credit(model=C, amount=12, expires_at=now + 3600))
    claim(3, now_ts=now)
    claim(3, now_ts=now)
    revoked = next(
        g for g in db.list_active_grants_for_user(UID) if g["expires_at"] == now + 3600
    )
    assert db.delete_grant(revoked["id"])
    assert pool.snapshot(UID, now_ts=now + 599)["models"][0]["holding"]["held"] == 3
    for n in (3, 3, 1):
        claim(n, now_ts=now + 600)
    assert pool.snapshot(UID, now_ts=now + 600)["models"][0]["holding"]["held"] == 7


def test_claim_validation_rollback_and_concurrency(player):
    pool.add(pool.Credit(model=C, amount=2))
    for invalid in (True, 1.0, 0, 2, 4):
        with pytest.raises(ValidationError):
            pool.Claim(model=C, amount=invalid)
    with pytest.raises(HTTPException, match="剩余额度不足"):
        claim(3)
    assert balance()["remaining"] == 2 and not db.list_active_grants_for_user(UID)
    pool.configure(pool.Settings(enabled=False))
    with pytest.raises(HTTPException, match="公共池已暂停"):
        claim()
    configure_window()
    db.update_unified_token(player, {"unlimited_quota": True})
    with pytest.raises(HTTPException, match="常驻畅享"):
        claim()
    db.update_unified_token(player, {"unlimited_quota": False})
    pool.add(pool.Credit(model=H, amount=20))

    def attempt(_):
        try:
            claim(3, H)
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=5) as executor:
        assert sorted(executor.map(attempt, range(5))) == [200, 200, 429, 429, 429]
    claim()
    assert balance()["remaining"] == 1 and balance(H)["remaining"] == 14
    assert pool.snapshot(UID)["models"][0]["claim_quota"]["used"] == 7


def test_public_notes_migration_only_once(player):
    now = time.time()
    with db.connect() as conn, conn:
        conn.execute("DELETE FROM admin_settings WHERE name='public_notes_migrated'")
        conn.execute(
            "INSERT INTO public_donations VALUES(1,?,?,1,?,'旧留言',?)",
            (UID, C, now, now + 86400),
        )
    db.reset_cache()
    (note,) = pool.list_notes(q=UID)
    assert note["content"] == "旧留言" and note["author"] == "<b>玩家</b>"
    assert note["expires_at"] == now + 86400
    pool.delete_note(note["id"])
    db.reset_cache()
    assert not pool.list_notes()


def test_patterns():
    for channel, level, sep in itertools.product(
        ("流式", "假流式", "抗截断", "stream", "fake", "nt"),
        ("none", "minimal", "low", "medium", "high", "xhigh"),
        ":-",
    ):
        for raw in (f"{C}-{channel}{sep}{level}", f"models/{C}{sep}{level}-{channel}"):
            assert enforcer.matches_model_patterns([C], raw)
            assert call_journal.base_model(raw) == C
            assert not enforcer.matches_model_patterns(["ge/*"], raw)
    assert enforcer.matches_model_patterns(["gemini-helium"], "gemini-helium-xhigh")
    assert not enforcer.matches_model_patterns([C], "ge/" + C)
    assert enforcer.matches_model_patterns([C + "-流式"], C + "-流式:xhigh")


@pytest.mark.asyncio
async def test_catalog_and_models(player, monkeypatch):
    discovered = [
        {
            "id": name,
            "supportedGenerationMethods": ["generateContent"],
            "thinkingLevels": ["XHIGH"],
        }
        for name in (C, H)
    ]
    monkeypatch.setattr(
        model_discovery, "get_models", AsyncMock(return_value=discovered)
    )
    monkeypatch.setattr(
        ge_channel,
        "list_models",
        AsyncMock(
            return_value=[
                {"id": "ge/" + C + suffix}
                for suffix in ("（不支持工具调用）", "-stream", "")
            ]
        ),
    )
    catalog = await routes_distribution.get_available_models_catalog(runtime_state)
    assert [i["id"] for i in catalog["items"]] == [C, H, "ge/" + C]
    db.update_unified_token(player, {"allowed_models": [H]})
    pool.add(pool.Credit(model=C + "-假流式-low", amount=1))
    with pytest.raises(HTTPException):
        enforcer.check_model_allowed(req(player, "GET"), C)
    with pytest.raises(HTTPException):
        acquire(player)
    claim()
    enforcer.check_model_allowed(req(player, "GET"), C + "-nt")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        for path, key, field in [
            ("/v1/models", "data", "id"),
            ("/v1beta/models", "models", "name"),
        ]:
            response = await client.get(path, headers={"x-goog-api-key": player})
            assert response.status_code == 200
            ids = {r[field].removeprefix("models/") for r in response.json()[key]}
            assert {C, C + "-假流式", C + ":xhigh"} <= ids
            assert H not in ids
    lease = acquire(player, C + "-假流式-low")
    assert not enforcer.filter_model_items(req(player, "GET"), [{"id": C}])
    lease.settle(True)
    assert balance()["used"] == 1
    pool.add(pool.Credit(model="ge/" + C, amount=1))
    assert not enforcer.filter_model_items(req(player, "GET"), [{"id": "ge/" + C}])
    claim(model="ge/" + C)
    assert enforcer.filter_model_items(
        req(player, "GET"), [{"id": "ge/" + C + "（不支持工具调用）"}]
    )


def test_admin_expiry_clear_and_faults(player):
    now = time.time()
    assert pool.Credit(model=C, amount=5).expires_at == lottery.quota_day_end(now)
    for n in (0, -1, 1.2, True):
        with pytest.raises(ValidationError):
            pool.Credit(model=C, amount=n)
    pool.add(pool.Credit(model=C, amount=3, expires_at=now + 60))
    pool.add(pool.Credit(model=C, amount=1, expires_at=None))
    debt = capacity.liabilities(C, [], list(pool.obligations(now)))
    assert debt["outstanding_total"] == debt["public_pool_unspent"] == 4
    assert pool.snapshot(now_ts=now + 60)["models"][0]["remaining"] == 1
    with pytest.raises(HTTPException):
        acquire(player)
    assert not players.simulate(db.get_managed_token(player), C)["allowed"]
    claim()
    assert acquire(player, simulate=True).grant_id
    simulated = players.simulate(db.get_managed_token(player), C)
    assert (
        simulated["funding_source"] == "public_pool"
        and simulated["remaining_in_source"] == 1
    )
    lease = acquire(player)
    assert balance()["remaining"] == 3
    lease.settle(False)
    lease.settle(True)
    assert balance()["remaining"] == 3
    guard = enforcer.LeaseGuard(acquire(player))
    del guard
    assert balance()["inflight"] == 0
    lease = acquire(player)
    pool.clear(C)
    assert not pool.snapshot()["models"]
    pool.add(pool.Credit(model=C, amount=1))
    assert balance()["remaining"] == 1
    lease.settle(True)
    assert balance()["used"] == 0
    with pytest.raises(HTTPException):
        acquire(player)
    claim()
    lease = acquire(player)
    with pytest.raises(HTTPException):
        acquire(player)
    lease.release()
    lease.release()
    assert balance()["inflight"] == 0


def test_grant_base_public_order_and_journal(player):
    db.update_unified_token(player, {"quota_requests": 1})
    issuance.direct(
        issuance.Direct(player_identifiers=[UID], quota_requests=1, allowed_models=[C])
    )
    pool.add(pool.Credit(model=C, amount=2))
    claim()
    grant = acquire(player)
    assert grant.grant_id
    grant.settle(True)
    base = acquire(player)
    assert base.funded_by_base
    base.settle(True)
    public = acquire(player, C + "-抗截断:xhigh")
    assert public.grant_id and not public.funded_by_base
    event = {}
    marker = call_journal._current.set({"request_id": "test"})
    try:
        public.settle(succeeded=True)
        public.settle(succeeded=True)
        event = call_journal._current.get()
    finally:
        call_journal._current.reset(marker)
    assert (
        event["settlement_status"] == "charged_public_pool"
        and event["settlement_label"] == "-1 公共池"
    )
    assert balance()["used"] == 1
    assert db.get_managed_token(player)["used_requests"] == 1
    assert db.get_group_daily_used("default", public.date_key) == 3


@pytest.mark.parametrize("model_only", [True, False])
@pytest.mark.parametrize("limit", ["rpm_limit", "max_concurrency"])
def test_pool_limits(player, model_only, limit):
    for model in (C, H):
        pool.add(pool.Credit(model=model, amount=5, expires_at=time.time() + 3600))
        claim(3, model)
    setting = {limit: 1}
    pool.configure(
        pool.Settings(**({"model_limits": {C: setting}} if model_only else setting))
    )
    now = time.time()
    lease = acquire(player, now_ts=now)
    assert balance()["inflight"] == pool.snapshot(admin=True)["inflight"] == 1
    with pytest.raises(HTTPException) as err:
        acquire(player, C + "-nt", now_ts=now + 1)
    assert (
        err.value.status_code == 429
        and err.value.detail["code"] == "public_pool_rate_limited"
    )
    if model_only:
        acquire(player, H, now_ts=now + 1).settle(False)
    else:
        with pytest.raises(HTTPException):
            acquire(player, H, now_ts=now + 1)
    lease.settle(False)
    assert balance()["inflight"] == pool.snapshot(admin=True)["inflight"] == 0
    if limit == "rpm_limit":
        with pytest.raises(HTTPException):
            acquire(player, now_ts=now + 59)
    acquire(player, now_ts=now + 60).settle(True)
    pool.configure(pool.Settings(enabled=False))
    assert not enforcer.filter_model_items(req(player, "GET"), [{"id": C}])
    with pytest.raises(HTTPException):
        acquire(player)


def test_donate_grants_buckets_and_inflight(player):
    now = time.time()
    for lifetime, amount in [(180, 3), (60, 2)]:
        issuance.direct(
            issuance.Direct(
                player_identifiers=[UID],
                allowed_models=[C, H],
                quota_requests=amount,
                model_quotas={C: 2, H: 3},
                expires_at=now + lifetime,
            )
        )
    lease = acquire(player, H)
    assert {i["model"]: i["max"] for i in pool.snapshot(UID)["donatable"]} == {
        C: 3,
        H: 4,
    }
    with pytest.raises(HTTPException):
        gift(4)
    assert not pool.snapshot()["models"]
    gift(2)
    rows = db.list_active_grants_for_user(UID)
    assert [r["used_model_quotas"] for r in rows] == [{C: 1}, {C: 1}]
    lease.settle(True)
    assert [r["used_requests"] for r in db.list_active_grants_for_user(UID)] == [2, 1]
    assert pool.snapshot(now_ts=now + 60)["models"][0]["remaining"] == 1
    assert pool.snapshot(now_ts=now + 180)["models"] == []
    gift(1)
    with pytest.raises(HTTPException):
        gift()
    gift(model=H)
    assert pool.snapshot(UID)["donatable"] == []


def test_mixed_gift_returns_public_first_and_records_only_personal_share(player):
    now = time.time()
    db.update_unified_token(player, {"quota_requests": 2, "allowed_models": [C]})
    issuance.direct(
        issuance.Direct(
            player_identifiers=[UID],
            quota_requests=2,
            allowed_models=[C],
            expires_at=now + 60,
        )
    )
    pool.add(pool.Credit(model=C, amount=9, expires_at=now + 3600))
    for offset in (0, 0, 600):
        claim(3, now_ts=now + offset)
    assert pool.snapshot(UID)["donatable"] == [
        {"model": C, "max": 13, "public_max": 9, "own_max": 4}
    ]
    gift(10, note="只捐了一次")
    (note,) = pool.snapshot()["notes"]
    assert (note["content"], note["amount"]) == ("只捐了一次", 1)
    (personal,) = db.list_active_grants_for_user(UID)
    assert personal["source_type"] == "direct" and personal["used_requests"] == 1
    assert db.get_managed_token(player)["used_requests"] == 0
    with db.connect() as conn:
        (donation,) = conn.execute("SELECT id,amount FROM public_donations")
        assert donation["amount"] == 1
        batches = conn.execute(
            "SELECT amount,expires_at,donation_id FROM public_batches WHERE grant_id IS NOT NULL ORDER BY id"
        )
        assert [tuple(row) for row in batches] == [
            (9, now + 3600, None),
            (1, now + 60, donation["id"]),
        ]


def test_repeated_returns_preserve_quota_panel_totals_and_real_usage(player):
    configure_window()
    pool.add(pool.Credit(model=C, amount=3, expires_at=time.time() + 3600))
    for _ in range(2):
        claim()
        gift()
        assert not db.list_user_active_keys(UID)[0]["active_grants"]
        with pytest.raises(HTTPException):
            acquire(player)
    claim(3)
    acquire(player).settle(True)
    gift(2)
    for _ in range(2):
        claim()
        (grant,) = db.list_user_active_keys(UID)[0]["active_grants"]
        assert (grant["quota_requests"], grant["used_requests"]) == (2, 1)
        gift()
        (grant,) = db.list_user_active_keys(UID)[0]["active_grants"]
        assert (grant["quota_requests"], grant["used_requests"]) == (1, 1)
        assert grant["is_exhausted"]
    with pytest.raises(HTTPException, match="最多领取 7 次"):
        claim()
    assert not pool.snapshot(UID)["donatable"]
    assert balance()["remaining"] == 2


def test_base_reservations_atomicity_and_note(player):
    db.update_unified_token(
        player, {"quota_requests": 4, "model_quotas": {C: 3}, "allowed_models": [C]}
    )
    lease = acquire(player)
    with pytest.raises(HTTPException):
        gift(3)
    with pytest.raises(HTTPException) as err:
        gift(note="🌊" * 21)
    assert err.value.status_code == 400
    gift(note="  " + "🌊" * 20 + "\n\r\0 ")
    note = pool.snapshot()["notes"][0]
    assert note["author"] == "<b>玩家</b>"
    assert note["content"] == "🌊" * 20 and "discord_id" not in note
    assert not pool.snapshot(now_ts=note["created_at"] + 86400)["notes"]
    assert not pool.snapshot(now_ts=lottery.quota_day_end(note["created_at"]))["models"]
    pool.delete_note(note["id"])
    assert not pool.snapshot()["notes"] and balance()["remaining"] == 1

    def attempt(_):
        try:
            gift()
            return 1
        except HTTPException:
            return 0

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert sum(executor.map(attempt, range(4))) == 1
    lease.settle(True)
    assert db.get_managed_token(player)["used_model_quotas"] == {C: 3}
    assert balance()["remaining"] == 2


@pytest.mark.parametrize(
    "invalid", [{"enabled": False}, {"unlimited_quota": True}, {"expires_at": 1}]
)
def test_donor_guard(player, invalid):
    db.update_unified_token(player, {"quota_requests": 10, **invalid})
    assert not pool.snapshot(UID)["donatable"]
    with pytest.raises(HTTPException):
        gift()
    with pytest.raises(HTTPException) as exc:
        claim()
    assert exc.value.status_code == (400 if "unlimited_quota" in invalid else 403)
    assert not pool.snapshot()["models"]


@pytest.mark.asyncio
async def test_claim_donate(player):
    configure_window()
    db.update_unified_token(player, {"quota_requests": 2, "allowed_models": [C]})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/claim/public-pool/donate"
        payload = {"model": C, "amount": 1, "note": "<img src=x>"}
        result = await client.post(url, json=payload)
        assert result.status_code == 200
        data = result.json()["status"]["public_pool"]
        assert data["donatable"] == [
            {"model": C, "max": 1, "public_max": 0, "own_max": 1}
        ]
        assert data["notes"][0]["content"] == payload["note"]
        assert (
            await client.post(url, json={**payload, "note": "云" * 21})
        ).status_code == 400
        response = await client.post(
            "/claim/public-pool/claim", json={"model": C, "amount": 1}
        )
        assert response.status_code == 200
        data = response.json()["status"]["public_pool"]
        assert data["models"][0]["claim_quota"]["remaining"] == 6
        assert data["donatable"] == [
            {"model": C, "max": 2, "public_max": 1, "own_max": 1}
        ]
        assert (await client.post(url, json=payload)).status_code == 400
        back = {**payload, "note": "", "expected_own_amount": 0}
        response = await client.post(url, json=back)
        assert response.status_code == 200
        status = response.json()["status"]
        assert status["public_pool"]["models"][0]["claim_quota"]["remaining"] == 6
        assert not status["active_keys"][0]["active_grants"]
        assert (await client.post(url, json=back)).status_code == 400
        assert db.get_managed_token(player)["used_requests"] == 1
        db.revoke_verified_user(UID)
        assert (await client.post(url, json=payload)).status_code == 403
        assert (
            await client.post(
                "/claim/public-pool/claim", json={"model": C, "amount": 1}
            )
        ).status_code == 403


def test_empty_selection_and_deadlines(player):
    boundary = lottery.quota_day_end(time.time()) + 86400
    assert lottery.quota_day_end(boundary - 1) == boundary
    assert lottery.quota_day_end(boundary) == boundary + 86400
    params = {
        "title": "测试",
        "winner_count": 1,
        "draw_at": boundary - 60,
        "reward_total_requests": 1,
        "allowed_models": [],
    }
    with pytest.raises(ValueError):
        lottery.create_pool(params)
    with pytest.raises(ValidationError):
        issuance.Reward(allowed_models=[], quota_requests=1)
    assert issuance.Reward(
        allowed_models=[], model_quotas={C: 2, H: 0}
    ).allowed_models == [C]
    row = lottery.create_pool({**params, "reward_model_quotas": {C: 1}})
    assert row["allowed_models"] == [C] and row[
        "reward_key_ttl_hours"
    ] == pytest.approx(1 / 60)
    with pytest.raises(ValueError):
        lottery.update_pool(
            row["id"], {"allowed_models": [], "reward_model_quotas": {}}
        )
    edited = lottery.update_pool(row["id"], {"draw_at": boundary + 60})
    assert edited["reward_quota_day"] and edited[
        "reward_key_ttl_hours"
    ] == pytest.approx(24 - 1 / 60)
    fixed = lottery.update_pool(row["id"], {"reward_key_ttl_hours": 0.1})
    assert not fixed["reward_quota_day"] and fixed["reward_key_ttl_hours"] == 0.1


def test_exact_scheduled_expiry_and_instant_opening(player):
    end = lottery.quota_day_end(time.time()) + 86400
    params = {
        "title": "边界",
        "draw_at": end - 60,
        "winner_count": 1,
        "allowed_models": [C],
        "reward_total_requests": 2,
    }
    scheduled = lottery.create_pool(params)
    lottery.join_pool(scheduled["id"], UID)
    lottery.execute_scheduled_draw(scheduled["id"], now_ts=end - 56)
    grants = db.list_active_grants_for_user(UID, now_ts=end - 1)
    assert len(grants) == 1 and grants[0]["expires_at"] == end
    instant = lottery.create_pool(
        {
            **params,
            "mode": "instant",
            "signup_start_at": end + 60,
            "draw_at": end + 180,
            "win_probability": 1.0,
        }
    )
    assert instant["reward_key_ttl_hours"] == pytest.approx(24 - 1 / 60)
    lottery.join_pool(instant["id"], UID, now_ts=end + 90)
    grants = db.list_active_grants_for_user(UID, now_ts=end + 91)
    assert len(grants) == 1 and grants[0]["expires_at"] == end + 86400


@pytest.mark.asyncio
async def test_public_failure_cleanup(player):
    pool.add(pool.Credit(model=C, amount=1))

    claim()

    async def disconnected():
        yield "data: {}"
        raise ConnectionError

    with pytest.raises(ConnectionError):
        async for _ in enforcer.wrap_gemini_sse_with_lease(
            disconnected(), acquire(player)
        ):
            pass
    assert balance()["inflight"] == 0 and balance()["remaining"] == 0
    assert db.list_active_grants_for_user(UID)[0]["used_requests"] == 0


def test_frontend_defaults_and_zero():
    root = Path(__file__).resolve().parents[2] / "web"
    if not shutil.which("node"):
        pytest.skip("Node required for TypeScript utilities")
    script = """
    import assert from 'node:assert/strict'
    import * as b from './src/utils/beijingTime.ts'
    import { rewardModels, baseModels } from './src/utils/distributionModels.ts'
    const now = Date.parse('2026-12-23T15:30:00+08:00')
    assert.deepEqual(b.drawPresets.map(p=>b.buildBeijingQuickPreset(p.key,now)),['2026-12-23T15:45','2026-12-23T15:55','2026-12-23T16:01'])
    const end = Date.parse('2026-12-23T16:00:00+08:00')
    assert.equal(b.getHoursUntilBeijing16('next16',end/1000-360),0.1)
    assert.equal(b.getHoursUntilBeijing16('next16',end/1000),24)
    assert.equal(b.getBeijing16TargetUnix('next16',end+60000),end/1000+86400)
    assert.equal(b.lotteryEffectiveTime('instant','', '2026-12-23T16:01',now/1000),end/1000+60)
    assert.deepEqual(rewardModels([],{}),[])
    assert.deepEqual(rewardModels([],{carbon:1}),['carbon'])
    assert.equal(baseModels([{id:'m-假流式-low'},{id:'m:xhigh'},{id:'m'}]).length,1)
    """
    subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", script],
        cwd=root,
        check=True,
    )
    selector = (root / "src/components/distribution/ModelSelectorField.vue").read_text(
        encoding="utf8"
    )
    assert "computed(() => props.modelValue.includes('*'))" in selector
    assert "!props.modelValue.length" not in selector
    preview = (root / "src/components/issuance/IssuancePreviewCard.vue").read_text(
        encoding="utf8"
    )
    assert "请先选择开放模型以预演容量影响" in preview


@pytest.mark.asyncio
async def test_list_claims_grouping_intervals_no_ip_and_red_flags(player):
    other_uid = "222333444555666777"
    normal_uid = "333444555666777888"
    db.upsert_verified_user(
        discord_id=other_uid, username="runner", display_name="连抢选手"
    )
    db.ensure_user_personal_token(discord_id=other_uid)
    db.upsert_verified_user(
        discord_id=normal_uid, username="casual", display_name="散领玩家"
    )
    db.ensure_user_personal_token(discord_id=normal_uid)

    base = lottery.quota_day_end(time.time()) - 7200
    pool.add(pool.Credit(model=C, amount=200, expires_at=base + 86400))
    pool.add(pool.Credit(model=H, amount=200, expires_at=base + 86400))

    other = "gemini-4-argon"
    pool.add(pool.Credit(model=other, amount=200, expires_at=base + 86400))
    pool.configure(
        pool.Settings(
            ungrouped_policy=pool.ClaimPolicy(
                window_minutes=10, window_limit=7, hold_limit=20
            )
        )
    )

    # UID 1 快速领满 7 次，隔一笔散领后在其它模型慢速领满 7 次。
    for offset, amt, mdl in [
        (0.0, 3, C),
        (1.5, 3, C),
        (5.0, 1, H),
        (705.0, 1, C),
        (1405.0, 3, other),
        (1500.0, 3, other),
        (1525.0, 1, other),
    ]:
        pool.claim(
            UID,
            pool.Claim(model=mdl, amount=amt),
            client_ip="198.51.100.9",
            now_ts=base + offset,
        )

    # UID 2 (other_uid): 两轮慢速抢满 (每轮耗时 90s > 60s)，但两轮紧邻无散领 -> 触发「连续两次抢满」红标，不触发「1分钟抢满」
    for offset, amt in [
        (10.0, 3),
        (40.0, 3),
        (100.0, 1),
        (750.0, 3),
        (780.0, 3),
        (840.0, 1),
    ]:
        pool.claim(
            other_uid,
            pool.Claim(model=C if offset < 750 else other, amount=amt),
            client_ip="203.0.113.7",
            now_ts=base + offset,
        )

    # UID 3 (normal_uid): 随用随领 2 笔共 6 次 -> 无任何红标
    pool.claim(normal_uid, pool.Claim(model=H, amount=3), now_ts=base + 20.0)
    pool.claim(normal_uid, pool.Claim(model=H, amount=3), now_ts=base + 920.0)

    res = pool.list_claims("quota_day", now_ts=base + 2000.0)
    assert res["user_count"] == 3
    assert res["total_amount"] == 15 + 14 + 6
    assert res["red_flagged_user_count"] == 2
    assert res["fast_full_user_count"] == 1
    assert res["consecutive_full_user_count"] == 1

    by_uid = {u["discord_id"]: u for u in res["users"]}

    u1 = by_uid[UID]
    assert u1["total_amount"] == 15 and u1["claim_count"] == 7
    assert [r["amount"] for r in u1["full_rounds"]] == [7, 7]
    assert u1["has_fast_full"] is True and u1["fast_full_count"] == 1
    assert u1["has_consecutive_full"] is False and u1["max_consecutive_full"] == 0
    assert u1["is_red_flagged"] is True
    assert u1["min_interval_sec"] == 1.5
    # 严禁暴露 IP 字段
    assert all("claim_ip" not in item and "ip" not in item for item in u1["claims"])
    # 倒序核验间隔：最后两笔是 1525.0 与 1500.0 -> 间隔 25.0s；最早一笔 interval_prev_sec 为 None
    assert u1["claims"][0]["interval_prev_sec"] == 25.0
    assert u1["claims"][-1]["interval_prev_sec"] is None

    u2 = by_uid[other_uid]
    assert u2["has_fast_full"] is False
    assert u2["has_consecutive_full"] is True
    assert u2["consecutive_full_count"] == 1
    assert u2["max_consecutive_full"] == 2
    assert u2["is_red_flagged"] is True
    # 第二轮首笔应标记 continues_prev_full=True，且距上一轮末笔间隔 650s。
    boundary_claim = next(c for c in u2["claims"] if c["claimed_at"] == base + 750.0)
    assert boundary_claim["continues_prev_full"] is True
    assert boundary_claim["interval_prev_sec"] == 650.0

    u3 = by_uid[normal_uid]
    assert u3["is_red_flagged"] is False
    assert u3["claims"][0]["interval_prev_sec"] == 900.0

    # 验证查询过滤与 HTTP 路由契约
    filtered = routes_distribution.get_public_claims(
        window="all", q="连抢选手", model=C
    )
    assert filtered["user_count"] == 1
    assert filtered["users"][0]["discord_id"] == other_uid
