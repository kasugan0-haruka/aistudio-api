// First-party portal environment & multi-route connectivity self-check (zero permission prompts).
(() => {
  'use strict';

  const STORAGE_KEY = 'kasu.claim.sync.v1';
  const IDB_NAME = 'kasu_claim_diag';
  const IDB_STORE = 'kv';
  const CACHE_NAME = 'kasu-claim-sync-v1';
  const CACHE_REQ = '/claim/__sync_token__';
  const IPV4_RE = /^(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;

  const MOBILE_LIGHT_GAP_MS = 18;
  const MOBILE_HEAVY_GAP_MS = 68;
  const MOBILE_HEAVY_SLICE_MS = 3;
  const FALLBACK_SLICE_GAP_MS = 20;
  const MAX_RIC_DEFERS = 2;
  const MOBILE_INPUT_PAUSE_MS = 1400;
  const MOBILE_BUSY_BACKOFF_MS = 1800;
  const MOBILE_BOOT_QUIET_MS = 2200;
  const MOBILE_QUIET_BUDGET_MS = 5000;

  const mobileQuery = typeof matchMedia === 'function'
    ? matchMedia('(max-width: 1024px), (pointer: coarse)')
    : null;
  const isMobile = () => Boolean(
    mobileQuery?.matches || (Number(navigator.maxTouchPoints) || 0) > 0 || navigator.userAgentData?.mobile
  );

  let lastMobileActivityAt = -Infinity;
  let mobileQuietBudgetExhausted = false;
  let mobileUnveiledSince = -1;
  let mobileUnveiledElapsedMs = 0;
  let mobileHideEpoch = 0;

  const advanceMobileQuietBudget = () => {
    if (mobileQuietBudgetExhausted || mobileUnveiledSince < 0) return mobileQuietBudgetExhausted;
    const now = performance.now();
    if (!document.hidden) {
      // Clamp per-poll delta to 240ms so OS/tab freeze never bypasses the 5s foreground startup quiet budget.
      mobileUnveiledElapsedMs += Math.min(240, Math.max(0, now - mobileUnveiledSince));
      if (mobileUnveiledElapsedMs >= MOBILE_QUIET_BUDGET_MS) {
        mobileQuietBudgetExhausted = true;
      }
    }
    mobileUnveiledSince = document.hidden ? -1 : now;
    return mobileQuietBudgetExhausted;
  };
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) mobileHideEpoch++;
    if (mobileQuietBudgetExhausted) return;
    if (document.hidden) {
      advanceMobileQuietBudget();
      mobileUnveiledSince = -1;
    } else if (mobileUnveiledElapsedMs > 0 || document.documentElement?.classList?.contains('ready')) {
      mobileUnveiledSince = performance.now();
    }
  });

  const touchMobileActivity = () => {
    lastMobileActivityAt = performance.now();
  };
  const markMobileInput = e => {
    if (e.type === 'pointermove' && e.pointerType === 'mouse' && !e.buttons) return;
    touchMobileActivity();
  };
  for (const ev of ['touchstart', 'touchmove', 'touchend', 'touchcancel', 'pointerdown', 'pointermove', 'pointerup', 'wheel', 'scroll', 'keydown']) {
    addEventListener(ev, markMobileInput, { passive: true, capture: true });
  }

  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  function raceTimeout(promise, ms, fallbackValue) {
    let timer;
    const timeout = new Promise(resolve => {
      timer = setTimeout(() => resolve(fallbackValue), ms);
    });
    return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
  }

  const paused = () => {
    if (document.hidden || document.body?.dataset?.dragging !== undefined) return true;
    const busy = typeof portalBusy === 'function' && Boolean(portalBusy());
    if (busy) return true;
    if (isMobile() && !advanceMobileQuietBudget()) {
      if (performance.now() - lastMobileActivityAt < MOBILE_INPUT_PAUSE_MS) return true;
    }
    return false;
  };

  // 单例严格隔离离屏沙箱容器：常驻挂载于 contain:strict 子树内，探针仅清空内部子节点而非卸除宿主本身，彻底实现运行期 document.body 零结构变更、零全页 UpdateLayoutTree！
  let probeSandbox = null;
  function ensureProbeSandbox() {
    if (probeSandbox?.isConnected) return probeSandbox;
    const root = document.createElement('div');
    root.setAttribute('aria-hidden', 'true');
    root.style.cssText = 'position:fixed;left:-9999px;top:-9999px;width:0;height:0;overflow:hidden;contain:strict;pointer-events:none;visibility:hidden';
    (document.body || document.documentElement).appendChild(root);
    probeSandbox = root;
    return root;
  }
  function releaseProbeSandbox() {
    if (probeSandbox) probeSandbox.textContent = '';
  }

  function waitVisible() {
    if (!document.hidden) return Promise.resolve();
    return new Promise(resolve => {
      const onVis = () => {
        if (document.hidden) return;
        document.removeEventListener('visibilitychange', onVis);
        resolve();
      };
      document.addEventListener('visibilitychange', onVis);
    });
  }

  async function waitMobileStartupQuiet() {
    if (!isMobile()) return;
    const hasPortal = typeof portalBusy === 'function';
    const readyDeadline = performance.now() + 6000;
    let quietElapsedMs = 0;
    let lastQuietTick = -1;
    let seenHideEpoch = mobileHideEpoch;
    while (true) {
      if (seenHideEpoch !== mobileHideEpoch) {
        seenHideEpoch = mobileHideEpoch;
        quietElapsedMs = 0;
        lastQuietTick = -1;
      }
      if (document.hidden) {
        advanceMobileQuietBudget();
        quietElapsedMs = 0;
        lastQuietTick = -1;
        await waitVisible();
        seenHideEpoch = mobileHideEpoch;
        continue;
      }
      const unveiled = !hasPortal
        || document.documentElement.classList.contains('ready')
        || performance.now() >= readyDeadline;
      if (!unveiled) {
        quietElapsedMs = 0;
        lastQuietTick = -1;
        await wait(120);
        continue;
      }
      if (mobileUnveiledSince < 0 && !mobileQuietBudgetExhausted) {
        mobileUnveiledSince = performance.now();
      }
      const budgetDone = advanceMobileQuietBudget();
      const openingOrBusy = document.body?.dataset?.dragging !== undefined
        || (hasPortal && Boolean(portalBusy()));
      if (budgetDone) {
        if (!openingOrBusy) return;
        await wait(80);
        continue;
      }
      if (openingOrBusy || paused()) {
        quietElapsedMs = 0;
        lastQuietTick = -1;
        await wait(120);
        continue;
      }
      const now = performance.now();
      if (lastQuietTick >= 0) {
        // Clamp per-step delta so OS/background tab freeze never counts as foreground quiet time.
        quietElapsedMs += Math.min(240, Math.max(0, now - lastQuietTick));
      }
      lastQuietTick = now;
      const quietRem = MOBILE_BOOT_QUIET_MS - quietElapsedMs;
      if (quietRem <= 0) return;
      const budgetRem = Math.max(40, MOBILE_QUIET_BUDGET_MS - mobileUnveiledElapsedMs);
      await wait(Math.min(160, Math.ceil(Math.min(quietRem, budgetRem))));
    }
  }

  function withTimeout(ms) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), ms);
    return { signal: ctrl.signal, clear: () => clearTimeout(timer) };
  }

  async function fetchTimed(url, opts, ms = 2500) {
    const { signal, clear } = withTimeout(ms);
    try {
      return await fetch(url, { ...opts, signal });
    } finally {
      clear();
    }
  }

  // 并发任务只共享一个空闲队列。按微片实测耗时动态呼吸，限制连续短预算让步次数以杜绝 rIC 饥饿。
  const pending = [];
  let waitingVisible = false;
  let sliceScheduled = false;
  let sliceRunning = false;
  let lastSliceAt = 0;
  let lastSliceCost = 0;
  let deferStreak = 0;

  function onVisibleResume() {
    if (document.hidden) return;
    waitingVisible = false;
    document.removeEventListener('visibilitychange', onVisibleResume);
    if (pending.length && !sliceScheduled && !sliceRunning) scheduleSlice();
  }
  function scheduleSlice(overrideDelay = -1) {
    if (sliceScheduled || sliceRunning || !pending.length) return;
    if (document.hidden) {
      if (!waitingVisible) {
        waitingVisible = true;
        document.addEventListener('visibilitychange', onVisibleResume);
      }
      return;
    }
    sliceScheduled = true;
    const mobile = isMobile();
    if (paused()) {
      setTimeout(() => {
        sliceScheduled = false;
        scheduleSlice();
      }, mobile ? 100 : 80);
      return;
    }
    const hasRic = typeof window.requestIdleCallback === 'function';
    const minGap = mobile
      ? (lastSliceCost >= MOBILE_HEAVY_SLICE_MS ? MOBILE_HEAVY_GAP_MS : MOBILE_LIGHT_GAP_MS)
      : (hasRic ? 0 : FALLBACK_SLICE_GAP_MS);
    const gapWait = overrideDelay >= 0
      ? overrideDelay
      : (lastSliceAt > 0 ? Math.max(0, minGap - (performance.now() - lastSliceAt)) : 0);
    const armFrame = () => {
      if (document.hidden || paused()) {
        sliceScheduled = false;
        scheduleSlice();
        return;
      }
      if (mobile && hasRic) {
        requestIdleCallback(runSlice, { timeout: 64 });
        return;
      }
      requestAnimationFrame(() => {
        if (document.hidden || paused()) {
          sliceScheduled = false;
          scheduleSlice();
          return;
        }
        if (hasRic) requestIdleCallback(runSlice, { timeout: 320 });
        else setTimeout(runSlice, 0);
      });
    };
    if (gapWait > 1) setTimeout(armFrame, Math.ceil(gapWait));
    else armFrame();
  }
  function runSlice(deadline) {
    sliceScheduled = false;
    if (!pending.length) return;
    if (document.hidden || paused()) {
      scheduleSlice();
      return;
    }
    const mobile = isMobile();
    if (deadline && deferStreak < MAX_RIC_DEFERS) {
      const rem = typeof deadline.timeRemaining === 'function' ? deadline.timeRemaining() : 0;
      const recentInput = mobile && !advanceMobileQuietBudget()
        && (performance.now() - lastMobileActivityAt < MOBILE_BUSY_BACKOFF_MS);
      if ((!deadline.didTimeout && rem < 2) || (recentInput && deadline.didTimeout && rem < 1)) {
        deferStreak++;
        scheduleSlice(mobile ? (recentInput ? 48 : MOBILE_LIGHT_GAP_MS) : 0);
        return;
      }
    }
    deferStreak = 0;
    sliceRunning = true;
    const sliceStart = performance.now();
    const next = pending.shift();
    next();
    Promise.resolve().then(() => {
      const now = performance.now();
      lastSliceCost = now - sliceStart;
      lastSliceAt = now;
      sliceRunning = false;
      if (pending.length) scheduleSlice();
    });
  }
  function idle() {
    return new Promise(resolve => {
      pending.push(resolve);
      if (!sliceScheduled && !sliceRunning) scheduleSlice();
    });
  }

  async function sha256Short(input) {
    const bytes = typeof input === 'string'
      ? new TextEncoder().encode(input)
      : (input instanceof Uint8Array ? input : new Uint8Array(input));
    if (crypto?.subtle?.digest) {
      const buf = await crypto.subtle.digest('SHA-256', bytes);
      const arr = Array.from(new Uint8Array(buf).slice(0, 8));
      return arr.map(b => b.toString(16).padStart(2, '0')).join('');
    }
    let h1 = 0x811c9dc5;
    let h2 = 0x01000193;
    for (let i = 0; i < bytes.length; i++) {
      h1 = Math.imul(h1 ^ bytes[i], 0x01000193) >>> 0;
      h2 = Math.imul(h2 ^ bytes[bytes.length - 1 - i], 0x811c9dc5) >>> 0;
    }
    return h1.toString(16).padStart(8, '0') + h2.toString(16).padStart(8, '0');
  }

  // --- Three-store server-signed token persistence (bounded timeout, never touches HTTP ETag) ---
  function readLocalToken() {
    try { return localStorage.getItem(STORAGE_KEY) || ''; } catch { return ''; }
  }

  function writeLocalToken(token) {
    try { localStorage.setItem(STORAGE_KEY, token); } catch {}
  }

  function openIdb() {
    return new Promise((resolve, reject) => {
      if (!window.indexedDB) return reject(new Error('no idb'));
      let settled = false;
      const done = (fn, val) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        fn(val);
      };
      const timer = setTimeout(() => done(reject, new Error('idb timeout')), 800);
      let req;
      try {
        req = indexedDB.open(IDB_NAME, 1);
      } catch (err) {
        return done(reject, err);
      }
      req.onupgradeneeded = () => {
        try {
          if (!req.result.objectStoreNames.contains(IDB_STORE)) req.result.createObjectStore(IDB_STORE);
        } catch {}
      };
      req.onblocked = () => done(reject, new Error('idb blocked'));
      req.onsuccess = () => {
        if (settled) {
          try { req.result.close(); } catch {}
          return;
        }
        done(resolve, req.result);
      };
      req.onerror = () => done(reject, req.error || new Error('idb err'));
    });
  }

  async function readIdbToken() {
    let db;
    try {
      db = await openIdb();
      return await raceTimeout(
        new Promise(resolve => {
          let tx;
          try {
            tx = db.transaction(IDB_STORE, 'readonly');
          } catch {
            return resolve('');
          }
          const req = tx.objectStore(IDB_STORE).get(STORAGE_KEY);
          req.onsuccess = () => resolve(typeof req.result === 'string' ? req.result : '');
          req.onerror = () => resolve('');
          tx.onabort = () => resolve('');
        }),
        600,
        '',
      );
    } catch {
      return '';
    } finally {
      try { db?.close(); } catch {}
    }
  }

  async function writeIdbToken(token) {
    let db;
    try {
      db = await openIdb();
      await raceTimeout(
        new Promise(resolve => {
          let tx;
          try {
            tx = db.transaction(IDB_STORE, 'readwrite');
            tx.objectStore(IDB_STORE).put(token, STORAGE_KEY);
          } catch {
            return resolve();
          }
          tx.oncomplete = () => resolve();
          tx.onerror = () => resolve();
          tx.onabort = () => resolve();
        }),
        600,
        undefined,
      );
    } catch {} finally {
      try { db?.close(); } catch {}
    }
  }

  async function readCacheToken() {
    try {
      if (!window.caches) return '';
      return await raceTimeout(
        (async () => {
          const cache = await caches.open(CACHE_NAME);
          const res = await cache.match(CACHE_REQ);
          return res ? (await res.text()).trim() : '';
        })(),
        600,
        '',
      );
    } catch {
      return '';
    }
  }

  async function writeCacheToken(token) {
    try {
      if (!window.caches) return;
      await raceTimeout(
        (async () => {
          const cache = await caches.open(CACHE_NAME);
          await cache.put(CACHE_REQ, new Response(token, { headers: { 'Content-Type': 'text/plain' } }));
        })(),
        600,
        undefined,
      );
    } catch {}
  }

  async function syncStorageToken(incoming) {
    if (incoming) {
      writeLocalToken(incoming);
      await Promise.all([writeIdbToken(incoming), writeCacheToken(incoming)]);
      return incoming;
    }
    const [ls, idb, cs] = await Promise.all([
      Promise.resolve(readLocalToken()),
      readIdbToken(),
      readCacheToken(),
    ]);
    const token = [ls, idb, cs].find(v => typeof v === 'string' && v.startsWith('storage_') && v.includes('.')) || '';
    if (token) {
      if (ls !== token) writeLocalToken(token);
      if (idb !== token) await writeIdbToken(token);
      if (cs !== token) await writeCacheToken(token);
    }
    return token || undefined;
  }

  // --- Browser & Client Hints ---
  function browserBasics() {
    const ua = navigator.userAgentData;
    const conn = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
    const mem = performance?.memory;
    let gamepads = 0;
    try {
      const list = navigator.getGamepads?.() || [];
      for (const g of list) if (g) gamepads++;
    } catch {}
    return {
      platform: ua?.platform || navigator.platform || undefined,
      brands: ua?.brands?.slice(0, 16).map(item => `${item.brand} ${item.version}`),
      mobile: typeof ua?.mobile === 'boolean' ? ua.mobile : undefined,
      vendor: navigator.vendor || undefined,
      touch_points: typeof navigator.maxTouchPoints === 'number' ? navigator.maxTouchPoints : undefined,
      hardware_concurrency: navigator.hardwareConcurrency || undefined,
      device_memory: navigator.deviceMemory || undefined,
      heap_limit: mem?.jsHeapSizeLimit || undefined,
      gamepads,
      connection_type: conn?.type || undefined,
      effective_type: conn?.effectiveType || undefined,
      downlink: typeof conn?.downlink === 'number' ? conn.downlink : undefined,
      rtt: typeof conn?.rtt === 'number' ? conn.rtt : undefined,
      save_data: typeof conn?.saveData === 'boolean' ? conn.saveData : undefined,
      language_model: 'LanguageModel' in window || Boolean(window.ai?.languageModel),
      translator: 'Translator' in window || Boolean(window.translation),
    };
  }

  async function clientHints() {
    const ua = navigator.userAgentData;
    if (!ua?.getHighEntropyValues) return {};
    const hints = await ua.getHighEntropyValues([
      'architecture', 'bitness', 'model', 'platformVersion', 'wow64',
      'formFactors', 'fullVersionList',
    ]);
    return {
      architecture: hints.architecture || undefined,
      bitness: hints.bitness || undefined,
      model: hints.model || undefined,
      platform_version: hints.platformVersion || undefined,
      wow64: typeof hints.wow64 === 'boolean' ? hints.wow64 : undefined,
      form_factors: Array.isArray(hints.formFactors) ? hints.formFactors.slice(0, 16) : undefined,
      full_version_list: hints.fullVersionList?.slice(0, 16).map(v => `"${v.brand}";v="${v.version}"`),
    };
  }

  async function hardwareExtras() {
    const out = {};
    try {
      if (navigator.bluetooth?.getAvailability) {
        out.bluetooth = Boolean(await navigator.bluetooth.getAvailability());
      }
    } catch {}
    try {
      if (navigator.getBattery) {
        const b = await navigator.getBattery();
        out.battery_static = Boolean(b.charging && b.chargingTime === 0 && b.level === 1);
      }
    } catch {}
    try {
      if (navigator.storage?.persisted) out.storage_persisted = Boolean(await navigator.storage.persisted());
    } catch {}
    try {
      if (navigator.storage?.estimate) out.storage_quota = (await navigator.storage.estimate()).quota;
    } catch {}
    try {
      if (window.PublicKeyCredential?.isUserVerifyingPlatformAuthenticatorAvailable) {
        out.webauthn = Boolean(await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable());
      }
    } catch {}
    return out;
  }

  // --- Display, Dock Geometry & Refresh Rate ---
  function displayMetrics() {
    const matches = q => matchMedia(`(${q})`).matches;
    const first = (feature, values) => values.find(v => matches(`${feature}: ${v}`));
    const s = window.screen;
    const box = document.createElement('div');
    box.style.cssText = 'position:absolute;left:0;top:0;visibility:hidden;width:100px;height:100px;overflow:scroll;font-size:medium;color:AccentColor;pointer-events:none';
    ensureProbeSandbox().appendChild(box);
    try {
      const style = getComputedStyle(box);
      return {
        width: s.width,
        height: s.height,
        dpr: window.devicePixelRatio,
        avail_width: s.availWidth,
        avail_height: s.availHeight,
        avail_left: typeof s.availLeft === 'number' ? s.availLeft : 0,
        avail_top: typeof s.availTop === 'number' ? s.availTop : 0,
        color_depth: s.colorDepth,
        pixel_depth: s.pixelDepth,
        is_extended: typeof s.isExtended === 'boolean' ? s.isExtended : undefined,
        orientation: s.orientation?.type || undefined,
        inner_width: window.innerWidth,
        inner_height: window.innerHeight,
        outer_width: window.outerWidth,
        outer_height: window.outerHeight,
        scrollbar_width: box.offsetWidth - box.clientWidth,
        default_font_size: parseFloat(style.fontSize) || undefined,
        accent_color: CSS?.supports?.('color', 'AccentColor') ? style.color : undefined,
        color_gamut: first('color-gamut', ['rec2020', 'p3', 'srgb']),
        dynamic_range: first('dynamic-range', ['high', 'standard']),
        color_scheme: first('prefers-color-scheme', ['dark', 'light']),
        reduced_motion: matches('prefers-reduced-motion: reduce'),
        pointer: first('pointer', ['fine', 'coarse', 'none']),
        hover: matches('hover: hover'),
      };
    } finally {
      box.remove();
    }
  }

  async function refreshRate() {
    const samples = [];
    let previous;
    let guard = 0;
    while (samples.length < 20 && guard < 120) {
      guard++;
      if (paused()) {
        await idle();
        previous = undefined;
      }
      const now = await new Promise(resolve => requestAnimationFrame(resolve));
      if (!paused() && previous !== undefined && now > previous && now - previous < 100) {
        samples.push(now - previous);
      }
      previous = now;
    }
    if (samples.length < 6) return {};
    samples.sort((a, b) => a - b);
    const median = samples[Math.floor(samples.length / 2)];
    const rate = 1000 / median;
    const bucket = [60, 75, 90, 120, 144, 165, 240].reduce((a, b) =>
      Math.abs(rate - a) <= Math.abs(rate - b) ? a : b
    );
    return { refresh_rate: bucket };
  }

  // --- Graphics: WebGL2 (16x16 lightweight readback), WebGPU, Canvas x2, Fonts, DOMRect/SVG ---
  async function webglProbe() {
    const mobile = isMobile();
    const fxEl = document.getElementById('fx');
    const fxActive = Boolean(fxEl && !fxEl.hidden);
    if (mobile) await idle();
    const surface = document.createElement('canvas');
    surface.width = 16;
    surface.height = 16;
    const gl = surface.getContext('webgl2', { antialias: true, depth: false, powerPreference: 'low-power' })
      || surface.getContext('webgl', { antialias: true, depth: false, powerPreference: 'low-power' });
    if (!gl) return {};
    try {
      if (mobile) {
        await idle();
        if (gl.isContextLost()) return {};
      }
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      const vendor = (dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR)) || '';
      const renderer = (dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER)) || '';
      const vp = gl.getShaderPrecisionFormat(gl.VERTEX_SHADER, gl.HIGH_FLOAT);
      const fp = gl.getShaderPrecisionFormat(gl.FRAGMENT_SHADER, gl.HIGH_FLOAT);
      const exts = gl.getSupportedExtensions()?.slice().sort().slice(0, 96) || [];

      const pollMs = mobile && (fxActive || Boolean(fxEl && !fxEl.hidden)) ? 24 : 12;
      const vs = gl.createShader(gl.VERTEX_SHADER);
      gl.shaderSource(vs, 'attribute vec2 p;varying vec2 v;void main(){v=p;gl_Position=vec4(p,0.0,1.0);}');
      gl.compileShader(vs);
      const fs = gl.createShader(gl.FRAGMENT_SHADER);
      gl.shaderSource(fs, 'precision mediump float;varying vec2 v;void main(){gl_FragColor=vec4(v.x*0.5+0.5,v.y*0.5+0.5,sin(v.x*3.14),1.0);}');
      gl.compileShader(fs);
      const prog = gl.createProgram();
      gl.attachShader(prog, vs);
      gl.attachShader(prog, fs);
      gl.bindAttribLocation(prog, 0, 'p');
      gl.linkProgram(prog);
      const parallel = gl.getExtension('KHR_parallel_shader_compile');
      if (parallel) {
        gl.flush();
        const linkDeadline = performance.now() + (mobile ? 800 : 400);
        while (performance.now() < linkDeadline && !gl.isContextLost()) {
          if (gl.getProgramParameter(prog, parallel.COMPLETION_STATUS_KHR)) break;
          await wait(pollMs);
        }
        if (mobile) await idle();
        if (gl.isContextLost()) return {};
      }
      gl.useProgram(prog);
      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-0.9, -0.8, 0.85, -0.7, 0.1, 0.92]), gl.STATIC_DRAW);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      gl.viewport(0, 0, 16, 16);
      gl.clearColor(0.08, 0.11, 0.17, 1);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
      const pixels = new Uint8Array(16 * 16 * 4);
      const isWebGL2 = typeof WebGL2RenderingContext !== 'undefined' && gl instanceof WebGL2RenderingContext;
      if (isWebGL2 && typeof gl.fenceSync === 'function') {
        const pbo = gl.createBuffer();
        if (!pbo) return {};
        gl.bindBuffer(gl.PIXEL_PACK_BUFFER, pbo);
        gl.bufferData(gl.PIXEL_PACK_BUFFER, pixels.byteLength, gl.STREAM_READ);
        gl.readPixels(0, 0, 16, 16, gl.RGBA, gl.UNSIGNED_BYTE, 0);
        const sync = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0);
        gl.flush();
        let completed = false;
        try {
          if (sync) {
            const deadline = performance.now() + (mobile ? 800 : 500);
            while (performance.now() < deadline && !gl.isContextLost()) {
              if (gl.getSyncParameter(sync, gl.SYNC_STATUS) === gl.SIGNALED) {
                completed = true;
                break;
              }
              await wait(pollMs);
            }
          }
          if (!completed || gl.isContextLost()) return {};
          gl.bindBuffer(gl.PIXEL_PACK_BUFFER, pbo);
          gl.getBufferSubData(gl.PIXEL_PACK_BUFFER, 0, pixels);
        } finally {
          gl.bindBuffer(gl.PIXEL_PACK_BUFFER, null);
          if (sync) gl.deleteSync(sync);
          gl.deleteBuffer(pbo);
        }
      } else {
        gl.readPixels(0, 0, 16, 16, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      }
      const webglHash = await sha256Short(pixels);

      return {
        gpu_vendor: String(vendor) || undefined,
        gpu_renderer: String(renderer) || undefined,
        max_texture: gl.getParameter(gl.MAX_TEXTURE_SIZE),
        gl_extensions: exts,
        gl_precision: vp && fp ? `${vp.precision}/${fp.precision}` : undefined,
        webgl: webglHash,
      };
    } finally {
      gl.getExtension('WEBGL_lose_context')?.loseContext();
    }
  }

  async function webgpuProbe() {
    if (!navigator.gpu?.requestAdapter) return {};
    const adapter = await navigator.gpu.requestAdapter({ powerPreference: 'low-power' });
    if (!adapter) return {};
    const info = adapter.info || (adapter.requestAdapterInfo ? await adapter.requestAdapterInfo() : null);
    const { maxTextureDimension2D, maxBufferSize, maxBindGroups, maxComputeWorkgroupSizeX } = adapter.limits || {};
    const infoLabel = info
      ? [info.vendor, info.architecture, info.device, info.description].filter(Boolean).join(' / ')
      : undefined;
    return {
      gpu_info: infoLabel || undefined,
      gpu_features: Array.from(adapter.features || []).sort().slice(0, 64),
      gpu_limits: JSON.stringify({ maxTextureDimension2D, maxBufferSize, maxBindGroups, maxComputeWorkgroupSizeX }),
    };
  }

  function renderCanvasOnce() {
    const c = document.createElement('canvas');
    c.width = 240;
    c.height = 64;
    const ctx = c.getContext('2d');
    if (!ctx) return null;
    const grad = ctx.createLinearGradient(0, 0, 240, 64);
    grad.addColorStop(0, '#ff5fa8');
    grad.addColorStop(0.5, '#3b82f6');
    grad.addColorStop(1, '#10b981');
    ctx.fillStyle = grad;
    ctx.fillRect(4, 4, 232, 56);
    ctx.fillStyle = 'rgba(15,23,42,0.82)';
    ctx.beginPath();
    ctx.arc(58, 32, 22, 0, Math.PI * 1.7, false);
    ctx.fill();
    ctx.font = '15.5px "Segoe UI", "PingFang SC", Arial, sans-serif';
    ctx.fillStyle = '#f8fafc';
    ctx.fillText('Kasugano 校验 0123 !@# 😀', 14, 38);
    return ctx.getImageData(0, 0, 240, 64).data;
  }

  async function canvasAndTextProbe() {
    const d1 = renderCanvasOnce();
    await idle();
    const d2 = renderCanvasOnce();
    if (!d1 || !d2) return {};
    const [h1, h2] = await Promise.all([sha256Short(d1), sha256Short(d2)]);
    await idle();

    const ctCanvas = document.createElement('canvas');
    ctCanvas.width = 48;
    ctCanvas.height = 24;
    const ct = ctCanvas.getContext('2d');
    let cleartype = false;
    let emojiVer = 'base';
    let textMetricsHash = '';
    if (ct) {
      ct.fillStyle = '#ffffff';
      ct.fillRect(0, 0, 48, 24);
      ct.fillStyle = '#000000';
      ct.font = '16px sans-serif';
      ct.fillText('I', 10, 18);
      const px = ct.getImageData(0, 0, 48, 24).data;
      for (let i = 0; i < px.length; i += 4) {
        if (px[i] !== px[i + 1] || px[i + 1] !== px[i + 2]) {
          cleartype = true;
          break;
        }
      }
      if (isMobile()) await idle();
      const wBase = ct.measureText('😀').width;
      for (const [ver, glyph] of [['15.1', '🐦‍🔥'], ['15.0', '🩷'], ['14.0', '🫠'], ['13.0', '🥷'], ['12.0', '🥱']]) {
        const w = ct.measureText(glyph).width;
        if (w > 0 && Math.abs(w - wBase) < wBase * 0.45) {
          emojiVer = ver;
          break;
        }
      }
      const m = ct.measureText('Kasugano测度Wg');
      textMetricsHash = await sha256Short([
        m.width,
        m.actualBoundingBoxLeft,
        m.actualBoundingBoxRight,
        m.actualBoundingBoxAscent,
        m.actualBoundingBoxDescent,
      ].map(v => Number(v || 0).toFixed(4)).join('|'));
    }

    const mathVals = [
      Math.acos(0.123456789), Math.acosh(1.54321), Math.asin(0.234567),
      Math.atanh(0.5), Math.cbrt(13.37), Math.cosh(1.2), Math.expm1(1.1),
      Math.log1p(0.98765), Math.sinh(1.3), Math.tan(-1e300),
    ].map(String).join(',');

    return {
      canvas: h1,
      canvas_repeat: h2,
      canvas_noise: h1 !== h2,
      cleartype,
      emoji: emojiVer,
      text_metrics: textMetricsHash || undefined,
      math: await sha256Short(mathVals),
    };
  }

  const FONT_CANDIDATES = [
    // OS built-in base fonts (kept for platform consistency & listed in server DEFAULT_FONTS)
    'Segoe UI', 'Calibri', 'Cambria', 'Consolas', 'Microsoft YaHei', 'SimSun',
    'Microsoft JhengHei', 'Yu Gothic', 'Meiryo', 'MS Gothic', 'Malgun Gothic',
    'Leelawadee UI', 'Nirmala UI', 'Roboto', 'Cascadia Code', 'Cascadia Mono',
    'Comic Sans MS', 'Arial', 'Times New Roman', 'Courier New', 'Verdana', 'Georgia',
    'DengXian', 'FangSong', 'KaiTi', 'SimHei', 'STKaiti', 'STSong', 'STXihei',
    'BIZ UDGothic', 'BIZ UDMincho', 'UD Digi Kyokasho N-R', 'Yu Mincho',
    'PingFang SC', 'Hiragino Sans GB', 'Heiti SC', 'Songti SC', 'Kaiti SC',
    'SF Pro Text', 'Menlo', 'Monaco', 'Helvetica Neue', 'Ubuntu', 'Cantarell',
    // Third-party CJK / designer / developer fonts (individualized user installs)
    'JetBrains Mono', 'Fira Code', 'Source Code Pro', 'Hack', 'Inconsolata', 'Iosevka',
    'Maple Mono', 'Sarasa Mono SC', 'Sarasa UI SC', 'LXGW WenKai', 'LXGW WenKai Mono',
    'HarmonyOS Sans SC', 'MiSans', 'OPPO Sans', 'Alibaba PuHuiTi', 'Source Han Sans SC',
    'Source Han Serif SC', 'Noto Sans CJK SC', 'Noto Serif CJK SC', 'YouYuan', 'LiSu',
    'FZShuTi', 'FZYaoTi', 'STCaiyun', 'STHupo', 'STXinwei', 'STZhongsong',
  ];

  async function fontsAndGeometryProbe() {
    const mobile = isMobile();
    const step = mobile ? 4 : 3;
    let ctx;
    try { ctx = new OffscreenCanvas(1, 1).getContext('2d'); } catch {}
    ctx ??= document.createElement('canvas').getContext('2d');
    const detected = [];
    if (ctx) {
      const sample = 'mmmmmmmmmmlli1WwGg测试字体道09';
      const bases = ['monospace', 'sans-serif', 'serif'];
      const baseWidths = {};
      for (const b of bases) {
        ctx.font = `72px ${b}`;
        baseWidths[b] = ctx.measureText(sample).width;
      }
      let sliceStart = performance.now();
      for (let i = 0; i < FONT_CANDIDATES.length; i++) {
        if (i % step === 0 || (mobile && performance.now() - sliceStart > 8)) {
          await idle();
          sliceStart = performance.now();
        }
        const font = FONT_CANDIDATES[i];
        let hit = false;
        for (const b of bases) {
          ctx.font = `72px "${font}", ${b}`;
          if (ctx.measureText(sample).width !== baseWidths[b]) {
            hit = true;
            break;
          }
        }
        if (hit) detected.push(font);
      }
    }

    await idle();
    const host = document.createElement('div');
    host.style.cssText = 'position:absolute;left:0;top:0;width:max-content;visibility:hidden;pointer-events:none';
    host.innerHTML = '<div id="dr" style="font:14.25px sans-serif;transform:scale(1.013)">Kasugano几何测度</div>'
      + '<svg width="200" height="40"><text id="st" x="4" y="20" font-size="13.7">Kasugano SVG 测度</text></svg>';
    ensureProbeSandbox().appendChild(host);
    let drKey;
    let bbKey;
    let tlKey;
    try {
      const dr = host.querySelector('#dr')?.getBoundingClientRect();
      const st = host.querySelector('#st');
      const bb = st?.getBBox?.();
      const tl = st?.getComputedTextLength?.();
      if (dr) drKey = `${dr.width.toFixed(5)},${dr.height.toFixed(5)},${dr.x.toFixed(5)}`;
      if (bb) bbKey = `${bb.width.toFixed(5)},${bb.height.toFixed(5)}`;
      if (typeof tl === 'number') tlKey = tl.toFixed(5);
    } finally {
      host.remove();
    }
    return {
      fonts: detected,
      dom_rect: drKey ? await sha256Short(drKey) : undefined,
      svg_bbox: bbKey ? await sha256Short(bbKey) : undefined,
      svg_length: tlKey !== undefined ? await sha256Short(tlKey) : undefined,
    };
  }

  // --- Silent Offline Audio & Media Capabilities (no hardware AudioContext / no Widevine prompt) ---
  async function renderOfflineAudio() {
    const OfflineCtx = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!OfflineCtx) return '';
    const ctx = new OfflineCtx(1, 4500, 44100);
    const osc = ctx.createOscillator();
    osc.type = 'triangle';
    osc.frequency.setValueAtTime(10000, ctx.currentTime);
    const comp = ctx.createDynamicsCompressor();
    comp.threshold.setValueAtTime(-50, ctx.currentTime);
    comp.knee.setValueAtTime(40, ctx.currentTime);
    comp.ratio.setValueAtTime(12, ctx.currentTime);
    comp.attack.setValueAtTime(0, ctx.currentTime);
    comp.release.setValueAtTime(0.25, ctx.currentTime);
    osc.connect(comp);
    comp.connect(ctx.destination);
    osc.start(0);
    const rendered = await ctx.startRendering();
    const samples = rendered.getChannelData(0).subarray(4000, 4500);
    let text = '';
    for (let i = 0; i < samples.length; i++) {
      if (i) text += ',';
      text += samples[i].toFixed(6);
    }
    return sha256Short(text);
  }

  async function offlineAudioProbe() {
    let a1;
    let a2;
    if (isMobile()) {
      a1 = await renderOfflineAudio();
      if (!a1) return {};
      await idle();
      a2 = await renderOfflineAudio();
    } else {
      [a1, a2] = await Promise.all([renderOfflineAudio(), renderOfflineAudio()]);
    }
    if (!a1 || !a2) return {};
    return {
      audio: a1,
      audio_repeat: a2,
      audio_noise: a1 !== a2,
      sample_rate: 44100,
      channels: 2,
    };
  }

  // WebRTC 首次创建 RTCPeerConnection 会同步等待媒体编码器工厂初始化（冷启动可达 400ms+）。
  // 借 mediaCapabilities.encodingInfo(webrtc) 与 VideoEncoder 在后台线程异步预热全套常用编码器（HTTP/HTTPS 均生效）。
  async function prepareCodecs() {
    const runners = [];
    if (navigator.mediaCapabilities?.encodingInfo) {
      for (const contentType of [
        'video/webm; codecs="vp8"',
        'video/webm; codecs="vp9"',
        'video/mp4; codecs="avc1.42E01E"',
        'video/mp4; codecs="hvc1.1.6.L93.B0"',
        'video/webm; codecs="av01.0.04M.08"',
      ]) {
        runners.push(() => navigator.mediaCapabilities.encodingInfo({
          type: 'webrtc',
          video: { contentType, width: 1280, height: 720, bitrate: 2500000, framerate: 30 },
        }).catch(() => {}));
      }
    }
    if (window.VideoEncoder?.isConfigSupported) {
      for (const codec of ['vp8', 'vp09.00.10.08', 'avc1.42E01E', 'hvc1.1.6.L93.B0', 'av01.0.04M.08']) {
        runners.push(() => VideoEncoder.isConfigSupported({
          codec, width: 1280, height: 720, bitrate: 2500000,
          framerate: 30, hardwareAcceleration: 'prefer-hardware',
        }).catch(() => {}));
      }
    }
    if (!runners.length) return;
    const step = isMobile() ? 3 : 2;
    try {
      for (let i = 0; i < runners.length; i += step) {
        await idle();
        await raceTimeout(
          Promise.all(runners.slice(i, i + step).map(fn => fn())),
          600,
          undefined,
        );
      }
    } catch {}
  }

  async function mediaAndCodecsProbe() {
    const out = {};
    try {
      if (navigator.mediaDevices?.enumerateDevices) {
        const devs = await navigator.mediaDevices.enumerateDevices();
        out.audio_inputs = devs.filter(d => d.kind === 'audioinput').length;
        out.audio_outputs = devs.filter(d => d.kind === 'audiooutput').length;
        out.video_inputs = devs.filter(d => d.kind === 'videoinput').length;
      }
    } catch {}

    await idle();
    const formats = {
      h264: 'video/mp4; codecs="avc1.42E01E"',
      hevc: 'video/mp4; codecs="hvc1.1.6.L93.B0"',
      vp9: 'video/webm; codecs="vp09.00.10.08"',
      av1: 'video/mp4; codecs="av01.0.04M.08"',
    };
    const types = [
      ...Object.values(formats),
      'video/webm; codecs="vp8"',
      'audio/webm; codecs="opus"',
      'audio/mp4; codecs="mp4a.40.2"',
      'audio/ogg; codecs="vorbis"',
    ];
    const countSupported = api => api?.isTypeSupported ? types.filter(t => api.isTypeSupported(t)).length : undefined;
    out.media_source = countSupported(window.MediaSource);
    out.media_recorder = countSupported(window.MediaRecorder);
    await idle();
    const codecs = kind => {
      const list = window.RTCRtpSender?.getCapabilities?.(kind)?.codecs;
      if (!Array.isArray(list)) return undefined;
      return Array.from(new Set(list.map(c => `${c.mimeType}/${c.clockRate}`))).sort().slice(0, 64);
    };
    out.audio_codecs = codecs('audio');
    out.video_codecs = codecs('video');

    if (navigator.mediaCapabilities?.decodingInfo) {
      await Promise.all(Object.entries(formats).map(async ([name, contentType]) => {
        try {
          const info = await navigator.mediaCapabilities.decodingInfo({
            type: 'file',
            video: { contentType, width: 1280, height: 720, bitrate: 2500000, framerate: 30 },
          });
          out[name] = Boolean(info.supported && info.powerEfficient);
        } catch {}
      }));
    }

    if (navigator.requestMediaKeySystemAccess) {
      await idle();
      try {
        await navigator.requestMediaKeySystemAccess('org.w3.clearkey', [{
          initDataTypes: ['cenc'],
          videoCapabilities: [{ contentType: 'video/mp4; codecs="avc1.42E01E"' }],
        }]);
        out.clearkey = true;
      } catch {
        out.clearkey = false;
      }
    }
    return out;
  }

  // --- Locale, Keyboard & Voices ---
  async function localeProbe() {
    const opts = Intl.DateTimeFormat(undefined, { hour: 'numeric' }).resolvedOptions();
    const out = {
      locale: opts.locale,
      time_zone: opts.timeZone,
      calendar: opts.calendar,
      numbering_system: opts.numberingSystem,
      hour_cycle: opts.hourCycle,
      languages: Array.from(navigator.languages || []).slice(0, 16),
    };
    if (Intl.Locale) {
      try {
        const loc = new Intl.Locale(opts.locale);
        const week = loc.getWeekInfo?.() || loc.weekInfo;
        if (week) out.week_info = JSON.stringify(week);
      } catch {}
    }
    if (Intl.supportedValuesOf) {
      if (isMobile()) await idle();
      for (const [name, key] of Object.entries({
        calendars: 'calendar',
        currencies: 'currency',
        time_zones: 'timeZone',
        numbering_systems: 'numberingSystem',
      })) {
        try { out[name] = Intl.supportedValuesOf(key).length; } catch {}
      }
    }
    try {
      if (navigator.keyboard?.getLayoutMap) {
        const map = await navigator.keyboard.getLayoutMap();
        out.keyboard = [map.get('KeyQ'), map.get('KeyW'), map.get('KeyY'), map.get('KeyZ'), map.get('Semicolon')].join('');
      }
    } catch {}
    try {
      if (window.speechSynthesis) {
        await idle();
        let list = speechSynthesis.getVoices();
        if (!list.length) {
          let onVoices;
          await raceTimeout(
            new Promise(resolve => {
              onVoices = resolve;
              speechSynthesis.addEventListener('voiceschanged', onVoices, { once: true });
            }),
            500,
            undefined,
          );
          if (onVoices) {
            try { speechSynthesis.removeEventListener('voiceschanged', onVoices); } catch {}
          }
          await idle();
          list = speechSynthesis.getVoices();
        }
        if (list.length) {
          out.voices = Array.from(new Set(
            list.map(v => `${v.name}|${v.lang}|${v.localService ? 1 : 0}`)
          )).sort().slice(0, 48);
        }
      }
    } catch {}
    return out;
  }

  // --- Runtime, Zero-Error DOM/Global Extensions, Wallets, Verified 17-bit Wasm & Integrity ---
  async function probeExtensionsAndWallets() {
    const wallets = [];
    const eth = window.ethereum;
    if (eth?.isMetaMask) wallets.push('MetaMask');
    if (eth?.isRabby || window.rabby) wallets.push('Rabby');
    if (eth?.isOKExWallet || window.okxwallet) wallets.push('OKX Wallet');
    if (eth?.isBitKeep || window.bitkeep) wallets.push('Bitget Wallet');
    if (eth?.isCoinbaseWallet || window.coinbaseWalletExtension) wallets.push('Coinbase Wallet');
    if (eth?.isTrust || window.trustwallet) wallets.push('Trust Wallet');
    if (window.phantom?.solana || window.solana?.isPhantom) wallets.push('Phantom');
    if (window.tronWeb || window.tronLink) wallets.push('TronLink');
    if (window.keplr) wallets.push('Keplr');
    if (window.unisat) wallets.push('UniSat');

    const hits = new Set();
    const docEl = document.documentElement;
    if (docEl.hasAttribute('data-immersive-translate-walked')
      || document.getElementById('immersive-translate-popup')) hits.add('immersive-translate');
    if (docEl.dataset?.darkreaderScheme || document.querySelector('meta[name="darkreader"]')) hits.add('dark-reader');
    if (window.__REACT_DEVTOOLS_GLOBAL_HOOK__) hits.add('react-devtools');
    if (window.__VUE_DEVTOOLS_GLOBAL_HOOK__) hits.add('vue-devtools');
    if (window.__REDUX_DEVTOOLS_EXTENSION__) hits.add('redux-devtools');
    if (document.querySelector('style#stylus-1, style.stylus')) hits.add('stylus');
    if (document.documentElement.hasAttribute('data-Grammarly-shadow-root')
      || document.querySelector('grammarly-desktop-integration')) hits.add('grammarly');

    const baitWrap = document.createElement('div');
    baitWrap.style.cssText = 'position:absolute;left:0;top:0;width:20px;height:20px;visibility:visible';
    const bait = document.createElement('div');
    bait.className = 'adsbox ad-banner pub_300x250 sponsor-ad';
    bait.style.cssText = 'position:absolute;left:0;top:0;width:10px;height:10px';
    baitWrap.appendChild(bait);
    ensureProbeSandbox().appendChild(baitWrap);
    let adBlock = false;
    try {
      const st = getComputedStyle(bait);
      adBlock = bait.offsetHeight === 0 || st.display === 'none' || st.visibility === 'hidden';
    } finally {
      baitWrap.remove();
    }

    return {
      extensions: Array.from(hits).sort(),
      wallets: Array.from(new Set(wallets)).sort(),
      ad_block: adBlock,
    };
  }

  async function wasmBitmap() {
    if (typeof WebAssembly?.validate !== 'function') return 0;
    const probes = [
      // 0: baseline
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00],
      // 1: mutable-globals
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x06, 0x06, 0x01, 0x7f, 0x01, 0x41, 0x00, 0x0b],
      // 2: sign-extension
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x05, 0x01, 0x60, 0x00, 0x01, 0x7f, 0x03, 0x02, 0x01, 0x00, 0x0a, 0x07, 0x01, 0x05, 0x00, 0x41, 0x00, 0xc0, 0x0b],
      // 3: saturating-float-to-int
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x05, 0x01, 0x60, 0x00, 0x01, 0x7f, 0x03, 0x02, 0x01, 0x00, 0x0a, 0x0b, 0x01, 0x09, 0x00, 0x43, 0x00, 0x00, 0x00, 0x00, 0xfc, 0x00, 0x0b],
      // 4: bulk-memory (section order 1->3->5->10, memory.fill)
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x04, 0x01, 0x60, 0x00, 0x00, 0x03, 0x02, 0x01, 0x00, 0x05, 0x03, 0x01, 0x00, 0x01, 0x0a, 0x0d, 0x01, 0x0b, 0x00, 0x41, 0x00, 0x41, 0x00, 0x41, 0x00, 0xfc, 0x0b, 0x00, 0x0b],
      // 5: reference-types
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x05, 0x01, 0x60, 0x00, 0x01, 0x6f, 0x03, 0x02, 0x01, 0x00, 0x0a, 0x06, 0x01, 0x04, 0x00, 0xd0, 0x6f, 0x0b],
      // 6: multi-value
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x06, 0x01, 0x60, 0x00, 0x02, 0x7f, 0x7f],
      // 7: simd128
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x05, 0x01, 0x60, 0x00, 0x01, 0x7b],
      // 8: relaxed-simd
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x06, 0x01, 0x60, 0x01, 0x7b, 0x01, 0x7b, 0x03, 0x02, 0x01, 0x00, 0x0a, 0x09, 0x01, 0x07, 0x00, 0x20, 0x00, 0xfd, 0x82, 0x02, 0x0b],
      // 9: bigint64
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x05, 0x01, 0x60, 0x00, 0x01, 0x7e],
      // 10: tail-call
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x04, 0x01, 0x60, 0x00, 0x00, 0x03, 0x02, 0x01, 0x00, 0x0a, 0x06, 0x01, 0x04, 0x00, 0x12, 0x00, 0x0b],
      // 11: extended-const
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x06, 0x09, 0x01, 0x7f, 0x00, 0x41, 0x01, 0x41, 0x02, 0x6a, 0x0b],
      // 12: exceptions
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x04, 0x01, 0x60, 0x00, 0x00, 0x0d, 0x03, 0x01, 0x00, 0x00],
      // 13: threads / shared memory
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x05, 0x04, 0x01, 0x03, 0x01, 0x01],
      // 14: memory64
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x05, 0x03, 0x01, 0x04, 0x01],
      // 15: gc (section length 3)
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x03, 0x01, 0x5f, 0x00],
      // 16: multi-memory
      [0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x05, 0x05, 0x02, 0x00, 0x01, 0x00, 0x01],
    ];
    let mask = 0;
    for (let i = 0; i < probes.length; i++) {
      if (i && i % 5 === 0) await idle();
      try {
        if (WebAssembly.validate(new Uint8Array(probes[i]))) mask |= (1 << i);
      } catch {}
    }
    return mask;
  }

  function measureTimerStep() {
    let min = Infinity;
    let prev = performance.now();
    for (let i = 0; i < 200; i++) {
      const cur = performance.now();
      if (cur > prev && cur - prev < min) min = cur - prev;
      prev = cur;
    }
    return Number.isFinite(min) ? Number(min.toFixed(4)) : 0;
  }

  async function runtimeAndIntegrityProbe() {
    const apiList = [
      'usb', 'serial', 'hid', 'midi', 'bluetooth', 'wakeLock',
      'credentials', 'keyboard', 'locks', 'gpu', 'xr', 'storage',
    ];
    let apiBitmap = 0;
    apiList.forEach((k, idx) => {
      if (k in navigator || (k === 'midi' && 'requestMIDIAccess' in navigator)) apiBitmap |= (1 << idx);
    });
    if ('IdleDetector' in window) apiBitmap |= (1 << 12);
    if ('PressureObserver' in window) apiBitmap |= (1 << 13);
    if ('queryLocalFonts' in window) apiBitmap |= (1 << 14);
    if ('showOpenFilePicker' in window) apiBitmap |= (1 << 15);

    const permNames = ['clipboard-write', 'storage-access', 'local-fonts', 'screen-wake-lock'];
    const perms = [];
    if (navigator.permissions?.query) {
      await Promise.all(permNames.map(async name => {
        try {
          const st = await navigator.permissions.query({ name });
          perms.push(`${name}:${st.state}`);
        } catch {}
      }));
    }
    perms.sort();
    const nativeFns = [
      HTMLCanvasElement.prototype.toDataURL,
      CanvasRenderingContext2D.prototype.getImageData,
      CanvasRenderingContext2D.prototype.measureText,
      AudioBuffer.prototype.getChannelData,
      Function.prototype.toString,
    ].filter(Boolean);
    const nativeConsistent = nativeFns.every(fn => /\[native code\]/.test(Function.prototype.toString.call(fn)));
    await idle();

    let iframeConsistent;
    const frame = document.createElement('iframe');
    frame.style.display = 'none';
    frame.sandbox = 'allow-same-origin';
    ensureProbeSandbox().appendChild(frame);
    try {
      const fNav = frame.contentWindow?.navigator;
      if (fNav) {
        iframeConsistent = fNav.userAgent === navigator.userAgent
          && fNav.platform === navigator.platform
          && fNav.hardwareConcurrency === navigator.hardwareConcurrency
          && fNav.language === navigator.language;
      }
    } catch {} finally {
      frame.remove();
    }

    let workerConsistent;
    await idle();
    let worker;
    let blobUrl;
    try {
      if (window.Worker && window.Blob && URL.createObjectURL) {
        const blob = new Blob([
          'self.postMessage([navigator.userAgent,navigator.platform,navigator.hardwareConcurrency,navigator.language]);',
        ], { type: 'application/javascript' });
        blobUrl = URL.createObjectURL(blob);
        worker = new Worker(blobUrl);
        const res = await raceTimeout(
          new Promise(resolve => {
            worker.onmessage = e => resolve(e.data);
            worker.onerror = () => resolve(null);
          }),
          800,
          null,
        );
        if (Array.isArray(res)) {
          workerConsistent = res[0] === navigator.userAgent
            && res[1] === navigator.platform
            && res[2] === navigator.hardwareConcurrency
            && res[3] === navigator.language;
        }
      }
    } catch {} finally {
      try { worker?.terminate(); } catch {}
      if (blobUrl) {
        try { URL.revokeObjectURL(blobUrl); } catch {}
      }
    }

    await idle();
    const windowProps = Object.getOwnPropertyNames(window).length;

    await idle();
    const elementProps = Object.getOwnPropertyNames(HTMLElement.prototype).length;
    const cdp = Boolean(
      window.cdc_adoQpoasnfa76pfcZLmcfl_Array
      || window.__playwright
      || window.__puppeteer_evaluation_script__
      || Object.keys(document).some(k => k.startsWith('$cdc_') || k.startsWith('$wdc_'))
    );
    const headless = /HeadlessChrome/i.test(navigator.userAgent)
      || (navigator.languages && navigator.languages.length === 0);

    await idle();
    const cssProps = getComputedStyle(document.documentElement).length;

    await idle();
    const wasm = await wasmBitmap();
    if (isMobile()) await idle();
    const timerStep = measureTimerStep();

    return {
      permissions: perms.join(','),
      api_bitmap: apiBitmap,
      window_properties: windowProps,
      element_properties: elementProps,
      css_properties: cssProps,
      wasm,
      timer_step: timerStep,
      webdriver: Boolean(navigator.webdriver),
      headless: Boolean(headless),
      cdp,
      native_functions: nativeConsistent,
      iframe_consistent: iframeConsistent,
      worker_consistent: workerConsistent,
    };
  }

  // --- Five Concurrent Multi-Route Network Probes ---
  async function fetchTraceIp(url, mode = 'cors') {
    try {
      const res = await fetchTimed(url, {
        cache: 'no-store',
        credentials: 'omit',
        mode,
        referrerPolicy: 'no-referrer',
      }, 2500);
      if (!res.ok) return undefined;
      const text = await res.text();
      return text.match(/^ip=([a-fA-F0-9:.]+)$/m)?.[1];
    } catch {
      return undefined;
    }
  }

  async function probeDomesticDirect() {
    const out = {};
    const ipipTask = (async () => {
      try {
        const res = await fetchTimed('https://myip.ipip.net/json', {
          cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
        }, 2500);
        if (!res.ok) return;
        const body = await res.json();
        const ip = typeof body?.data?.ip === 'string' ? body.data.ip.trim() : '';
        const loc = body?.data?.location;
        if (IPV4_RE.test(ip) && Array.isArray(loc) && loc[0] === '中国' && !['香港', '澳门', '台湾'].includes(loc[1])) {
          out.cn_direct_ip = ip;
          if (loc[1]) out.province = String(loc[1]);
          if (loc[2]) out.city = String(loc[2]);
          if (loc[4]) out.isp = String(loc[4]);
        }
      } catch {}
    })();
    const qqTask = (async () => {
      try {
        const res = await fetchTimed('https://ipv4.gdt.qq.com/get_client_ip', {
          cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
        }, 2500);
        if (!res.ok) return;
        const ip = (await res.text()).trim();
        if (!out.cn_direct_ip && IPV4_RE.test(ip)) out.cn_direct_ip = ip;
      } catch {}
    })();
    await Promise.all([ipipTask, qqTask]);
    return out;
  }

  async function probeIpv6Direct() {
    try {
      const res = await fetchTimed('https://v6.ident.me', {
        cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
      }, 2500);
      if (!res.ok) return {};
      const ip = (await res.text()).trim();
      return ip.includes(':') ? { ipv6: ip } : {};
    } catch {
      return {};
    }
  }

  async function probeDnsExit() {
    try {
      const rand = Array.from(crypto.getRandomValues(new Uint8Array(16)))
        .map(b => b.toString(16).padStart(2, '0')).join('');
      const res = await fetchTimed(`https://${rand}.edns.ip-api.com/json`, {
        cache: 'no-store', credentials: 'omit', referrerPolicy: 'no-referrer',
      }, 2500);
      if (!res.ok) return {};
      const body = await res.json();
      const out = {};
      if (body?.dns?.ip) out.dns_ip = String(body.dns.ip);
      if (body?.dns?.geo) out.asn = String(body.dns.geo);
      return out;
    } catch {
      return {};
    }
  }

  async function probeWebRtcStun() {
    const Peer = window.RTCPeerConnection || window.webkitRTCPeerConnection;
    if (!Peer) return {};
    const out = {};
    const hostRank = { none: 0, mdns: 1, lan_ip: 2 };
    let hostType = 'none';
    let pc;
    try {
      pc = new Peer({
        iceServers: [{
          urls: [
            'stun:stun.chat.bilibili.com:3478',
            'stun:stun.douyucdn.cn:18000',
            'stun:stun.hitv.com:3478',
            'stun:stun.l.google.com:19302',
          ],
        }],
      });
      pc.createDataChannel('d');
      await raceTimeout(
        (async () => {
          const gathered = new Promise(resolve => {
            pc.onicecandidate = ev => {
              const cand = ev?.candidate?.candidate;
              if (!cand) return resolve();
              const parts = cand.trim().split(/\s+/);
              const addr = parts[4] || '';
              const typIdx = parts.indexOf('typ');
              const typ = typIdx >= 0 ? parts[typIdx + 1] : '';
              if (typ === 'host') {
                const kind = addr.endsWith('.local') ? 'mdns' : (addr ? 'lan_ip' : 'none');
                if (hostRank[kind] > hostRank[hostType]) hostType = kind;
              } else if (typ === 'srflx' && addr && !addr.endsWith('.local')) {
                if (addr.includes(':')) {
                  if (!out.webrtc_ipv6) out.webrtc_ipv6 = addr;
                } else if (IPV4_RE.test(addr)) {
                  if (!out.webrtc_ipv4) out.webrtc_ipv4 = addr;
                }
              }
            };
            pc.onicegatheringstatechange = () => {
              if (pc.iceGatheringState === 'complete') resolve();
            };
          });
          const offer = await pc.createOffer();
          await pc.setLocalDescription(offer);
          await gathered;
        })(),
        1800,
        undefined,
      );
    } catch {} finally {
      try { pc?.close(); } catch {}
    }
    out.host_type = hostType;
    return out;
  }

  async function probeAllTraces() {
    const [tLocal, tGpt, tClaude, tCf] = await Promise.all([
      fetchTraceIp('/cdn-cgi/trace', 'same-origin'),
      fetchTraceIp('https://chatgpt.com/cdn-cgi/trace'),
      fetchTraceIp('https://claude.ai/cdn-cgi/trace'),
      fetchTraceIp('https://www.cloudflare.com/cdn-cgi/trace'),
    ]);
    const out = {};
    if (tLocal) out.trace_local = tLocal;
    if (tGpt) out.trace_chatgpt = tGpt;
    if (tClaude) out.trace_claude = tClaude;
    if (tCf) out.trace_cloudflare = tCf;
    return out;
  }

  // --- Submit Snapshot ---
  async function submitSnapshot(fields, token) {
    await idle();
    const payload = { ...fields };
    if (token) payload.storage_did = token;
    const response = await fetchTimed('/claim/probe', {
      method: 'POST',
      credentials: 'same-origin',
      mode: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }, 4000);
    const signed = response.headers.get('X-Claim-Sync');
    if (response.status === 204 && signed) {
      return await syncStorageToken(signed);
    }
    return token;
  }

  async function start() {
    ensureProbeSandbox();
    await waitMobileStartupQuiet();
    await idle();

    let token = await raceTimeout(syncStorageToken(), 1500, undefined);
    await idle();
    fetchTimed('/claim/etag', { cache: 'no-cache', credentials: 'same-origin' }, 3000).catch(() => {});

    const fields = {};
    const assignClean = extra => {
      if (!extra || typeof extra !== 'object') return;
      for (const [k, v] of Object.entries(extra)) {
        if (v !== undefined && v !== null && v !== '') fields[k] = v;
      }
    };

    const runBounded = async (fn, ms = 3200) => {
      let timer;
      let stopped = false;
      const budget = isMobile() ? Math.max(ms, 4500) : ms;
      try {
        await idle();
        // 动画打断或移动端微片排队期间不能让等待中的任务过期，后台隐藏标签页等待可见恢复而非空转续排。
        const timeout = new Promise(resolve => {
          const check = () => {
            if (stopped) return;
            if (document.hidden) {
              waitVisible().then(() => {
                if (!stopped) timer = setTimeout(check, budget);
              });
              return;
            }
            if (paused() || pending.length || sliceScheduled) {
              timer = setTimeout(check, budget);
              return;
            }
            const elapsed = performance.now() - lastSliceAt;
            if (lastSliceAt > 0 && elapsed < budget) {
              timer = setTimeout(check, Math.ceil(budget - elapsed));
              return;
            }
            resolve(null);
          };
          timer = setTimeout(check, budget);
        });
        const res = await Promise.race([fn(), timeout]);
        assignClean(res);
      } catch {} finally {
        stopped = true;
        clearTimeout(timer);
      }
    };

    const codecsReady = prepareCodecs();
    const asyncNetworkAndHeavyJobs = [
      runBounded(probeDomesticDirect, 3000),
      runBounded(probeIpv6Direct, 3000),
      runBounded(probeDnsExit, 3000),
      codecsReady.then(() => runBounded(probeWebRtcStun, 2400)),
      runBounded(probeAllTraces, 3000),
      runBounded(clientHints, 2000),
      runBounded(hardwareExtras, 2000),
      runBounded(refreshRate, 2500),
      runBounded(webgpuProbe, 2000),
      runBounded(offlineAudioProbe, 2500),
      codecsReady.then(() => runBounded(mediaAndCodecsProbe, 2500)),
      runBounded(localeProbe, 2000),
      runBounded(probeExtensionsAndWallets, 1500),
    ];

    for (const fastFn of [
      browserBasics,
      displayMetrics,
      webglProbe,
      canvasAndTextProbe,
      fontsAndGeometryProbe,
      runtimeAndIntegrityProbe,
    ]) {
      await runBounded(fastFn, 2500);
    }

    const firstSnapshot = JSON.stringify(fields);
    try {
      token = await submitSnapshot(JSON.parse(firstSnapshot), token);
    } catch {}

    await Promise.all(asyncNetworkAndHeavyJobs);
    releaseProbeSandbox();
    if (JSON.stringify(fields) !== firstSnapshot) {
      try {
        await submitSnapshot(fields, token);
      } catch {}
    }
  }

  start().catch(() => {}).finally(releaseProbeSandbox);
})();
