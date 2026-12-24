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
  // Page 2 steady-state color grading (focus = 1, irisPulse = 0, lod = 0: L-zone high-chroma
  // restraint + ocular Oklab detailPass + obsidian lash anchor + jewel baseline chroma) is
  // pre-baked once into gradedHero (texture unit 3) with a full hardware mipchain, eliminating
  // per-frame full-screen/particle Oklab + dual-tap detailPass overhead, sub-pixel detailPass
  // zoom ringing, and background-vs-droplet ocular clarity seams.
  const colorMathGLSL = `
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
    }`;

  // hero is uploaded with UNPACK_FLIP_Y_WEBGL = false (image row 0 at texture memory row 0 / texUV.y = 0).
  // In an FBO attachment, texUV = (0, 0) corresponds to NDC (-1, -1), so bakeVS must NOT flip Y.
  const bakeVS = `#version 300 es
    uniform vec4 assetRect;
    out vec2 texUV;
    out vec2 worldUV;
    void main() {
      vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
      texUV = p;
      worldUV = assetRect.xy + p * assetRect.zw;
      gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0);
    }`;

  const bakeFS = `#version 300 es
    precision highp float;
    precision highp sampler2D;
    uniform sampler2D hero;
    uniform int useRightEye;
    uniform float baseLodBias;
    in vec2 texUV;
    in vec2 worldUV;
    out vec4 color;
    ${colorMathGLSL}
    void main() {
      vec4 base = textureLod(hero, texUV, baseLodBias);
      bool fullDesktop = useRightEye != 0;
      vec2 eyeCenter = fullDesktop ? vec2(0.6388, 0.5098) : vec2(0.3738, 0.5048);
      vec2 rel = (worldUV - eyeCenter) / vec2(0.0520, 0.0740);
      float d2 = dot(rel, rel);

      float leftZone = fullDesktop ? (1.0 - smoothstep(0.32, 0.55, worldUV.x)) : 0.0;
      float bottomZone = smoothstep(0.54, 0.74, worldUV.y);
      float edgeMargin = fullDesktop ? (0.24 * smoothstep(0.76, 0.92, worldUV.x)) : 0.0;
      float lZone = max(1.0 - (1.0 - leftZone) * (1.0 - bottomZone), edgeMargin);
      float d = d2 < 2.25 ? sqrt(d2) : 2.0;
      float eyeProtect = d2 < 2.25 ? (1.0 - smoothstep(0.95, 1.50, d)) : 0.0;
      float zoneWeight = lZone * (1.0 - eyeProtect);

      if (d2 >= 1.2996 && zoneWeight <= 0.002) {
        color = vec4(base.rgb, 1.0);
        return;
      }
      float rgbMax = max(base.r, max(base.g, base.b));
      vec2 rgBg = vec2(base.r - base.g, base.b - base.g);
      vec2 abProxy = vec2(0.24272 * rgBg.x + 0.06485 * rgBg.y, 0.09024 * rgBg.x - 0.30702 * rgBg.y);
      if (d2 >= 1.2996 && dot(abProxy, abProxy) < 0.00385 * (0.32 + rgbMax)) {
        color = vec4(base.rgb, 1.0);
        return;
      }

      vec3 baseLin = srgbToLinear(base.rgb);
      vec3 lab = linearToOklab(baseLin);
      float C = length(lab.yz);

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
          color = vec4(lModified ? linearToSrgb(max(vec3(0.0), oklabToLinear(lab))) : base.rgb, 1.0);
          return;
        }
      }

      float w = 1.0 - smoothstep(0.95, 1.14, d);
      if (w <= 0.001) {
        color = vec4(lModified ? linearToSrgb(max(vec3(0.0), oklabToLinear(lab))) : base.rgb, 1.0);
        return;
      }

      float innerIris = 1.0 - smoothstep(0.90, 1.06, d);
      float chromaQ = smoothstep(mix(0.062, 0.036, innerIris), mix(0.098, 0.068, innerIris), C);
      float catchMask = smoothstep(0.86, 0.93, lab.x) * (1.0 - smoothstep(0.030, 0.058, C));
      float limbalRing = smoothstep(0.72, 0.94, d) * (1.0 - smoothstep(0.96, 1.08, d));

      vec3 blurLin = srgbToLinear(textureLod(hero, texUV, baseLodBias + 1.8).rgb);
      vec3 blurLab = linearToOklab(blurLin);
      float detailL = clamp(lab.x - blurLab.x, -0.16, 0.16);
      vec2 detailAB = clamp(lab.yz - blurLab.yz, vec2(-0.075), vec2(0.075));
      float clarityW = w * mix(0.28, 0.80, chromaQ) * (1.0 - 0.65 * catchMask);
      lab.x  += detailL * clarityW;
      lab.yz += detailAB * (clarityW * 0.65);

      float darkQ = smoothstep(0.02, 0.16, lab.x) * (1.0 - smoothstep(0.26, 0.44, lab.x));
      float pastelAnchor = smoothstep(0.66, 0.88, lab.x) * (1.0 - catchMask);
      lab.x -= (0.056 * darkQ + 0.032 * limbalRing * chromaQ + 0.032 * pastelAnchor * chromaQ) * w;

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
      vec3 finalLin = mix(rawSteadyLin, clamp(rawSteadyLin, 0.003, 0.965), w);

      if (catchMask > 0.001) {
        vec3 sparkle = min(vec3(1.0), baseLin * 1.12 + 0.024);
        finalLin = mix(finalLin, sparkle, catchMask * w);
      }

      color = vec4(linearToSrgb(finalLin), 1.0);
    }`;

  // Pre-bakes a 16-texel mip-grid-aligned signed-delta opalescent eye sub-patch pulsedEyeTex (TEXTURE4,
  // with full hardware mipchain). Every pulsedEye texel stores (128.0 / 255.0) + clamp(vividSrgb - c1.rgb, -127/255, 127/255):
  // outside the iris and on catchlights/lashes (emitMask == 0), every texel is exact byte 128 across ALL mip levels
  // (2x2 box-filter average of 128 is exact 128!), eliminating 100% of downsampled LOD bleed while keeping runtime
  // shimmer at a single clamp(c1.rgb + irisPulse * (dPulse - 128/255), 0, 1) with 0 Oklab / 0 pow() / 0 atan()!
  const pulsedEyeBakeFS = `#version 300 es
    precision highp float;
    precision highp sampler2D;
    uniform sampler2D hero;
    uniform sampler2D gradedHero;
    uniform vec4 assetRect;
    uniform vec4 eyePatchRect; // xy: (ix0 / W, iy0 / H), zw: (W / pw, H / ph)
    uniform int useRightEye;
    uniform float baseLodBias;
    in vec2 texUV;
    out vec4 color;
    const vec4 ZERO_DELTA = vec4(128.0 / 255.0, 128.0 / 255.0, 128.0 / 255.0, 1.0);
    ${colorMathGLSL}
    void main() {
      vec2 hUV = eyePatchRect.xy + texUV / eyePatchRect.zw;
      vec2 worldUV = assetRect.xy + hUV * assetRect.zw;
      vec2 eyeCenter = (useRightEye != 0) ? vec2(0.6388, 0.5098) : vec2(0.3738, 0.5048);
      vec2 rel = (worldUV - eyeCenter) / vec2(0.0520, 0.0740);
      float d2 = dot(rel, rel);
      if (d2 >= 1.2996) {
        color = ZERO_DELTA;
        return;
      }
      float d = sqrt(d2);
      float irisWin = 1.0 - smoothstep(0.95, 1.14, d);
      if (irisWin <= 0.002) {
        color = ZERO_DELTA;
        return;
      }

      vec4 c0 = textureLod(hero, hUV, baseLodBias);
      vec3 baseLab = linearToOklab(srgbToLinear(c0.rgb));
      float C = length(baseLab.yz);
      float innerIris = 1.0 - smoothstep(0.90, 1.06, d);
      float chromaQ = smoothstep(mix(0.062, 0.036, innerIris), mix(0.098, 0.068, innerIris), C);
      // Erode catchlight protection by 2 texels (5x5 max of catchMask) so both 1.28x 4K magnification
      // and mip1/mip2 downsampling (e.g. 720p LOD ~ 0.73) keep all 2x2 box-filter texels at exact byte 128!
      vec2 stepUV = 1.0 / vec2(textureSize(hero, 0));
      float catchMax = smoothstep(0.86, 0.93, baseLab.x) * (1.0 - smoothstep(0.030, 0.058, C));
      for (int oy = -2; oy <= 2; oy++) {
        for (int ox = -2; ox <= 2; ox++) {
          if (ox == 0 && oy == 0) continue;
          vec3 nLab = linearToOklab(srgbToLinear(textureLod(hero, hUV + vec2(float(ox), float(oy)) * stepUV, baseLodBias).rgb));
          float nC = length(nLab.yz);
          catchMax = max(catchMax, smoothstep(0.86, 0.93, nLab.x) * (1.0 - smoothstep(0.030, 0.058, nC)));
        }
      }
      float emitMask = clamp(chromaQ * (1.0 - catchMax) * irisWin, 0.0, 1.0);
      if (emitMask <= 0.002) {
        color = ZERO_DELTA;
        return;
      }

      vec4 c1 = textureLod(gradedHero, hUV, 0.0);
      vec3 c1Lin = srgbToLinear(c1.rgb);
      vec3 steadyLab = linearToOklab(c1Lin);
      float detailC = length(steadyLab.yz);
      if (detailC <= 1e-4) {
        color = ZERO_DELTA;
        return;
      }

      float V0 = clamp(max(max(c1Lin.r, c1Lin.g), c1Lin.b), 0.006, 0.965);
      float hueAngle = atan(steadyLab.z, steadyLab.y);
      float dTheta = 0.24 * cos(0.6 * hueAngle - 0.55);
      float dt2 = dTheta * dTheta;
      float sn = dTheta * (1.0 - dt2 * 0.16605);
      float cs = 1.0 - dt2 * (0.5 - dt2 * 0.0415);
      vec2 abScaled = steadyLab.yz * 2.35;
      vec2 vividAB = vec2(abScaled.x * cs - abScaled.y * sn, abScaled.x * sn + abScaled.y * cs);
      vec3 candLin = max(vec3(0.002), oklabToLinear(vec3(steadyLab.x, vividAB)));
      float candMin = min(min(candLin.r, candLin.g), candLin.b);
      candLin = max(vec3(0.002), candLin - vec3(candMin * 0.72));
      float candPeak = max(1e-4, max(max(candLin.r, candLin.g), candLin.b));
      candLin *= V0 / candPeak;

      vec3 vividSrgb = linearToSrgb(mix(c1Lin, candLin, 0.46 * emitMask));
      vec3 signedDelta = clamp(vividSrgb - c1.rgb, vec3(-127.0 / 255.0), vec3(127.0 / 255.0));
      color = vec4(vec3(128.0 / 255.0) + signedDelta, 1.0);
    }`;

  const copyFS = `#version 300 es
    precision highp float;
    precision highp sampler2D;
    uniform sampler2D hero;
    uniform float srcLod;
    in vec2 texUV;
    out vec4 color;
    void main() {
      color = textureLod(hero, texUV, srcLod);
    }`;

  const buildSampleHero = forParticle => {
    const sample0 = forParticle ? 'SAMPLE_HERO0(texUV, gX, gY, sampLod)' : 'textureLod(hero, texUV, lod)';
    const sample1 = forParticle ? 'SAMPLE_HERO1(texUV, gX, gY, sampLod)' : 'textureLod(gradedHero, texUV, lod)';
    const samplePulse = forParticle
      ? 'textureGrad(pulsedEye, patchUV, gX * eyePatchRect.zw, gY * eyePatchRect.zw)'
      : 'textureLod(pulsedEye, patchUV, lod)';
    const header = forParticle ? `
    #ifdef MOBILE_GPU
      #define SAMPLE_HERO0(uv, gx, gy, l) textureLod(hero, uv, l)
      #define SAMPLE_HERO1(uv, gx, gy, l) textureLod(gradedHero, uv, l)
    #else
      #define SAMPLE_HERO0(uv, gx, gy, l) textureGrad(hero, uv, gx, gy)
      #define SAMPLE_HERO1(uv, gx, gy, l) textureGrad(gradedHero, uv, gx, gy)
    #endif` : '';
    const sig = forParticle
      ? 'mediump vec4 gradeHeroParticle(vec2 worldUV, vec2 texUV, vec2 gX, vec2 gY, float sampLod)'
      : 'mediump vec4 gradeHero(vec2 worldUV)';
    const initTexUV = forParticle ? '' : 'vec2 texUV = (worldUV - assetRect.xy) / assetRect.zw;';
    const sharedGrade = `
      if (focus <= 0.001) return vec4((${sample0}).rgb, 1.0);
      bool fullDesktop = useRightEye != 0;
      vec2 eyeCenter = fullDesktop ? vec2(0.6388, 0.5098) : vec2(0.3738, 0.5048);
      if (irisPulse <= 0.002 || focus <= 0.005) {
        if (focus >= 0.999) return vec4((${sample1}).rgb, 1.0);
        vec2 relSkip = (worldUV - eyeCenter) / vec2(0.0520, 0.0740);
        if (dot(relSkip, relSkip) >= 1.60 && worldUV.y <= 0.530 &&
            (!fullDesktop || (worldUV.x >= 0.560 && worldUV.x <= 0.750))) {
          return vec4((${sample0}).rgb, 1.0);
        }
        return vec4(mix((${sample0}).rgb, (${sample1}).rgb, focus), 1.0);
      }
      mediump vec4 c1 = ${sample1};
      vec2 patchUV = (texUV - eyePatchRect.xy) * eyePatchRect.zw;
      if (patchUV.x <= 0.01 || patchUV.x >= 0.99 || patchUV.y <= 0.01 || patchUV.y >= 0.99) {
        return focus >= 0.999 ? vec4(c1.rgb, 1.0) : vec4(mix((${sample0}).rgb, c1.rgb, focus), 1.0);
      }
      mediump vec3 dPulse = (${samplePulse}).rgb - (128.0 / 255.0);
      mediump vec3 pulsedRgb = clamp(c1.rgb + clamp(irisPulse, 0.0, 1.0) * dPulse, 0.0, 1.0);
      return focus >= 0.999 ? vec4(pulsedRgb, 1.0) : vec4(mix((${sample0}).rgb, pulsedRgb, focus), 1.0);`;
    const body = forParticle ? `
      #ifdef MOBILE_GPU
        return vec4((focus < 0.5 ? ${sample0} : ${sample1}).rgb, 1.0);
      #else
        ${sharedGrade}
      #endif` : sharedGrade;
    return `
    uniform sampler2D gradedHero;
    ${forParticle ? '#ifndef MOBILE_GPU\n    uniform sampler2D pulsedEye;\n    uniform vec4 eyePatchRect;\n    #endif' : 'uniform sampler2D pulsedEye;\n    uniform vec4 eyePatchRect;'}
    uniform vec4 assetRect;
    uniform int useRightEye;
    uniform mediump float focus;
    uniform mediump float irisPulse;
    ${header}

    ${sig} {
      ${initTexUV}
      ${body}
    }`;
  };

  const backgroundVS = `#version 300 es
    uniform vec4 crop;
    out vec2 uv;
    void main() {
      vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
      uv = crop.xy + p * crop.zw;
      gl_Position = vec4(p * vec2(2,-2) + vec2(-1,1), 0, 1);
    }`;

  const backgroundFS = `
    precision highp float;
    precision highp sampler2D;
    uniform sampler2D hero;
    uniform float lod;
    in vec2 uv;
    out vec4 color;
    ${buildSampleHero(false)}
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
        vec2 basePos = vec2(x, 2160. - 1214.703 - 500. + y * 2.66768 + (v0 + 120. * age) * age);
        float size = mix(50., 200., randomValue(s)) * .5 * mix(.5, 1., f);
        // The JSON omits the renderer defaults. Calibration against 4K
        // desktop frames gives ~3.35 px for the moving core; the transparent
        // sides of the shaft must not be counted as the width of the line.
        float w = size * .195;
        // ComputeParticleTrailTangents + ComputeParticlePosition. The shaft
        // is 1:2, centered on the particle, with UV y=0 at the moving head.
        float stretch = clamp(speed * .1, 1., 10.);
        vec2 quadSize = vec2(w * widthScale, size * .25 * 2. * stretch * lengthScale);
        // Lossless tight UV envelope around active shaft mask (x in [27..222]/256 with mip margin)
        const vec4 shaftBox = vec4(0.0820, 0.0, 0.8945, 1.0);
        vec2 midLocal = .5 * (shaftBox.xy + shaftBox.zw) - .5;
        vec2 halfSpan = .5 * (shaftBox.zw - shaftBox.xy);
        // Instance-uniform viewport frustum cull (identical across all 4 quad vertices, zero torn triangles)
        vec2 cUV = (basePos - midLocal * quadSize) / scene;
        vec2 hUV = (halfSpan * quadSize) / scene;
        if (cUV.x + hUV.x <= crop.x || cUV.x - hUV.x >= crop.x + crop.z ||
            cUV.y + hUV.y <= crop.y || cUV.y - hUV.y >= crop.y + crop.w) {
          gl_Position = vec4(2,2,2,1);
          return;
        }
        vec2 stCrop = mix(shaftBox.xy, shaftBox.zw, st);
        pos = basePos - (stCrop - .5) * quadSize;
        uv = stCrop;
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
        float peakOp = mix(.05, 1., randomValue(s));
        #ifdef MOBILE_GPU
          if (peakOp < .14) {
            gl_Position = vec4(2., 2., 2., 1.);
            return;
          }
        #endif
        opacity = peakOp * born * clamp((1. - age / birth.y) / .9, 0., 1.);
        if (opacity <= .001) {
          gl_Position = vec4(2., 2., 2., 1.);
          return;
        }
        // dv/dt = g - drag*v. Use the integral directly, even after a frame skip.
        float terminal = 5. * .5 / 2.;
        y += terminal * motionAge + (v0 - terminal) * .5 * (1. - exp(-2. * motionAge));
        // Per-frame lossless tight UV envelopes around active droplet normals (with >= 4-texel mip margin)
        const vec4 dropBoxes[5] = vec4[5](
          vec4(0.0508, 0.1055, 0.8828, 0.8867),
          vec4(0.0000, 0.0000, 0.9336, 1.0000),
          vec4(0.0000, 0.0000, 1.0000, 1.0000),
          vec4(0.0234, 0.0000, 1.0000, 1.0000),
          vec4(0.0000, 0.0000, 1.0000, 0.9805)
        );
        vec4 uvBox = dropBoxes[int(frame)];
        vec2 midLocal = .5 * (uvBox.xy + uvBox.zw) - .5;
        vec2 halfSpan = .5 * (uvBox.zw - uvBox.xy);
        axis = vec2(cos(angle), sin(angle));
        vec2 down = vec2(-axis.y, axis.x);
        // Measured local sprite edge = half the overridden size, BEFORE XY scaling.
        float halfEdge = size * .5 * widthScale;
        vec2 basisU = vec2(axis.x * 2.02020, axis.y * 1.18549) * halfEdge;
        vec2 basisV = vec2(down.x * 2.02020, down.y * 1.18549) * halfEdge;
        vec2 basePos = vec2(x, 2160. - 1148.35242 + y * 1.18549);
        // Instance-uniform rotated AABB frustum cull (eliminates ~42%-48% off-screen particles at VS stage)
        vec2 cUV = (basePos + basisU * midLocal.x + basisV * midLocal.y) / scene;
        vec2 hUV = (abs(basisU) * halfSpan.x + abs(basisV) * halfSpan.y) / scene;
        if (cUV.x + hUV.x <= crop.x || cUV.x - hUV.x >= crop.x + crop.z ||
            cUV.y + hUV.y <= crop.y || cUV.y - hUV.y >= crop.y + crop.w) {
          gl_Position = vec4(2., 2., 2., 1.);
          return;
        }
        vec2 stCrop = mix(uvBox.xy, uvBox.zw, st);
        vec2 local = stCrop - .5;
        pos = basePos + basisU * local.x + basisV * local.y;
        uv = vec2((frame + stCrop.x) * .2, stCrop.y);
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
    uniform vec2 texSize;
    uniform float lod, rainGain;
    in vec2 uv;
    in vec2 sceneUV;
    flat in vec2 axis;
    flat in float opacity;
    out mediump vec4 color;
    ${buildSampleHero(true)}
    void refractSubAssetUV(vec2 baseWorldUV, vec2 offset, out vec2 worldUV, out vec2 texUV) {
      vec2 baseUV = (baseWorldUV - assetRect.xy) / assetRect.zw;
      vec2 dUV = offset / assetRect.zw;
      if (assetRect.z < 0.999) {
        // Exact C^1 rational soft-limit near portrait sub-image left/right edges [0.002, 0.998] to prevent CLAMP_TO_EDGE smear
        if (dUV.x < 0.0) {
          float avail = baseUV.x - 0.002;
          dUV.x = avail > 0.0 ? -avail * (-dUV.x) / (avail - dUV.x) : 0.0;
        } else if (dUV.x > 0.0) {
          float avail = 0.998 - baseUV.x;
          dUV.x = avail > 0.0 ? avail * dUV.x / (avail + dUV.x) : 0.0;
        }
      }
      texUV = baseUV + dUV;
      worldUV = assetRect.xy + texUV * assetRect.zw;
    }
    void main() {
      #ifdef MOBILE_GPU
        // Mobile TBDR zero-discard fast path: keeps Early-Z / HSR / Forward Pixel Kill active on Apple/Mali/Adreno,
        // skips expensive hero sampling on deadzone pixels (alpha=0 blends for free in on-chip Tile SRAM),
        // and uses single-cycle textureLod + mediump color math with 0 Oklab/pow/atan!
        #ifdef TRAIL
          mediump float baseAlpha = opacity * rainGain;
          if (baseAlpha <= 0.006) { color = vec4(0.0); return; }
          mediump float mask = texture(atlas, uv).r;
          mediump float alpha = baseAlpha * mask;
          if (alpha <= 0.006) { color = vec4(0.0); return; }
          mediump vec2 normal = vec2(1.0, mask * 2.0 - 1.0);
          vec2 offset = axis * normal.x + vec2(-axis.y, axis.x) * normal.y;
          float dropLod = lod + (1.0 - mask) * 0.85;
        #else
          mediump float alpha = opacity * rainGain;
          if (alpha <= 0.006) { color = vec4(0.0); return; }
          mediump vec2 raw = texture(atlas, uv).rg - (128.5 / 255.0);
          mediump float r2 = dot(raw, raw);
          const mediump float dz = 2.05 / 255.0;
          if (r2 <= dz * dz) { color = vec4(0.0); return; }
          mediump vec2 normal = raw * ((1.0 - dz * inversesqrt(r2)) * (2.0 / (1.0 - 2.0 * dz)));
          vec2 offset = axis * normal.x + vec2(-axis.y, axis.x) * normal.y;
          if (dot(offset, offset) < 6e-8) { color = vec4(0.0); return; }
          float dropLod = lod + smoothstep(0.012, 0.16, r2) * 1.55;
        #endif
        vec2 worldUV, texUV;
        refractSubAssetUV(sceneUV, offset, worldUV, texUV);
        color = vec4(gradeHeroParticle(worldUV, texUV, vec2(0.0), vec2(0.0), dropLod).rgb, alpha);
      #else
        #ifdef TRAIL
          // light_shafts_0 is RG88. ConvertTextureFormat = .rrrg, R is white.
          float mask = texture(atlas, uv).r;
          float alpha = opacity * mask * rainGain;
          vec2 normal = vec2(1.0, mask * 2.0 - 1.0);
        #else
          // rain-drops.webp VP8L stores neutral flat exteriors across {128,129}x{128,129} (center 128.5/255).
          // C^1 smooth radial deadzone (dz = 2.05 LSB, knee = 0.45 LSB) keeps normal & its 1st derivative
          // continuous and NaN-free across all 2x2 quad helper lanes before taking dFdx/dFdy.
          float alpha = opacity * rainGain;
          vec2 raw = texture(atlas, uv).rg - (128.5 / 255.0);
          float r2 = dot(raw, raw);
          const float dz = 2.05 / 255.0;
          const float knee = 0.45 / 255.0;
          const float uMax = 0.5 - dz;
          const float normGain = (uMax + knee) / (uMax * uMax);
          float u = max(0.0, sqrt(r2) - dz);
          float smoothMag = ((u * u) / (u + knee)) * normGain;
          vec2 normal = raw * (smoothMag * inversesqrt(max(r2, 1e-12)));
        #endif
        vec2 offset = axis * normal.x + vec2(-axis.y, axis.x) * normal.y;
        vec2 worldUV, texUV;
        refractSubAssetUV(sceneUV, offset, worldUV, texUV);
        // Evaluate screen-space refracted Jacobian derivatives in strictly uniform control flow before any discard.
        vec2 rawGX = dFdx(texUV);
        vec2 rawGY = dFdy(texUV);

        if (alpha <= 0.002) discard;
        #ifndef TRAIL
          if (r2 <= dz * dz || dot(offset, offset) < 6e-8) discard;
        #endif

        // Match baseLod (-0.5 mip bias -> 0.7071x) in flat droplet centers so interiors stay razor-sharp (Mip 0 at 4K),
        // smoothly rising to full 1.0x isotropic Nyquist footprint on curved meniscus rims (clamped against atlas creases).
        vec2 spanXY = vec2(length(rawGX * texSize), length(rawGY * texSize));
        float maxRaw = max(spanXY.x, spanXY.y);
        float gradScale = mix(0.70710678, 1.0, smoothstep(1.05, 2.2, maxRaw));
        float maxSpan = exp2(lod + 4.25);
        vec2 gX = rawGX * (spanXY.x * gradScale > maxSpan ? (maxSpan / spanXY.x) : gradScale);
        vec2 gY = rawGY * (spanXY.y * gradScale > maxSpan ? (maxSpan / spanXY.y) : gradScale);

        color = vec4(gradeHeroParticle(worldUV, texUV, gX, gY, lod).rgb, alpha);
      #endif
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

  // ================= Mobile Slim Liquid Glass Pre-Baker & Scroll Throttle =================
  // Pre-bakes HiDPI optical textures (smoked glass depth, convex meniscus specular dome,
  // Fresnel inner bevel, subtle prismatic edge dispersion, micro-frost grain) and a blurred
  // Page-2 hero backdrop snapshot once off-screen, replacing per-card real-time SVG/CSS
  // backdrop-filter render passes during mobile vertical list scrolling.
  const SCROLL_SAFETY_MS = 2400;
  let mobileScrollActive = false;
  let mobileScrollSafetyTimer = 0;
  let mobileScrollSkippedFrames = 0;
  const scrollListeners = new Set();

  function setRainScrollActive(active) {
    const next = Boolean(active);
    if (mobileScrollSafetyTimer) {
      clearTimeout(mobileScrollSafetyTimer);
      mobileScrollSafetyTimer = 0;
    }
    if (next) {
      mobileScrollSafetyTimer = setTimeout(() => {
        mobileScrollSafetyTimer = 0;
        if (mobileScrollActive) {
          mobileScrollActive = false;
          for (const fn of scrollListeners) {
            try { fn(false); } catch {}
          }
        }
      }, SCROLL_SAFETY_MS);
    }
    if (next !== mobileScrollActive) {
      mobileScrollActive = next;
      for (const fn of scrollListeners) {
        try { fn(next); } catch {}
      }
    }
    return mobileScrollActive;
  }
  window.setRainScrollActive = setRainScrollActive;

  const slimGlass = (() => {
    const cache = new Map();
    const state = {
      baked: false,
      key: '',
      width: 356,
      height: 56,
      radius: 16,
      dpr: 2,
      hasBackdrop: false,
      hasHeroBackdrop: false,
      target: null,
    };
    let ambientTint = [12, 15, 34];
    let backdropUrl = '';

    function encodeCanvas(cv, preferWebp = false) {
      if (preferWebp) {
        try {
          const webp = cv.toDataURL('image/webp', .88);
          if (webp && webp.startsWith('data:image/webp')) return webp;
        } catch {}
      }
      return cv.toDataURL('image/png');
    }

    function roundedRectPath(ctx, x, y, w, h, r) {
      const rr = Math.max(0, Math.min(r, w * .5, h * .5));
      ctx.beginPath();
      ctx.moveTo(x + rr, y);
      ctx.lineTo(x + w - rr, y);
      ctx.arcTo(x + w, y, x + w, y + rr, rr);
      ctx.lineTo(x + w, y + h - rr);
      ctx.arcTo(x + w, y + h, x + w - rr, y + h, rr);
      ctx.lineTo(x + rr, y + h);
      ctx.arcTo(x, y + h, x, y + h - rr, rr);
      ctx.lineTo(x, y + rr);
      ctx.arcTo(x, y, x + rr, y, rr);
      ctx.closePath();
    }

    function bakeCapsuleVariant(w, h, r, dpr, active) {
      const pw = Math.max(64, Math.round(w * dpr));
      const ph = Math.max(24, Math.round(h * dpr));
      const cv = document.createElement('canvas');
      cv.width = pw;
      cv.height = ph;
      const ctx = cv.getContext('2d');
      if (!ctx) return '';
      try {
        ctx.scale(dpr, dpr);
        const [tr, tg, tb] = ambientTint;
        const topA = active ? .42 : .34;
        const midA = active ? .34 : .26;
        const loA = active ? .40 : .32;
        const botA = active ? .48 : .40;

        ctx.save();
        roundedRectPath(ctx, .5, .5, w - 1, h - 1, r);
        ctx.clip();

        // 1. Smoked translucent liquid-glass vertical body gradient
        const bodyGrad = ctx.createLinearGradient(0, 0, 0, h);
        bodyGrad.addColorStop(0, `rgba(${Math.min(255, tr + 18)},${Math.min(255, tg + 22)},${Math.min(255, tb + 38)},${topA})`);
        bodyGrad.addColorStop(.30, `rgba(${tr},${tg},${tb},${midA})`);
        bodyGrad.addColorStop(.74, `rgba(${Math.max(0, tr - 2)},${Math.max(0, tg - 2)},${Math.min(255, tb + 4)},${loA})`);
        bodyGrad.addColorStop(1, `rgba(${Math.min(255, tr + 14)},${Math.min(255, tg + 20)},${Math.min(255, tb + 36)},${botA})`);
        ctx.fillStyle = bodyGrad;
        ctx.fillRect(0, 0, w, h);

        // 2. Top-left convex meniscus specular dome
        ctx.save();
        ctx.scale(1, .55);
        const domeR = Math.max(w * .48, h * 1.45);
        const dome = ctx.createRadialGradient(w * .26, h * .14, 2, w * .26, h * .14, domeR);
        dome.addColorStop(0, `rgba(255,255,255,${active ? .20 : .13})`);
        dome.addColorStop(.45, `rgba(222,236,255,${active ? .07 : .042})`);
        dome.addColorStop(1, 'rgba(222,236,255,0)');
        ctx.fillStyle = dome;
        ctx.fillRect(0, 0, w, h * 2);
        ctx.restore();

        // 3. Bottom-right cool internal caustic reflection
        const caustic = ctx.createRadialGradient(w * .80, h * .98, 2, w * .80, h * .98, Math.max(w * .42, h * 1.1));
        caustic.addColorStop(0, `rgba(196,224,255,${active ? .14 : .088})`);
        caustic.addColorStop(.55, `rgba(182,216,255,${active ? .045 : .025})`);
        caustic.addColorStop(1, 'rgba(182,216,255,0)');
        ctx.fillStyle = caustic;
        ctx.fillRect(0, 0, w, h);

        // 4. Curved top & bottom Fresnel meniscus catchlights
        const topLip = ctx.createLinearGradient(0, 0, w, 0);
        topLip.addColorStop(0, 'rgba(255,255,255,.04)');
        topLip.addColorStop(.22, `rgba(255,255,255,${active ? .30 : .21})`);
        topLip.addColorStop(.62, `rgba(232,242,255,${active ? .16 : .11})`);
        topLip.addColorStop(1, 'rgba(255,255,255,.03)');
        ctx.fillStyle = topLip;
        ctx.fillRect(0, 0, w, 2.2);

        const botLip = ctx.createLinearGradient(0, 0, w, 0);
        botLip.addColorStop(0, 'rgba(196,224,255,.03)');
        botLip.addColorStop(.45, `rgba(196,224,255,${active ? .17 : .11})`);
        botLip.addColorStop(.86, `rgba(210,232,255,${active ? .22 : .14})`);
        botLip.addColorStop(1, 'rgba(196,224,255,.04)');
        ctx.fillStyle = botLip;
        ctx.fillRect(0, h - 2.0, w, 2.0);

        // 5. Subtle prismatic edge dispersion (warm rose top-left / cool ice-cyan bottom-right)
        const warmArc = ctx.createLinearGradient(0, 0, w * .65, h);
        warmArc.addColorStop(0, `rgba(255,210,234,${active ? .22 : .14})`);
        warmArc.addColorStop(.55, 'rgba(255,210,234,0)');
        ctx.lineWidth = 1.15;
        ctx.strokeStyle = warmArc;
        roundedRectPath(ctx, 1.4, 1.4, w - 2.8, h - 2.8, Math.max(4, r - 1));
        ctx.stroke();

        const coolArc = ctx.createLinearGradient(w, h, w * .35, 0);
        coolArc.addColorStop(0, `rgba(176,224,255,${active ? .24 : .15})`);
        coolArc.addColorStop(.55, 'rgba(176,224,255,0)');
        ctx.strokeStyle = coolArc;
        ctx.stroke();

        // 6. Subtle inner specular micro-rim (blends seamlessly under CSS ::before hairline)
        const rimGrad = ctx.createLinearGradient(0, 0, w * .82, h);
        rimGrad.addColorStop(0, `rgba(255,255,255,${active ? .42 : .28})`);
        rimGrad.addColorStop(.40, `rgba(255,255,255,${active ? .11 : .07})`);
        rimGrad.addColorStop(.68, 'rgba(255,255,255,.04)');
        rimGrad.addColorStop(1, `rgba(206,226,255,${active ? .28 : .18})`);
        ctx.lineWidth = .8;
        ctx.strokeStyle = rimGrad;
        roundedRectPath(ctx, .6, .6, w - 1.2, h - 1.2, Math.max(4, r - .3));
        ctx.stroke();
        ctx.restore();
        return encodeCanvas(cv, true);
      } catch {
        return '';
      } finally {
        cv.width = cv.height = 0;
      }
    }

    function bakeFallbackBackdrop() {
      const cv = document.createElement('canvas');
      cv.width = 48;
      cv.height = 80;
      const ctx = cv.getContext('2d');
      if (!ctx) return '';
      try {
        const g = ctx.createLinearGradient(0, 0, 48, 80);
        g.addColorStop(0, 'rgba(14,17,38,0.88)');
        g.addColorStop(.52, 'rgba(11,13,30,0.82)');
        g.addColorStop(1, 'rgba(8,10,24,0.92)');
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, 48, 80);
        return encodeCanvas(cv, true);
      } catch {
        return '';
      } finally {
        cv.width = cv.height = 0;
      }
    }

    function boxBlur2Pass(data, w, h, radius) {
      const tmp = new Uint8ClampedArray(data.length);
      const win = radius * 2 + 1;
      for (let y = 0; y < h; y++) {
        const row = y * w;
        for (let x = 0; x < w; x++) {
          let r = 0, g = 0, b = 0;
          for (let k = -radius; k <= radius; k++) {
            const sx = x + k < 0 ? 0 : (x + k >= w ? w - 1 : x + k);
            const p = (row + sx) * 4;
            r += data[p]; g += data[p + 1]; b += data[p + 2];
          }
          const o = (row + x) * 4;
          tmp[o] = (r / win) | 0;
          tmp[o + 1] = (g / win) | 0;
          tmp[o + 2] = (b / win) | 0;
          tmp[o + 3] = 255;
        }
      }
      for (let x = 0; x < w; x++) {
        for (let y = 0; y < h; y++) {
          let r = 0, g = 0, b = 0;
          for (let k = -radius; k <= radius; k++) {
            const sy = y + k < 0 ? 0 : (y + k >= h ? h - 1 : y + k);
            const p = (sy * w + x) * 4;
            r += tmp[p]; g += tmp[p + 1]; b += tmp[p + 2];
          }
          const o = (y * w + x) * 4;
          data[o] = (r / win) | 0;
          data[o + 1] = (g / win) | 0;
          data[o + 2] = (b / win) | 0;
          data[o + 3] = 255;
        }
      }
    }

    function applyVars(targetEl, entry) {
      const el = targetEl || document.documentElement;
      if (!el?.style) return;
      if (entry?.surface) el.style.setProperty('--mobile-glass-surface', `url("${entry.surface}")`);
      if (entry?.active) el.style.setProperty('--mobile-glass-surface-active', `url("${entry.active}")`);
      if (backdropUrl) el.style.setProperty('--mobile-glass-backdrop', `url("${backdropUrl}")`);
      if (document.documentElement) document.documentElement.dataset.glassBaked = '1';
    }

    function bake(opts = {}) {
      if (typeof document === 'undefined' || !document.documentElement) return null;
      const target = opts.target || state.target || document.documentElement;
      state.target = target;
      const rawW = Number(opts.width) || state.width || 356;
      const rawH = Number(opts.height) || state.height || 56;
      const w = Math.max(120, Math.min(720, Math.round(rawW / 4) * 4));
      const h = Math.max(36, Math.min(160, Math.round(rawH / 2) * 2));
      const rawR = Number(opts.radius);
      const r = Math.max(8, Math.min(Math.floor(h * .5), Number.isFinite(rawR) && rawR > 0 ? Math.round(rawR) : Math.min(18, Math.round(h * .3))));
      const dpr = Math.max(1, Math.min(2, Math.round((Number(opts.dpr) || window.devicePixelRatio || 1) * 4) / 4));
      const tintKey = ambientTint.join(',');
      const key = `${w}x${h}:${r}:${dpr}:${tintKey}`;

      if (!backdropUrl) {
        backdropUrl = bakeFallbackBackdrop();
        state.hasBackdrop = Boolean(backdropUrl);
      }

      let entry = cache.get(key);
      if (!entry) {
        const surface = bakeCapsuleVariant(w, h, r, dpr, false);
        const active = bakeCapsuleVariant(w, h, r, dpr, true);
        if (!surface) return null;
        entry = { surface, active };
        cache.set(key, entry);
        if (cache.size > 6) cache.delete(cache.keys().next().value);
      } else {
        cache.delete(key);
        cache.set(key, entry);
      }

      state.baked = true;
      state.key = key;
      state.width = w;
      state.height = h;
      state.radius = r;
      state.dpr = dpr;
      applyVars(target, entry);
      return {
        surface: entry.surface,
        active: entry.active,
        backdrop: backdropUrl,
        width: w,
        height: h,
        radius: r,
        dpr,
        key,
        baked: true,
      };
    }

    function bakeBackdropFromHero(heroImg, assetRect, baseCrop, cam) {
      if (!heroImg?.naturalWidth || !heroImg?.naturalHeight || !assetRect || !baseCrop) return false;
      const s = Math.max(.25, 1 + (Number(cam?.zoom) || 0));
      const tx = (Number(cam?.pan) || 0) * .01;
      const ty = (Number(cam?.tilt) || 0) * .01;
      const cropX = baseCrop[0] + baseCrop[2] * (.5 - (.5 + tx) / s);
      const cropY = baseCrop[1] + baseCrop[3] * (.5 - (.5 + ty) / s);
      const cropW = baseCrop[2] / s;
      const cropH = baseCrop[3] / s;
      const u0 = Math.max(0, Math.min(1, (cropX - assetRect[0]) / assetRect[2]));
      const v0 = Math.max(0, Math.min(1, (cropY - assetRect[1]) / assetRect[3]));
      const uw = Math.max(.01, Math.min(1 - u0, cropW / assetRect[2]));
      const vh = Math.max(.01, Math.min(1 - v0, cropH / assetRect[3]));

      const bw = 72, bh = 128;
      const cv = document.createElement('canvas');
      cv.width = bw;
      cv.height = bh;
      const ctx = cv.getContext('2d', { willReadFrequently: true });
      if (!ctx) return false;
      try {
        ctx.drawImage(
          heroImg,
          u0 * heroImg.naturalWidth, v0 * heroImg.naturalHeight,
          uw * heroImg.naturalWidth, vh * heroImg.naturalHeight,
          0, 0, bw, bh
        );
        const imgData = ctx.getImageData(0, 0, bw, bh);
        const d = imgData.data;
        boxBlur2Pass(d, bw, bh, 3);
        boxBlur2Pass(d, bw, bh, 2);

        // Apply Page-2 smoked glass restraint & sample lower-mid ambient tint for capsule harmonization
        let sumR = 0, sumG = 0, sumB = 0, cnt = 0;
        const yLo = Math.floor(bh * .48), yHi = Math.floor(bh * .88);
        for (let y = 0; y < bh; y++) {
          const dark = y >= yLo ? .76 : .84;
          for (let x = 0; x < bw; x++) {
            const p = (y * bw + x) * 4;
            const r = Math.round(d[p] * dark * .88 + 9 * .12);
            const g = Math.round(d[p + 1] * dark * .88 + 11 * .12);
            const b = Math.round(d[p + 2] * dark * .92 + 24 * .08);
            d[p] = r; d[p + 1] = g; d[p + 2] = b; d[p + 3] = 255;
            if (y >= yLo && y < yHi) {
              sumR += r; sumG += g; sumB += b; cnt++;
            }
          }
        }
        ctx.putImageData(imgData, 0, 0);
        const url = encodeCanvas(cv, true);
        if (url) {
          backdropUrl = url;
          state.hasBackdrop = true;
          state.hasHeroBackdrop = true;
          const el = state.target || document.documentElement;
          if (el?.style) el.style.setProperty('--mobile-glass-backdrop', `url("${backdropUrl}")`);
        }
        if (cnt > 0) {
          // Gently blend sampled wallpaper hue into legible dark indigo-glass base
          const nextTint = [
            Math.max(8, Math.min(22, Math.round(10 + (sumR / cnt) * .12))),
            Math.max(10, Math.min(26, Math.round(12 + (sumG / cnt) * .12))),
            Math.max(22, Math.min(44, Math.round(24 + (sumB / cnt) * .18))),
          ];
          const delta = Math.abs(nextTint[0] - ambientTint[0]) +
            Math.abs(nextTint[1] - ambientTint[1]) +
            Math.abs(nextTint[2] - ambientTint[2]);
          if (delta >= 5 && !mobileScrollActive) {
            ambientTint = nextTint;
            cache.clear();
            bake({ width: state.width, height: state.height, radius: state.radius, dpr: state.dpr, target: state.target });
          }
        }
        return true;
      } catch {
        return false;
      } finally {
        cv.width = cv.height = 0;
      }
    }

    function getState() {
      return {
        baked: state.baked,
        key: state.key,
        width: state.width,
        height: state.height,
        radius: state.radius,
        dpr: state.dpr,
        hasBackdrop: state.hasBackdrop,
        hasHeroBackdrop: state.hasHeroBackdrop,
        scrollActive: mobileScrollActive,
        scrollSkippedFrames: mobileScrollSkippedFrames,
      };
    }

    return { bake, bakeBackdropFromHero, getState };
  })();

  window.bakeMobileDrawGlass = Object.assign(
    function bakeMobileDrawGlass(opts) { return slimGlass.bake(opts); },
    { getState: slimGlass.getState }
  );
  // Pre-bake default slim Liquid Glass capsule texture immediately on load so Frame 0 has zero FOUC
  try { slimGlass.bake(); } catch {}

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
      powerPreference = 'default', mobile = false
    } = opts;
    const isMobile = Boolean(mobile);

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

    const cleanup = [], hostCleanup = [];
    let raf = 0, last = null, elapsed = 0, stopped = false, dirty = true, emitterDirty = false;
    const trailPhase = Math.random() * 3;
    while (gl.getError() !== gl.NO_ERROR) {}
    const maxTexSize = Math.max(1024, Number(gl.getParameter(gl.MAX_TEXTURE_SIZE)) || 2048);
    let uploadSource = opts.bitmap || img;
    let rawW = opts.bitmap ? opts.bitmap.width : (img.naturalWidth || img.width);
    let rawH = opts.bitmap ? opts.bitmap.height : (img.naturalHeight || img.height);
    const mobileMaxDim = Math.min(1088, maxTexSize);
    const downscaleHero = isMobile && Math.max(rawW, rawH) > mobileMaxDim;
    const uploadCap = downscaleHero ? Math.min(maxTexSize, 2048) : maxTexSize;
    let prescaledCanvas = null;
    if (Math.max(rawW, rawH) > uploadCap) {
      try {
        const s = uploadCap / Math.max(rawW, rawH);
        const sw = Math.max(2, Math.min(uploadCap, Math.floor(rawW * s * .5) * 2));
        const sh = Math.max(2, Math.min(uploadCap, Math.floor(rawH * s * .5) * 2));
        prescaledCanvas = document.createElement('canvas');
        prescaledCanvas.width = sw;
        prescaledCanvas.height = sh;
        const ctx2d = prescaledCanvas.getContext('2d');
        if (!ctx2d) throw Error('2D prescale context unavailable');
        ctx2d.drawImage(uploadSource, 0, 0, sw, sh);
        uploadSource = prescaledCanvas;
        rawW = sw;
        rawH = sh;
      } catch (err) {
        console.warn('[rain-prescale]', err);
        window.discardRainPreload();
        return null;
      }
    }
    const needFboDownscale = isMobile && Math.max(rawW, rawH) > mobileMaxDim;
    const heroScale = needFboDownscale ? mobileMaxDim / Math.max(rawW, rawH) : 1;
    const textureWidth = needFboDownscale ? Math.max(2, Math.min(mobileMaxDim, Math.round(rawW * heroScale * .5) * 2)) : rawW;
    const textureHeight = needFboDownscale ? Math.max(2, Math.min(mobileMaxDim, Math.round(rawH * heroScale * .5) * 2)) : rawH;
    const frameInterval = Number.isFinite(maxFps) && maxFps > 0 ? 1000 / maxFps : 0;
    let bg, beads, streaks, buffer, emitter, trails, span;
    let heroTex = null, rawHeroTex = null, gradedHeroTex = null, pulsedEyeTex = null, bakedUseRight = -1;
    let eyePatchW = 4, eyePatchH = 4;
    const eyePatchRect = new Float32Array([0, 0, 1, 1]);
    let baseCrop = initialCrop.slice(), baseLod = 0;
    const viewCrop = new Float32Array(initialCrop);
    let camHero = Number(opts.camera?.hero) || 0;
    let camPan = Number(opts.camera?.pan) || 0;
    let camTilt = Number(opts.camera?.tilt) || 0;
    let camZoom = Number(opts.camera?.zoom) || 0;
    let camMotion = 0, camActiveUntil = 0, eyeFreezeRate = 0, eyeLag = 0, fadeElapsed = 0, viewDirty = true;
    let lastBeadTime = -1, lastStreakTime = -1, lastStreakEpoch = -1, lastEyeLag = -1, lastDualTrail = -1, lastPulse = -1;
    let focus = Math.max(0, Math.min(1, Number(opts.focus) || 0)), focusDirty = true;
    let irisActive = focus > 0.005, irisClock = 0;
    let nextBurstAt = irisActive ? (.95 + Math.random() * .4) : 0, activeBurst = null;
    let singlesSinceDouble = 1;
    let waitUntil = 0, shadersReady = false, mapsReady = false, fadeIn = false;
    let backdropIdleId = 0, backdropIdleIsRic = false, lastBackdropCrop = null;
    const parallelCompile = gl.getExtension('KHR_parallel_shader_compile');

    function cancelBackdropBake() {
      if (!backdropIdleId) return;
      if (backdropIdleIsRic && typeof window.cancelIdleCallback === 'function') {
        window.cancelIdleCallback(backdropIdleId);
      } else {
        clearTimeout(backdropIdleId);
      }
      backdropIdleId = 0;
      backdropIdleIsRic = false;
    }

    function scheduleBackdropBake() {
      if (stopped || backdropIdleId || !img?.naturalWidth) return;
      if (lastBackdropCrop &&
          Math.abs(lastBackdropCrop[0] - baseCrop[0]) < .004 &&
          Math.abs(lastBackdropCrop[1] - baseCrop[1]) < .004 &&
          Math.abs(lastBackdropCrop[2] - baseCrop[2]) < .004 &&
          Math.abs(lastBackdropCrop[3] - baseCrop[3]) < .004) return;
      const run = () => {
        backdropIdleId = 0;
        backdropIdleIsRic = false;
        if (stopped || document.hidden || mobileScrollActive) return;
        if (slimGlass.bakeBackdropFromHero(img, assetRect, baseCrop, { pan: camPan, tilt: camTilt, zoom: camZoom })) {
          lastBackdropCrop = baseCrop.slice();
        }
      };
      if (typeof window.requestIdleCallback === 'function') {
        backdropIdleIsRic = true;
        backdropIdleId = window.requestIdleCallback(run, { timeout: 600 });
      } else {
        backdropIdleIsRic = false;
        backdropIdleId = setTimeout(run, 48);
      }
    }

    const onScrollThrottleChange = active => {
      if (!active && !stopped) {
        last = null;
        waitUntil = 0;
        if (shadersReady && !lastBackdropCrop) scheduleBackdropBake();
      }
    };
    scrollListeners.add(onScrollThrottleChange);
    hostCleanup.push(() => {
      scrollListeners.delete(onScrollThrottleChange);
      cancelBackdropBake();
    });

    function compileTransientProgram(vs, fs) {
      const p = gl.createProgram();
      const shaders = [];
      for (const [type, source] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
        const sh = gl.createShader(type);
        gl.shaderSource(sh, source);
        gl.compileShader(sh);
        gl.attachShader(p, sh);
        shaders.push(sh);
      }
      gl.linkProgram(p);
      return { p, shaders, released: false };
    }

    function releaseTransientProgram(raw) {
      if (!raw || raw.released) return;
      raw.released = true;
      if (!gl.isContextLost()) {
        for (const sh of raw.shaders) gl.deleteShader(sh);
        gl.deleteProgram(raw.p);
      }
      raw.shaders.length = 0;
    }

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
      if (u.gradedHero) gl.uniform1i(u.gradedHero, 3);
      if (u.pulsedEye) gl.uniform1i(u.pulsedEye, 4);
      if (u.eyePatchRect) gl.uniform4fv(u.eyePatchRect, eyePatchRect);
      gl.uniform4fv(u.assetRect, assetRect);
      if (u.texSize) gl.uniform2f(u.texSize, textureWidth, textureHeight);
      return { p, u };
    }

    function releaseRawHero() {
      if (!rawHeroTex) return;
      const t = rawHeroTex;
      rawHeroTex = null;
      if (!gl.isContextLost()) gl.deleteTexture(t);
    }

    function texture(unit, img, format, w = textureWidth, h = textureHeight, mipmapped = true) {
      const tex = gl.createTexture();
      cleanup.push(() => gl.deleteTexture(tex));
      gl.activeTexture(gl.TEXTURE0 + unit);
      gl.bindTexture(gl.TEXTURE_2D, tex);
      if (unit === 0 && img) {
        gl.texImage2D(gl.TEXTURE_2D, 0, format, gl.RGBA, gl.UNSIGNED_BYTE, img);
        if (mipmapped) gl.generateMipmap(gl.TEXTURE_2D);
      } else if (unit === 0 || unit === 3 || unit === 4) {
        gl.texImage2D(gl.TEXTURE_2D, 0, format, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      } else {
        // Eight original mip levels, stacked vertically by decode_rain.py.
        const channels = format === gl.RG8 ? gl.RG : gl.RED;
        gl.texStorage2D(gl.TEXTURE_2D, img.length, format, img[0].width, img[0].height);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAX_LEVEL, img.length - 1);
        img.forEach((level, i) =>
          gl.texSubImage2D(gl.TEXTURE_2D, i, 0, 0, channels, gl.UNSIGNED_BYTE, level));
      }
      const minFilter = !mipmapped ? gl.LINEAR : (isMobile ? gl.LINEAR_MIPMAP_NEAREST : gl.LINEAR_MIPMAP_LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, minFilter);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      return tex;
    }

    function computeUseRight() {
      const sFull = Math.max(.25, 1 + camZoom);
      const rightAtFocus = baseCrop[0] + baseCrop[2] * (.5 + (.5 - camPan * .01) / sFull);
      const thresh = bakedUseRight === 1 ? .657 : bakedUseRight === 0 ? .663 : .66;
      return rightAtFocus > thresh ? 1 : 0;
    }

    function checkLinked(raw) {
      const ok = gl.getProgramParameter(raw.p, gl.LINK_STATUS);
      if (!ok) {
        const err = [gl.getProgramInfoLog(raw.p), ...raw.shaders.map(s => gl.getShaderInfoLog(s))].join('\n');
        throw Error(err);
      }
      for (const sh of raw.shaders) gl.deleteShader(sh);
      raw.shaders.length = 0;
    }

    function computeEyePatch(useRight) {
      const cx = useRight ? .6388 : .3738;
      const cy = useRight ? .5098 : .5048;
      const rx = .0520 * 1.16, ry = .0740 * 1.16;
      const hMinX = (cx - rx - assetRect[0]) / assetRect[2];
      const hMaxX = (cx + rx - assetRect[0]) / assetRect[2];
      const hMinY = (cy - ry - assetRect[1]) / assetRect[3];
      const hMaxY = (cy + ry - assetRect[1]) / assetRect[3];
      const W = textureWidth, H = textureHeight;
      // Align origin & dimensions to 16-texel boundaries with >=8-texel zero-delta border so mip levels 0..4
      // share exact 2^k box-filter phase with gradedHeroTex and coarse LODs never clip or misalign!
      const align = 16, pad = 8;
      let ix0 = Math.max(0, Math.min(W - align, Math.floor(hMinX * W - pad) & ~(align - 1)));
      let iy0 = Math.max(0, Math.min(H - align, Math.floor(hMinY * H - pad) & ~(align - 1)));
      let rawW1 = Math.max(align, Math.ceil(hMaxX * W + pad) - ix0);
      let rawH1 = Math.max(align, Math.ceil(hMaxY * H + pad) - iy0);
      const pw = Math.min(maxTexSize, Math.min(W - ix0, (rawW1 + align - 1) & ~(align - 1)));
      const ph = Math.min(maxTexSize, Math.min(H - iy0, (rawH1 + align - 1) & ~(align - 1)));
      eyePatchW = Math.max(4, pw);
      eyePatchH = Math.max(4, ph);
      eyePatchRect[0] = ix0 / W;
      eyePatchRect[1] = iy0 / H;
      eyePatchRect[2] = W / eyePatchW;
      eyePatchRect[3] = H / eyePatchH;
    }

    function bakeGradedAndIris(useRight, preBake = null, preIris = null, preCopy = null) {
      const rawB = preBake || compileTransientProgram(bakeVS, bakeFS);
      const rawI = preIris || compileTransientProgram(bakeVS, pulsedEyeBakeFS);
      const needDownsample = Boolean(rawHeroTex);
      const rawC = needDownsample ? (preCopy || compileTransientProgram(bakeVS, copyFS)) : preCopy;
      const fbo = gl.createFramebuffer();
      const blendWasOn = gl.isEnabled(gl.BLEND);
      try {
        while (gl.getError() !== gl.NO_ERROR) {}
        if (!fbo) throw Error('gradedHero FBO alloc failed');
        checkLinked(rawB);
        checkLinked(rawI);
        if (needDownsample && rawC) checkLinked(rawC);
        if (blendWasOn) gl.disable(gl.BLEND);

        // 1) If mobile FBO downscale is pending, downsample rawHeroTex -> heroTex FIRST and free rawHeroTex immediately!
        //    This cuts peak VRAM and guarantees initial bake & subsequent useRight rebakes share the exact same heroTex input.
        if (needDownsample && rawC) {
          const srcBias = Math.max(0, Math.log2(Math.max(rawW / textureWidth, rawH / textureHeight)));
          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, rawHeroTex);
          gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
          gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, heroTex, 0);
          if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
            throw Error('hero downsample FBO incomplete');
          }
          gl.viewport(0, 0, textureWidth, textureHeight);
          gl.useProgram(rawC.p);
          gl.uniform1i(gl.getUniformLocation(rawC.p, 'hero'), 0);
          gl.uniform4fv(gl.getUniformLocation(rawC.p, 'assetRect'), assetRect);
          gl.uniform1f(gl.getUniformLocation(rawC.p, 'srcLod'), srcBias);
          gl.drawArrays(gl.TRIANGLES, 0, 3);

          gl.bindFramebuffer(gl.FRAMEBUFFER, null);
          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, heroTex);
          gl.generateMipmap(gl.TEXTURE_2D);
          releaseRawHero();
        }

        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, heroTex);

        // 2) Bake steady-state Page 2 gradedHero (TEXTURE3, RGBA8) & build mipchain
        gl.activeTexture(gl.TEXTURE3);
        gl.bindTexture(gl.TEXTURE_2D, null);
        gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
        gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, gradedHeroTex, 0);
        if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
          throw Error('gradedHero bake FBO incomplete');
        }
        gl.viewport(0, 0, textureWidth, textureHeight);
        gl.useProgram(rawB.p);
        gl.uniform1i(gl.getUniformLocation(rawB.p, 'hero'), 0);
        gl.uniform4fv(gl.getUniformLocation(rawB.p, 'assetRect'), assetRect);
        gl.uniform1i(gl.getUniformLocation(rawB.p, 'useRightEye'), useRight);
        gl.uniform1f(gl.getUniformLocation(rawB.p, 'baseLodBias'), 0);
        gl.drawArrays(gl.TRIANGLES, 0, 3);

        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.activeTexture(gl.TEXTURE3);
        gl.bindTexture(gl.TEXTURE_2D, gradedHeroTex);
        gl.generateMipmap(gl.TEXTURE_2D);

        // 3) Bake 1:1 integer-texel-aligned fixed-peak opalescent eye sub-patch pulsedEyeTex (TEXTURE4) & build mipchain!
        computeEyePatch(useRight);
        gl.activeTexture(gl.TEXTURE4);
        gl.bindTexture(gl.TEXTURE_2D, pulsedEyeTex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, eyePatchW, eyePatchH, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
        gl.bindTexture(gl.TEXTURE_2D, null);
        gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
        gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, pulsedEyeTex, 0);
        if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
          throw Error('pulsedEye bake FBO incomplete');
        }
        gl.viewport(0, 0, eyePatchW, eyePatchH);
        gl.useProgram(rawI.p);
        gl.uniform1i(gl.getUniformLocation(rawI.p, 'hero'), 0);
        gl.uniform1i(gl.getUniformLocation(rawI.p, 'gradedHero'), 3);
        gl.uniform4fv(gl.getUniformLocation(rawI.p, 'assetRect'), assetRect);
        gl.uniform4fv(gl.getUniformLocation(rawI.p, 'eyePatchRect'), eyePatchRect);
        gl.uniform1i(gl.getUniformLocation(rawI.p, 'useRightEye'), useRight);
        gl.uniform1f(gl.getUniformLocation(rawI.p, 'baseLodBias'), 0);
        gl.drawArrays(gl.TRIANGLES, 0, 3);

        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.activeTexture(gl.TEXTURE4);
        gl.bindTexture(gl.TEXTURE_2D, pulsedEyeTex);
        gl.generateMipmap(gl.TEXTURE_2D);

        const bakeErr = gl.getError();
        if (bakeErr !== gl.NO_ERROR) throw Error('GL bake error ' + bakeErr);
        bakedUseRight = useRight;
      } finally {
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        if (fbo) gl.deleteFramebuffer(fbo);
        gl.activeTexture(gl.TEXTURE4);
        gl.bindTexture(gl.TEXTURE_2D, pulsedEyeTex);
        gl.activeTexture(gl.TEXTURE3);
        gl.bindTexture(gl.TEXTURE_2D, gradedHeroTex);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, heroTex);
        if (blendWasOn) gl.enable(gl.BLEND);
        if (canvas.width > 0 && canvas.height > 0) {
          gl.viewport(0, 0, canvas.width, canvas.height);
        }
        gl.useProgram(null);
        releaseTransientProgram(rawB);
        releaseTransientProgram(rawI);
        if (rawC) releaseTransientProgram(rawC);
      }
    }

    function fitEmitters() {
      // Stable boxes anchored to the iris / visible crop. Browser chrome resizing within
      // one bucket only moves the camera, avoiding unnecessary emitter resets.
      const subAsset = assetRect[2] < 1;
      const width = baseCrop[2] * 3840;
      let next = 0;
      if (subAsset) {
        next = width <= 1152 && span !== 1440 && span !== 1760 ? 1152
          : (width <= 1440 && span !== 1760 ? 1440 : 1760);
      } else if (isMobile) {
        next = width <= 1600 && span !== 2560 && span !== 3840 ? 1600
          : width <= 2560 && span !== 3840 ? 2560 : 3840;
      }
      const centreX = subAsset
        ? (assetRect[0] + assetRect[2] * anchor) * 3840 + (.5 - anchor) * next
        : (baseCrop[0] + baseCrop[2] * .5) * 3840;
      if (span === next) {
        if (isMobile && !subAsset && next < 3840) {
          gl.useProgram(beads.p);
          gl.uniform2f(beads.u.spawnX, centreX, next + 88 * dropSize);
          gl.useProgram(streaks.p);
          gl.uniform2f(streaks.u.spawnX, centreX, next + 20 * streakWidth);
        }
        return;
      }
      span = next;
      const bounded = subAsset || (isMobile && next < 3840);
      // Only sprite radii need to extend past the box. Optical bleed is
      // already present in the texture, not part of the emission area.
      const dropWidth = bounded ? span + 88 * dropSize : dropSpan;
      const trailWidth = bounded ? span + 20 * streakWidth : trailSpan;
      const dropDensity = isMobile ? .46 : 1;
      const trailDensity = isMobile ? .52 : 1;
      const drops = Math.max(1, Math.ceil(fullDrops * (dropWidth / dropSpan) * dropDensity));
      trails = Math.max(1, Math.ceil(fullTrails * (trailWidth / trailSpan) * trailDensity));
      emitter = makeEmitter(drops, 400 * (dropWidth / dropSpan) * dropDensity);
      // Pre-roll 60s once during init so all droplets start near steady-state age/lifespan distribution on Frame 0
      emitter.emit(DROP_PREROLL);
      emitterDirty = true;
      elapsed = 0;
      eyeFreezeRate = eyeLag = 0;
      lastBeadTime = lastStreakTime = lastStreakEpoch = lastEyeLag = lastDualTrail = -1;
      gl.useProgram(beads.p);
      gl.uniform2f(beads.u.spawnX, bounded ? centreX : 1897.10767, dropWidth);
      gl.useProgram(streaks.p);
      gl.uniform2f(streaks.u.spawnX, bounded ? centreX : 1933.1748, trailWidth);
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
      const useRight = computeUseRight();
      const rebaked = Boolean(gradedHeroTex && useRight !== bakedUseRight);
      if (rebaked) {
        bakeGradedAndIris(useRight);
      }
      for (const { p, u } of [bg, beads, streaks]) {
        gl.useProgram(p);
        if (viewDirty) {
          if (u.crop) gl.uniform4fv(u.crop, viewCrop);
          gl.uniform1f(u.lod, viewLod);
          if (u.useRightEye) gl.uniform1i(u.useRightEye, useRight);
        }
        if (rebaked && u.eyePatchRect) {
          gl.uniform4fv(u.eyePatchRect, eyePatchRect);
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
      if (!sameCrop) scheduleBackdropBake();
      if (shadersReady && !mapsReady) safePaintBase(true);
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
      const amp = .90 + Math.random() * .14;
      return {
        start: startAt,
        isDouble,
        beatDur,
        echoGap,
        amp,
        duration: isDouble ? (echoGap + beatDur) : beatDur,
      };
    }

    function bellShape(u) {
      if (u <= 0 || u >= 1) return 0;
      return 13.4 * Math.pow(u, 1.5) * Math.pow(1 - u, 2.4);
    }

    function evalIrisPulse() {
      if (!irisActive || focus <= .005) return 0;
      const t = irisClock;
      if (!activeBurst && t >= nextBurstAt) {
        if (camMotion) nextBurstAt = Math.max(nextBurstAt, t + .24);
        else activeBurst = spawnIrisBurst(t);
      }
      if (!activeBurst) return 0;
      const dt = t - activeBurst.start;
      if (dt > activeBurst.duration) {
        nextBurstAt = t + nextIrisGap();
        activeBurst = null;
        return 0;
      }
      let env = bellShape(dt / activeBurst.beatDur);
      if (activeBurst.isDouble) {
        const b2 = .88 * bellShape((dt - activeBurst.echoGap) / activeBurst.beatDur);
        const mid = .3846 * activeBurst.beatDur + .5 * activeBurst.echoGap;
        const sig = .26 * activeBurst.echoGap;
        const notch = 1 - .68 * Math.exp(-((dt - mid) * (dt - mid)) / (sig * sig));
        env = Math.max(env, b2) * notch;
      }
      return Math.min(1, activeBurst.amp * env);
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
      if (shadersReady && !mapsReady && (viewDirty || focusDirty)) safePaintBase();
    }

    function setFocus(next) {
      if (stopped) return;
      applyFocusValue(next);
      if (shadersReady && !mapsReady && focusDirty) safePaintBase();
    }

    function safePaintBase(needResize = false) {
      try {
        if (needResize) resize();
        paintBase();
      } catch (err) {
        console.warn('[rain-base]', err);
        lost();
      }
    }

    function paintBase(pulse = evalIrisPulse(), pulseChanged = true) {
      syncView();
      gl.disable(gl.BLEND);
      gl.useProgram(bg.p);
      if (pulseChanged && bg.u.irisPulse) {
        gl.uniform1f(bg.u.irisPulse, pulse);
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
      const pulseChanged = pulse !== lastPulse;
      lastPulse = pulse;
      const dual = eyeLag > 1e-4 ? 1 : 0;
      const dualChanged = dual !== lastDualTrail;
      const lagChanged = dualChanged || Math.abs(eyeLag - lastEyeLag) >= 1e-5;
      if (lagChanged) lastEyeLag = eyeLag;
      paintBase(pulse, pulseChanged);
      gl.enable(gl.BLEND);
      gl.useProgram(beads.p);
      if (pulseChanged && beads.u.irisPulse) gl.uniform1f(beads.u.irisPulse, pulse);
      if (lagChanged && beads.u.eyeLag) gl.uniform1f(beads.u.eyeLag, eyeLag);
      const beadTime = t % 64;
      if (beadTime !== lastBeadTime) {
        lastBeadTime = beadTime;
        gl.uniform1f(beads.u.time, beadTime);
      }
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, emitter.count);
      gl.useProgram(streaks.p);
      if (pulseChanged && streaks.u.irisPulse) gl.uniform1f(streaks.u.irisPulse, pulse);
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
      // Throttle BEFORE running opts.beforeFrame(now) so mobile DOM camera & WebGL step 1:1 in lockstep
      // and phase-accumulated waitUntil locks 60.0fps smoothly across 60/72/75/90/120/132/144/165Hz panels!
      const preBypass = isMobile ? dirty : (dirty || viewDirty || focusDirty || fadeIn || Boolean(activeBurst));
      if (frameInterval > 0 && !preBypass && waitUntil > 0 && now + .5 < waitUntil) {
        raf = requestAnimationFrame(frame);
        return;
      }
      try {
        opts.beforeFrame?.(now);
      } catch (err) {
        console.warn('[rain-beforeFrame]', err);
      }
      if (stopped || document.hidden) return;
      const scrollBypass = dirty || viewDirty || focusDirty || fadeIn;
      if (isMobile && mobileScrollActive && !scrollBypass) {
        // Hold last presented WebGL swapchain frame at 0 GPU draw cost during active mobile scroll.
        mobileScrollSkippedFrames++;
        last = null;
        waitUntil = 0;
        raf = requestAnimationFrame(frame);
        return;
      }
      const bypassCap = isMobile ? dirty : (dirty || viewDirty || focusDirty || fadeIn || Boolean(activeBurst));
      if (frameInterval > 0) {
        waitUntil = (bypassCap || !waitUntil || now - waitUntil >= frameInterval)
          ? now + frameInterval
          : waitUntil + frameInterval;
      }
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
      for (const releaseHost of hostCleanup) {
        try { releaseHost(); } catch {}
      }
      hostCleanup.length = 0;
      if (!gl.isContextLost()) {
        gl.bindVertexArray(null);
        gl.useProgram(null);
        for (const release of cleanup) release();
      }
      cleanup.length = 0;
    }

    try {
      const vao = gl.createVertexArray();
      cleanup.push(() => gl.deleteVertexArray(vao));
      gl.bindVertexArray(vao);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
      gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.BROWSER_DEFAULT_WEBGL);
      if (needFboDownscale) {
        // Upload bounded source to transient rawHeroTex, then downsample first inside bakeGradedAndIris & delete immediately!
        rawHeroTex = gl.createTexture();
        cleanup.push(releaseRawHero);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, rawHeroTex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, gl.RGBA, gl.UNSIGNED_BYTE, uploadSource);
        gl.generateMipmap(gl.TEXTURE_2D);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
        heroTex = texture(0, null, gl.RGBA8, textureWidth, textureHeight, true);
      } else {
        heroTex = texture(0, uploadSource, gl.RGBA8, textureWidth, textureHeight, true);
        gl.pixelStorei(gl.UNPACK_COLORSPACE_CONVERSION_WEBGL, gl.NONE);
      }
      if (prescaledCanvas) {
        prescaledCanvas.width = prescaledCanvas.height = 0;
        prescaledCanvas = null;
      }
      uploadSource = null;
      gradedHeroTex = texture(3, null, gl.RGBA8, textureWidth, textureHeight, true);
      computeEyePatch(computeUseRight());
      pulsedEyeTex = texture(4, null, gl.RGBA8, eyePatchW, eyePatchH, true);
      const allocErr = gl.getError();
      if (allocErr !== gl.NO_ERROR) throw Error('GL texture alloc error ' + allocErr);
      const version = '#version 300 es\n' + (isMobile ? '#define MOBILE_GPU\n' : '');
      const trail = version + '#define TRAIL\n';
      // Kick off all HLSL compiles (including one-shot bakes) in parallel on ANGLE worker threads
      const rawBake = compileTransientProgram(bakeVS, bakeFS);
      const rawIrisBake = compileTransientProgram(bakeVS, pulsedEyeBakeFS);
      const rawCopy = needFboDownscale ? compileTransientProgram(bakeVS, copyFS) : null;
      cleanup.push(() => {
        releaseTransientProgram(rawBake);
        releaseTransientProgram(rawIrisBake);
        if (rawCopy) releaseTransientProgram(rawCopy);
      });
      const rawBg = compileProgram(backgroundVS, version + backgroundFS);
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
      hostCleanup.push(() => activeBatch.controller.abort());
      const mapsPromise = activeBatch.promise;
      const nextTick = () => new Promise(resolve =>
        document.hidden ? setTimeout(resolve, 16) : requestAnimationFrame(resolve));

      const baseReady = (async () => {
        if (parallelCompile) {
          const progs = [rawBake.p, rawIrisBake.p, ...(rawCopy ? [rawCopy.p] : []), rawBg.p, rawBeads.p, rawStreaks.p];
          while (!stopped) {
            if (progs.every(p => gl.getProgramParameter(p, parallelCompile.COMPLETION_STATUS_KHR))) break;
            await nextTick();
          }
        }
        if (stopped || gl.isContextLost()) return false;
        bakeGradedAndIris(computeUseRight(), rawBake, rawIrisBake, rawCopy);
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
        const baseErr = gl.getError();
        if (baseErr !== gl.NO_ERROR) throw Error('GL baseReady error ' + baseErr);
        scheduleBackdropBake();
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
            while (gl.getError() !== gl.NO_ERROR) {}
            texture(1, results[0].value, gl.RG8);
            texture(2, results[1].value, gl.R8);
            const mapErr = gl.getError();
            if (mapErr !== gl.NO_ERROR) throw Error('Rain atlas upload GL error: ' + mapErr);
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
            while (gl.getError() !== gl.NO_ERROR) {}
            drawRainFrame(0, performance.now());
            const frame0Err = gl.getError();
            if (frame0Err !== gl.NO_ERROR) throw Error('Rain frame0 GL error: ' + frame0Err);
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
        setScrollActive: setRainScrollActive,
        flushFrame: () => {
          try {
            if (mapsReady && !stopped) drawRainFrame(0, performance.now());
          } catch (err) {
            console.warn('[rain-flush]', err);
            lost();
          }
        },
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

