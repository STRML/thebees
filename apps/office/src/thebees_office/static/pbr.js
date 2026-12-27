// Procedural PBR textures, studio PMREM environment map, sign atlas, and instanced batching.

import * as THREE from "./vendor/three.module.min.js";
import { drawSign } from "./monitors.js";

function makeCanvasTexture(canvas, { srgb = false, wrapS = THREE.RepeatWrapping, wrapT = THREE.RepeatWrapping, repeat = null, anisotropy = 1 } = {}) {
  const tex = new THREE.CanvasTexture(canvas);
  if (srgb) tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = wrapS;
  tex.wrapT = wrapT;
  if (repeat) tex.repeat.set(repeat[0], repeat[1]);
  if (anisotropy > 1) tex.anisotropy = anisotropy;
  return tex;
}

/**
 * Convert a procedural grayscale height canvas into a true tangent-space RGB normal map via 3x3 Sobel.
 */
function heightCanvasToNormalCanvas(heightCanvas, strength = 2.0) {
  const w = heightCanvas.width;
  const h = heightCanvas.height;
  const src = heightCanvas.getContext("2d").getImageData(0, 0, w, h).data;
  const outCanvas = document.createElement("canvas");
  outCanvas.width = w;
  outCanvas.height = h;
  const outCtx = outCanvas.getContext("2d");
  const outImg = outCtx.createImageData(w, h);
  const dst = outImg.data;

  const sample = (x, y) => {
    const wx = ((x % w) + w) % w;
    const wy = ((y % h) + h) % h;
    return src[(wy * w + wx) * 4] / 255;
  };

  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const tl = sample(x - 1, y - 1);
      const t = sample(x, y - 1);
      const tr = sample(x + 1, y - 1);
      const l = sample(x - 1, y);
      const r = sample(x + 1, y);
      const bl = sample(x - 1, y + 1);
      const b = sample(x, y + 1);
      const br = sample(x + 1, y + 1);

      const dx = (tr + 2 * r + br - (tl + 2 * l + bl)) * strength;
      const dy = (bl + 2 * b + br - (tl + 2 * t + tr)) * strength;
      const dz = 1.0;
      const invLen = 1 / Math.hypot(dx, dy, dz);

      const idx = (y * w + x) * 4;
      dst[idx] = Math.round((-dx * invLen * 0.5 + 0.5) * 255);
      dst[idx + 1] = Math.round((-dy * invLen * 0.5 + 0.5) * 255);
      dst[idx + 2] = Math.round((dz * invLen * 0.5 + 0.5) * 255);
      dst[idx + 3] = 255;
    }
  }
  outCtx.putImageData(outImg, 0, 0);
  return outCanvas;
}

/**
 * Deterministic PRNG (Mulberry32) so procedural wood/carpet/fabric maps never shimmer across reloads.
 */
function mulberry32(seed) {
  let a = seed >>> 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/**
 * Build a studio-grade Severance office HDRI-style environment map using PMREMGenerator.
 * Gives every aluminum mullion, glass partition, monitor glass, chrome espresso bar,
 * and stainless elevator door rich physical overhead troffer reflections with zero extra lights.
 */
export function createOfficeEnvironment(renderer) {
  const pmrem = new THREE.PMREMGenerator(renderer);
  pmrem.compileEquirectangularShader();

  const envScene = new THREE.Scene();
  envScene.background = new THREE.Color("#1a2436");

  // Darker architectural shell so overhead HDR light strips drive real specular contrast
  const shell = new THREE.Mesh(
    new THREE.BoxGeometry(24, 9, 24),
    new THREE.MeshBasicMaterial({ color: "#4f6280", side: THREE.BackSide }),
  );
  envScene.add(shell);

  // Deep architectural cobalt carpet bounce
  const floorBounce = new THREE.Mesh(
    new THREE.PlaneGeometry(24, 24),
    new THREE.MeshBasicMaterial({ color: "#1a2a54" }),
  );
  floorBounce.rotation.x = -Math.PI / 2;
  floorBounce.position.y = -4.4;
  envScene.add(floorBounce);

  // High-dynamic-range overhead ceiling troffer light strips for crisp glass & metal reflections
  const stripGeo = new THREE.PlaneGeometry(3.2, 1.4);
  const stripMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(5.2, 5.5, 6.1) });
  const warmMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(4.2, 3.2, 2.2) });
  for (let x = -7; x <= 7; x += 4.6) {
    for (let z = -7; z <= 7; z += 4.6) {
      const m = new THREE.Mesh(stripGeo, (Math.abs(x) > 5 && z > 2) ? warmMat : stripMat);
      m.rotation.x = Math.PI / 2;
      m.position.set(x, 4.3, z);
      envScene.add(m);
    }
  }

  // Cool architectural skylight band + warm oak/tungsten bounce band
  const winBand = new THREE.Mesh(
    new THREE.PlaneGeometry(18, 2.4),
    new THREE.MeshBasicMaterial({ color: new THREE.Color(2.4, 2.8, 3.3) }),
  );
  winBand.position.set(0, 1.2, -11.8);
  envScene.add(winBand);

  const warmBounce = new THREE.Mesh(
    new THREE.PlaneGeometry(20, 1.8),
    new THREE.MeshBasicMaterial({ color: new THREE.Color(1.45, 1.05, 0.70) }),
  );
  warmBounce.rotation.y = Math.PI;
  warmBounce.position.set(0, -1.8, 11.8);
  envScene.add(warmBounce);

  const rt = pmrem.fromScene(envScene, 0.04);
  envScene.traverse((o) => {
    if (o.geometry) o.geometry.dispose();
    if (o.material) o.material.dispose();
  });
  pmrem.dispose();
  return rt;
}

