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


def balance(model=C):
    return next(
        row for row in pool.snapshot(admin=True)["models"] if row["model"] == model
    )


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
    assert UID in pool.ge_users(time.time())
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
    assert acquire(player, simulate=True).public_batch_id
    simulated = players.simulate(db.get_managed_token(player), C)
    assert (
        simulated["funding_source"] == "public_pool"
        and simulated["remaining_in_source"] == 4
    )
    lease = acquire(player)
    assert balance()["remaining"] == 3
    lease.settle(False)
    lease.settle(True)
    assert balance()["remaining"] == 4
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
    grant = acquire(player)
    assert grant.grant_id
    grant.settle(True)
    base = acquire(player)
    assert base.funded_by_base
    base.settle(True)
    public = acquire(player, C + "-抗截断:xhigh")
    assert public.public_batch_id and not public.funded_by_base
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
        pool.add(pool.Credit(model=model, amount=5, expires_at=None))
    setting = {limit: 1}
    pool.configure(
        pool.Settings(**({"model_limits": {C: setting}} if model_only else setting))
    )
    now = time.time()
    lease = acquire(player, now_ts=now)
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
    note = pool.snapshot()["donations"][0]
    assert note["note"] == "🌊" * 20 and "discord_id" not in note
    assert not pool.snapshot(now_ts=note["created_at"] + 86400)["donations"]
    assert not pool.snapshot(now_ts=lottery.quota_day_end(note["created_at"]))["models"]
    pool.hide_note(note["id"])
    assert not pool.snapshot()["donations"] and balance()["remaining"] == 1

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
    assert not pool.snapshot()["models"]


@pytest.mark.asyncio
async def test_claim_donate(player):
    db.update_unified_token(player, {"quota_requests": 2, "allowed_models": [C]})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        url = "/claim/public-pool/donate"
        payload = {"model": C, "amount": 1, "note": "<img src=x>"}
        result = await client.post(url, json=payload)
        assert result.status_code == 200
        data = result.json()["status"]["public_pool"]
        assert data["donatable"] == [{"model": C, "max": 1}]
        assert data["donations"][0]["note"] == payload["note"]
        assert (
            await client.post(url, json={**payload, "note": "云" * 21})
        ).status_code == 400
        db.revoke_verified_user(UID)
        assert (await client.post(url, json=payload)).status_code == 403
        assert not pool.available_models(enforcer.get_request_policy(req(player)))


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

    async def disconnected():
        yield "data: {}"
        raise ConnectionError

    with pytest.raises(ConnectionError):
        async for _ in enforcer.wrap_gemini_sse_with_lease(
            disconnected(), acquire(player)
        ):
            pass
    assert balance()["inflight"] == 0 and balance()["remaining"] == 1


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
