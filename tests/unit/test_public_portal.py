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
    subprocess.run(
        ["node", "-"],
        input=logic + "\n" + short_fn + script,
        encoding="utf8",
        check=True,
    )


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
            "models": [
                {
                    "model": model,
                    "remaining": 4,
                    "group_name": "主力模型",
                    "claim_quota": {"remaining": 3, "limit": 5, "window_minutes": 12},
                    "holding": None,
                }
            ],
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
                pool["models"][0]["claim_quota"]["remaining"] = 0
                pool["models"][0]["remaining"] = 1
                route.fulfill(json={"status": status})
            elif path.endswith("/claim/public-pool/donate"):
                payload = route.request.post_data_json
                status["active_keys"][0]["used_requests"] = payload[
                    "expected_own_amount"
                ]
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
    page.wait_for_function(
        "appStatus.public_pool.models[0].claim_quota.remaining === 0"
    )
    assert page.get_by_role("button", name="领 1 次").is_disabled()
    assert row.get_attribute("aria-expanded") == "true"
    row.click()
    assert row.get_attribute("aria-expanded") == "false"
    page.evaluate("appStatus.active_keys[0].unlimited_quota = true; renderPublicPool()")
    row.click()
    assert "常驻畅享" in page.locator(".public-claim").inner_text()
    assert page.locator(".public-claim button:disabled").count() == 2


def test_portal_claim_holding_space_and_guest_hint(portal):
    page = portal
    page.locator(".public-model").click()
    page.evaluate("""() => {
      appStatus.public_pool.models[0].holding = {bucket:'主力模型', held:9, limit:10, remaining:1}
      renderPublicPool()
    }""")
    hint = page.locator(".public-claim small")
    assert "主力模型 · 12 分钟余 3/5 次 · 组内已持有 9/10 次" in hint.inner_text()
    assert page.get_by_role("button", name="领 1 次").is_enabled()
    assert page.get_by_role("button", name="领 3 次").is_disabled()
    page.evaluate("""() => {
      Object.assign(appStatus.public_pool.models[0].holding, {held:10, remaining:0})
      renderPublicPool()
    }""")
    assert page.locator(".public-claim button:disabled").count() == 2
    page.evaluate("appStatus.verified = false; renderPublicPool()")
    assert "12 分钟限领 5 次 · 组内最多持有 10 次" in hint.inner_text()
    assert "已持有" not in hint.inner_text()
    page.evaluate("""() => {
      appStatus.verified = true
      Object.assign(appStatus.public_pool.models[0], {claim_quota: null, holding: null})
      renderPublicPool()
    }""")
    assert "当前分组不限领取频率与持有上限" in hint.inner_text()
    assert page.get_by_role("button", name="领 3 次").is_enabled()