/**
 * Refined Lumon / Severance modular loop-pile carpet tile maps (albedo + bump + roughness).
 * Tiled in world meters via world-scaled repeats (no UV stretching!).
 */
function buildCarpetMaps(maxAniso) {
  const S = 512;
  const colC = document.createElement("canvas");
  colC.width = colC.height = S;
  const colCtx = colC.getContext("2d");

  const bumpC = document.createElement("canvas");
  bumpC.width = bumpC.height = S;
  const bumpCtx = bumpC.getContext("2d");

  const roughC = document.createElement("canvas");
  roughC.width = roughC.height = S;
  const roughCtx = roughC.getContext("2d");

  // 2x2 quarter-turn architectural carpet tiles (deep refined slate-cobalt, not oversaturated neon)
  const tile = S / 2;
  const rand = mulberry32(1013);
  for (let ty = 0; ty < 2; ty++) {
    for (let tx = 0; tx < 2; tx++) {
      const ox = tx * tile;
      const oy = ty * tile;
      const alt = (tx + ty) % 2 === 1;
      colCtx.fillStyle = alt ? "#2d4592" : "#344ea0";
      colCtx.fillRect(ox, oy, tile, tile);

      roughCtx.fillStyle = alt ? "#eaeaea" : "#dedede";
      roughCtx.fillRect(ox, oy, tile, tile);

      bumpCtx.fillStyle = "#808080";
      bumpCtx.fillRect(ox, oy, tile, tile);

      // Fine directional ribbed loop-pile weave (alternating H/V per tile like real commercial carpet!)
      for (let i = 0; i < tile; i += 2) {
        const tone = (i % 4 === 0) ? 1 : -1;
        colCtx.fillStyle = tone > 0 ? "rgba(180,206,255,0.038)" : "rgba(14,24,62,0.055)";
        bumpCtx.fillStyle = tone > 0 ? "rgba(255,255,255,0.18)" : "rgba(0,0,0,0.18)";
        if (alt) {
          colCtx.fillRect(ox, oy + i, tile, 1);
          bumpCtx.fillRect(ox, oy + i, tile, 1);
        } else {
          colCtx.fillRect(ox + i, oy, 1, tile);
          bumpCtx.fillRect(ox + i, oy, 1, tile);
        }
      }

      // Micro-tuft grain
      for (let k = 0; k < 2600; k++) {
        const px = ox + Math.floor(rand() * tile);
        const py = oy + Math.floor(rand() * tile);
        const bright = rand() > 0.5;
        colCtx.fillStyle = bright ? "rgba(210,226,255,0.04)" : "rgba(12,20,56,0.055)";
        colCtx.fillRect(px, py, 2, 2);
        bumpCtx.fillStyle = bright ? "rgba(235,235,235,0.16)" : "rgba(35,35,35,0.16)";
        bumpCtx.fillRect(px, py, 2, 2);
      }

      // Subtle bevel tile seam
      colCtx.strokeStyle = "rgba(15, 24, 58, 0.22)";
      colCtx.lineWidth = 2;
      colCtx.strokeRect(ox + 1, oy + 1, tile - 2, tile - 2);
      bumpCtx.strokeStyle = "#303030";
      bumpCtx.lineWidth = 2;
      bumpCtx.strokeRect(ox + 1, oy + 1, tile - 2, tile - 2);
      roughCtx.strokeStyle = "#ffffff";
      roughCtx.lineWidth = 2;
      roughCtx.strokeRect(ox + 1, oy + 1, tile - 2, tile - 2);
    }
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.8);
  return {
    map: makeCanvasTexture(colC, { srgb: true, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { anisotropy: maxAniso }),
    roughnessMap: makeCanvasTexture(roughC, { anisotropy: maxAniso }),
  };
}

/**
 * Architectural modular drywall panels with subtle plaster micro-grain, recessed shadow reveals,
 * and integrated anodized kick-baseboard + crown shadow line.
 */
function buildWallMaps(maxAniso) {
  const S = 512;
  const colC = document.createElement("canvas");
  colC.width = colC.height = S;
  const colCtx = colC.getContext("2d");

  const bumpC = document.createElement("canvas");
  bumpC.width = bumpC.height = S;
  const bumpCtx = bumpC.getContext("2d");

  // Warm-cool architectural off-white with subtle top/bottom vertical AO gradient
  const grad = colCtx.createLinearGradient(0, 0, 0, S);
  grad.addColorStop(0.0, "#dce3ee");
  grad.addColorStop(0.06, "#edf2f8");
  grad.addColorStop(0.84, "#e8eef6");
  grad.addColorStop(0.94, "#d3dce8");
  grad.addColorStop(1.0, "#b8c3d4");
  colCtx.fillStyle = grad;
  colCtx.fillRect(0, 0, S, S);

  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(2027);
  for (let i = 0; i < 6500; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    const hi = rand() > 0.5;
    colCtx.fillStyle = hi ? "rgba(255,255,255,0.03)" : "rgba(40,56,82,0.025)";
    colCtx.fillRect(x, y, 2, 2);
    bumpCtx.fillStyle = hi ? "rgba(170,170,170,0.18)" : "rgba(95,95,95,0.18)";
    bumpCtx.fillRect(x, y, 2, 2);
  }

  // Crisp recessed vertical architectural reveal joints
  for (const x of [0, 256]) {
    colCtx.fillStyle = "#b8c4d6";
    colCtx.fillRect(x, 0, 3, S);
    colCtx.fillStyle = "rgba(255,255,255,0.65)";
    colCtx.fillRect(x + 3, 0, 2, S);
    bumpCtx.fillStyle = "#222222";
    bumpCtx.fillRect(x, 0, 3, S);
    bumpCtx.fillStyle = "#b4b4b4";
    bumpCtx.fillRect(x + 3, 0, 2, S);
  }

  // Top cove shadow reveal + bottom anodized dark-slate baseboard
  colCtx.fillStyle = "#a9b6c9";
  colCtx.fillRect(0, 0, S, 8);
  colCtx.fillStyle = "#334155";
  colCtx.fillRect(0, S - 26, S, 26);
  colCtx.fillStyle = "#1e293b";
  colCtx.fillRect(0, S - 28, S, 3);
  bumpCtx.fillStyle = "#d0d0d0";
  bumpCtx.fillRect(0, S - 26, S, 26);

  const normC = heightCanvasToNormalCanvas(bumpC, 1.6);
  return {
    map: makeCanvasTexture(colC, { srgb: true, wrapT: THREE.ClampToEdgeWrapping, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { wrapT: THREE.ClampToEdgeWrapping, anisotropy: maxAniso }),
  };
}

/**
 * Suspended acoustic drop-ceiling T-grid texture (classic Severance MDR architectural grid).
 */
function buildCeilingMaps(maxAniso) {
  const S = 512;
  const colC = document.createElement("canvas");
  colC.width = colC.height = S;
  const colCtx = colC.getContext("2d");

  const bumpC = document.createElement("canvas");
  bumpC.width = bumpC.height = S;
  const bumpCtx = bumpC.getContext("2d");

  colCtx.fillStyle = "#e6ecf5";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#888888";
  bumpCtx.fillRect(0, 0, S, S);

  // Fine acoustic pinhole micro-stipple
  const rand = mulberry32(3037);
  for (let i = 0; i < 4800; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    colCtx.fillStyle = "rgba(80, 96, 122, 0.065)";
    colCtx.fillRect(x, y, 2, 2);
    bumpCtx.fillStyle = "#484848";
    bumpCtx.fillRect(x, y, 2, 2);
  }

  // 2x4 acoustic tile T-bar aluminum grid lines
  const drawBar = (x, y, w, h) => {
    colCtx.fillStyle = "#bcc7d8";
    colCtx.fillRect(x, y, w, h);
    colCtx.fillStyle = "#f8fbff";
    colCtx.fillRect(x + 1, y + 1, Math.max(1, w - 2), Math.max(1, h - 2));
    bumpCtx.fillStyle = "#dadada";
    bumpCtx.fillRect(x, y, w, h);
  };
  drawBar(0, 0, S, 6);
  drawBar(0, 256, S, 6);
  for (const x of [0, 128, 256, 384]) {
    drawBar(x, 0, 5, S);
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.4);
  return {
    map: makeCanvasTexture(colC, { srgb: true, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { anisotropy: maxAniso }),
  };
}

function buildOakMaps(maxAniso) {
  const S = 512;
  const colC = document.createElement("canvas");
  colC.width = colC.height = S;
  const colCtx = colC.getContext("2d");

  const bumpC = document.createElement("canvas");
  bumpC.width = bumpC.height = S;
  const bumpCtx = bumpC.getContext("2d");

  colCtx.fillStyle = "#c89f72";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(4049);
  // Subtle plank bands + flowing organic grain streaks
  for (let p = 0; p < 4; p++) {
    const py = p * 128;
    const shift = (p % 2 === 0) ? 4 : -5;
    colCtx.fillStyle = `rgb(${200 + shift}, ${159 + shift}, ${114 + shift})`;
    colCtx.fillRect(0, py, S, 128);
    colCtx.fillStyle = "rgba(92, 60, 32, 0.14)";
    colCtx.fillRect(0, py, S, 1);
  }
  for (let i = 0; i < 420; i++) {
    const y = rand() * S;
    const h = 1 + rand() * 3.5;
    const dark = rand() > 0.35;
    colCtx.fillStyle = dark ? `rgba(110, 70, 36, ${0.04 + rand() * 0.08})` : `rgba(246, 224, 190, ${0.04 + rand() * 0.07})`;
    colCtx.beginPath();
    colCtx.moveTo(0, y);
    const wave = (rand() - 0.5) * 10;
    colCtx.bezierCurveTo(S * 0.33, y + wave, S * 0.66, y - wave, S, y + (rand() - 0.5) * 4);
    colCtx.lineWidth = h;
    colCtx.strokeStyle = colCtx.fillStyle;
    colCtx.stroke();

    bumpCtx.beginPath();
    bumpCtx.moveTo(0, y);
    bumpCtx.bezierCurveTo(S * 0.33, y + wave, S * 0.66, y - wave, S, y);
    bumpCtx.lineWidth = 1;
    bumpCtx.strokeStyle = dark ? "rgba(65,65,65,0.25)" : "rgba(185,185,185,0.22)";
    bumpCtx.stroke();
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.3);
  return {
    map: makeCanvasTexture(colC, { srgb: true, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { anisotropy: maxAniso }),
  };
}

function buildFeltMaps(maxAniso) {
  const S = 256;
  const colC = document.createElement("canvas");
  colC.width = colC.height = S;
  const colCtx = colC.getContext("2d");

  const bumpC = document.createElement("canvas");
  bumpC.width = bumpC.height = S;
  const bumpCtx = bumpC.getContext("2d");

  colCtx.fillStyle = "#3b475a";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(5051);
  for (let y = 0; y < S; y += 2) {
    colCtx.fillStyle = (y % 4 === 0) ? "rgba(255,255,255,0.028)" : "rgba(10,16,28,0.045)";
    colCtx.fillRect(0, y, S, 1);
    bumpCtx.fillStyle = (y % 4 === 0) ? "rgba(210,210,210,0.2)" : "rgba(50,50,50,0.2)";
    bumpCtx.fillRect(0, y, S, 1);
  }
  for (let i = 0; i < 3200; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    const hi = rand() > 0.5;
    colCtx.fillStyle = hi ? "rgba(180,198,224,0.05)" : "rgba(15,23,42,0.06)";
    colCtx.fillRect(x, y, 2, 1);
    bumpCtx.fillStyle = hi ? "rgba(200,200,200,0.22)" : "rgba(55,55,55,0.22)";
    bumpCtx.fillRect(x, y, 2, 1);
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.5);
  return {
    map: makeCanvasTexture(colC, { srgb: true, repeat: [3, 2], anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { repeat: [3, 2], anisotropy: maxAniso }),
  };
}

/**
 * Architectural glass with subtle frosted horizontal privacy band + top/bottom edge gasket tint.
 * Uses pure alpha + PMREM environment reflection (ZERO transmission render-pass overhead!).
 */
function buildGlassAlphaMap() {
  const W = 128;
  const H = 256;
  const c = document.createElement("canvas");
  c.width = W;
  c.height = H;
  const ctx = c.getContext("2d");

  // Clear low-opacity glass body
  ctx.fillStyle = "rgb(42,42,42)";
  ctx.fillRect(0, 0, W, H);

  // Subtle etched frosted architectural privacy band across mid-height (classic Severance studio glass)
  const bandGrad = ctx.createLinearGradient(0, H * 0.44, 0, H * 0.58);
  bandGrad.addColorStop(0, "rgb(42,42,42)");
  bandGrad.addColorStop(0.18, "rgb(112,112,112)");
  bandGrad.addColorStop(0.82, "rgb(112,112,112)");
  bandGrad.addColorStop(1, "rgb(42,42,42)");
  ctx.fillStyle = bandGrad;
  ctx.fillRect(0, H * 0.44, W, H * 0.14);

  // Fine horizontal pinstripes bordering the frosted band
  ctx.fillStyle = "rgb(150,150,150)";
  ctx.fillRect(0, Math.round(H * 0.42), W, 2);
  ctx.fillRect(0, Math.round(H * 0.60), W, 2);

  // Subtle edge Fresnel/gasket darkening at top and bottom frames
  ctx.fillStyle = "rgb(95,95,95)";
  ctx.fillRect(0, 0, W, 6);
  ctx.fillRect(0, H - 6, W, 6);

  return makeCanvasTexture(c, { wrapT: THREE.ClampToEdgeWrapping });
}

function createContactShadowTexture() {
  const S = 128;
  const c = document.createElement("canvas");
  c.width = c.height = S;
  const ctx = c.getContext("2d");
  const g = ctx.createRadialGradient(S / 2, S / 2, S * 0.04, S / 2, S / 2, S * 0.49);
  g.addColorStop(0.0, "rgba(6, 10, 22, 0.64)");
  g.addColorStop(0.48, "rgba(6, 10, 22, 0.36)");
  g.addColorStop(0.78, "rgba(6, 10, 22, 0.11)");
  g.addColorStop(1.0, "rgba(6, 10, 22, 0.0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, S, S);
  const tex = new THREE.CanvasTexture(c);
  tex.generateMipmaps = false;
  tex.minFilter = THREE.LinearFilter;
  return tex;
}

function createCreviceAOTexture() {
  // Linear cosine-falloff strip: dark along v=0 (wall/baseboard seam), smooth fade to transparent at v=1
  const W = 16;
  const H = 64;
  const c = document.createElement("canvas");
  c.width = W;
  c.height = H;
  const ctx = c.getContext("2d");
  const g = ctx.createLinearGradient(0, 0, 0, H);
  g.addColorStop(0.0, "rgba(5, 9, 20, 0.48)");
  g.addColorStop(0.32, "rgba(5, 9, 20, 0.22)");
  g.addColorStop(0.72, "rgba(5, 9, 20, 0.06)");
  g.addColorStop(1.0, "rgba(5, 9, 20, 0.0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, W, H);
  const tex = new THREE.CanvasTexture(c);
  tex.generateMipmaps = false;
  tex.minFilter = THREE.LinearFilter;
  return tex;
}

function createLightShaftTexture() {
  // Whisper-soft volumetric light cone tapering downward and outward from recessed troffers
  const W = 128;
  const H = 128;
  const c = document.createElement("canvas");
  c.width = W;
  c.height = H;
  const ctx = c.getContext("2d");
  const img = ctx.createImageData(W, H);
  const d = img.data;
  for (let y = 0; y < H; y++) {
    const v = y / (H - 1); // 0 top (ceiling), 1 bottom (floor)
    const vFade = Math.pow(1 - v, 1.85) * Math.sin(Math.min(1, v * 5) * Math.PI * 0.5);
    for (let x = 0; x < W; x++) {
      const u = (x / (W - 1)) * 2 - 1; // -1..1
      const spread = 0.48 + v * 0.48;
      const hFade = Math.max(0, 1 - (u * u) / (spread * spread));
      const a = Math.round(vFade * hFade * hFade * 255);
      const i = (y * W + x) * 4;
      d[i] = 255;
      d[i + 1] = 255;
      d[i + 2] = 255;
      d[i + 3] = a;
    }
  }
  ctx.putImageData(img, 0, 0);
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.generateMipmaps = false;
  tex.minFilter = THREE.LinearFilter;
  return tex;
}

function createGlowTexture() {
  const S = 128;
  const c = document.createElement("canvas");
  c.width = c.height = S;
  const ctx = c.getContext("2d");
  const g = ctx.createRadialGradient(S / 2, S / 2, 0, S / 2, S / 2, S * 0.5);
  g.addColorStop(0.0, "rgba(255, 255, 255, 0.85)");
  g.addColorStop(0.28, "rgba(255, 255, 255, 0.36)");
  g.addColorStop(0.65, "rgba(255, 255, 255, 0.08)");
  g.addColorStop(1.0, "rgba(255, 255, 255, 0.0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, S, S);
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.generateMipmaps = false;
  tex.minFilter = THREE.LinearFilter;
  return tex;
}

/**
 * Create the full shared PBR material library for OfficeScene (created ONCE per session).
 */
export function createPBRMaterials(renderer) {
  const maxAniso = Math.min(16, renderer.capabilities.getMaxAnisotropy?.() || 8);
  const carpetMaps = buildCarpetMaps(maxAniso);
  const wallMaps = buildWallMaps(maxAniso);
  const ceilMaps = buildCeilingMaps(maxAniso);
  const oakMaps = buildOakMaps(maxAniso);
  const feltMaps = buildFeltMaps(maxAniso);
  const glassAlpha = buildGlassAlphaMap();
  const contactShadowTex = createContactShadowTexture();
  const creviceAOTex = createCreviceAOTexture();
  const lightShaftTex = createLightShaftTexture();
  const glowTex = createGlowTexture();

  const textures = [
    carpetMaps.map, carpetMaps.normalMap, carpetMaps.roughnessMap,
    wallMaps.map, wallMaps.normalMap,
    ceilMaps.map, ceilMaps.normalMap,
    oakMaps.map, oakMaps.normalMap,
    feltMaps.map, feltMaps.normalMap,
    glassAlpha, contactShadowTex, creviceAOTex, lightShaftTex, glowTex,
  ];

  const mats = {
    carpet: new THREE.MeshStandardMaterial({
      map: carpetMaps.map,
      normalMap: carpetMaps.normalMap,
      normalScale: new THREE.Vector2(0.55, 0.55),
      roughnessMap: carpetMaps.roughnessMap,
      roughness: 0.92,
      metalness: 0.02,
      envMapIntensity: 0.35,
    }),
    wall: new THREE.MeshStandardMaterial({
      map: wallMaps.map,
      normalMap: wallMaps.normalMap,
      normalScale: new THREE.Vector2(0.32, 0.32),
      roughness: 0.80,
      metalness: 0.02,
      envMapIntensity: 0.42,
    }),
    ceiling: new THREE.MeshStandardMaterial({
      map: ceilMaps.map,
      normalMap: ceilMaps.normalMap,
      normalScale: new THREE.Vector2(0.38, 0.38),
      roughness: 0.90,
      metalness: 0.03,
      emissive: new THREE.Color("#b8cae4"),
      emissiveIntensity: 0.06,
      envMapIntensity: 0.32,
    }),
    lightTile: new THREE.MeshStandardMaterial({
      color: "#ffffff",
      emissive: "#f4f9ff",
      emissiveIntensity: 1.95,
      roughness: 0.16,
      metalness: 0.04,
    }),
    ultraLightTile: new THREE.MeshStandardMaterial({
      color: "#fff3e6",
      emissive: "#fb923c",
      emissiveIntensity: 2.05,
      roughness: 0.16,
      metalness: 0.04,
    }),
    trofferFrame: new THREE.MeshStandardMaterial({
      color: "#cfd8e6",
      roughness: 0.24,
      metalness: 0.82,
      envMapIntensity: 1.5,
    }),
    mullion: new THREE.MeshStandardMaterial({
      color: "#171f2c",
      roughness: 0.26,
      metalness: 0.78,
      envMapIntensity: 1.65,
    }),
    // Reflective glass without `transmission` (avoids Three.js's extra full-scene transmission render pass)
    glass: new THREE.MeshPhysicalMaterial({
      color: "#d4ecff",
      transparent: true,
      alphaMap: glassAlpha,
      opacity: 1.0,
      roughness: 0.04,
      metalness: 0.12,
      reflectivity: 0.94,
      clearcoat: 1.0,
      clearcoatRoughness: 0.03,
      envMapIntensity: 2.4,
      depthWrite: false,
    }),
    divider: new THREE.MeshStandardMaterial({
      map: feltMaps.map,
      normalMap: feltMaps.normalMap,
      normalScale: new THREE.Vector2(0.45, 0.45),
      roughness: 0.92,
      metalness: 0.02,
      envMapIntensity: 0.32,
    }),
    dividerTrim: new THREE.MeshStandardMaterial({
      color: "#9aa9be",
      roughness: 0.22,
      metalness: 0.86,
      envMapIntensity: 1.65,
    }),
    deskTop: new THREE.MeshStandardMaterial({
      map: oakMaps.map,
      normalMap: oakMaps.normalMap,
      normalScale: new THREE.Vector2(0.32, 0.32),
      roughness: 0.42,
      metalness: 0.04,
      envMapIntensity: 0.95,
    }),
    deskMat: new THREE.MeshStandardMaterial({
      color: "#18212f",
      roughness: 0.84,
      metalness: 0.04,
      envMapIntensity: 0.45,
    }),
    blackMetal: new THREE.MeshStandardMaterial({
      color: "#141a24",
      roughness: 0.34,
      metalness: 0.62,
      envMapIntensity: 1.35,
    }),
    brushedSteel: new THREE.MeshStandardMaterial({
      color: "#a8b6c8",
      roughness: 0.24,
      metalness: 0.88,
      envMapIntensity: 1.65,
    }),
    cabinet: new THREE.MeshStandardMaterial({
      color: "#f1f5f9",
      roughness: 0.38,
      metalness: 0.08,
      envMapIntensity: 1.0,
    }),
    counter: new THREE.MeshStandardMaterial({
      color: "#e2e8f0",
      roughness: 0.22,
      metalness: 0.14,
      envMapIntensity: 1.25,
    }),
    keyboard: new THREE.MeshStandardMaterial({
      color: "#dce4ef",
      roughness: 0.42,
      metalness: 0.14,
      envMapIntensity: 0.9,
    }),
    ceramic: new THREE.MeshStandardMaterial({
      color: "#ffffff",
      roughness: 0.18,
      metalness: 0.05,
      envMapIntensity: 1.3,
    }),
    terracotta: new THREE.MeshStandardMaterial({
      color: "#be6843",
      roughness: 0.82,
      metalness: 0.02,
      envMapIntensity: 0.5,
    }),
    pcLed: new THREE.MeshBasicMaterial({ color: "#ffffff" }),
    stickyNote: new THREE.MeshStandardMaterial({
      color: "#ffffff",
      roughness: 0.82,
      metalness: 0.0,
      side: THREE.DoubleSide,
    }),
    contactShadow: new THREE.MeshBasicMaterial({
      map: contactShadowTex,
      transparent: true,
      depthWrite: false,
      polygonOffset: true,
      polygonOffsetFactor: -1,
    }),
    creviceAO: new THREE.MeshBasicMaterial({
      map: creviceAOTex,
      transparent: true,
      depthWrite: false,
      polygonOffset: true,
      polygonOffsetFactor: -1,
      side: THREE.DoubleSide,
    }),
    lightShaft: new THREE.MeshBasicMaterial({
      map: lightShaftTex,
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      opacity: 0.055,
      side: THREE.DoubleSide,
    }),
    lampPool: new THREE.MeshBasicMaterial({
      map: glowTex,
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      opacity: 0.34,
      polygonOffset: true,
      polygonOffsetFactor: -1,
    }),
    glowHalo: new THREE.MeshBasicMaterial({
      map: glowTex,
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      opacity: 0.30,
      side: THREE.DoubleSide,
    }),
    floorLightPool: new THREE.MeshBasicMaterial({
      map: glowTex,
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      opacity: 0.16,
      polygonOffset: true,
      polygonOffsetFactor: -1,
    }),
  };

  return { mats, textures, carpetMaps, ceilMaps, maxAniso };
}

export class SignAtlas {
  constructor(maxAniso = 8) {
    this.width = 2048;
    this.height = 1024;
    this.canvas = document.createElement("canvas");
    this.canvas.width = this.width;
    this.canvas.height = this.height;
    this.ctx = this.canvas.getContext("2d");
    this.ctx.fillStyle = "#0b1019";
    this.ctx.fillRect(0, 0, this.width, this.height);

    this.curX = 4;
    this.curY = 4;
    this.rowH = 0;
    this.pad = 4;
    this.slots = new Map();
    this.quads = [];
    this.maxAniso = maxAniso;
  }

  _alloc(w, h) {
    if (this.curX + w + this.pad > this.width) {
      this.curX = 4;
      this.curY += this.rowH + this.pad;
      this.rowH = 0;
    }
    if (this.curY + h + this.pad > this.height) {
      return null;
    }
    const rect = { x: this.curX, y: this.curY, w, h };
    this.curX += w + this.pad;
    if (h > this.rowH) this.rowH = h;
    return rect;
  }

  _drawSign(text, opts) {
    const {
      bg = "#162133",
      fg = "#f4f7fb",
      accent = null,
      subtext = "",
      width = 320,
      height = 72,
    } = opts;
    const key = `${text}|${bg}|${fg}|${accent || ""}|${subtext}|${width}x${height}`;
    if (this.slots.has(key)) return this.slots.get(key);

    const rect = this._alloc(width, height);
    if (!rect) return null;
    const { x, y, w, h } = rect;
    drawSign(this.ctx, x, y, w, h, text, { bg, fg, accent, subtext });

    const uv = {
      u0: x / this.width,
      u1: (x + w) / this.width,
      v0: 1 - (y + h) / this.height,
      v1: 1 - y / this.height,
    };
    this.slots.set(key, uv);
    return uv;
  }

  addSignQuad(text, opts, worldW, worldH, x, y, z, rotY) {
    const uv = this._drawSign(text, opts);
    if (!uv) return false;
    this.quads.push({ uv, worldW, worldH, x, y, z, rotY });
    return true;
  }

  buildMesh() {
    if (this.quads.length === 0) return null;
    const count = this.quads.length;
    const positions = new Float32Array(count * 6 * 3);
    const normals = new Float32Array(count * 6 * 3);
    const uvs = new Float32Array(count * 6 * 2);

    const corners = [
      [-0.5, -0.5], [0.5, -0.5], [0.5, 0.5],
      [-0.5, -0.5], [0.5, 0.5], [-0.5, 0.5],
    ];

    let pi = 0;
    let ui = 0;
    for (const q of this.quads) {
      const cos = Math.cos(q.rotY);
      const sin = Math.sin(q.rotY);
      const nx = sin;
      const nz = cos;
      const uvCoords = [
        [q.uv.u0, q.uv.v0], [q.uv.u1, q.uv.v0], [q.uv.u1, q.uv.v1],
        [q.uv.u0, q.uv.v0], [q.uv.u1, q.uv.v1], [q.uv.u0, q.uv.v1],
      ];
      for (let i = 0; i < 6; i++) {
        const lx = corners[i][0] * q.worldW;
        const ly = corners[i][1] * q.worldH;
        positions[pi] = q.x + lx * cos;
        positions[pi + 1] = q.y + ly;
        positions[pi + 2] = q.z - lx * sin;
        normals[pi] = nx;
        normals[pi + 1] = 0;
        normals[pi + 2] = nz;
        pi += 3;
        uvs[ui] = uvCoords[i][0];
        uvs[ui + 1] = uvCoords[i][1];
        ui += 2;
      }
    }

    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
    geo.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
    geo.setAttribute("uv", new THREE.BufferAttribute(uvs, 2));
    geo.computeBoundingSphere();

    const tex = new THREE.CanvasTexture(this.canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    tex.anisotropy = this.maxAniso;
    tex.needsUpdate = true;

    const mat = new THREE.MeshStandardMaterial({
      color: "#080c14",
      map: tex,
      emissiveMap: tex,
      emissive: new THREE.Color("#ffffff"),
      emissiveIntensity: 0.98,
      roughness: 0.44,
      metalness: 0.04,
      envMapIntensity: 0.22,
    });

    const mesh = new THREE.Mesh(geo, mat);
    mesh.frustumCulled = false;
    mesh.matrixAutoUpdate = false;
    mesh.updateMatrix();
    return mesh;
  }
}

/**
 * Merge an array of `{ geometry, matrix, color }` entries into ONE indexed/non-indexed BufferGeometry
 * with vertex colors (`color` attribute), cutting dozens of static meshes down to 1 single draw call.
 */
export function mergeColoredGeometries(entries) {
  let totalVerts = 0;
  const prepared = [];
  const tmpColor = new THREE.Color();

  for (const entry of entries) {
    const src = entry.geometry.index ? entry.geometry.toNonIndexed() : entry.geometry.clone();
    if (entry.matrix) src.applyMatrix4(entry.matrix);
    if (!src.attributes.normal) src.computeVertexNormals();
    const pos = src.attributes.position;
    totalVerts += pos.count;
    prepared.push({ geo: src, color: tmpColor.set(entry.color || "#ffffff").clone() });
  }

  const positions = new Float32Array(totalVerts * 3);
  const normals = new Float32Array(totalVerts * 3);
  const colors = new Float32Array(totalVerts * 3);

  let offset = 0;
  for (const { geo, color } of prepared) {
    const pos = geo.attributes.position;
    const norm = geo.attributes.normal;
    const count = pos.count;
    positions.set(pos.array, offset * 3);
    normals.set(norm.array, offset * 3);
    const r = color.r, g = color.g, b = color.b;
    for (let i = 0; i < count; i++) {
      const idx = (offset + i) * 3;
      colors[idx] = r;
      colors[idx + 1] = g;
      colors[idx + 2] = b;
    }
    offset += count;
    geo.dispose();
  }

  const merged = new THREE.BufferGeometry();
  merged.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  merged.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
  merged.setAttribute("color", new THREE.BufferAttribute(colors, 3));
  merged.computeBoundingSphere();
  return merged;
}

/**
 * Collects identical `(geometry, material)` transforms across the entire office floor
 * and flushes each bucket into a SINGLE frozen `THREE.InstancedMesh` (1 draw call for N copies!).
 */
export class InstancedBatchBuilder {
  constructor() {
    this.buckets = new Map();
    this._mat = new THREE.Matrix4();
    this._pos = new THREE.Vector3();
    this._quat = new THREE.Quaternion();
    this._euler = new THREE.Euler();
    this._scale = new THREE.Vector3();
  }

  add(key, geometry, material, matrix, { color = null, castShadow = false, receiveShadow = false } = {}) {
    let b = this.buckets.get(key);
    if (!b) {
      b = { geometry, material, matrices: [], colors: [], hasColor: false, castShadow, receiveShadow };
      this.buckets.set(key, b);
    }
    const idx = b.matrices.length;
    b.matrices.push(matrix.clone());
    if (color !== null) {
      b.hasColor = true;
      b.colors.push(color instanceof THREE.Color ? color.clone() : new THREE.Color(color));
    } else {
      b.colors.push(null);
    }
    if (castShadow) b.castShadow = true;
    if (receiveShadow) b.receiveShadow = true;
    return { key, index: idx };
  }

  addBox(key, unitBoxGeo, material, w, h, d, x, y, z, rotY = 0, opts = {}) {
    return this.addTRS(key, unitBoxGeo, material, x, y, z, opts.rotX || 0, rotY, opts.rotZ || 0, w, h, d, opts);
  }

  addTRS(key, geometry, material, x, y, z, rx = 0, ry = 0, rz = 0, sx = 1, sy = 1, sz = 1, opts = {}) {
    this._pos.set(x, y, z);
    this._euler.set(rx, ry, rz, "YXZ");
    this._quat.setFromEuler(this._euler);
    this._scale.set(sx, sy, sz);
    this._mat.compose(this._pos, this._quat, this._scale);
    return this.add(key, geometry, material, this._mat, opts);
  }

  flush(parent) {
    const meshes = new Map();
    const defaultCol = new THREE.Color(1, 1, 1);
    for (const [key, b] of this.buckets.entries()) {
      const count = b.matrices.length;
      if (count === 0) continue;
      const im = new THREE.InstancedMesh(b.geometry, b.material, count);
      for (let i = 0; i < count; i++) {
        im.setMatrixAt(i, b.matrices[i]);
        if (b.hasColor) {
          im.setColorAt(i, b.colors[i] || defaultCol);
        }
      }
      im.instanceMatrix.needsUpdate = true;
      if (im.instanceColor) im.instanceColor.needsUpdate = true;
      im.castShadow = b.castShadow;
      im.receiveShadow = b.receiveShadow;
      im.frustumCulled = false; // Spans the floor; 1 instanced draw call is cheaper than per-instance culling
      im.matrixAutoUpdate = false;
      im.updateMatrix();
      parent.add(im);
      meshes.set(key, im);
    }
    return meshes;
  }
}
