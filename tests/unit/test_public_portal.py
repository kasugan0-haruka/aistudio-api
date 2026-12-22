"""Offline portal checks use only synthetic status data."""

import shutil
import subprocess
from pathlib import Path

import pytest

PORTAL = (
    Path(__file__).resolve().parents[2] / "src/aistudio_api/static/portal/index.html"
)


def test_portal_quota_groups():
    if not shutil.which("node"):
        pytest.skip("Node required for portal logic")
    html = PORTAL.read_text(encoding="utf8")
    logic = html[
        html.index("function formatRemainTtl") : html.index("function renderQuotaPanel")
    ]
    script = """
    const assert = require('node:assert/strict')
    const serverNowMs = () => 1000000
    const c = 'gemini-4-carbon', n = 'gemini-4-neon'
    const grant = {id:'g', title:'不能显示', allowed_models:[c+'-nt:high'], quota_requests:3, expires_at:1240}
    const appStatus = {active_keys:[
      {quota_requests:8, used_requests:8, allowed_models:['empty'], expires_at:1100},
      {quota_requests:5, used_requests:2, allowed_models:[c,'models/'+c+'-low-流式'], expires_at:1600, active_grants:[grant]},
      {model_quotas:{[c+'-fake']:2, [n]:1},used_model_quotas:{[c+'-fake']:1},expires_at:1500,active_grants:[grant]},
      {allowed_models:[n,c],quota_requests:1,expires_at:1060},
      {allowed_models:[c,n],quota_requests:2},
      {allowed_models:['*',c],quota_requests:1},
      {allowed_models:[],unlimited_quota:true},
      {allowed_models:['empty'],quota_requests:1,used_requests:1,expires_at:1180},
      {allowed_models:['ge/'+c+'-抗截断-xhigh'],quota_requests:4},
      {allowed_models:[c],unlimited_quota:true,expires_at:900},
    ]}
    const {buckets} = collectQuotaBuckets()
    assert.deepEqual(buckets.map(b=>[b.title,b.remText,b.ttlText]),[
      [c,'7 / 10','剩 4m'],[n,'1 / 1','剩 9m'],[c+' / '+n,'3 / 3','永久'],
      ['全模型通用','不限次数','永久'],['ge/'+c,'4 / 4','永久'],['empty','已用完','剩 3m'],
    ])
    assert.deepEqual(buckets.map(b=>b.pct),[70,100,100,100,100,0])
    """
    subprocess.run(["node", "-"], input=logic + script, encoding="utf8", check=True)


@pytest.fixture
def portal():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        chrome = Path(pw.chromium.executable_path)
        if not chrome.exists():
            chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
        if not chrome.exists():
            pytest.skip("Chromium required for portal rendering")
        browser = pw.chromium.launch(executable_path=chrome, headless=True)
        page = browser.new_page(reduced_motion="reduce")
        page.set_default_timeout(4000)
        model = "gemini-4-carbon"
        pool = {
            "enabled": True,
            "models": [{"model": model, "remaining": 4}],
            "claim_quota": {"remaining": 3, "limit": 10},
            "donatable": [],
            "notes": [
                {
                    "id": i,
                    "author": "<b>昵称</b>",
                    "model": model,
                    "amount": 3,
                    "content": "云" * 19 + str(i),
                }
                for i in range(5)
            ],
        }
        status = {
            "verified": True,
            "authenticated": True,
            "public_pool": pool,
            "active_keys": [
                {"source": "user", "allowed_models": [model], "quota_requests": 2}
            ],
        }

        def handle(route):
            path = route.request.url
            if path == "http://portal.test/claim":
                route.fulfill(path=PORTAL, content_type="text/html; charset=utf-8")
            elif path.endswith("/claim/status"):
                route.fulfill(json=status)
            elif path.endswith("/claim/public-pool/claim"):
                assert route.request.post_data_json == {"model": model, "amount": 3}
                pool["claim_quota"]["remaining"] = 0
                pool["models"][0]["remaining"] = 1
                route.fulfill(json={"status": status})
            else:
                route.abort()

        page.route("**/*", handle)
        try:
            page.goto("http://portal.test/claim")
            page.locator("#tab-draw").click()
            page.locator("#quota-panel .qp-grant").wait_for()
            yield page
        finally:
            browser.close()


