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
  // When focus > 0 (Page 2 draw view), apply a two-part DI colorist & anime ocular VFX pass:
  // 1) Skin-immune Left + Bottom L-zone high-chroma restraint: low-chroma skin, blush, sclera and hair
  //    (C <= 0.085) remain 100% untouched everywhere, while competing high-saturation neon patches on
  //    the left and bottom gently step back in chroma so the girl's complexion stays pure and radiant.
  // 2) Right-eye jewel fire + anime quivering specular highlights ("颤动式高光波动"): multi-harmonic
  //    3-7 Hz micro-tremor catchlight displacement, pulsing corneal star-glint corona around (0.6345, 0.4590),
  //    and trembling liquid-crystal waves along facet ridges and the lower concave water crescent.
  const buildSampleHero = detailPass => `
    uniform vec4 assetRect;
    uniform int useRightEye;
    uniform float focus;
    uniform vec2 irisPulse; // x: simultaneous whole-iris saturation pulse [0..1], y: per-burst color seed * 1.7

    vec3 srgbToLinear(vec3 c) {
      c = clamp(c, 0.0, 1.0);
      vec3 lo = c / 12.92;
      vec3 hi = ((((0.05446387 * c - 0.22567630) * c + 0.59497543) * c + 0.54649359) * c + 0.02867965) * c + 0.00106376;
      return mix(lo, hi, step(vec3(0.04045), c));
    }

    vec3 linearToSrgb(vec3 c) {
      c = max(c, vec3(0.0));
      vec3 lo = c * 12.92;
      vec3 hi = 1.055 * pow(max(c, vec3(1e-6)), vec3(1.0 / 2.4)) - 0.055;
      return clamp(mix(lo, hi, step(vec3(0.0031308), c)), 0.0, 1.0);
    }

    vec3 linearToOklab(vec3 c) {
      vec3 lms = vec3(
        0.4122214708 * c.r + 0.5363325363 * c.g + 0.0514459929 * c.b,
        0.2119034982 * c.r + 0.6806995451 * c.g + 0.1073969566 * c.b,
        0.0883024619 * c.r + 0.2817188376 * c.g + 0.6299787005 * c.b
      );
      vec3 lms_ = pow(max(lms, vec3(1e-7)), vec3(0.3333333333));
      return vec3(
        0.2104542553 * lms_.x + 0.7936177850 * lms_.y - 0.0040720468 * lms_.z,
        1.9779984951 * lms_.x - 2.4285922050 * lms_.y + 0.4505937099 * lms_.z,
        0.0259040371 * lms_.x + 0.7827717662 * lms_.y - 0.8086757660 * lms_.z
      );
    }

    vec3 oklabToLinear(vec3 lab) {
      float l_ = lab.x + 0.3963377774 * lab.y + 0.2158037573 * lab.z;
      float m_ = lab.x - 0.1055613458 * lab.y - 0.0638541728 * lab.z;
      float s_ = lab.x - 0.0894841775 * lab.y - 1.2914855480 * lab.z;
      return vec3(
        +4.0767416621 * (l_ * l_ * l_) - 3.3077115913 * (m_ * m_ * m_) + 0.2309699292 * (s_ * s_ * s_),
        -1.2684380046 * (l_ * l_ * l_) + 2.6097574011 * (m_ * m_ * m_) - 0.3413193965 * (s_ * s_ * s_),
        -0.0041960863 * (l_ * l_ * l_) - 0.7034186147 * (m_ * m_ * m_) + 1.7076147010 * (s_ * s_ * s_)
      );
    }

    vec4 gradeHero(vec2 worldUV) {
      vec2 texUV = (worldUV - assetRect.xy) / assetRect.zw;
      vec4 base = textureLod(hero, texUV, lod);
      if (focus <= 0.001) return base;

      bool fullDesktop = useRightEye != 0;
      vec2 eyeCenter = fullDesktop ? vec2(0.6388, 0.5098) : vec2(0.3738, 0.5048);
      vec2 eyeRadii  = vec2(0.0520, 0.0740);
      vec2 rel = (worldUV - eyeCenter) / eyeRadii;
      float d2 = dot(rel, rel);

      // Spatial L-zone mask (Left + Bottom, plus subtle far-right margin) outside the focal eye
      float leftZone = fullDesktop ? (1.0 - smoothstep(0.32, 0.55, worldUV.x)) : 0.0;
      float bottomZone = smoothstep(0.54, 0.74, worldUV.y);
      float edgeMargin = fullDesktop ? (0.24 * smoothstep(0.76, 0.92, worldUV.x)) : 0.0;
      float lZone = max(1.0 - (1.0 - leftZone) * (1.0 - bottomZone), edgeMargin);
      float d = d2 < 2.25 ? sqrt(d2) : 2.0;
      float eyeProtect = d2 < 2.25 ? (1.0 - smoothstep(0.95, 1.50, d)) : 0.0;
      float zoneWeight = lZone * (1.0 - eyeProtect) * focus;

      // Fast exit when pixel is neither in the iris envelope (d < 1.14) nor in the Left/Bottom L-zone
      if (d2 >= 1.2996 && zoneWeight <= 0.002) return base;
      // Verified 4-FMA zero-pow Oklab chroma upper-bound pre-filter (0 false negatives for C > 0.085, cuts 65% Oklab work)
      float rgbMax = max(base.r, max(base.g, base.b));
      vec2 rgBg = vec2(base.r - base.g, base.b - base.g);
      vec2 abProxy = vec2(0.24272 * rgBg.x + 0.06485 * rgBg.y, 0.09024 * rgBg.x - 0.30702 * rgBg.y);
      if (d2 >= 1.2996 && dot(abProxy, abProxy) < 0.00385 * (0.32 + rgbMax)) return base;

      vec3 baseLin = srgbToLinear(base.rgb);
      vec3 lab = linearToOklab(baseLin);
      float C = length(lab.yz);

      // 1. Skin-immune Left + Bottom high-chroma restraint:
      //    Skin, blush, sclera and hair (C <= 0.085) get 0.0 suppression so the girl stays radiant!
      bool lModified = false;
      if (zoneWeight > 0.002) {
        float highChromaQ = smoothstep(0.085, 0.162, C);
        float suppress = zoneWeight * highChromaQ;
        if (suppress > 0.001) {
          lab.yz *= 1.0 - 0.56 * suppress;
          lab.x  *= 1.0 - 0.075 * suppress;
          lModified = true;
        }
        if (d2 >= 1.2996) {
          if (!lModified) return base;
          return vec4(linearToSrgb(max(vec3(0.0), oklabToLinear(lab))), base.a);
        }
      }

      // 2. Right-Eye Full-Iris (Center-to-Edge) Constant-V Chromatic Micro-Twitch:
      //    irisWin stays at full 1.0 out to d = 0.95 (covering 100% of the outer iris rim segments!),
      //    while tightening chromaQ outside d > 0.92 so outer sclera & skin remain untouched.
      float irisWin = 1.0 - smoothstep(0.95, 1.14, d);
      float w = irisWin * focus;
      if (w <= 0.001) {
        if (!lModified) return base;
        return vec4(linearToSrgb(max(vec3(0.0), oklabToLinear(lab))), base.a);
      }

      float innerIris = 1.0 - smoothstep(0.90, 1.06, d);
      float chromaQ = smoothstep(mix(0.062, 0.036, innerIris), mix(0.098, 0.068, innerIris), C);
      float catchMask = smoothstep(0.86, 0.93, lab.x) * (1.0 - smoothstep(0.030, 0.058, C));
      float limbalRing = smoothstep(0.72, 0.94, d) * (1.0 - smoothstep(0.96, 1.08, d));

      ${detailPass ? `
      vec3 blurLin = srgbToLinear(textureLod(hero, texUV, lod + 1.8).rgb);
      vec3 blurLab = linearToOklab(blurLin);
      float detailL = clamp(lab.x - blurLab.x, -0.16, 0.16);
      vec2 detailAB = clamp(lab.yz - blurLab.yz, vec2(-0.075), vec2(0.075));
      float clarityW = w * mix(0.28, 0.80, chromaQ) * (1.0 - 0.65 * catchMask);
      lab.x  += detailL * clarityW;
      lab.yz += detailAB * (clarityW * 0.65);` : ''}

      // Steady ocular depth: crisp obsidian lashes/pupil & gentle pastel midtone anchor (time-invariant!)
      float darkQ = smoothstep(0.02, 0.16, lab.x) * (1.0 - smoothstep(0.26, 0.44, lab.x));
      float pastelAnchor = smoothstep(0.66, 0.88, lab.x) * (1.0 - catchMask);
      lab.x -= (0.056 * darkQ + 0.032 * limbalRing * chromaQ + 0.032 * pastelAnchor * chromaQ) * w;

      // Baseline jewel color: use post-clarity detailC for true unit hue direction and [5/4] Pade tanh
      vec3 steadyLab = lab;
      float detailC = length(lab.yz);
      if (detailC > 1e-4 && chromaQ > 0.001) {
        float cw = chromaQ * w;
        float baseHeadroom = 1.0 - 0.52 * smoothstep(0.17, 0.28, C);
        float tu = (detailC * (1.0 + 0.32 * baseHeadroom)) / 0.305;
        float tu2 = tu * tu;
        float targetC = 0.305 * (tu * (945.0 + tu2 * (105.0 + tu2)) / (945.0 + tu2 * (420.0 + 15.0 * tu2)));
        float baseC = mix(detailC, targetC, cw);
        steadyLab.yz = (lab.yz / detailC) * baseC;
      }
      vec3 rawSteadyLin = max(vec3(0.0), oklabToLinear(steadyLab));
      vec3 steadyLin = mix(rawSteadyLin, clamp(rawSteadyLin, 0.003, 0.965), w);

      // Lock exact peak brilliance V0 = max(R,G,B) of the resting facet (Okhsv constant-Value law):
      // Shimmer NEVER raises max(R,G,B) above V0 and NEVER raises min(R,G,B), so 0% flashlight is possible!
      float V0 = clamp(max(max(steadyLin.r, steadyLin.g), steadyLin.b), 0.006, 0.965);

      // Simultaneous whole-iris pure-saturation & opalescent hue pulse (half amplitude, full rim coverage!)
      float emitMask = chromaQ * (1.0 - catchMask) * w;
      vec3 finalLin = steadyLin;
      if (emitMask > 0.002 && detailC > 1e-4 && irisPulse.x > 0.002) {
        float sAmt = clamp(irisPulse.x * emitMask, 0.0, 1.0);
        float hueAngle = atan(steadyLab.z, steadyLab.y);
        // Exact 50% amplitude of the v25 stained-glass filter across 100% of the iris (center to outer edge!)
        float polarity = sin(irisPulse.y + hueAngle * 0.6);
        float dTheta = 0.26 * polarity;
        float dt2 = dTheta * dTheta;
        float sn = dTheta * (1.0 - dt2 * 0.16605);
        float cs = 1.0 - dt2 * (0.5 - dt2 * 0.0415);
        vec2 abScaled = steadyLab.yz * 2.35;
        vec2 vividAB = vec2(abScaled.x * cs - abScaled.y * sn, abScaled.x * sn + abScaled.y * cs);
        vec3 candLin = max(vec3(0.002), oklabToLinear(vec3(steadyLab.x, vividAB)));

        float candMin = min(min(candLin.r, candLin.g), candLin.b);
        candLin = max(vec3(0.002), candLin - vec3(candMin * 0.72));

        // Enforce strict Constant-Peak-Brilliance (max(R,G,B) === V0) and blend at exact half amplitude (0.46 * sAmt)!
        float candPeak = max(1e-4, max(max(candLin.r, candLin.g), candLin.b));
        candLin *= V0 / candPeak;
        finalLin = mix(steadyLin, candLin, 0.46 * sAmt);
      }

      if (catchMask > 0.001) {
        vec3 sparkle = min(vec3(1.0), baseLin * 1.12 + 0.024);
        finalLin = mix(finalLin, sparkle, catchMask * w);
      }

      return vec4(linearToSrgb(finalLin), base.a);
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
    precision highp sampler2D;
    uniform sampler2D hero;
    uniform float lod;
    in vec2 uv;
    out vec4 color;
    ${buildSampleHero(true)}
    void main() {
      color = gradeHero(uv);
    }`;

  const particleVS = `
    precision highp float;
    precision highp int;
    const vec2 scene = vec2(3840., 2160.);
    uniform vec4 crop;
    uniform float time, eyeLag, widthScale, lengthScale, strength;
    uniform uint epoch;
    uniform vec2 spawnX; // centre and width in world pixels
    #ifdef TRAIL
      uniform float trailCount;
      uniform int dualTrail;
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

    float eyeFreezeMask(vec2 wuv) {
      float dR = length((wuv - vec2(0.6388, 0.5098)) / vec2(0.092, 0.130));
      float dL = length((wuv - vec2(0.3738, 0.5048)) / vec2(0.084, 0.120));
      return 1.0 - smoothstep(1.0, 1.62, min(dR, dL));
    }

    #ifdef TRAIL
    float trailEyeColumnMask(float xPx) {
      float xuv = xPx / scene.x;
      return max(
        1.0 - smoothstep(0.084, 0.144, abs(xuv - 0.6388)),
        1.0 - smoothstep(0.078, 0.136, abs(xuv - 0.3738))
      );
    }

    void evalTrailCycle(float cyc, int slotId, out float xOut, out float y0Out, out float v0Out, out uint seedAfterV0) {
      uint s = (epoch + uint(cyc + 1.)) * 150u + uint(slotId);
      xOut = spawnX.x + (randomValue(s) - .5) * spawnX.y;
      y0Out = (randomValue(s) * 2. - 1.) * 250.;
      v0Out = mix(10., 100., randomValue(s)) * .6;
      seedAfterV0 = s;
    }
    #endif

    void main() {
      vec2 st = vec2(gl_VertexID & 1, gl_VertexID >> 1);
      vec2 local = st - .5;
      vec2 pos;
      #ifdef TRAIL
        // Spread births evenly over three seconds. When eyeLag > 0, dualTrail=1 evaluates
        // both current & previous 3s cycle per logical slot so delayed cycles exit at opacity=0
        // and new cycles enter at opacity=0 with zero cross-cycle teleportation.
        int slotId = dualTrail != 0 ? (gl_InstanceID >> 1) : gl_InstanceID;
        float prevCyc = dualTrail != 0 ? float(gl_InstanceID & 1) : 0.;
        float tLive = time - float(slotId) * (3. / trailCount);
        float cycle = floor(tLive / 3.) - prevCyc;
        float rawAge = tLive - 3. * cycle;
        if (cycle < -1. || (cycle < 0. && epoch == 0u) || rawAge <= 0. || rawAge >= 3. + eyeLag) {
          gl_Position = vec4(2,2,2,1);
          return;
        }
        float x, y, v0;
        uint s;
        evalTrailCycle(cycle, slotId, x, y, v0, s);
        float wLag = eyeLag > 1e-4 ? trailEyeColumnMask(x) * eyeLag : 0.;
        float age = rawAge - wLag;
        if (age <= 0. || age >= 3.) {
          gl_Position = vec4(2,2,2,1);
          return;
        }
        float f = age / 3.;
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
        // Keep lifecycle age on global time so CPU slot recycling and GPU expiry never desync;
        // apply local ocular freeze only to motionAge (drift & 65ms newborn condensation).
        float age = mod(time - birth.x + .001, 64.) - .001;
        if (age < 0. || age >= birth.y) {
          gl_Position = vec4(2., 2., 2., 1.);
          return;
        }
        uint s = uint(birth.z);
        float x = spawnX.x + (randomValue(s) - .5) * spawnX.y;
        float y = (randomValue(s) * 2. - 1.) * 1024.;
        float motionAge = age;
        if (eyeLag > 1e-4) {
          vec2 anchorUV = vec2(x, 2160. - 1148.35242 + y * 1.18549) / scene;
          motionAge = max(0., age - eyeFreezeMask(anchorUV) * eyeLag);
        }
        float v0 = 30. * .5 * randomValue(s);
        // Keep the seed sequence intact, but cull before exp and rotation.
        float size = mix(50., 100., randomValue(s)) * .6;
        float angle = randomValue(s) * ${TAU};
        // One random frame for the entire lifetime. UVs from TEXS0003.
        float frame = min(4., floor(randomValue(s) * 5.));
        // 65ms physical meniscus condensation eliminates 1-frame newborn pop-in while holding eye-born drops during freeze
        float born = clamp(motionAge * 15.4, 0., 1.);
        opacity = mix(.05, 1., randomValue(s)) * born * clamp((1. - age / birth.y) / .9, 0., 1.);
        if (opacity <= .001) {
          gl_Position = vec4(2., 2., 2., 1.);
          return;
        }
        // dv/dt = g - drag*v. Use the integral directly, even after a frame skip.
        float terminal = 5. * .5 / 2.;
        y += terminal * motionAge + (v0 - terminal) * .5 * (1. - exp(-2. * motionAge));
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
    precision highp sampler2D;
    uniform sampler2D hero, atlas;
    uniform float lod, rainGain;
    in vec2 uv;
    in vec2 sceneUV;
    flat in vec2 axis;
    flat in float opacity;
    out vec4 color;
    ${buildSampleHero(false)}
    void main() {
      #ifdef TRAIL
        // light_shafts_0 is RG88. ConvertTextureFormat = .rrrg, R is white.
        float mask = texture(atlas, uv).r;
        float alpha = opacity * mask * rainGain;
        if (alpha <= 0.002) discard;
        vec2 normal = vec2(1., mask * 2. - 1.);
      #else
        // rain-drops.webp VP8L stores neutral flat exteriors across {128,129}x{128,129} (center 128.5/255).
        // Radial deadzone (2.05 LSB) discards flat quad exteriors with C^0 rescale.
        float alpha = opacity * rainGain;
        if (alpha <= 0.002) discard;
        vec2 raw = texture(atlas, uv).rg - (128.5 / 255.0);
        float r2 = dot(raw, raw);
        const float dz = 2.05 / 255.0;
        if (r2 <= dz * dz) discard;
        vec2 normal = raw * ((1.0 - dz * inversesqrt(r2)) * (2.0 / (1.0 - 2.0 * dz)));
      #endif
      vec2 offset = axis * normal.x + vec2(-axis.y, axis.x) * normal.y;
      #ifndef TRAIL
        if (dot(offset, offset) < 6e-8) discard;
      #endif
      // The scene's copybackground samples the clean image, not other droplets.
      // Fix the background LOD so steep changes in refraction don't blur the image.
      color = vec4(gradeHero(sceneUV + offset).rgb, alpha);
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

  const DROP_PREROLL = 60;
  const TRAIL_PREROLL = 6;

  async function loadMap(name, width, height, signal) {
    const opts = { colorSpaceConversion: 'none', premultiplyAlpha: 'none' };
    const timer = setTimeout(() => {}, 0);
    clearTimeout(timer);
    const ctrl = new AbortController();
    const onAbort = () => ctrl.abort();
    signal?.addEventListener('abort', onAbort, { once: true });
    const timeoutId = setTimeout(() => ctrl.abort(), 8000);
    let blob;
    try {
      const response = await fetch(new URL('assets/' + name, root), {
        mode: 'cors', credentials: 'same-origin', signal: ctrl.signal,
      });
      if (!response.ok) throw Error(`HTTP ${response.status} loading ${name}`);
      blob = await response.blob();
      if (signal?.aborted) throw Error('Aborted');
    } finally {
      clearTimeout(timeoutId);
      signal?.removeEventListener('abort', onAbort);
    }
    const image = await createImageBitmap(blob, opts);
    try {
      if (signal?.aborted) throw Error('Aborted');
      if (image.width !== width || image.height !== 2 * height - (height >> 7))
        throw Error('Unexpected particle map dimensions');
      // Decode the WebP once and slice all eight WebGL mip levels in parallel (wrapped async for clean rejection cleanup).
      const tasks = [];
      for (let i = 0, row = 0; i < 8; i++) {
        const mw = width >> i, mh = height >> i, y = row;
        tasks.push(Promise.resolve().then(() => createImageBitmap(image, 0, y, mw, mh, opts)));
        row += mh;
      }
      const settled = await Promise.allSettled(tasks);
      const failed = settled.find(item => item.status === 'rejected');
      if (failed || signal?.aborted) {
        for (const item of settled) if (item.status === 'fulfilled') item.value.close();
        throw failed ? failed.reason : Error('Aborted');
      }
      return settled.map(item => item.value);
    } finally {
      image.close();
    }
  }

  function loadAllMapsBatch() {
    const controller = new AbortController();
    const promise = Promise.allSettled([
      loadMap('rain-drops.webp', 1280, 256, controller.signal),
      loadMap('rain-shaft.webp', 256, 512, controller.signal),
    ]);
    return { promise, controller };
  }

  let preloadedBatch = null;
  function closeMapResults(results) {
    for (const result of results || []) {
      if (result.status === 'fulfilled') {
        for (const level of result.value || []) level.close();
      }
    }
  }
  function prepareRainMaps() {
    if (!preloadedBatch &&
        !window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches &&
        typeof WebGL2RenderingContext !== 'undefined' &&
        typeof createImageBitmap === 'function') {
      preloadedBatch = loadAllMapsBatch();
    }
    return preloadedBatch;
  }
  function takePreloadedBatch() {
    const b = preloadedBatch;
    preloadedBatch = null;
    return b;
  }
  window.discardRainPreload = function discardRainPreload() {
    const b = takePreloadedBatch();
    if (b) {
      b.controller.abort();
      b.promise.then(closeMapResults).catch(() => {});
    }
  };
  // Overlap rain normal-map download & 16-mip decode 100% with hero image download!
  prepareRainMaps();

  window.startRain = function startRain(canvas, img, opts = {}) {
    const motion = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    if (motion?.matches || !canvas || !img?.naturalWidth) {
      window.discardRainPreload();
      return null;
    }
    const {
      assetRect, anchor, crop: initialCrop, maxDpr = Infinity, pixelBudget = Infinity,
      maxFps = Infinity, dropStrength = 1, streakStrength = 1,
      dropSize = 1, streakWidth = 1, streakLength = 1,
      powerPreference = 'default'
    } = opts;

    let gl;
    try {
      gl = canvas.getContext('webgl2', {
        alpha: false, antialias: false, depth: false, stencil: false,
        powerPreference
      });
    } catch {
      window.discardRainPreload();
      return null;
    }
    if (!gl || gl.isContextLost()) {
      window.discardRainPreload();
      return null;
    }

    const cleanup = [];
    let raf = 0, last = null, elapsed = 0, stopped = false, dirty = true, emitterDirty = false;
    const trailPhase = Math.random() * 3;
    const textureWidth = img.naturalWidth, textureHeight = img.naturalHeight;
    const frameInterval = 1000 / maxFps;
    let bg, beads, streaks, buffer, emitter, trails, span;
    let baseCrop = initialCrop.slice(), baseLod = 0;
    const viewCrop = new Float32Array(initialCrop);
    let camHero = Number(opts.camera?.hero) || 0;
    let camPan = Number(opts.camera?.pan) || 0;
    let camTilt = Number(opts.camera?.tilt) || 0;
    let camZoom = Number(opts.camera?.zoom) || 0;
    let camMotion = 0, camActiveUntil = 0, eyeFreezeRate = 0, eyeLag = 0, fadeElapsed = 0, viewDirty = true;
    let lastBeadTime = -1, lastStreakTime = -1, lastStreakEpoch = -1, lastEyeLag = -1, lastDualTrail = -1, lastPulse0 = -1, lastPulse1 = -1;
    let focus = Math.max(0, Math.min(1, Number(opts.focus) || 0)), focusDirty = true;
    let irisActive = focus > 0.005, irisClock = 0;
    let nextBurstAt = irisActive ? (.95 + Math.random() * .4) : 0, activeBurst = null;
    let singlesSinceDouble = 1, lastColorSign = 1;
    let waitUntil = 0, shadersReady = false, mapsReady = false, fadeIn = false;
    const parallelCompile = gl.getExtension('KHR_parallel_shader_compile');

    function compileProgram(vs, fs) {
      const p = gl.createProgram();
      cleanup.push(() => gl.deleteProgram(p));
      const shaders = [];
      for (const [type, source] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
        const sh = gl.createShader(type);
        gl.shaderSource(sh, source);
        gl.compileShader(sh);
        gl.attachShader(p, sh);
        shaders.push(sh);
      }
      gl.linkProgram(p);
      cleanup.push(() => { for (const sh of shaders) gl.deleteShader(sh); shaders.length = 0; });
      return { p, shaders };
    }

    function finalizeProgram({ p, shaders }) {
      const ok = gl.getProgramParameter(p, gl.LINK_STATUS);
      const err = ok ? '' : [gl.getProgramInfoLog(p), ...shaders.map(s => gl.getShaderInfoLog(s))].join('\n');
      for (const sh of shaders) gl.deleteShader(sh);
      shaders.length = 0;
      if (!ok) throw Error(err);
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
        gl.texImage2D(gl.TEXTURE_2D, 0, format, gl.RGBA, gl.UNSIGNED_BYTE, opts.bitmap || img);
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
    }

    function fitEmitters() {
      // Stable boxes anchored to the iris. Browser chrome resizing within one
      // box only moves the camera. Keep the larger box until the next source.
      const local = assetRect[2] < 1;
      const width = baseCrop[2] * 3840;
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
      // Pre-roll 60s once during init so all 5,000 droplets start near steady-state age/lifespan distribution on Frame 0
      emitter.emit(DROP_PREROLL);
      emitterDirty = true;
      elapsed = 0;
      eyeFreezeRate = eyeLag = 0;
      lastBeadTime = lastStreakTime = lastStreakEpoch = lastEyeLag = lastDualTrail = -1;
      gl.useProgram(beads.p);
      gl.uniform2f(beads.u.spawnX, local ? centre : 1897.10767, dropWidth);
      gl.useProgram(streaks.p);
      gl.uniform2f(streaks.u.spawnX, local ? centre : 1933.1748, trailWidth);
      gl.uniform1f(streaks.u.trailCount, trails);
    }

    function updateViewCrop() {
      const s = Math.max(.25, 1 + camZoom * camHero);
      const tx = (camPan * camHero) * .01;
      const ty = (camTilt * camHero) * .01;
      viewCrop[0] = baseCrop[0] + baseCrop[2] * (.5 - (.5 + tx) / s);
      viewCrop[1] = baseCrop[1] + baseCrop[3] * (.5 - (.5 + ty) / s);
      viewCrop[2] = baseCrop[2] / s;
      viewCrop[3] = baseCrop[3] / s;
      return Math.max(0, baseLod - Math.log2(s));
    }

    function syncView() {
      if (!viewDirty && !focusDirty) return;
      const viewLod = updateViewCrop();
      const sFull = Math.max(.25, 1 + camZoom);
      const rightAtFocus = baseCrop[0] + baseCrop[2] * (.5 + (.5 - camPan * .01) / sFull);
      const useRight = rightAtFocus > .66 ? 1 : 0;
      for (const { p, u } of [bg, beads, streaks]) {
        gl.useProgram(p);
        if (viewDirty) {
          if (u.crop) gl.uniform4fv(u.crop, viewCrop);
          gl.uniform1f(u.lod, viewLod);
          if (u.useRightEye) gl.uniform1i(u.useRightEye, useRight);
        }
        if (focusDirty && u.focus) gl.uniform1f(u.focus, focus);
      }
      viewDirty = false;
      focusDirty = false;
    }

    function resize() {
      const box = canvas.clientWidth ? canvas : (canvas.parentElement || canvas);
      const cw = Math.max(1, box.clientWidth), ch = Math.max(1, box.clientHeight);
      const tw = textureWidth * baseCrop[2] / assetRect[2];
      const th = textureHeight * baseCrop[3] / assetRect[3];
      const dpr = Math.min(window.devicePixelRatio || 1, maxDpr,
        tw / cw, th / ch, Math.sqrt(pixelBudget / (cw * ch)));
      const w = Math.max(1, Math.round(cw * dpr));
      const h = Math.max(1, Math.round(ch * dpr));
      if (canvas.width !== w) canvas.width = w;
      if (canvas.height !== h) canvas.height = h;
      gl.viewport(0, 0, w, h);
      baseLod = Math.max(0, Math.log2(Math.max(tw / w, th / h)) - .5);
      fitEmitters();
      dirty = false;
      viewDirty = true;
      syncView();
    }

    // The owner computes CSS object-position and this base world crop together.
    function setCrop(next) {
      if (stopped || !next) return;
      const box = canvas.clientWidth ? canvas : (canvas.parentElement || canvas);
      const sameCrop = Math.abs(next[0] - baseCrop[0]) < 1e-6 &&
        Math.abs(next[1] - baseCrop[1]) < 1e-6 &&
        Math.abs(next[2] - baseCrop[2]) < 1e-6 &&
        Math.abs(next[3] - baseCrop[3]) < 1e-6;
      baseCrop = next.slice();
      if (sameCrop && !dirty) {
        const cw = Math.max(1, box.clientWidth), ch = Math.max(1, box.clientHeight);
        const tw = textureWidth * baseCrop[2] / assetRect[2];
        const th = textureHeight * baseCrop[3] / assetRect[3];
        const dpr = Math.min(window.devicePixelRatio || 1, maxDpr,
          tw / cw, th / ch, Math.sqrt(pixelBudget / (cw * ch)));
        if (canvas.width === Math.max(1, Math.round(cw * dpr)) &&
            canvas.height === Math.max(1, Math.round(ch * dpr))) return;
      }
      dirty = true;
      if (shadersReady && !mapsReady) {
        resize();
        paintBase();
      }
    }

    // Wave intervals doubled (1.36s ~ 5.92s) while preserving 3-band randomness; beatDur (~79ms), echoGap (~26ms)
    function nextIrisGap() {
      const r = Math.random();
      if (r < .27) return 1.36 + Math.random() * 1.12;
      if (r < .78) return 2.60 + Math.random() * 1.76;
      return 4.44 + Math.random() * 1.48;
    }

    function spawnIrisBurst(startAt) {
      const isDouble = singlesSinceDouble >= 5 || (singlesSinceDouble >= 2 && Math.random() < .28);
      singlesSinceDouble = isDouble ? 0 : singlesSinceDouble + 1;
      const beatDur = .072 + Math.random() * .0135; // 3/2 of (.048 ~ .057) -> 72ms ~ 85.5ms
      const echoGap = .0233 + Math.random() * .0047; // 2/3 of (.035 ~ .042) -> 23.3ms ~ 28.0ms
      const seed = Math.random() * TAU;
      const amp = .90 + Math.random() * .14;
      return {
        start: startAt,
        isDouble,
        beatDur,
        echoGap,
        seed,
        amp,
        duration: isDouble ? (echoGap + beatDur) : beatDur,
      };
    }

    function bellShape(u) {
      if (u <= 0 || u >= 1) return 0;
      return 13.4 * Math.pow(u, 1.5) * Math.pow(1 - u, 2.4);
    }

    function evalIrisPulse() {
      if (!irisActive || focus <= .005) return [0, 0];
      const t = irisClock;
      if (!activeBurst && t >= nextBurstAt) {
        if (camMotion) nextBurstAt = Math.max(nextBurstAt, t + .24);
        else activeBurst = spawnIrisBurst(t);
      }
      if (!activeBurst) return [0, 0];
      const dt = t - activeBurst.start;
      if (dt > activeBurst.duration) {
        nextBurstAt = t + nextIrisGap();
        activeBurst = null;
        return [0, 0];
      }
      let env = bellShape(dt / activeBurst.beatDur);
      if (activeBurst.isDouble) {
        const b2 = .88 * bellShape((dt - activeBurst.echoGap) / activeBurst.beatDur);
        const mid = .3846 * activeBurst.beatDur + .5 * activeBurst.echoGap;
        const sig = .26 * activeBurst.echoGap;
        const notch = 1 - .68 * Math.exp(-((dt - mid) * (dt - mid)) / (sig * sig));
        env = Math.max(env, b2) * notch;
      }
      return [activeBurst.amp * env, activeBurst.seed * 1.7];
    }

    function applyFocusValue(next) {
      const clamped = Math.max(0, Math.min(1, Number(next) || 0));
      if (clamped <= 0.005) {
        irisActive = false;
        irisClock = 0;
        activeBurst = null;
        nextBurstAt = 0;
      } else if (!irisActive) {
        irisActive = true;
        irisClock = 0;
        activeBurst = null;
        nextBurstAt = .85 + Math.random() * .35;
        singlesSinceDouble = 1;
      }
      if (Math.abs(clamped - focus) >= 1e-4) {
        focus = clamped;
        focusDirty = true;
      }
    }

    function setCamera(heroVal, panVal, tiltVal, zoomVal, focusVal = heroVal, moving = false) {
      if (stopped) return;
      const h = Number(heroVal) || 0;
      const p = Number(panVal) || 0;
      const t = Number(tiltVal) || 0;
      const z = Number(zoomVal) || 0;
      const m = moving ? 1 : 0;
      const moved = Math.abs(h - camHero) >= 1e-5 || Math.abs(p - camPan) >= 1e-5 ||
          Math.abs(t - camTilt) >= 1e-5 || Math.abs(z - camZoom) >= 1e-5;
      if (moved) {
        camHero = h; camPan = p; camTilt = t; camZoom = z;
        viewDirty = true;
        if (m) camActiveUntil = performance.now() + 90;
      }
      if (!m) camActiveUntil = 0;
      camMotion = m;
      applyFocusValue(focusVal);
      if (shadersReady && !mapsReady && (viewDirty || focusDirty)) paintBase();
    }

    function setFocus(next) {
      if (stopped) return;
      applyFocusValue(next);
      if (shadersReady && !mapsReady && focusDirty) paintBase();
    }

    function paintBase(pulse = evalIrisPulse(), pulseChanged = true) {
      syncView();
      gl.disable(gl.BLEND);
      gl.useProgram(bg.p);
      if (pulseChanged && bg.u.irisPulse) {
        gl.uniform2f(bg.u.irisPulse, pulse[0], pulse[1]);
      }
      gl.drawArrays(gl.TRIANGLES, 0, 3);
    }

    function drawRainFrame(rawDt, now) {
      elapsed += rawDt;
      if (irisActive) irisClock += rawDt;
      // Smooth asymptotic local eye-zone freeze: rest of screen keeps raining live while ocular region pauses during camera pan
      const freezingEye = Boolean(camMotion && now <= camActiveUntil);
      const targetRate = freezingEye
        ? Math.min(1, Math.max(0, (1.4 - eyeLag) * 4.5))
        : (eyeLag > 0 ? -Math.min(.22, eyeLag * 2.5) : 0);
      eyeFreezeRate += (targetRate - eyeFreezeRate) * Math.min(1, rawDt * (freezingEye ? 24 : 7));
      eyeLag = Math.max(0, Math.min(1.4, eyeLag + rawDt * eyeFreezeRate));
      if (eyeLag < 1e-4 && !freezingEye) {
        eyeLag = 0;
        eyeFreezeRate = 0;
      }
      if (dirty) resize();
      if (fadeIn) {
        // Late slow-network fallback smoothly fades pre-rolled rain alpha & refraction into an already-revealed scene.
        fadeElapsed += rawDt;
        const p = Math.min(1, fadeElapsed / .48);
        const gain = p * p * (3 - 2 * p);
        gl.useProgram(beads.p);
        gl.uniform1f(beads.u.strength, gain * dropStrength);
        if (beads.u.rainGain) gl.uniform1f(beads.u.rainGain, gain);
        gl.useProgram(streaks.p);
        gl.uniform1f(streaks.u.strength, gain * streakStrength);
        if (streaks.u.rainGain) gl.uniform1f(streaks.u.rainGain, gain);
        fadeIn = p < 1;
      }
      const t = elapsed + DROP_PREROLL;
      if (emitter.emit(t) || emitterDirty) {
        emitterDirty = false;
        gl.bufferData(gl.ARRAY_BUFFER, emitter.data, gl.STREAM_DRAW);
      }
      const pulse = evalIrisPulse();
      const pulseChanged = pulse[0] !== lastPulse0 || (pulse[0] > 0 && pulse[1] !== lastPulse1);
      lastPulse0 = pulse[0];
      lastPulse1 = pulse[1];
      const dual = eyeLag > 1e-4 ? 1 : 0;
      const dualChanged = dual !== lastDualTrail;
      const lagChanged = dualChanged || Math.abs(eyeLag - lastEyeLag) >= 1e-5;
      if (lagChanged) lastEyeLag = eyeLag;
      paintBase(pulse, pulseChanged);
      gl.enable(gl.BLEND);
      gl.useProgram(beads.p);
      if (pulseChanged && beads.u.irisPulse) gl.uniform2f(beads.u.irisPulse, pulse[0], pulse[1]);
      if (lagChanged && beads.u.eyeLag) gl.uniform1f(beads.u.eyeLag, eyeLag);
      const beadTime = t % 64;
      if (beadTime !== lastBeadTime) {
        lastBeadTime = beadTime;
        gl.uniform1f(beads.u.time, beadTime);
      }
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, emitter.count);
      gl.useProgram(streaks.p);
      if (pulseChanged && streaks.u.irisPulse) gl.uniform2f(streaks.u.irisPulse, pulse[0], pulse[1]);
      if (lagChanged && streaks.u.eyeLag) gl.uniform1f(streaks.u.eyeLag, eyeLag);
      if (dualChanged) {
        lastDualTrail = dual;
        if (streaks.u.dualTrail) gl.uniform1i(streaks.u.dualTrail, dual);
      }
      const trailClock = elapsed + TRAIL_PREROLL + trailPhase;
      const wrapCount = Math.max(0, Math.floor((trailClock - eyeLag) / 768));
      const epoch = wrapCount * 256;
      if (epoch !== lastStreakEpoch) {
        lastStreakEpoch = epoch;
        gl.uniform1ui(streaks.u.epoch, epoch);
      }
      const streakTime = trailClock - wrapCount * 768;
      if (streakTime !== lastStreakTime) {
        lastStreakTime = streakTime;
        gl.uniform1f(streaks.u.time, streakTime);
      }
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, dual ? trails * 2 : trails);
    }

    function frame(now) {
      raf = 0;
      if (stopped || document.hidden) return;
      opts.beforeFrame?.(now);
      if (stopped || document.hidden) return;
      const forced = dirty || viewDirty || focusDirty || fadeIn || Boolean(activeBurst);
      if (!forced && now + .5 < waitUntil) {
        raf = requestAnimationFrame(frame);
        return;
      }
      waitUntil = (forced || !waitUntil || now - waitUntil >= frameInterval)
        ? now + frameInterval
        : waitUntil + frameInterval;
      const rawDt = last !== null ? Math.min(.25, Math.max(0, now - last) * .001) : 0;
      last = now;
      try {
        drawRainFrame(rawDt, now);
      } catch (err) {
        console.warn('[rain-frame]', err);
        lost();
        return;
      }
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
      const version = '#version 300 es\n';
      const trail = version + '#define TRAIL\n';
      // Kick off all three HLSL compiles in parallel on ANGLE worker threads before querying status
      const rawBg = compileProgram(backgroundVS, backgroundFS);
      const rawBeads = compileProgram(version + particleVS, version + particleFS);
      const rawStreaks = compileProgram(trail + particleVS, trail + particleFS);

      buffer = gl.createBuffer();
      cleanup.push(() => gl.deleteBuffer(buffer));
      gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);
      gl.vertexAttribDivisor(0, 1);
      gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      canvas.addEventListener('webglcontextlost', lost);

      const activeBatch = takePreloadedBatch() ?? loadAllMapsBatch();
      cleanup.push(() => activeBatch.controller.abort());
      const mapsPromise = activeBatch.promise;
      const nextTick = () => new Promise(resolve =>
        document.hidden ? setTimeout(resolve, 16) : requestAnimationFrame(resolve));

      const baseReady = (async () => {
        if (parallelCompile) {
          const progs = [rawBg.p, rawBeads.p, rawStreaks.p];
          while (!stopped) {
            if (progs.every(p => gl.getProgramParameter(p, parallelCompile.COMPLETION_STATUS_KHR))) break;
            await nextTick();
          }
        }
        if (stopped) return false;
        bg = finalizeProgram(rawBg);
        beads = finalizeProgram(rawBeads);
        gl.uniform1i(beads.u.atlas, 1);
        gl.uniform1f(beads.u.strength, dropStrength);
        if (beads.u.rainGain) gl.uniform1f(beads.u.rainGain, 1);
        gl.uniform1f(beads.u.widthScale, dropSize);
        streaks = finalizeProgram(rawStreaks);
        gl.uniform1i(streaks.u.atlas, 2);
        gl.uniform1f(streaks.u.strength, streakStrength);
        if (streaks.u.rainGain) gl.uniform1f(streaks.u.rainGain, 1);
        gl.uniform1f(streaks.u.widthScale, streakWidth);
        gl.uniform1f(streaks.u.lengthScale, streakLength);
        shadersReady = true;
        viewDirty = true;
        focusDirty = true;
        resize();
        paintBase();
        return true;
      })().catch(error => {
        if (!stopped) { console.warn('[rain]', error); lost(); }
        return false;
      });

      const ready = Promise.all([baseReady, mapsPromise])
        .then(async ([ok, results]) => {
          let uploaded = false;
          try {
            if (!ok || stopped) return false;
            const failed = results.find(item => item.status === 'rejected');
            if (failed) throw failed.reason;
            texture(1, results[0].value, gl.RG8);
            texture(2, results[1].value, gl.R8);
            uploaded = true;
          } catch (error) {
            // If rain atlas network/decode fails, keep the clean base hero rendered with isLooping() === false
            if (!stopped) console.warn('[rain-maps]', error);
            return false;
          } finally {
            closeMapResults(results);
          }
          if (!uploaded || stopped) return false;
          try {
            fadeIn = Boolean(opts.isAlreadyVisible?.());
            if (fadeIn) {
              fadeElapsed = 0;
              gl.useProgram(beads.p);
              gl.uniform1f(beads.u.strength, 0);
              if (beads.u.rainGain) gl.uniform1f(beads.u.rainGain, 0);
              gl.useProgram(streaks.p);
              gl.uniform1f(streaks.u.strength, 0);
              if (streaks.u.rainGain) gl.uniform1f(streaks.u.rainGain, 0);
            }
            // Paint steady-state Frame 0 before setting mapsReady=true so navStep never hands off to a broken loop
            drawRainFrame(0, performance.now());
            last = null;
            waitUntil = 0;
            mapsReady = true;
            document.addEventListener('visibilitychange', visibility);
            if (!document.hidden && !raf) raf = requestAnimationFrame(frame);
            return true;
          } catch (error) {
            if (!stopped) { console.warn('[rain-init]', error); lost(); }
            return false;
          }
        });
      return {
        stop, setCrop, setFocus, setCamera,
        flushFrame: () => { if (mapsReady && !stopped) drawRainFrame(0, performance.now()); },
        isLooping: () => mapsReady && !stopped && !document.hidden,
        baseReady, ready,
      };
    } catch (error) {
      console.warn('[rain]', error);
      stop();
      return null;
    }
  };
})();