@pytest.mark.parametrize("mixed", [False, True])
def test_portal_return_or_donate(portal, mixed):
    page = portal
    page.evaluate("""() => {
      const model = 'gemini-4-carbon'
      appStatus.public_pool.donatable = [
        {model, max:4, public_max:2, own_max:2},
        {model:'ge/' + model, max:3, public_max:0, own_max:3},
      ]
      appStatus.active_keys[0].active_grants = [
        {id:'public', source_type:'public_pool', allowed_models:[model], quota_requests:2}
      ]
      renderQuotaPanel()
      renderPublicPool()
    }""")
    quota = page.locator("#quota-panel .qp-grant-meta span").first
    assert quota.inner_text() == "4 / 4"
    toggle, submit = page.locator("#public-toggle"), page.locator("#public-submit")
    note, amount = page.locator("#public-note"), page.locator("#public-amount")
    model = page.locator("#public-model")
    assert toggle.inner_text() == "捐赠 / 放回"
    toggle.click()
    assert toggle.inner_text() == "取消"
    assert amount.get_attribute("max") == "4"
    assert note.is_disabled() and "纯放回" in note.get_attribute("placeholder")
    assert submit.inner_text() == "确认放回"
    model.select_option("ge/gemini-4-carbon")
    assert amount.get_attribute("max") == "3" and note.is_enabled()
    note.fill("切换后清空")
    model.select_option("gemini-4-carbon")
    assert note.is_disabled() and note.input_value() == ""
    amount.fill("3")
    assert note.is_enabled() and submit.inner_text() == "确认捐赠"
    assert "最多 20 字" in note.get_attribute("placeholder")
    note.fill("分享一次")
    if not mixed:
        amount.fill("2")
        assert note.is_disabled() and note.input_value() == ""
        assert submit.inner_text() == "确认放回"
    with page.expect_request("**/claim/public-pool/donate") as request:
        submit.click()
    assert request.value.post_data_json == {
        "model": "gemini-4-carbon",
        "amount": 3 if mixed else 2,
        "expected_own_amount": int(mixed),
        "note": "分享一次" if mixed else "",
    }
    page.locator("#public-form").wait_for(state="hidden")
    expected = "已捐赠，谢谢你的分享！" if mixed else "已放回公共池"
    assert page.locator("#public-msg").inner_text() == expected
    assert quota.inner_text() == ("1 / 2" if mixed else "2 / 2")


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
    page.evaluate(
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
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
            "pools": [
                {
                    "id": "p1",
                    "title": "测试池",
                    "mode": "instant",
                    "status": "open",
                    "winner_count": 10,
                    "remaining_slots": 5,
                }
            ],
            "public_pool": {
                "enabled": True,
                "models": [{"model": "gemini-4-carbon", "remaining": 4}],
                "donatable": [],
                "notes": [
                    {
                        "id": 1,
                        "author": "旅人",
                        "model": "gemini-4-carbon",
                        "amount": 2,
                        "content": "手机端不渲染",
                    }
                ],
            },
            "active_keys": [
                {
                    "source": "user",
                    "allowed_models": ["gemini-4-carbon"],
                    "quota_requests": 2,
                }
            ],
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
                    route.fulfill(
                        path=fp,
                        content_type=mime.get(
                            fp.suffix.lower(), "application/octet-stream"
                        ),
                    )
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
            page.wait_for_function(
                "document.querySelector('#quota-panel .qp-grant') !== null && !animatingView()",
                timeout=4000,
            )
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            res = page.evaluate("""() => {
              const qp = document.querySelector('#quota-panel')
              const card = document.querySelector('.draw-card')
              const li = card?.closest('li')
              const fx = document.getElementById('fx')
              const rootStyle = getComputedStyle(document.documentElement)
              const cardStyle = card ? getComputedStyle(card) : null
              const cardRimStyle = card ? getComputedStyle(card, '::before') : null
              const cardRect = card ? card.getBoundingClientRect() : null
              const hiddenParts = card
                ? ['.draw-arrow', '.draw-desc', '.count', '.line-bar'].every(
                    sel => getComputedStyle(card.querySelector(sel)).display === 'none'
                  )
                : false
              return {
                noWindowChrome: !('chrome' in window),
                mobileUaAttr: document.documentElement.hasAttribute('data-mobile-ua'),
                notesHidden: document.getElementById('notes-panel').hidden,
                notesDisplay: getComputedStyle(document.getElementById('notes-panel')).display,
                notesChildren: document.getElementById('notes-track').childElementCount,
                qpFilter: getComputedStyle(qp).backdropFilter || '',
                cardFilter: cardStyle ? (cardStyle.backdropFilter || '') : '',
                sharedFilterConnected: Boolean(document.getElementById('lg-f-mobile-draw')?.isConnected),
                cardRimContent: cardRimStyle ? cardRimStyle.content : 'none',
                cardRimBg: cardRimStyle ? (cardRimStyle.backgroundImage || '') : '',
                cardHeight: cardRect ? cardRect.height : 0,
                cardTitle: card?.querySelector('.draw-name')?.textContent || '',
                cardRatio: card?.querySelector('.draw-ratio')?.textContent || '',
                cardRatioDisplay: card ? getComputedStyle(card.querySelector('.draw-ratio')).display : 'none',
                hiddenParts,
                glassBakedAttr: document.documentElement.dataset.glassBaked || '',
                rimVar: rootStyle.getPropertyValue('--mobile-glass-rim').trim(),
                activeRimVar: rootStyle.getPropertyValue('--mobile-glass-rim-active').trim(),
                legacySurfaceVar: rootStyle.getPropertyValue('--mobile-glass-surface').trim(),
                bakeState: window.bakeMobileDrawGlass?.getState?.() || null,
                liOpacity: li ? li.style.opacity : '',
                rimContent: getComputedStyle(qp, '::before').content,
                webglReady: Boolean(fx && !fx.hidden && fx.width > 0 && fx.height > 0),
                rainLooping: Boolean(rain?.isLooping?.()),
              }
            }""")
            assert res["noWindowChrome"] is True
            assert res["mobileUaAttr"] is True
            assert (
                res["notesHidden"] is True
                and res["notesDisplay"] == "none"
                and res["notesChildren"] == 0
            )
            assert "url(" in res["qpFilter"]
            assert (
                "url(" in res["cardFilter"] and "#lg-f-mobile-draw" in res["cardFilter"]
            )
            assert res["sharedFilterConnected"] is True
            assert res["cardRimContent"] != "none"
            assert 'url("data:image/png' in res["cardRimBg"]
            assert 40 <= res["cardHeight"] <= 72
            assert res["cardTitle"] == "测试池" and res["cardRatio"] == "5/10"
            assert res["cardRatioDisplay"] == "block" and res["hiddenParts"] is True
            assert res["glassBakedAttr"] == "1"
            assert 'url("data:image/png' in res["rimVar"]
            assert 'url("data:image/png' in res["activeRimVar"]
            assert res["legacySurfaceVar"] == ""
            assert (
                res["bakeState"]
                and res["bakeState"]["baked"] is True
                and res["bakeState"]["rimBaked"] is True
                and res["bakeState"]["centerAlpha"] == 0
                and res["bakeState"]["drawViewIdle"] is True
            )
            assert res["liOpacity"] == "" and res["rimContent"] != "none"
            assert res["webglReady"] is True and res["rainLooping"] is True
        finally:
            browser.close()


def test_portal_mobile_slim_vertical_list_scroll_and_desktop_preserved():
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
        )
        page = ctx.new_page()
        page.set_default_timeout(5000)
        pools = [
            {
                "id": "p-instant",
                "title": "即开体验池 · 超长标题测试用于验证单行优雅截断不会撑破细长卡片高度",
                "description": "手机端不应显示这段说明",
                "mode": "instant",
                "status": "open",
                "winner_count": 20,
                "remaining_slots": 7,
            },
            {
                "id": "p-scheduled",
                "title": "定时开奖池",
                "mode": "scheduled",
                "status": "open",
                "winner_count": 12,
                "signup_count": 5,
            },
            {
                "id": "p-won",
                "title": "已中奖活动",
                "mode": "scheduled",
                "status": "drawn",
                "winner_count": 8,
                "won_count": 8,
                "my_entry": {"status": "won"},
            },
            {
                "id": "p-empty-instant",
                "title": "已抢完池",
                "mode": "instant",
                "status": "open",
                "winner_count": 6,
                "remaining_slots": 0,
            },
            *[
                {
                    "id": f"p-extra-{i}",
                    "title": f"纵向滚动测试池 #{i}",
                    "mode": "instant",
                    "status": "open",
                    "winner_count": 10 + i,
                    "remaining_slots": i,
                }
                for i in range(1, 9)
            ],
        ]
        status = {
            "verified": True,
            "authenticated": True,
            "pools": pools,
            "public_pool": {
                "enabled": True,
                "models": [{"model": "gemini-4-carbon", "remaining": 4}],
                "donatable": [],
                "notes": [
                    {
                        "id": 1,
                        "author": "旅人",
                        "model": "gemini-4-carbon",
                        "amount": 2,
                        "content": "桌面端留言恢复校验",
                    }
                ],
            },
            "active_keys": [
                {
                    "source": "user",
                    "allowed_models": ["gemini-4-carbon"],
                    "quota_requests": 2,
                }
            ],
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
                    route.fulfill(
                        path=fp,
                        content_type=mime.get(
                            fp.suffix.lower(), "application/octet-stream"
                        ),
                    )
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
            # Regression guard #1: While parked on home tab with all 12 pools rendered, ZERO lottery items leak visibly
            page.evaluate("flushPools()")
            page.wait_for_function(
                "document.querySelectorAll('#pool-list .draw-card').length === 12"
            )
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            home_leak_check = page.evaluate("""() => {
              const stage = document.querySelector('.draw-stage')
              const lis = [...document.querySelectorAll('#pool-list > li')]
              const cards = [...document.querySelectorAll('#pool-list .draw-card')]
              return {
                parked: stage.hasAttribute('data-parked'),
                count: cards.length,
                allLisHidden: lis.every(el => getComputedStyle(el).visibility === 'hidden'),
                allCardsHidden: cards.every(el => getComputedStyle(el).visibility === 'hidden'),
                allCardsNonInteractive: cards.every(el => getComputedStyle(el).pointerEvents === 'none'),
                drawViewIdleOnHome: window.bakeMobileDrawGlass?.getState?.()?.drawViewIdle,
              }
            }""")
            assert home_leak_check["parked"] is True
            assert home_leak_check["count"] == 12
            assert home_leak_check["allLisHidden"] is True
            assert home_leak_check["allCardsHidden"] is True
            assert home_leak_check["allCardsNonInteractive"] is True
            assert home_leak_check["drawViewIdleOnHome"] is False

            page.locator("#tab-draw").click()
            page.wait_for_function("!animatingView()", timeout=4000)
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )

            mobile_info = page.evaluate("""() => {
              const list = document.getElementById('pool-list')
              const listStyle = getComputedStyle(list)
              const leftRect = document.getElementById('draw-left').getBoundingClientRect()
              const listRect = list.getBoundingClientRect()
              const dockRect = document.querySelector('.dock').getBoundingClientRect()
              const items = [...list.querySelectorAll(':scope > li')]
              const cards = items.map(li => li.querySelector('.draw-card'))
              const rects = cards.slice(0, 6).map(el => el.getBoundingClientRect())
              const stackedVertically = rects.every((r, idx) =>
                idx === 0 || (r.top >= rects[idx - 1].bottom - 0.5 && Math.abs(r.left - rects[0].left) < 1 && Math.abs(r.width - rects[0].width) < 1)
              )
              const firstStyle = getComputedStyle(cards[0])
              const deepItemStyle = getComputedStyle(items[11])
              const deepCard = cards[11]
              const deepCardStyle = getComputedStyle(deepCard)
              // Regression guard #2: Zero Backdrop Root blockers on any ancestor from visible .draw-card up to body
              const ancestorViolations = []
              for (let cur = cards[0].parentElement; cur && cur !== document.documentElement; cur = cur.parentElement) {
                const st = getComputedStyle(cur)
                const maskImg = st.maskImage || 'none'
                const webkitMaskImg = st.webkitMaskImage || 'none'
                const containTokens = (st.contain || '').split(/\\s+/)
                const badContain = containTokens.some(t => t === 'paint' || t === 'strict' || t === 'content')
                if (maskImg !== 'none' || webkitMaskImg !== 'none' || st.opacity !== '1' || st.filter !== 'none' || badContain) {
                  ancestorViolations.push({
                    tag: cur.tagName,
                    id: cur.id,
                    cls: cur.className,
                    maskImg,
                    webkitMaskImg,
                    opacity: st.opacity,
                    filter: st.filter,
                    contain: st.contain,
                  })
                }
              }
              const cardContainTokens = (firstStyle.contain || '').split(/\\s+/)
              const defs = document.getElementById('lg-svg-defs')
              const sharedFilters = defs ? defs.querySelectorAll('#lg-f-mobile-draw').length : 0
              const visibleRefractingCards = cards.filter(c => !c.hasAttribute('data-offscreen'))
              return {
                overflowY: listStyle.overflowY,
                overscrollY: listStyle.overscrollBehaviorY,
                touchAction: listStyle.touchAction,
                scrollable: list.scrollHeight > list.clientHeight + 20,
                boundsOk: leftRect.bottom <= listRect.top + 0.5 && listRect.bottom <= dockRect.top + 0.5,
                stackedVertically,
                maxCardHeight: Math.max(...rects.map(r => r.height)),
                ratios: cards.slice(0, 4).map(c => c.querySelector('.draw-ratio').textContent),
                wonAttr: cards[2].dataset.won || '',
                endedAttrs: [cards[0].dataset.ended || '', cards[2].dataset.ended || '', cards[3].dataset.ended || ''],
                hiddenDesktopParts: cards.slice(0, 4).every(c =>
                  ['.draw-arrow', '.draw-desc', '.count', '.line-bar'].every(
                    sel => getComputedStyle(c.querySelector(sel)).display === 'none'
                  )
                ),
                cardContainHasPaint: cardContainTokens.some(t => t === 'paint' || t === 'strict' || t === 'content'),
                visibleCardsActuallyVisible: visibleRefractingCards.length > 0 && visibleRefractingCards.every(
                  c => getComputedStyle(c).visibility === 'visible' && getComputedStyle(c.closest('li')).visibility === 'visible'
                ),
                cardBackdrop: firstStyle.backdropFilter || '',
                allVisibleUseSharedFilter: visibleRefractingCards.length > 0 && visibleRefractingCards.every(
                  c => (getComputedStyle(c).backdropFilter || '').includes('#lg-f-mobile-draw')
                ),
                sharedFilters,
                ancestorViolations,
                bakeState: window.bakeMobileDrawGlass?.getState?.() || null,
                deepContentVisibility: deepItemStyle.contentVisibility,
                deepOffscreen: deepCard.hasAttribute('data-offscreen'),
                deepCardBackdrop: deepCardStyle.backdropFilter || '',
                viewRoleDesc: document.getElementById('view-draw').getAttribute('aria-roledescription'),
              }
            }""")
            assert mobile_info["overflowY"] == "auto"
            assert mobile_info["overscrollY"] == "contain"
            assert "pan-y" in mobile_info["touchAction"]
            assert mobile_info["scrollable"] is True
            assert mobile_info["boundsOk"] is True
            assert mobile_info["stackedVertically"] is True
            assert mobile_info["maxCardHeight"] <= 72
            assert mobile_info["ratios"] == ["7/20", "5/12", "8/8", "0/6"]
            assert mobile_info["wonAttr"] == "1"
            assert mobile_info["endedAttrs"] == ["", "1", "1"]
            assert mobile_info["hiddenDesktopParts"] is True
            assert mobile_info["cardContainHasPaint"] is False
            assert mobile_info["visibleCardsActuallyVisible"] is True
            assert (
                "url(" in mobile_info["cardBackdrop"]
                and "#lg-f-mobile-draw" in mobile_info["cardBackdrop"]
            )
            assert mobile_info["allVisibleUseSharedFilter"] is True
            assert mobile_info["sharedFilters"] == 1
            assert mobile_info["ancestorViolations"] == []
            assert (
                mobile_info["bakeState"]
                and mobile_info["bakeState"]["baked"] is True
                and mobile_info["bakeState"]["rimBaked"] is True
                and mobile_info["bakeState"]["centerAlpha"] == 0
                and mobile_info["bakeState"]["drawViewIdle"] is True
            )
            assert mobile_info["deepContentVisibility"] == "visible"
            assert mobile_info["deepOffscreen"] is True
            assert mobile_info["deepCardBackdrop"] == "none"
            assert mobile_info["viewRoleDesc"] is None

            # Verify smooth vertical scrolling throttles rain WebGL, updates IntersectionObserver offscreen flags, and recovers
            scroll_info = page.evaluate("""async () => {
              const list = document.getElementById('pool-list')
              const before = window.bakeMobileDrawGlass.getState()
              let sawActive = false
              let sawAttr = false
              let sawBusy = false
              list.scrollTo({ top: 220, behavior: 'smooth' })
              for (let f = 0; f < 16; f++) {
                await new Promise(r => requestAnimationFrame(r))
                if (window.bakeMobileDrawGlass.getState().scrollActive) {
                  sawActive = true
                  sawAttr = sawAttr || list.hasAttribute('data-scrolling')
                  sawBusy = sawBusy || portalBusy()
                }
              }
              const skippedDuringScroll = window.bakeMobileDrawGlass.getState().scrollSkippedFrames
              list.scrollTop = list.scrollHeight
              list.dispatchEvent(new Event('scroll'))
              list.dispatchEvent(new Event('scrollend'))
              await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))
              const after = window.bakeMobileDrawGlass.getState()
              const lastCard = list.querySelector(':scope > li:last-child .draw-card')
              return {
                midActive: sawActive,
                midAttr: sawAttr,
                midBusy: sawBusy,
                skippedDelta: skippedDuringScroll - before.scrollSkippedFrames,
                endActive: after.scrollActive,
                endAttr: list.hasAttribute('data-scrolling'),
                endDrawViewIdle: after.drawViewIdle,
                lastCardOffscreen: lastCard.hasAttribute('data-offscreen'),
                lastCardBackdrop: getComputedStyle(lastCard).backdropFilter || '',
                rainStillLooping: Boolean(rain?.isLooping?.()),
              }
            }""")
            assert scroll_info["midActive"] is True
            assert scroll_info["midAttr"] is True
            assert scroll_info["midBusy"] is True
            assert scroll_info["skippedDelta"] >= 1
            assert scroll_info["endActive"] is False
            assert scroll_info["endAttr"] is False
            assert scroll_info["endDrawViewIdle"] is True
            assert scroll_info["lastCardOffscreen"] is False
            assert "#lg-f-mobile-draw" in scroll_info["lastCardBackdrop"]
            assert scroll_info["rainStillLooping"] is True

            # Clicking a deep mobile slim card opens #draw-detail directly without horizontal wheel interception
            target_card = page.locator(
                '#pool-list .draw-card[data-pool-id="p-extra-6"]'
            )
            target_card.scroll_into_view_if_needed()
            target_card.click()
            page.wait_for_function(
                "document.getElementById('draw-detail').open === true"
            )
            assert page.locator("#detail-title").inner_text() == "纵向滚动测试池 #6"
            page.locator("#close-draw").click()
            page.wait_for_function(
                "document.getElementById('draw-detail').open === false"
            )

            # Switching back to home tab parks and hides all mobile cards again and restores 60fps home rain
            page.locator("#tab-home").click()
            page.wait_for_function(
                "document.querySelector('.draw-stage').hasAttribute('data-parked')",
                timeout=4000,
            )
            re_parked = page.evaluate("""() => ({
              allLisHidden: [...document.querySelectorAll('#pool-list > li')].every(el => getComputedStyle(el).visibility === 'hidden'),
              allCardsHidden: [...document.querySelectorAll('#pool-list .draw-card')].every(el => getComputedStyle(el).visibility === 'hidden'),
              drawViewIdle: window.bakeMobileDrawGlass?.getState?.()?.drawViewIdle,
            })""")
            assert re_parked["allLisHidden"] is True
            assert re_parked["allCardsHidden"] is True
            assert re_parked["drawViewIdle"] is False

            # Switch back to draw tab then resize to desktop width to verify clean carousel & per-card SVG filter restoration
            page.locator("#tab-draw").click()
            page.wait_for_function("!animatingView()", timeout=4000)

            # Resizing the touch context to wide viewport switches pool layout cleanly back to desktop carousel
            page.set_viewport_size({"width": 1440, "height": 900})
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            resized_info = page.evaluate("""() => {
              const firstLi = document.querySelector('#pool-list > li')
              const firstCard = firstLi.querySelector('.draw-card')
              const bf = getComputedStyle(firstCard).backdropFilter || ''
              const fid = (bf.match(/#(lg-f-\\d+)/) || [])[1]
              return {
                viewRoleDesc: document.getElementById('view-draw').getAttribute('aria-roledescription'),
                liPosition: getComputedStyle(firstLi).position,
                cardHeight: firstCard.getBoundingClientRect().height,
                ratioDisplay: getComputedStyle(firstCard.querySelector('.draw-ratio')).display,
                descDisplay: getComputedStyle(firstCard.querySelector('.draw-desc')).display,
                countDisplay: getComputedStyle(firstCard.querySelector('.count')).display,
                barDisplay: getComputedStyle(firstCard.querySelector('.line-bar')).display,
                hasConnectedSvgFilter: Boolean(fid && document.getElementById(fid)?.isConnected),
              }
            }""")
            assert resized_info["viewRoleDesc"] == "carousel"
            assert resized_info["liPosition"] == "absolute"
            assert resized_info["cardHeight"] >= 140
            assert resized_info["ratioDisplay"] == "none"
            assert resized_info["descDisplay"] != "none"
            assert resized_info["countDisplay"] != "none"
            assert resized_info["barDisplay"] != "none"
            assert resized_info["hasConnectedSvgFilter"] is True

            # Fresh desktop context verifies full desktop carousel, card anatomy, SVG Liquid Glass & notes panel
            desk_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            desk_page = desk_ctx.new_page()
            desk_page.set_default_timeout(5000)
            desk_page.route("**/*", handle)
            desk_page.goto("http://portal.test/claim")
            desk_page.wait_for_function(
                "document.documentElement.classList.contains('ready')", timeout=6000
            )
            desk_page.locator("#tab-draw").click()
            desk_page.wait_for_function(
                "document.querySelectorAll('#pool-list .draw-card').length === 12 && !animatingView()",
                timeout=5000,
            )
            desk_page.evaluate(
                "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )
            desktop_info = desk_page.evaluate("""() => {
              const firstLi = document.querySelector('#pool-list > li')
              const firstCard = firstLi.querySelector('.draw-card')
              const bf = getComputedStyle(firstCard).backdropFilter || ''
              const fid = (bf.match(/#(lg-f-\\d+)/) || [])[1]
              return {
                viewRoleDesc: document.getElementById('view-draw').getAttribute('aria-roledescription'),
                liPosition: getComputedStyle(firstLi).position,
                cardHeight: firstCard.getBoundingClientRect().height,
                ratioDisplay: getComputedStyle(firstCard.querySelector('.draw-ratio')).display,
                descDisplay: getComputedStyle(firstCard.querySelector('.draw-desc')).display,
                countDisplay: getComputedStyle(firstCard.querySelector('.count')).display,
                barDisplay: getComputedStyle(firstCard.querySelector('.line-bar')).display,
                hasConnectedSvgFilter: Boolean(fid && document.getElementById(fid)?.isConnected),
                notesVisible: !document.getElementById('notes-panel').hidden,
              }
            }""")
            assert desktop_info["viewRoleDesc"] == "carousel"
            assert desktop_info["liPosition"] == "absolute"
            assert desktop_info["cardHeight"] >= 140
            assert desktop_info["ratioDisplay"] == "none"
            assert desktop_info["descDisplay"] != "none"
            assert desktop_info["countDisplay"] != "none"
            assert desktop_info["barDisplay"] != "none"
            assert desktop_info["hasConnectedSvgFilter"] is True
            assert desktop_info["notesVisible"] is True
            desk_ctx.close()
        finally:
            browser.close()


def test_portal_copy_fallback_and_manual_reveal():
    playwright = pytest.importorskip("playwright.sync_api")
    portal_dir = PORTAL.parent
    mime = {
        ".html": "text/html; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".webp": "image/webp",
        ".jpg": "image/jpeg",
        ".woff2": "font/woff2",
    }
    full_key = "sk-kasu-secretfullkey0000001geSR"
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
        )
        page = ctx.new_page()
        page.set_default_timeout(5000)
        status = {
            "verified": True,
            "authenticated": True,
            "base_url": "https://pg.kasugano-haruka.com/v1",
            "primary_key": full_key,
            "key_disabled": False,
            "pools": [
                {
                    "id": "p-won",
                    "title": "已中签测试池",
                    "mode": "scheduled",
                    "status": "drawn",
                    "winner_count": 5,
                    "won_count": 5,
                    "my_entry": {
                        "status": "won",
                        "issued_key": full_key,
                        "issued_key_active": True,
                    },
                }
            ],
            "public_pool": {"enabled": False, "models": [], "donatable": [], "notes": []},
            "active_keys": [
                {
                    "source": "user",
                    "key": full_key,
                    "allowed_models": ["*"],
                    "quota_requests": 10,
                }
            ],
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
                    route.fulfill(
                        path=fp,
                        content_type=mime.get(
                            fp.suffix.lower(), "application/octet-stream"
                        ),
                    )
                    return
                route.abort()
            else:
                route.abort()

        page.route("**/*", handle)
        try:
            page.goto("http://portal.test/claim")
            page.wait_for_function(
                "document.documentElement.classList.contains('ready') && document.getElementById('api-key').dataset.value",
                timeout=6000,
            )

            # 1) Simulate WebView where navigator.clipboard.writeText rejects (NotAllowedError),
            #    verifying silent fallback to execCommand('copy') copies the full unmasked key.
            page.evaluate("""() => {
              window.__copiedViaExec = [];
              document.addEventListener('copy', () => {
                const el = document.activeElement;
                const val = (el && 'value' in el)
                  ? el.value.slice(el.selectionStart || 0, el.selectionEnd || 0)
                  : String(window.getSelection?.() || '');
                window.__copiedViaExec.push(val);
              });
              Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: {
                  writeText: () => Promise.reject(new DOMException('Write permission denied', 'NotAllowedError')),
                },
              });
            }""")
            height_before = page.locator("#copy-key").bounding_box()["height"]
            page.locator("#copy-key").click()
            page.wait_for_function(
                "document.getElementById('copy-key').hasAttribute('data-copied')"
            )
            fallback_res = page.evaluate("""() => ({
              copiedList: window.__copiedViaExec,
              hasFailed: document.getElementById('copy-key').hasAttribute('data-failed'),
              hasManual: document.getElementById('copy-key').hasAttribute('data-manual'),
              stateText: document.querySelector('#copy-key .cp-state').textContent,
              maskedDisplay: document.getElementById('api-key').textContent,
            })""")
            assert fallback_res["copiedList"] == [full_key]
            assert fallback_res["hasFailed"] is False
            assert fallback_res["hasManual"] is False
            assert fallback_res["stateText"] == "已复制"
            assert "•" in fallback_res["maskedDisplay"]

            # Also verify modal <dialog> top-layer #won-key copy works via execCommand fallback
            page.locator("#tab-draw").click()
            page.wait_for_function("!animatingView()", timeout=4000)
            page.locator('#pool-list .draw-card[data-pool-id="p-won"]').click()
            page.wait_for_function("document.getElementById('draw-detail').open === true")
            page.locator("#won-key").click()
            modal_res = page.evaluate("""() => ({
              copiedList: window.__copiedViaExec,
              wonText: document.getElementById('won-key').textContent,
            })""")
            assert modal_res["copiedList"] == [full_key, full_key]
            assert "已复制" in modal_res["wonText"]

            # 2) Simulate extreme browser where BOTH clipboard.writeText AND execCommand('copy') fail:
            #    verifying #won-key reveals & selects text, and home #copy-key opens selectable readonly input.
            page.evaluate("document.execCommand = () => false")
            page.evaluate(
                "document.getElementById('won-key').textContent = maskKey(appStatus.primary_key)"
            )
            page.locator("#won-key").click()
            won_manual = page.evaluate("""() => ({
              text: document.getElementById('won-key').textContent,
              selected: String(window.getSelection?.() || ''),
              userSelect: getComputedStyle(document.getElementById('won-key')).userSelect,
            })""")
            assert won_manual["text"] == full_key
            assert won_manual["selected"] == full_key
            assert won_manual["userSelect"] == "text"

            page.locator("#close-draw").click()
            page.wait_for_function("document.getElementById('draw-detail').open === false")
            page.locator("#tab-home").click()
            page.wait_for_function("!animatingView()", timeout=4000)

            page.locator("#copy-key").click()
            page.wait_for_function(
                "document.getElementById('copy-key').hasAttribute('data-manual')"
            )
            height_manual = page.locator("#copy-key").bounding_box()["height"]
            assert abs(height_manual - height_before) <= 1.5
            manual_res = page.evaluate("""() => {
              const input = document.querySelector('#copy-key .cp-manual');
              return {
                hidden: input.hidden,
                readOnly: input.readOnly,
                value: input.value,
                selStart: input.selectionStart,
                selEnd: input.selectionEnd,
                userSelect: getComputedStyle(input).userSelect,
                stateText: document.querySelector('#copy-key .cp-state').textContent,
                codeDisplay: getComputedStyle(document.getElementById('api-key')).display,
              };
            }""")
            assert manual_res["hidden"] is False
            assert manual_res["readOnly"] is True
            assert manual_res["value"] == full_key
            assert manual_res["selStart"] == 0
            assert manual_res["selEnd"] == len(full_key)
            assert manual_res["userSelect"] == "text"
            assert manual_res["stateText"] == "请长按复制"
            assert manual_res["codeDisplay"] == "none"

            # Tapping outside dismisses manual mode, wipes plaintext value from DOM, and restores masked key
            page.mouse.click(10, 10)
            after_dismiss = page.evaluate("""() => {
              const panel = document.getElementById('copy-key');
              const input = panel.querySelector('.cp-manual');
              return {
                hasManual: panel.hasAttribute('data-manual'),
                hidden: input.hidden,
                value: input.value,
                maskedText: document.getElementById('api-key').textContent,
              };
            }""")
            assert after_dismiss["hasManual"] is False
            assert after_dismiss["hidden"] is True
            assert after_dismiss["value"] == ""
            assert "•" in after_dismiss["maskedText"]
        finally:
            browser.close()