def test_portal_claim_expansion(portal):
    page = portal
    row = page.locator("#public-list .public-model")
    row.click()
    assert row.get_attribute("aria-expanded") == "true"
    page.evaluate("appStatus.public_pool.models[0].remaining = 3; renderPublicPool()")
    assert row.get_attribute("aria-expanded") == "true"
    page.get_by_role("button", name="领 3 次").click()
    page.wait_for_function("appStatus.public_pool.claim_quota.remaining === 0")
    assert page.get_by_role("button", name="领 1 次").is_disabled()
    assert row.get_attribute("aria-expanded") == "true"
    row.click()
    assert row.get_attribute("aria-expanded") == "false"
    page.evaluate("appStatus.active_keys[0].unlimited_quota = true; renderPublicPool()")
    row.click()
    assert "常驻畅享" in page.locator(".public-claim").inner_text()
    assert page.locator(".public-claim button:disabled").count() == 2


def test_portal_note_rail(portal):
    page = portal
    rail = page.locator("#note-rail")
    assert rail.is_visible()
    cards = rail.locator(".note-card")
    assert cards.count() == 10
    assert not rail.locator("b").count()
    active = rail.locator(".note-card:not([data-offscreen])")
    assert active.count() == 1 and "云" * 19 + "0" in active.inner_text()
    assert active.evaluate(
        "el => el.lastElementChild.scrollWidth <= el.lastElementChild.clientWidth"
    )
    for w, h in [(390, 844), (640, 360), (768, 1024), (3840, 2160)]:
        page.set_viewport_size({"width": w, "height": h})
        assert page.evaluate("""() => {
          const rect = s => document.querySelector(s).getBoundingClientRect()
          const rail = rect('#note-rail'), dock = rect('.dock'), list = rect('#pool-list')
          return rect('#draw-left').bottom <= list.top && list.bottom <= Math.min(rail.top, dock.top)
            && (rail.bottom <= dock.top || dock.bottom <= rail.top) && rail.bottom <= innerHeight
        }""")
    # 用可控帧时钟快进两轮以上，保持真实 DOM、ResizeObserver 和折射引擎。
    page.evaluate("""() => {
      const frames = new Map()
      let id = 0, t = performance.now()
      window.requestAnimationFrame = fn => { frames.set(++id, fn); return id }
      window.cancelAnimationFrame = token => frames.delete(token)
      window.advance = () => {
        const callbacks = Array.from(frames.values())
        frames.clear()
        t += 100
        for (const fn of callbacks) fn(t)
      }
    }""")
    page.emulate_media(reduced_motion="no-preference")
    page.wait_for_function(
        "document.querySelectorAll('.note-card:not([data-offscreen])').length >= 8",
        polling=50,
    )
    assert page.evaluate("""() => {
      const nodes = [...document.querySelectorAll('#note-track li')]
      const defs = document.getElementById('lg-svg-defs')
      const filters = [...defs.querySelectorAll('filter')]
      const observer = new MutationObserver(() => {})
      observer.observe(defs, {subtree:true, attributes:true, attributeFilter:['href']})
      let previous = new Map(), crossings = 0
      for(let i=0; i<1000; i++){
        advance()
        const current = new Map()
        for(const n of nodes){
          if (!n.hasAttribute('data-active')) continue
          const {m41:x, m42:y} = new DOMMatrix(n.style.transform)
          const last = previous.get(n)
          if(y !== 0 || (last !== undefined && x >= last)) return false
          if(last >= 0 && x < 0) crossings++
          current.set(n, x)
        }
        previous = current
      }
      if (crossings < 20 || observer.takeRecords().length) return false
      observer.disconnect()
      for(let i=0; i<30; i++){
        appStatus.public_pool.notes.reverse()
        applyStatusPayload(appStatus)
      }
      return filters.length >= 10 && filters.length === defs.querySelectorAll('filter').length
        && filters.every(f => f.isConnected) && nodes.every(n => n.isConnected)
    }""")
    page.evaluate(
        "document.querySelector('#tab-home').click(); for(let i=0;i<40;i++) advance()"
    )
    assert not page.locator("#note-track li[data-active]").count()
    page.evaluate("appStatus.public_pool.notes = []; applyStatusPayload(appStatus)")
    assert rail.is_hidden()
    assert not page.locator(".draw-stage[data-has-notes]").count()
