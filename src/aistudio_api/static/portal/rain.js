// Graceful Butterfly IV · 2995727885. No audio, post-process buffer or CPU particle walk.
(() => {
  'use strict';

  const root = new URL('.', document.currentScript?.src || document.baseURI);
  const fullDrops = 5000, fullTrails = 150;
  const dropSpan = 2048 * 2.02020, trailSpan = 2000 * 2.36047;
  const TAU = 2 * Math.PI;

  // All UVs use a top-left origin (as do the unflipped HTML images).
  // Both passes project in the original world. Convert only at the final sample,
  // after applying refraction, so a half-width asset doesn't halve the bend.
  const sampleHero = `
    uniform vec4 assetRect;
    vec4 sampleHero(vec2 worldUV) {
      return textureLod(hero, (worldUV - assetRect.xy) / assetRect.zw, lod);
    }`;

  const backgroundVS = `#version 300 es
    uniform vec4 crop;
    out vec2 uv;
    void main() {
      vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
      uv = crop.xy + p * crop.zw;
      gl_Position = vec4(p * vec2(2,-2) + vec2(-1,1), 0, 1);
    }`;

  const backgroundFS = `#version 300 es
    precision highp float;
    uniform sampler2D hero;
    uniform float lod;
    in vec2 uv;
    out vec4 color;
    ${sampleHero}
    void main() {
      color = sampleHero(uv);
    }`;

  const particleVS = `
    precision highp float;
    precision highp int;
    const vec2 scene = vec2(3840., 2160.);
    uniform vec4 crop;
    uniform float time, widthScale, lengthScale, strength;
    uniform uint epoch;
    uniform vec2 spawnX; // centre and width in world pixels
    #ifdef TRAIL
      uniform float trailCount;
    #endif
    #ifndef TRAIL
      layout(location=0) in vec3 birth; // time modulo 64, lifespan, random seed
    #endif
    out vec2 uv;
    out vec2 sceneUV;
    flat out vec2 axis;
    flat out float opacity;

    float randomValue(inout uint state) {
      state = state * 747796405u + 2891336453u;
      uint x = ((state >> ((state >> 28u) + 4u)) ^ state) * 277803737u;
      return float((x >> 22u) ^ x) * (1.0 / 4294967296.0);
    }

    void main() {
      vec2 st = vec2(gl_VertexID & 1, gl_VertexID >> 1);
      vec2 local = st - .5;
      vec2 pos;
      #ifdef TRAIL
        // Spread births evenly over three seconds, including smaller emitters.
        float t = time - float(gl_InstanceID) * (3. / trailCount);
        if (t < 0. && epoch == 0u) {
          gl_Position = vec4(2,2,2,1);
          return;
        }
        float cycle = floor(t / 3.);
        float age = t - 3. * cycle;
        float f = age / 3.;
        uint s = (epoch + uint(cycle + 1.)) * 150u + uint(gl_InstanceID);
        float x = spawnX.x + (randomValue(s) - .5) * spawnX.y;
        float y = (randomValue(s) * 2. - 1.) * 250.;
        float v0 = mix(10., 100., randomValue(s)) * .6;
        float speed = v0 + 240. * age;
        // World-space emitter: scale the spawn box, not the falling quad.
        pos = vec2(x, 2160. - 1214.703 - 500. + y * 2.66768);
        pos.y += (v0 + 120. * age) * age;
        float size = mix(50., 200., randomValue(s)) * .5 * mix(.5, 1., f);
        // The JSON omits the renderer defaults. Calibration against 4K
        // desktop frames gives ~3.35 px for the moving core; the transparent
        // sides of the shaft must not be counted as the width of the line.
        float w = size * .195;
        // ComputeParticleTrailTangents + ComputeParticlePosition. The shaft
        // is 1:2, centered on the particle, with UV y=0 at the moving head.
        float stretch = clamp(speed * .1, 1., 10.);
        pos -= local * vec2(w * widthScale, size * .25 * 2. * stretch * lengthScale);
        uv = st;
        opacity = min(1., min(f / .3, (1. - f) / .5));
        axis = vec2(-1., 0.);
      #else
        float age = mod(time - birth.x + .001, 64.) - .001;
        if (age >= birth.y) {
          gl_Position = vec4(2., 2., 2., 1.);
          return;
        }
        uint s = uint(birth.z);
        float x = spawnX.x + (randomValue(s) - .5) * spawnX.y;
        float y = (randomValue(s) * 2. - 1.) * 1024.;
        float v0 = 30. * .5 * randomValue(s);
        // Keep the seed sequence intact, but cull before exp and rotation.
        float size = mix(50., 100., randomValue(s)) * .6;
        float angle = randomValue(s) * ${TAU};
        // One random frame for the entire lifetime. UVs from TEXS0003.
        float frame = min(4., floor(randomValue(s) * 5.));
        // fadeouttime is where fading STARTS. A newly emitted drop is at full alpha.
        opacity = mix(.05, 1., randomValue(s)) * clamp((1. - age / birth.y) / .9, 0., 1.);
        if (opacity <= .001) {
          gl_Position = vec4(2., 2., 2., 1.);
          return;
        }
        // dv/dt = g - drag*v. Use the integral directly, even after a frame skip.
        float terminal = 5. * .5 / 2.;
        y += terminal * age + (v0 - terminal) * .5 * (1. - exp(-2. * age));
        axis = vec2(cos(angle), sin(angle));
        vec2 down = vec2(-axis.y, axis.x);
        // Measured local sprite edge = half the overridden size, BEFORE XY scaling.
        vec2 delta = (axis * local.x + down * local.y) * (size * .5 * widthScale);
        pos = vec2(x, 2160. - 1148.35242 + y * 1.18549)
            + delta * vec2(2.02020, 1.18549);
        uv = vec2((frame + st.x) * .2, st.y);
      #endif
      // Tangents are normalized before applying refract amount, regardless of size.
      axis *= .05 * strength * opacity;
      sceneUV = pos / scene;
      vec2 p = (sceneUV - crop.xy) / crop.zw;
      gl_Position = vec4(p * vec2(2,-2) + vec2(-1,1), 0, 1);
    }`;

  const particleFS = `
    precision highp float;
    uniform sampler2D hero, atlas;
    uniform float lod;
    in vec2 uv;
    in vec2 sceneUV;
    flat in vec2 axis;
    flat in float opacity;
    out vec4 color;
    ${sampleHero}
    void main() {
      #ifdef TRAIL
        // light_shafts_0 is RG88. ConvertTextureFormat = .rrrg, R is white.
        float mask = texture(atlas, uv).r;
        vec2 normal = vec2(1., mask * 2. - 1.);
        float alpha = opacity * mask;
      #else
        // AG from the RGBA8888 normals was repacked to RG. Normal mask
        // and blank albedo are both constant white over all five frames.
        vec2 normal = texture(atlas, uv).rg * 2. - 1.;
        float alpha = opacity;
      #endif
      vec2 offset = axis * normal.x + vec2(-axis.y, axis.x) * normal.y;
      // The scene's copybackground samples the clean image, not other droplets.
      // Fix the background LOD so steep changes in refraction don't blur the image.
      color = vec4(sampleHero(sceneUV + offset).rgb, alpha);
    }`;

  // Only birth events touch the CPU. The earliest expiry sits at the root of
  // this heap, so hitting maxcount skips straight to the next available slot.
  function makeEmitter(drops, rate) {
    const data = new Float32Array(drops * 3);
    const expires = new Float64Array(drops);
    const heap = new Uint16Array(drops);
    const interval = 1 / rate;
    let count = 0, next = interval;
    function emit(now) {
      let changed = false;
      while (next <= now + 1e-9) {
        const reuse = count > 0 && expires[heap[0]] <= next;
        let k = reuse ? 0 : count;
        const slot = reuse ? heap[0] : count++;
        const life = 10 + Math.random() * 20;
        data[slot * 3] = next % 64;
        data[slot * 3 + 1] = life;
        data[slot * 3 + 2] = Math.floor(Math.random() * 16777216);
        expires[slot] = next + life;

        // Sift up for a new slot or down for a recycled root.
        while (k > 0) {
          const parent = (k - 1) >> 1;
          if (expires[heap[parent]] <= expires[slot]) break;
          heap[k] = heap[parent];
          k = parent;
        }
        for (let child = k * 2 + 1; child < count; child = k * 2 + 1) {
          if (child + 1 < count && expires[heap[child + 1]] < expires[heap[child]]) child++;
          if (expires[slot] <= expires[heap[child]]) break;
          heap[k] = heap[child];
          k = child;
        }
        heap[k] = slot;
        next += interval;
        if (count === drops) next = Math.max(next, expires[heap[0]]);
        changed = true;
      }
      return changed;
    }
    return { data, emit, get count() { return count; } };
  }

  async function loadMap(name, width, height) {
    const image = new Image();
    image.src = new URL('assets/' + name, root).href;
    await image.decode();
    if (image.naturalWidth !== width || image.naturalHeight !== 2 * height - (height >> 7))
      throw Error('Unexpected particle map dimensions');
    // Crop first. WebGL can reject a large DOM source at a small mip level
    // even if an UNPACK_SKIP_ROWS subrectangle would fit.
    const levels = [];
    for (let i = 0, row = 0; i < 8; i++) {
      levels.push(createImageBitmap(image, 0, row, width >> i, height >> i,
        { colorSpaceConversion: 'none', premultiplyAlpha: 'none' }));
      row += height >> i;
    }
    return Promise.all(levels);
  }

  window.startRain = function startRain(canvas, img, opts = {}) {
    const motion = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (motion?.matches || !canvas || !img?.naturalWidth) return null;
    const {
      assetRect, anchor, crop: initialCrop, maxDpr = Infinity, pixelBudget = Infinity,
      maxFps = Infinity, dropStrength = 1, streakStrength = 1,
      dropSize = 1, streakWidth = 1, streakLength = 1
    } = opts;

    let gl;
    try {
      gl = canvas.getContext('webgl2', {
        alpha: false, antialias: false, depth: false, stencil: false,
        powerPreference: 'low-power'
      });
    } catch { return null; }
    if (!gl || gl.isContextLost()) return null;

    const cleanup = [];
    let raf = 0, last = null, elapsed = 0, stopped = false, dirty = true;
    const textureWidth = img.naturalWidth, textureHeight = img.naturalHeight;
    const frameInterval = 1000 / maxFps;
    let bg, beads, streaks, buffer, emitter, trails, span, crop = initialCrop;
    let waitUntil = 0, mapsReady = false;

    function program(vs, fs) {
      const p = gl.createProgram();
      cleanup.push(() => gl.deleteProgram(p));
      for (const [type, source] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
        const sh = gl.createShader(type);
        gl.shaderSource(sh, source);
        gl.compileShader(sh);
        gl.attachShader(p, sh);
        gl.deleteShader(sh);
      }
      gl.linkProgram(p);
      if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
        throw Error([gl.getProgramInfoLog(p), ...gl.getAttachedShaders(p).map(s => gl.getShaderInfoLog(s))].join('\n'));
      }
      gl.useProgram(p);
      const u = {};
      for (let i = 0, n = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS); i < n; i++) {
        const { name } = gl.getActiveUniform(p, i);
        u[name] = gl.getUniformLocation(p, name);
      }
      gl.uniform1i(u.hero, 0);
      gl.uniform4fv(u.assetRect, assetRect);
      return { p, u };
    }

    function texture(unit, img, format) {
      const tex = gl.createTexture();
      cleanup.push(() => gl.deleteTexture(tex));
      gl.activeTexture(gl.TEXTURE0 + unit);
      gl.bindTexture(gl.TEXTURE_2D, tex);
      if (unit === 0) {
        gl.texImage2D(gl.TEXTURE_2D, 0, format, gl.RGBA, gl.UNSIGNED_BYTE, img);
        gl.generateMipmap(gl.TEXTURE_2D);
      } else {
        // Eight original mip levels, stacked vertically by decode_rain.py.
        const channels = format === gl.RG8 ? gl.RG : gl.RED;
        gl.texStorage2D(gl.TEXTURE_2D, img.length, format, img[0].width, img[0].height);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAX_LEVEL, img.length - 1);
        img.forEach((level, i) =>
          gl.texSubImage2D(gl.TEXTURE_2D, i, 0, 0, channels, gl.UNSIGNED_BYTE, level));
      }
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      if (gl.getError() !== gl.NO_ERROR) throw Error('WebGL texture upload failed on unit ' + unit);
    }

    function fitEmitters() {
      // Stable boxes anchored to the iris. Browser chrome resizing within one
      // box only moves the camera. Keep the larger box until the next source.
      const local = assetRect[2] < 1;
      const width = crop[2] * 3840;
      const next = !local ? 0 : width <= 1152 && span !== 1440 ? 1152 : 1440;
      if (span === next) return;
      span = next;
      const centre = (assetRect[0] + assetRect[2] * anchor) * 3840 + (.5 - anchor) * span;
      // Only sprite radii need to extend past the box. Optical bleed is
      // already present in the texture, not part of the emission area.
      const dropWidth = local ? span + 88 * dropSize : dropSpan;
      const trailWidth = local ? span + 20 * streakWidth : trailSpan;
      const drops = Math.ceil(fullDrops * (dropWidth / dropSpan));
      trails = Math.ceil(fullTrails * (trailWidth / trailSpan));
      emitter = makeEmitter(drops, 400 * dropWidth / dropSpan);
      elapsed = 0;
      gl.useProgram(beads.p);
      gl.uniform2f(beads.u.spawnX, local ? centre : 1897.10767, dropWidth);
      gl.useProgram(streaks.p);
      gl.uniform2f(streaks.u.spawnX, local ? centre : 1933.1748, trailWidth);
      gl.uniform1f(streaks.u.trailCount, trails);
    }

    function resize() {
      const cw = Math.max(1, canvas.clientWidth), ch = Math.max(1, canvas.clientHeight);
      const tw = textureWidth * crop[2] / assetRect[2];
      const th = textureHeight * crop[3] / assetRect[3];
      const dpr = Math.min(window.devicePixelRatio || 1, maxDpr,
        tw / cw, th / ch, Math.sqrt(pixelBudget / (cw * ch)));
      const w = Math.max(1, Math.round(cw * dpr));
      const h = Math.max(1, Math.round(ch * dpr));
      if (canvas.width !== w) canvas.width = w;
      if (canvas.height !== h) canvas.height = h;
      gl.viewport(0, 0, w, h);
      const lod = Math.max(0, Math.log2(Math.max(tw / w, th / h)) - .5);
      for (const { p, u } of [bg, beads, streaks]) {
        gl.useProgram(p);
        gl.uniform4fv(u.crop, crop);
        gl.uniform1f(u.lod, lod);
      }
      fitEmitters();
      dirty = false;
    }

    // The owner computes CSS object-position and this world crop together.
    function setCrop(next) {
      if (stopped) return;
      crop = next;
      dirty = true;
      if (!mapsReady) {
        resize();
        paintBase();
      }
    }

    function paintBase() {
      gl.disable(gl.BLEND);
      gl.useProgram(bg.p);
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }

    function frame(now) {
      raf = 0;
      if (stopped || document.hidden) return;
      if (!dirty && now + .5 < waitUntil) {
        raf = requestAnimationFrame(frame);
        return;
      }
      waitUntil = (dirty ? now : Math.max(waitUntil, now - 1)) + frameInterval;
      if (last !== null) elapsed += Math.min(.25, Math.max(0, now - last) * .001);
      last = now;
      if (dirty) resize();
      const t = elapsed + 10; // Rain_main.starttime, no pre-roll for the fast layer
      if (emitter.emit(t)) {
        gl.bufferData(gl.ARRAY_BUFFER, emitter.data, gl.STREAM_DRAW);
      }
      paintBase();
      gl.enable(gl.BLEND);
      gl.useProgram(beads.p);
      gl.uniform1f(beads.u.time, t % 64);
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, emitter.count);
      gl.useProgram(streaks.p);
      const epoch = Math.floor(elapsed / 768);
      gl.uniform1ui(streaks.u.epoch, epoch * 256);
      gl.uniform1f(streaks.u.time, elapsed % 768);
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, trails);
      raf = requestAnimationFrame(frame);
    }

    function visibility() {
      cancelAnimationFrame(raf);
      last = null;
      waitUntil = 0;
      if (!stopped && !document.hidden) raf = requestAnimationFrame(frame);
    }
    function lost(event) {
      if (stopped) return;
      if (event?.type === 'webglcontextlost') event.preventDefault();
      stop();
      canvas.dispatchEvent(new Event('rain:lost'));
    }
    function stop() {
      if (stopped) return;
      stopped = true;
      cancelAnimationFrame(raf);
      document.removeEventListener('visibilitychange', visibility);
      canvas.removeEventListener('webglcontextlost', lost);
      if (!gl.isContextLost()) {
        gl.bindVertexArray(null);
        gl.useProgram(null);
        for (const release of cleanup) release();
      }
    }

    try {
      const vao = gl.createVertexArray();
      cleanup.push(() => gl.deleteVertexArray(vao));
      gl.bindVertexArray(vao);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.BROWSER_DEFAULT_WEBGL);
      texture(0, img, gl.RGBA8);
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
      bg = program(backgroundVS, backgroundFS);
      const version = '#version 300 es\n';
      beads = program(version + particleVS, version + particleFS);
      gl.uniform1i(beads.u.atlas, 1);
      gl.uniform1f(beads.u.strength, dropStrength);
      gl.uniform1f(beads.u.widthScale, dropSize);
      const trail = version + '#define TRAIL\n';
      streaks = program(trail + particleVS, trail + particleFS);
      gl.uniform1i(streaks.u.atlas, 2);
      gl.uniform1f(streaks.u.strength, streakStrength);
      gl.uniform1f(streaks.u.widthScale, streakWidth);
      gl.uniform1f(streaks.u.lengthScale, streakLength);

      buffer = gl.createBuffer();
      cleanup.push(() => gl.deleteBuffer(buffer));
      gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);
      gl.vertexAttribDivisor(0, 1);
      gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      resize();
      paintBase(); // synchronous first frame while the two maps decode
      canvas.addEventListener('webglcontextlost', lost);
      Promise.all([loadMap('rain-drops.webp', 1280, 256), loadMap('rain-shaft.webp', 256, 512)])
        .then(([normal, shaft]) => {
          try {
            if (stopped) return;
            texture(1, normal, gl.RG8);
            texture(2, shaft, gl.R8);
          } finally {
            for (const level of [...normal, ...shaft]) level.close();
          }
          mapsReady = true;
          document.addEventListener('visibilitychange', visibility);
          visibility();
        }).catch(error => {
          if (!stopped) { console.warn('[rain]', error); lost(); }
        });
      return { stop, setCrop };
    } catch (error) {
      console.warn('[rain]', error);
      stop();
      return null;
    }
  };
})();

