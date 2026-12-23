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
    short_start = html.index("const shortModelName =")
    short_fn = html[short_start : html.index("const notesFeed =", short_start)]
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
    assert.equal(shortModelName('gemini-4-carbon'), 'carbon')
    assert.equal(shortModelName('foo.bar/gemini-4-carbon'), 'carbon')
    assert.equal(shortModelName('ge/gemini-4-neon-抗截断:xhigh'), 'neon')
    assert.equal(shortModelName('gemini-4-hydrogen'), 'hydrogen')
    assert.equal(shortModelName('gemini-helium'), 'helium')
    assert.equal(shortModelName('gemini-4-argon'), 'argon')
    assert.equal(shortModelName('gemini-3.1-pro-preview'), '3.1-pro')
    assert.equal(shortModelName('gemini-3.8-flash'), '3.8-flash')
    assert.equal(shortModelName('claude-opus-4-6-20250514'), 'opus-4-6')
    """
    subprocess.run(["node", "-"], input=logic + "\n" + short_fn + script, encoding="utf8", check=True)


@pytest.fixture
def portal():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        chrome = Path(pw.chromium.executable_path)
        if not chrome.exists():
            chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
        if not chrome.exists():
            pytest.skip("Chromium required for portal rendering")
        browser = pw.chromium.launch(
            executable_path=chrome, headless=True, args=["--use-angle=d3d11"]
        )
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


def test_portal_notes_panel_and_mobile_glass(portal):
    page = portal
    assert page.locator("#note-rail").count() == 0
    panel = page.locator("#notes-panel")
    assert panel.is_visible()
    assert not panel.locator("b").count()
    items = panel.locator(".notes-group").first.locator(".note-item")
    assert items.count() == 5
    first_text = items.first.inner_text()
    assert "<b>昵称</b>" in first_text
    assert "carbon × 3" in first_text
    assert "gemini-4-carbon" not in first_text
    assert "云" * 19 + "0" in first_text
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    # Reduced-motion mode: overflow notes remain keyboard & scroll reachable, and double-prepend preserves scrollTop anchor
    assert page.evaluate("""async () => {
      const vp = document.getElementById('notes-viewport')
      if (vp.tabIndex !== 0 || getComputedStyle(vp).overflowY !== 'auto' || vp.scrollHeight <= vp.clientHeight) return false
      const items0 = vp.querySelector('.notes-group').children
      vp.scrollTop = items0[1].offsetTop + 7
      const targetId = items0[1].dataset.noteId
      appStatus.public_pool.notes = [{id: 101, author: 'a1', model: 'gemini-4-carbon', amount: 1, content: '前插一'}, ...appStatus.public_pool.notes]
      applyStatusPayload(appStatus)
      appStatus.public_pool.notes = [{id: 102, author: 'a2', model: 'gemini-4-neon', amount: 2, content: '前插二'}, ...appStatus.public_pool.notes]
      applyStatusPayload(appStatus)
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))
      const match = [...vp.querySelector('.notes-group').children].find(el => el.dataset.noteId === targetId)
      const ok = Boolean(match && Math.abs(vp.scrollTop - (match.offsetTop + 7)) <= 1)
      appStatus.public_pool.notes = appStatus.public_pool.notes.slice(2)
      vp.scrollTop = 0
      applyStatusPayload(appStatus)
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))
      return ok
    }""")
    # Aligned 1:1 with #public-panel, owns its own distinct connected SVG Liquid Glass filter, and uses 16px inset non-connected dividers
    assert page.evaluate("""() => {
      const pubEl = document.querySelector('#public-panel')
      const pub = pubEl.getBoundingClientRect()
      const notesEl = document.querySelector('#notes-panel')
      const notes = notesEl.getBoundingClientRect()
      const item = document.querySelector('#notes-panel .note-item + .note-item')
      const ir = item.getBoundingClientRect()
      const pubFid = ((getComputedStyle(pubEl).backdropFilter || '').match(/#(lg-f-\\d+)/) || [])[1]
      const fid = ((getComputedStyle(notesEl).backdropFilter || '').match(/#(lg-f-\\d+)/) || [])[1]
      return Math.abs(pub.left - notes.left) < 0.5 && Math.abs(pub.width - notes.width) < 0.5
        && Math.abs((ir.left - notes.left) - 16) < 1 && Math.abs((notes.right - ir.right) - 16) < 1
        && getComputedStyle(item).borderTopWidth === '1px'
        && Boolean(pubFid && fid && fid !== pubFid && document.getElementById(pubFid)?.isConnected && document.getElementById(fid)?.isConnected)
    }""")
    # Mobile viewports: notes mechanism completely off + Liquid Glass refraction & specular rim restored
    for w, h in [(390, 844), (640, 360), (768, 1024)]:
        page.set_viewport_size({"width": w, "height": h})
        page.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        assert panel.is_hidden()
        assert page.evaluate("""() => {
          const rect = s => document.querySelector(s).getBoundingClientRect()
          const dock = rect('.dock'), list = rect('#pool-list')
          const bf = getComputedStyle(document.querySelector('#quota-panel')).backdropFilter || ''
          const rim = getComputedStyle(document.querySelector('#quota-panel'), '::before').content
          return document.querySelector('#notes-track').childElementCount === 0
            && rect('#draw-left').bottom <= list.top && list.bottom <= dock.top
            && bf.includes('url(') && rim !== 'none'
        }""")
    # Desktop viewport: exact cycleHeight wrap continuity, ID-preserving note updates, zero SVG filter leaks, and home park pause
    page.set_viewport_size({"width": 3840, "height": 2160})
    page.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    assert panel.is_visible()
    page.evaluate("""() => {
      const frames = new Map()
      let id = 0, t = performance.now()
      window.requestAnimationFrame = fn => { frames.set(++id, fn); return id }
      window.cancelAnimationFrame = token => frames.delete(token)
      window.framePendingCount = () => frames.size
      window.advance = () => {
        const callbacks = Array.from(frames.values())
        frames.clear()
        t += 100
        for (const fn of callbacks) fn(t)
      }
    }""")
    page.emulate_media(reduced_motion="no-preference")
    page.wait_for_function(
        "document.querySelectorAll('#notes-track .notes-group').length === 2",
        polling=50,
    )
    assert page.evaluate("""async () => {
      const track = document.getElementById('notes-track')
      const groups = track.querySelectorAll('.notes-group')
      const cycleH = groups[1].getBoundingClientRect().height
      const defs = document.getElementById('lg-svg-defs')
      const filters = [...defs.querySelectorAll('filter')]
      const observer = new MutationObserver(() => {})
      observer.observe(defs, {subtree:true, attributes:true, attributeFilter:['href']})
      advance() // establish time baseline
      let prevY = -new DOMMatrix(track.style.transform).m42, wraps = 0
      for (let i = 0; i < 600; i++) {
        advance()
        const y = -new DOMMatrix(track.style.transform).m42
        const expected = (prevY + 1.5) % cycleH
        const diff = Math.min(Math.abs(y - expected), Math.abs(y - expected + cycleH), Math.abs(y - expected - cycleH))
        if (diff > 0.06) return false
        if (y < prevY - 10) wraps++
        prevY = y
      }
      if (wraps < 2 || observer.takeRecords().length) return false
      observer.disconnect()
      // Prepending a new note preserves exact current note ID & intra-note pixel offset
      const anchorBefore = (() => {
        const curY = -new DOMMatrix(track.style.transform).m42
        for (const el of track.querySelector('.notes-group').children) {
          if (curY < el.offsetTop + el.offsetHeight) return { id: el.dataset.noteId, off: curY - el.offsetTop }
        }
        return null
      })()
      appStatus.public_pool.notes = [{id: 99, author: 'new', model: 'gemini-4-neon', amount: 1, content: '新寄语'}, ...appStatus.public_pool.notes]
      applyStatusPayload(appStatus)
      await new Promise(r => setTimeout(r, 40))
      const anchorAfter = (() => {
        const curY = -new DOMMatrix(track.style.transform).m42
        for (const el of track.querySelector('.notes-group').children) {
          if (curY < el.offsetTop + el.offsetHeight) return { id: el.dataset.noteId, off: curY - el.offsetTop }
        }
        return null
      })()
      if (!anchorBefore || !anchorAfter || anchorBefore.id !== anchorAfter.id || Math.abs(anchorBefore.off - anchorAfter.off) > 0.2) return false
      // 30 rapid synchronous updates before ResizeObserver settles must preserve pendingResume (not reset to 0)
      for (let i = 0; i < 30; i++) {
        appStatus.public_pool.notes.reverse()
        applyStatusPayload(appStatus)
      }
      await new Promise(r => setTimeout(r, 40))
      const afterBurstY = -new DOMMatrix(track.style.transform).m42
      return afterBurstY > 0.5 && filters.length === defs.querySelectorAll('filter').length
        && filters.every(f => f.isConnected)
    }""")
    page.evaluate(
        "document.querySelector('#tab-home').click(); for(let i=0;i<40;i++) advance()"
    )
    assert page.evaluate("""() => {
      const parked = document.querySelector('.draw-stage').hasAttribute('data-parked')
      const y0 = -new DOMMatrix(document.getElementById('notes-track').style.transform).m42
      for (let i = 0; i < 10; i++) advance()
      const y1 = -new DOMMatrix(document.getElementById('notes-track').style.transform).m42
      return parked && y0 === y1
    }""")
    page.evaluate("appStatus.public_pool.notes = []; applyStatusPayload(appStatus)")
    assert panel.is_hidden()


def test_portal_cold_mobile_discord_glass_and_rain_webgl():
    playwright = pytest.importorskip("playwright.sync_api")
    portal_dir = PORTAL.parent
    mime = {
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".webp": "image/webp",
        ".jpg": "image/jpeg",
        ".woff2": "font/woff2",
    }
    with playwright.sync_playwright() as pw:
        chrome = Path(pw.chromium.executable_path)
        if not chrome.exists():
            chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
        if not chrome.exists():
            pytest.skip("Chromium required for portal rendering")
        browser = pw.chromium.launch(
            executable_path=chrome, headless=True, args=["--use-angle=d3d11"]
        )
        ctx = browser.new_context(
            viewport={"width": 390, "height": 844},
            device_scale_factor=2,
            is_mobile=True,
            has_touch=True,
            user_agent="Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/UQ1A; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36 Discord-Android/260015",
        )
        ctx.add_init_script("try { delete window.chrome; } catch {}")
        page = ctx.new_page()
        status = {
            "verified": True,
            "authenticated": True,
            "pools": [{"id": "p1", "title": "测试池", "mode": "instant", "status": "open", "winner_count": 10, "remaining_slots": 5}],
            "public_pool": {
                "enabled": True,
                "models": [{"model": "gemini-4-carbon", "remaining": 4}],
                "claim_quota": {"remaining": 3, "limit": 10},
                "donatable": [],
                "notes": [{"id": 1, "author": "旅人", "model": "gemini-4-carbon", "amount": 2, "content": "手机端不渲染"}],
            },
            "active_keys": [{"source": "user", "allowed_models": ["gemini-4-carbon"], "quota_requests": 2}],
        }

        def handle(route):
            url = route.request.url.split("?", 1)[0]
            if url == "http://portal.test/claim":
                route.fulfill(path=PORTAL, content_type=mime[".html"])
            elif url.endswith("/claim/status"):
                route.fulfill(json=status)
            elif "/claim/" in url:
                rel = url.split("/claim/", 1)[1]
                fp = (portal_dir / rel).resolve()
                if fp.is_file() and portal_dir.resolve() in fp.parents:
                    route.fulfill(path=fp, content_type=mime.get(fp.suffix.lower(), "application/octet-stream"))
                    return
                route.abort()
            else:
                route.abort()

        page.route("**/*", handle)
        try:
            page.goto("http://portal.test/claim")
            page.wait_for_function(
                "document.documentElement.classList.contains('ready') && Boolean(rain?.isLooping?.())",
                timeout=6000,
            )
            page.locator("#tab-draw").click()
            page.wait_for_function("document.querySelector('#quota-panel .qp-grant') !== null")
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            res = page.evaluate("""() => {
              const qp = document.querySelector('#quota-panel')
              const card = document.querySelector('.draw-card')
              const li = card?.closest('li')
              const fx = document.getElementById('fx')
              return {
                noWindowChrome: !('chrome' in window),
                mobileUaAttr: document.documentElement.hasAttribute('data-mobile-ua'),
                notesHidden: document.getElementById('notes-panel').hidden,
                notesDisplay: getComputedStyle(document.getElementById('notes-panel')).display,
                notesChildren: document.getElementById('notes-track').childElementCount,
                qpFilter: getComputedStyle(qp).backdropFilter || '',
                cardFilter: card ? (getComputedStyle(card).backdropFilter || '') : '',
                liOpacity: li ? li.style.opacity : '',
                rimContent: getComputedStyle(qp, '::before').content,
                webglReady: Boolean(fx && !fx.hidden && fx.width > 0 && fx.height > 0),
                rainLooping: Boolean(rain?.isLooping?.()),
              }
            }""")
            assert res["noWindowChrome"] is True
            assert res["mobileUaAttr"] is True
            assert res["notesHidden"] is True and res["notesDisplay"] == "none" and res["notesChildren"] == 0
            assert "url(" in res["qpFilter"] and "url(" in res["cardFilter"]
            assert res["liOpacity"] == "" and res["rimContent"] != "none"
            assert res["webglReady"] is True and res["rainLooping"] is True
        finally:
            browser.close()
