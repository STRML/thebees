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

export function heightCanvasToNormalCanvas(heightCanvas, strength) {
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

      // Canvas y increases downward while CanvasTexture.flipY flips v upward, so outward +v normal uses +dy.
      const dx = (tr + 2 * r + br - (tl + 2 * l + bl)) * strength;
      const dy = (bl + 2 * b + br - (tl + 2 * t + tr)) * strength;
      const dz = 1.0;
      const invLen = 1 / Math.hypot(dx, dy, dz);

      const idx = (y * w + x) * 4;
      dst[idx] = Math.round((-dx * invLen * 0.5 + 0.5) * 255);
      dst[idx + 1] = Math.round((dy * invLen * 0.5 + 0.5) * 255);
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
export function mulberry32(seed) {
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
  envScene.background = new THREE.Color("#111922");

  const shell = new THREE.Mesh(
    new THREE.BoxGeometry(24, 9, 24),
    new THREE.MeshBasicMaterial({ color: "#2c3947", side: THREE.BackSide }),
  );
  envScene.add(shell);

  const floorBounce = new THREE.Mesh(
    new THREE.PlaneGeometry(24, 24),
    new THREE.MeshBasicMaterial({ color: "#101c26" }),
  );
  floorBounce.rotation.x = -Math.PI / 2;
  floorBounce.position.y = -4.4;
  envScene.add(floorBounce);

  const stripGeo = new THREE.PlaneGeometry(3.2, 1.4);
  const stripMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(4.4, 5.2, 5.0) });
  const warmMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(3.4, 2.3, 1.35) });
  for (let x = -7; x <= 7; x += 4.6) {
    for (let z = -7; z <= 7; z += 4.6) {
      const m = new THREE.Mesh(stripGeo, (Math.abs(x) > 5 && z > 2) ? warmMat : stripMat);
      m.rotation.x = Math.PI / 2;
      m.position.set(x, 4.3, z);
      envScene.add(m);
    }
  }

  const winBand = new THREE.Mesh(
    new THREE.PlaneGeometry(18, 2.4),
    new THREE.MeshBasicMaterial({ color: new THREE.Color(1.35, 1.65, 2.05) }),
  );
  winBand.position.set(0, 1.2, -11.8);
  envScene.add(winBand);

  const warmBounce = new THREE.Mesh(
    new THREE.PlaneGeometry(20, 1.8),
    new THREE.MeshBasicMaterial({ color: new THREE.Color(1.25, 0.78, 0.36) }),
  );
  warmBounce.rotation.y = Math.PI;
  warmBounce.position.set(0, -1.8, 11.8);
  envScene.add(warmBounce);

  const amberStrip = new THREE.Mesh(
    new THREE.PlaneGeometry(0.9, 3.2),
    new THREE.MeshBasicMaterial({ color: new THREE.Color(2.6, 1.1, 0.35) }),
  );
  amberStrip.rotation.y = Math.PI / 2;
  amberStrip.position.set(-11.9, 1.6, 4.5);
  envScene.add(amberStrip);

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

  // 2x2 quarter-turn modular carpet tiles (muted slate-petrol teal-navy)
  const tile = S / 2;
  const rand = mulberry32(1013);
  for (let ty = 0; ty < 2; ty++) {
    for (let tx = 0; tx < 2; tx++) {
      const ox = tx * tile;
      const oy = ty * tile;
      const alt = (tx + ty) % 2 === 1;
      colCtx.fillStyle = alt ? "#23394c" : "#1d3142";
      colCtx.fillRect(ox, oy, tile, tile);

      roughCtx.fillStyle = alt ? "#e4e4e4" : "#dadada";
      roughCtx.fillRect(ox, oy, tile, tile);

      bumpCtx.fillStyle = "#808080";
      bumpCtx.fillRect(ox, oy, tile, tile);

      for (let i = 0; i < tile; i += 2) {
        const tone = (i % 4 === 0) ? 1 : -1;
        colCtx.fillStyle = tone > 0 ? "rgba(172,212,224,0.05)" : "rgba(7,16,25,0.07)";
        bumpCtx.fillStyle = tone > 0 ? "rgba(255,255,255,0.22)" : "rgba(0,0,0,0.22)";
        if (alt) {
          colCtx.fillRect(ox, oy + i, tile, 1);
          bumpCtx.fillRect(ox, oy + i, tile, 1);
        } else {
          colCtx.fillRect(ox + i, oy, 1, tile);
          bumpCtx.fillRect(ox + i, oy, 1, tile);
        }
      }

      // Micro-tuft grain
      for (let k = 0; k < 2800; k++) {
        const px = ox + Math.floor(rand() * tile);
        const py = oy + Math.floor(rand() * tile);
        const bright = rand() > 0.5;
        colCtx.fillStyle = bright ? "rgba(196,222,228,0.045)" : "rgba(8,16,24,0.06)";
        colCtx.fillRect(px, py, 2, 2);
        bumpCtx.fillStyle = bright ? "rgba(238,238,238,0.18)" : "rgba(30,30,30,0.18)";
        bumpCtx.fillRect(px, py, 2, 2);
      }

      for (let k = 0; k < 520; k++) {
        const px = ox + Math.floor(rand() * tile);
        const py = oy + Math.floor(rand() * tile);
        const light = rand() > 0.55;
        colCtx.fillStyle = light ? "rgba(208,220,214,0.14)" : "rgba(8,12,16,0.2)";
        colCtx.fillRect(px, py, 1, 1);
        roughCtx.fillStyle = light ? "rgba(255,255,255,0.4)" : "rgba(80,80,80,0.35)";
        roughCtx.fillRect(px, py, 1, 1);
      }

      for (let k = 0; k < 7; k++) {
        const sx = ox + rand() * tile;
        const sy = oy + rand() * tile;
        const len = 14 + rand() * 36;
        const ang = (rand() - 0.5) * 0.55;
        const light = rand() > 0.5;
        colCtx.strokeStyle = light ? `rgba(198,212,208,${0.06 + rand() * 0.06})` : `rgba(7,12,17,${0.07 + rand() * 0.06})`;
        colCtx.lineWidth = 1 + rand() * 1.3;
        colCtx.beginPath();
        colCtx.moveTo(sx, sy);
        colCtx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
        colCtx.stroke();

        roughCtx.strokeStyle = `rgba(132,132,132,${0.2 + rand() * 0.16})`;
        roughCtx.lineWidth = 1.5;
        roughCtx.beginPath();
        roughCtx.moveTo(sx, sy);
        roughCtx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
        roughCtx.stroke();
      }
    }
  }

  // Foot-traffic wear paths wrapped across tile borders so seams never clip
  const wearSpots = [
    [0.28 * S, 0.44 * S, 0.3 * S],
    [0.7 * S, 0.7 * S, 0.25 * S],
    [0.52 * S, 0.1 * S, 0.18 * S],
  ];
  for (const [cx0, cy0, r] of wearSpots) {
    for (const ox of [-S, 0, S]) {
      const cx = cx0 + ox;
      if (cx + r < 0 || cx - r > S) continue;
      for (const oy of [-S, 0, S]) {
        const cy = cy0 + oy;
        if (cy + r < 0 || cy - r > S) continue;
        const wearGrad = colCtx.createRadialGradient(cx, cy, 0, cx, cy, r);
        wearGrad.addColorStop(0, "rgba(116,142,146,0.10)");
        wearGrad.addColorStop(0.6, "rgba(112,138,144,0.045)");
        wearGrad.addColorStop(1, "rgba(112,138,144,0)");
        colCtx.fillStyle = wearGrad;
        colCtx.fillRect(cx - r, cy - r, r * 2, r * 2);

        const sheenGrad = roughCtx.createRadialGradient(cx, cy, 0, cx, cy, r);
        sheenGrad.addColorStop(0, "rgba(108,108,108,0.45)");
        sheenGrad.addColorStop(0.55, "rgba(128,128,128,0.28)");
        sheenGrad.addColorStop(1, "rgba(140,140,140,0)");
        roughCtx.fillStyle = sheenGrad;
        roughCtx.fillRect(cx - r, cy - r, r * 2, r * 2);
      }
    }
  }

  for (let ty = 0; ty < 2; ty++) {
    for (let tx = 0; tx < 2; tx++) {
      const ox = tx * tile;
      const oy = ty * tile;
      colCtx.strokeStyle = "rgba(6,12,19,0.62)";
      colCtx.lineWidth = 2.5;
      colCtx.strokeRect(ox + 1.25, oy + 1.25, tile - 2.5, tile - 2.5);
      colCtx.strokeStyle = "rgba(132,160,168,0.17)";
      colCtx.lineWidth = 1;
      colCtx.strokeRect(ox + 3.75, oy + 3.75, tile - 7.5, tile - 7.5);

      bumpCtx.strokeStyle = "#242424";
      bumpCtx.lineWidth = 3;
      bumpCtx.strokeRect(ox + 1.5, oy + 1.5, tile - 3, tile - 3);
      bumpCtx.strokeStyle = "#bcbcbc";
      bumpCtx.lineWidth = 1;
      bumpCtx.strokeRect(ox + 4.5, oy + 4.5, tile - 9, tile - 9);

      roughCtx.strokeStyle = "#ffffff";
      roughCtx.lineWidth = 2.5;
      roughCtx.strokeRect(ox + 1.25, oy + 1.25, tile - 2.5, tile - 2.5);
    }
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 2.0);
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

  const roughC = document.createElement("canvas");
  roughC.width = roughC.height = S;
  const roughCtx = roughC.getContext("2d");

  // Weathered clinical off-white drywall with institutional cool gray-green cast and bottom grime gradient
  const grad = colCtx.createLinearGradient(0, 0, 0, S);
  grad.addColorStop(0.0, "#a4aeaa");
  grad.addColorStop(0.05, "#c4cec9");
  grad.addColorStop(0.55, "#ced7d2");
  grad.addColorStop(0.86, "#bcc6c1");
  grad.addColorStop(0.94, "#aeb8b3");
  grad.addColorStop(1.0, "#9aa49f");
  colCtx.fillStyle = grad;
  colCtx.fillRect(0, 0, S, S);

  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const roughGrad = roughCtx.createLinearGradient(0, 0, 0, S);
  roughGrad.addColorStop(0.0, "#b4b4b4");
  roughGrad.addColorStop(0.55, "#cdcdcd");
  roughGrad.addColorStop(1.0, "#d6d6d6");
  roughCtx.fillStyle = roughGrad;
  roughCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(2027);
  for (let i = 0; i < 6500; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    const hi = rand() > 0.5;
    colCtx.fillStyle = hi ? "rgba(248,252,250,0.035)" : "rgba(58,72,66,0.03)";
    colCtx.fillRect(x, y, 2, 2);
    bumpCtx.fillStyle = hi ? "rgba(170,170,170,0.18)" : "rgba(95,95,95,0.18)";
    bumpCtx.fillRect(x, y, 2, 2);
  }

  // Vertical condensation drips and water-stain streaks descending from the ceiling cove reveal
  for (let i = 0; i < 14; i++) {
    const x = Math.floor(rand() * S);
    const y0 = 8;
    const len = 60 + rand() * 190;
    const width = 2 + rand() * 5;
    const drip = colCtx.createLinearGradient(0, y0, 0, y0 + len);
    drip.addColorStop(0.0, "rgba(92, 102, 88, 0.24)");
    drip.addColorStop(0.45, "rgba(96, 106, 92, 0.12)");
    drip.addColorStop(1.0, "rgba(96, 106, 92, 0)");
    colCtx.fillStyle = drip;
    colCtx.fillRect(x, y0, width, len);

    const damp = roughCtx.createLinearGradient(0, y0, 0, y0 + len);
    damp.addColorStop(0.0, "rgba(96, 96, 96, 0.5)");
    damp.addColorStop(0.55, "rgba(116, 116, 116, 0.28)");
    damp.addColorStop(1.0, "rgba(130, 130, 130, 0)");
    roughCtx.fillStyle = damp;
    roughCtx.fillRect(x, y0, width, len);
  }

  // Subtle hairline plaster stress fissures (kept fine so large walls never look stamped)
  colCtx.strokeStyle = "rgba(72, 82, 76, 0.14)";
  bumpCtx.strokeStyle = "rgba(56, 56, 56, 0.18)";
  for (let c = 0; c < 3; c++) {
    let x = 28 + rand() * (S - 56);
    let y = 36 + rand() * (S - 160);
    colCtx.lineWidth = 0.55 + rand() * 0.3;
    bumpCtx.lineWidth = 0.7;
    colCtx.beginPath();
    bumpCtx.beginPath();
    colCtx.moveTo(x, y);
    bumpCtx.moveTo(x, y);
    const segs = 3 + Math.floor(rand() * 3);
    for (let s = 0; s < segs; s++) {
      x += (rand() - 0.5) * 11;
      y += 6 + rand() * 14;
      colCtx.lineTo(x, y);
      bumpCtx.lineTo(x, y);
    }
    colCtx.stroke();
    bumpCtx.stroke();
  }

  // Recessed vertical architectural reveal joints with rust/oxide flecks inside the grooves
  for (const x of [0, 256]) {
    colCtx.fillStyle = "#8f9995";
    colCtx.fillRect(x, 0, 3, S);
    colCtx.fillStyle = "rgba(244,250,248,0.6)";
    colCtx.fillRect(x + 3, 0, 2, S);
    bumpCtx.fillStyle = "#202020";
    bumpCtx.fillRect(x, 0, 3, S);
    bumpCtx.fillStyle = "#b8b8b8";
    bumpCtx.fillRect(x + 3, 0, 2, S);
    roughCtx.fillStyle = "#e0e0e0";
    roughCtx.fillRect(x, 0, 3, S);

    for (let k = 0; k < 42; k++) {
      const fy = Math.floor(rand() * S);
      colCtx.fillStyle = rand() > 0.45 ? "rgba(134, 74, 38, 0.42)" : "rgba(158, 96, 48, 0.3)";
      colCtx.fillRect(x + Math.floor(rand() * 4), fy, 1 + Math.floor(rand() * 2), 1 + Math.floor(rand() * 3));
    }
  }

  // Chair-rail / baseboard scuffs, heel rubs and grime buildup above the baseboard
  const grimeGrad = colCtx.createLinearGradient(0, S - 150, 0, S - 26);
  grimeGrad.addColorStop(0, "rgba(74, 84, 76, 0)");
  grimeGrad.addColorStop(1, "rgba(66, 76, 68, 0.34)");
  colCtx.fillStyle = grimeGrad;
  colCtx.fillRect(0, S - 150, S, 124);

  const grimeRough = roughCtx.createLinearGradient(0, S - 150, 0, S - 26);
  grimeRough.addColorStop(0, "rgba(120, 120, 120, 0)");
  grimeRough.addColorStop(1, "rgba(96, 96, 96, 0.36)");
  roughCtx.fillStyle = grimeRough;
  roughCtx.fillRect(0, S - 150, S, 124);

  for (let k = 0; k < 30; k++) {
    const sx = rand() * S;
    const sy = S - 132 + rand() * 92;
    const len = 8 + rand() * 30;
    const ang = (rand() - 0.5) * 0.7;
    const dark = rand() > 0.3;
    colCtx.strokeStyle = dark ? `rgba(48, 56, 50, ${0.16 + rand() * 0.16})` : `rgba(236, 242, 238, ${0.14 + rand() * 0.12})`;
    colCtx.lineWidth = 1 + rand() * 1.8;
    colCtx.beginPath();
    colCtx.moveTo(sx, sy);
    colCtx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
    colCtx.stroke();

    roughCtx.strokeStyle = `rgba(110, 110, 110, ${0.24 + rand() * 0.2})`;
    roughCtx.lineWidth = 1.5;
    roughCtx.beginPath();
    roughCtx.moveTo(sx, sy);
    roughCtx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
    roughCtx.stroke();
  }

  colCtx.fillStyle = "#98a29e";
  colCtx.fillRect(0, 0, S, 8);
  colCtx.fillStyle = "rgba(30, 38, 42, 0.32)";
  colCtx.fillRect(0, 8, S, 3);
  colCtx.fillStyle = "#2c3642";
  colCtx.fillRect(0, S - 26, S, 26);
  colCtx.fillStyle = "#1a232e";
  colCtx.fillRect(0, S - 28, S, 3);
  bumpCtx.fillStyle = "#d0d0d0";
  bumpCtx.fillRect(0, S - 26, S, 26);
  roughCtx.fillStyle = "#565656";
  roughCtx.fillRect(0, S - 26, S, 26);

  const normC = heightCanvasToNormalCanvas(bumpC, 1.7);
  return {
    map: makeCanvasTexture(colC, { srgb: true, wrapT: THREE.ClampToEdgeWrapping, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { wrapT: THREE.ClampToEdgeWrapping, anisotropy: maxAniso }),
    roughnessMap: makeCanvasTexture(roughC, { wrapT: THREE.ClampToEdgeWrapping, anisotropy: maxAniso }),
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

  colCtx.fillStyle = "#cfd6d2";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#888888";
  bumpCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(3037);
  for (let i = 0; i < 5600; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    colCtx.fillStyle = "rgba(72, 84, 78, 0.08)";
    colCtx.fillRect(x, y, 2, 2);
    bumpCtx.fillStyle = "#404040";
    bumpCtx.fillRect(x, y, 2, 2);
  }
  for (let i = 0; i < 2200; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    colCtx.fillStyle = "rgba(242, 246, 242, 0.06)";
    colCtx.fillRect(x, y, 1, 1);
    bumpCtx.fillStyle = "#a8a8a8";
    bumpCtx.fillRect(x, y, 1, 1);
  }

  // Yellowish-brown HVAC condensation / water-stain rings on two tiles
  const drawWaterStain = (cx, cy, radius, inner) => {
    const stain = colCtx.createRadialGradient(cx, cy, radius * 0.1, cx, cy, radius);
    stain.addColorStop(0.0, "rgba(150, 132, 92, 0.14)");
    stain.addColorStop(0.55, "rgba(134, 114, 74, 0.18)");
    stain.addColorStop(0.82, "rgba(108, 88, 52, 0.30)");
    stain.addColorStop(1.0, "rgba(120, 102, 68, 0)");
    colCtx.fillStyle = stain;
    colCtx.beginPath();
    colCtx.arc(cx, cy, radius, 0, Math.PI * 2);
    colCtx.fill();

    colCtx.strokeStyle = "rgba(96, 78, 46, 0.42)";
    colCtx.lineWidth = 1.6;
    colCtx.beginPath();
    colCtx.arc(cx, cy, radius * 0.78, 0, Math.PI * 2);
    colCtx.stroke();

    if (inner) {
      colCtx.strokeStyle = "rgba(104, 86, 52, 0.28)";
      colCtx.lineWidth = 1.2;
      colCtx.beginPath();
      colCtx.arc(cx, cy, radius * 0.46, 0, Math.PI * 2);
      colCtx.stroke();
    }
  };
  drawWaterStain(192, 128, 62, true);
  drawWaterStain(322, 382, 50, false);

  const sootH = colCtx.createLinearGradient(0, 256 - 26, 0, 256 + 26);
  sootH.addColorStop(0, "rgba(34, 42, 40, 0)");
  sootH.addColorStop(0.5, "rgba(34, 42, 40, 0.16)");
  sootH.addColorStop(1, "rgba(34, 42, 40, 0)");
  colCtx.fillStyle = sootH;
  colCtx.fillRect(0, 256 - 26, S, 52);

  for (const x of [128, 256, 384]) {
    const sootV = colCtx.createLinearGradient(x - 18, 0, x + 18, 0);
    sootV.addColorStop(0, "rgba(34, 42, 40, 0)");
    sootV.addColorStop(0.5, "rgba(34, 42, 40, 0.13)");
    sootV.addColorStop(1, "rgba(34, 42, 40, 0)");
    colCtx.fillStyle = sootV;
    colCtx.fillRect(x - 18, 0, 36, S);
  }

  const drawBar = (x, y, w, h) => {
    colCtx.fillStyle = "#7f8a8a";
    colCtx.fillRect(x, y, w, h);
    colCtx.fillStyle = "#bcc5c1";
    colCtx.fillRect(x + 1, y + 1, Math.max(1, w - 2), Math.max(1, h - 2));
    colCtx.fillStyle = "rgba(58, 66, 64, 0.35)";
    for (let g = 0; g < 10; g++) {
      const gx = x + rand() * w;
      const gy = y + rand() * h;
      colCtx.fillRect(gx, gy, 2 + rand() * 4, 1);
    }
    bumpCtx.fillStyle = "#dadada";
    bumpCtx.fillRect(x, y, w, h);
    bumpCtx.fillStyle = "#8e8e8e";
    bumpCtx.fillRect(x, y + Math.max(0, h - 1), w, 1);
  };
  drawBar(0, 0, S, 6);
  drawBar(0, 256, S, 6);
  for (const x of [0, 128, 256, 384]) {
    drawBar(x, 0, 5, S);
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.75);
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

  const roughC = document.createElement("canvas");
  roughC.width = roughC.height = S;
  const roughCtx = roughC.getContext("2d");

  colCtx.fillStyle = "#8a6441";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const roughGrad = roughCtx.createLinearGradient(0, 0, S, S);
  roughGrad.addColorStop(0.0, "#b2b2b2");
  roughGrad.addColorStop(0.5, "#9c9c9c");
  roughGrad.addColorStop(1.0, "#bcbcbc");
  roughCtx.fillStyle = roughGrad;
  roughCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(4049);
  for (let p = 0; p < 4; p++) {
    const py = p * 128;
    const shift = (p % 2 === 0) ? 5 : -6;
    colCtx.fillStyle = `rgb(${138 + shift}, ${100 + shift}, ${65 + shift})`;
    colCtx.fillRect(0, py, S, 128);
    colCtx.fillStyle = "rgba(44, 28, 14, 0.4)";
    colCtx.fillRect(0, py, S, 2);
    colCtx.fillStyle = "rgba(226, 194, 152, 0.16)";
    colCtx.fillRect(0, py + 2, S, 1);
    bumpCtx.fillStyle = "#4a4a4a";
    bumpCtx.fillRect(0, py, S, 2);
    bumpCtx.fillStyle = "#b4b4b4";
    bumpCtx.fillRect(0, py + 2, S, 1);
    roughCtx.fillStyle = "#e0e0e0";
    roughCtx.fillRect(0, py, S, 2);
  }
  for (let i = 0; i < 460; i++) {
    const y = rand() * S;
    const h = 1 + rand() * 3.2;
    const dark = rand() > 0.35;
    colCtx.fillStyle = dark ? `rgba(72, 44, 20, ${0.06 + rand() * 0.1})` : `rgba(232, 202, 158, ${0.05 + rand() * 0.08})`;
    colCtx.beginPath();
    colCtx.moveTo(0, y);
    const wave = (rand() - 0.5) * 12;
    colCtx.bezierCurveTo(S * 0.33, y + wave, S * 0.66, y - wave, S, y + (rand() - 0.5) * 4);
    colCtx.lineWidth = h;
    colCtx.strokeStyle = colCtx.fillStyle;
    colCtx.stroke();

    bumpCtx.beginPath();
    bumpCtx.moveTo(0, y);
    bumpCtx.bezierCurveTo(S * 0.33, y + wave, S * 0.66, y - wave, S, y);
    bumpCtx.lineWidth = 1;
    bumpCtx.strokeStyle = dark ? "rgba(58,58,58,0.28)" : "rgba(190,190,190,0.24)";
    bumpCtx.stroke();

    roughCtx.beginPath();
    roughCtx.moveTo(0, y);
    roughCtx.bezierCurveTo(S * 0.33, y + wave, S * 0.66, y - wave, S, y);
    roughCtx.lineWidth = 1;
    roughCtx.strokeStyle = dark ? "rgba(255,255,255,0.18)" : "rgba(90,90,90,0.16)";
    roughCtx.stroke();
  }

  // Coffee-mug ring stain: dried tide ring + faint spill halo
  const mugX = 356;
  const mugY = 196;
  const mugR = 34;
  const mugGrad = colCtx.createRadialGradient(mugX, mugY, mugR * 0.35, mugX, mugY, mugR * 1.25);
  mugGrad.addColorStop(0.0, "rgba(64, 42, 22, 0.05)");
  mugGrad.addColorStop(0.72, "rgba(58, 38, 20, 0.16)");
  mugGrad.addColorStop(1.0, "rgba(58, 38, 20, 0)");
  colCtx.fillStyle = mugGrad;
  colCtx.beginPath();
  colCtx.arc(mugX, mugY, mugR * 1.25, 0, Math.PI * 2);
  colCtx.fill();

  colCtx.strokeStyle = "rgba(52, 32, 14, 0.42)";
  colCtx.lineWidth = 3.2;
  colCtx.beginPath();
  colCtx.arc(mugX, mugY, mugR, 0.25, Math.PI * 1.88);
  colCtx.stroke();
  colCtx.strokeStyle = "rgba(42, 26, 12, 0.28)";
  colCtx.lineWidth = 1.2;
  colCtx.beginPath();
  colCtx.arc(mugX, mugY, mugR - 3.5, 0.6, Math.PI * 1.6);
  colCtx.stroke();

  const mugRough = roughCtx.createRadialGradient(mugX, mugY, mugR * 0.5, mugX, mugY, mugR * 1.25);
  mugRough.addColorStop(0.0, "rgba(210, 210, 210, 0.4)");
  mugRough.addColorStop(0.75, "rgba(236, 236, 236, 0.5)");
  mugRough.addColorStop(1.0, "rgba(236, 236, 236, 0)");
  roughCtx.fillStyle = mugRough;
  roughCtx.beginPath();
  roughCtx.arc(mugX, mugY, mugR * 1.25, 0, Math.PI * 2);
  roughCtx.fill();

  for (let k = 0; k < 90; k++) {
    const sx = rand() * S;
    const sy = rand() * S;
    const len = 5 + rand() * 22;
    const ang = rand() * Math.PI;
    const light = rand() > 0.45;
    colCtx.strokeStyle = light ? `rgba(226, 198, 158, ${0.1 + rand() * 0.1})` : `rgba(54, 34, 16, ${0.1 + rand() * 0.1})`;
    colCtx.lineWidth = 0.7;
    colCtx.beginPath();
    colCtx.moveTo(sx, sy);
    colCtx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
    colCtx.stroke();

    roughCtx.strokeStyle = `rgba(244, 244, 244, ${0.25 + rand() * 0.2})`;
    roughCtx.lineWidth = 1;
    roughCtx.beginPath();
    roughCtx.moveTo(sx, sy);
    roughCtx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
    roughCtx.stroke();
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.5);
  return {
    map: makeCanvasTexture(colC, { srgb: true, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { anisotropy: maxAniso }),
    roughnessMap: makeCanvasTexture(roughC, { anisotropy: maxAniso }),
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

  // Slate-charcoal / petrol wool cubicle felt
  colCtx.fillStyle = "#2f3a43";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(5051);
  for (let y = 0; y < S; y += 2) {
    colCtx.fillStyle = (y % 4 === 0) ? "rgba(214,226,232,0.035)" : "rgba(8,14,20,0.055)";
    colCtx.fillRect(0, y, S, 1);
    bumpCtx.fillStyle = (y % 4 === 0) ? "rgba(226,226,226,0.24)" : "rgba(42,42,42,0.24)";
    bumpCtx.fillRect(0, y, S, 1);
  }
  for (let x = 0; x < S; x += 3) {
    colCtx.fillStyle = (x % 6 === 0) ? "rgba(190,206,214,0.024)" : "rgba(10,16,22,0.04)";
    colCtx.fillRect(x, 0, 1, S);
    bumpCtx.fillStyle = (x % 6 === 0) ? "rgba(196,196,196,0.2)" : "rgba(54,54,54,0.2)";
    bumpCtx.fillRect(x, 0, 1, S);
  }
  for (let i = 0; i < 3600; i++) {
    const x = Math.floor(rand() * S);
    const y = Math.floor(rand() * S);
    const hi = rand() > 0.5;
    colCtx.fillStyle = hi ? "rgba(176,194,204,0.055)" : "rgba(10,16,22,0.07)";
    colCtx.fillRect(x, y, 2, 1);
    bumpCtx.fillStyle = hi ? "rgba(210,210,210,0.26)" : "rgba(46,46,46,0.26)";
    bumpCtx.fillRect(x, y, 2, 1);
  }

  for (let k = 0; k < 26; k++) {
    const sx = rand() * S;
    const sy = rand() * S;
    const smudge = colCtx.createRadialGradient(sx, sy, 0, sx, sy, 6 + rand() * 8);
    smudge.addColorStop(0, "rgba(8, 12, 16, 0.28)");
    smudge.addColorStop(0.5, "rgba(16, 22, 28, 0.12)");
    smudge.addColorStop(1, "rgba(16, 22, 28, 0)");
    colCtx.fillStyle = smudge;
    colCtx.fillRect(sx - 14, sy - 14, 28, 28);

    colCtx.fillStyle = "rgba(6, 8, 10, 0.45)";
    colCtx.fillRect(sx, sy, 1.5, 1.5);
    bumpCtx.fillStyle = "rgba(34,34,34,0.5)";
    bumpCtx.fillRect(Math.floor(sx), Math.floor(sy), 2, 2);
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.9);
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

  const rand = mulberry32(6067);
  for (let k = 0; k < 7; k++) {
    const cx = 14 + rand() * (W - 28);
    const edge = rand() > 0.5 ? Math.round(H * 0.44) : Math.round(H * 0.58);
    const cy = edge + (rand() - 0.5) * 16;
    const r = 8 + rand() * 10;
    const smudge = ctx.createRadialGradient(cx, cy, 0, cx, cy, r);
    smudge.addColorStop(0, "rgba(92, 92, 92, 0.5)");
    smudge.addColorStop(0.6, "rgba(74, 74, 74, 0.25)");
    smudge.addColorStop(1, "rgba(60, 60, 60, 0)");
    ctx.fillStyle = smudge;
    ctx.fillRect(cx - r, cy - r, r * 2, r * 2);
  }
  for (let k = 0; k < 70; k++) {
    const dx = Math.floor(rand() * W);
    const dy = Math.floor(H * 0.4 + rand() * H * 0.24);
    ctx.fillStyle = rand() > 0.5 ? "rgba(88, 88, 88, 0.35)" : "rgba(64, 64, 64, 0.25)";
    ctx.fillRect(dx, dy, 1, 1);
  }

  ctx.fillStyle = "rgb(128,128,128)";
  ctx.fillRect(0, 0, W, 6);
  ctx.fillRect(0, H - 6, W, 6);
  ctx.fillRect(0, 0, 3, H);
  ctx.fillRect(W - 3, 0, 3, H);
  ctx.fillStyle = "rgb(164,164,164)";
  ctx.fillRect(0, 6, W, 1);
  ctx.fillRect(0, H - 7, W, 1);

  return makeCanvasTexture(c, { wrapT: THREE.ClampToEdgeWrapping });
}

/**
 * Brushed, grimy galvanized HVAC sheet metal for exposed ducts, conduit and vents.
 */
function buildDuctSteelMaps(maxAniso) {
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

  // Galvanized sheet-metal base with brushed grain along the sheet direction
  colCtx.fillStyle = "#7b8689";
  colCtx.fillRect(0, 0, S, S);
  bumpCtx.fillStyle = "#808080";
  bumpCtx.fillRect(0, 0, S, S);

  const roughGrad = roughCtx.createLinearGradient(0, 0, 0, S);
  roughGrad.addColorStop(0.0, "#9a9a9a");
  roughGrad.addColorStop(0.5, "#b0b0b0");
  roughGrad.addColorStop(1.0, "#8e8e8e");
  roughCtx.fillStyle = roughGrad;
  roughCtx.fillRect(0, 0, S, S);

  const rand = mulberry32(7079);
  for (let i = 0; i < 900; i++) {
    const y = rand() * S;
    const x = rand() * S;
    const len = 30 + rand() * 180;
    const bright = rand() > 0.48;
    colCtx.strokeStyle = bright ? `rgba(206, 216, 218, ${0.08 + rand() * 0.14})` : `rgba(38, 46, 48, ${0.06 + rand() * 0.1})`;
    colCtx.lineWidth = 0.7 + rand() * 1.2;
    colCtx.beginPath();
    colCtx.moveTo(x, y);
    colCtx.lineTo(x + len, y + (rand() - 0.5) * 2);
    colCtx.stroke();

    bumpCtx.strokeStyle = bright ? `rgba(190,190,190,${0.18 + rand() * 0.14})` : `rgba(72,72,72,${0.16 + rand() * 0.12})`;
    bumpCtx.lineWidth = 1;
    bumpCtx.beginPath();
    bumpCtx.moveTo(x, y);
    bumpCtx.lineTo(x + len, y);
    bumpCtx.stroke();

    roughCtx.strokeStyle = bright ? "rgba(70, 70, 70, 0.25)" : "rgba(232, 232, 232, 0.22)";
    roughCtx.lineWidth = 1;
    roughCtx.beginPath();
    roughCtx.moveTo(x, y);
    roughCtx.lineTo(x + len, y);
    roughCtx.stroke();
  }

  const drawSeam = (x, y, w, h) => {
    colCtx.fillStyle = "#4a5356";
    colCtx.fillRect(x, y, w, h);
    colCtx.fillStyle = "rgba(214, 222, 224, 0.4)";
    colCtx.fillRect(x + 1, y + 1, Math.max(1, w - 2), Math.max(1, h - 2));
    bumpCtx.fillStyle = "#3a3a3a";
    bumpCtx.fillRect(x, y, w, h);
    roughCtx.fillStyle = "#dcdcdc";
    roughCtx.fillRect(x, y, w, h);
  };
  drawSeam(0, 128, S, 2);
  drawSeam(0, 384, S, 2);
  drawSeam(256, 0, 2, S);

  for (let rx = 28; rx < S; rx += 56) {
    for (const ry of [118, 132, 374, 388]) {
      const rad = 3.2;
      const rivet = colCtx.createRadialGradient(rx - 1, ry - 1, 0, rx, ry, rad);
      rivet.addColorStop(0, "rgba(206, 216, 218, 0.85)");
      rivet.addColorStop(0.6, "rgba(110, 120, 122, 0.8)");
      rivet.addColorStop(1, "rgba(44, 52, 54, 0.7)");
      colCtx.fillStyle = rivet;
      colCtx.beginPath();
      colCtx.arc(rx, ry, rad, 0, Math.PI * 2);
      colCtx.fill();

      const rb = bumpCtx.createRadialGradient(rx, ry, 0, rx, ry, rad + 1);
      rb.addColorStop(0, "#e8e8e8");
      rb.addColorStop(0.7, "#9c9c9c");
      rb.addColorStop(1, "#5a5a5a");
      bumpCtx.fillStyle = rb;
      bumpCtx.beginPath();
      bumpCtx.arc(rx, ry, rad + 1, 0, Math.PI * 2);
      bumpCtx.fill();
    }
  }

  for (let k = 0; k < 26; k++) {
    const gx = rand() * S;
    const gy = rand() * S;
    const r = 24 + rand() * 60;
    const grime = colCtx.createRadialGradient(gx, gy, 0, gx, gy, r);
    grime.addColorStop(0, `rgba(38, 34, 26, ${0.16 + rand() * 0.14})`);
    grime.addColorStop(0.6, "rgba(48, 44, 34, 0.08)");
    grime.addColorStop(1, "rgba(48, 44, 34, 0)");
    colCtx.fillStyle = grime;
    colCtx.fillRect(gx - r, gy - r, r * 2, r * 2);

    const grimeR = roughCtx.createRadialGradient(gx, gy, 0, gx, gy, r);
    grimeR.addColorStop(0, "rgba(236, 236, 236, 0.5)");
    grimeR.addColorStop(0.6, "rgba(214, 214, 214, 0.25)");
    grimeR.addColorStop(1, "rgba(200, 200, 200, 0)");
    roughCtx.fillStyle = grimeR;
    roughCtx.fillRect(gx - r, gy - r, r * 2, r * 2);
  }
  for (let k = 0; k < 420; k++) {
    const px = Math.floor(rand() * S);
    const py = Math.floor(rand() * S);
    colCtx.fillStyle = rand() > 0.5 ? "rgba(116, 74, 36, 0.32)" : "rgba(28, 30, 26, 0.28)";
    colCtx.fillRect(px, py, 1 + Math.floor(rand() * 2), 1 + Math.floor(rand() * 2));
  }

  const normC = heightCanvasToNormalCanvas(bumpC, 1.7);
  return {
    map: makeCanvasTexture(colC, { srgb: true, anisotropy: maxAniso }),
    normalMap: makeCanvasTexture(normC, { anisotropy: maxAniso }),
    roughnessMap: makeCanvasTexture(roughC, { anisotropy: maxAniso }),
  };
}

/**
 * Irregular dark oily/dusty floor scuff and water-stain decal with soft feathered edges.
 */
function createGrimeDecalTexture() {
  const S = 256;
  const c = document.createElement("canvas");
  c.width = c.height = S;
  const ctx = c.getContext("2d");
  const rand = mulberry32(8089);

  // Blotch built from overlapping feathered lobes
  const lobes = 16;
  for (let i = 0; i < lobes; i++) {
    const ang = (i / lobes) * Math.PI * 2 + rand() * 0.7;
    const dist = rand() * S * 0.13;
    const cx = S / 2 + Math.cos(ang) * dist;
    const cy = S / 2 + Math.sin(ang) * dist;
    const r = S * (0.1 + rand() * 0.13);
    const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, r);
    const tone = 10 + Math.floor(rand() * 14);
    g.addColorStop(0, `rgba(${tone}, ${tone + 2}, ${tone + 1}, ${0.18 + rand() * 0.14})`);
    g.addColorStop(0.55, `rgba(${tone + 6}, ${tone + 7}, ${tone + 5}, ${0.07 + rand() * 0.08})`);
    g.addColorStop(1, "rgba(18, 20, 18, 0)");
    ctx.fillStyle = g;
    ctx.fillRect(cx - r, cy - r, r * 2, r * 2);
  }

  const ringR = S * 0.32;
  const tide = ctx.createRadialGradient(S / 2, S / 2, ringR * 0.5, S / 2, S / 2, ringR * 1.12);
  tide.addColorStop(0.0, "rgba(44, 36, 24, 0.06)");
  tide.addColorStop(0.78, "rgba(56, 44, 26, 0.24)");
  tide.addColorStop(0.9, "rgba(72, 58, 36, 0.32)");
  tide.addColorStop(1.0, "rgba(72, 58, 36, 0)");
  ctx.fillStyle = tide;
  ctx.beginPath();
  ctx.arc(S / 2, S / 2, ringR * 1.12, 0, Math.PI * 2);
  ctx.fill();

  for (let k = 0; k < 12; k++) {
    const sx = S * 0.26 + rand() * S * 0.48;
    const sy = S * 0.28 + rand() * S * 0.44;
    const len = 18 + rand() * 44;
    const ang = rand() * Math.PI;
    ctx.strokeStyle = `rgba(10, 12, 10, ${0.16 + rand() * 0.16})`;
    ctx.lineWidth = 1.5 + rand() * 2.5;
    ctx.beginPath();
    ctx.moveTo(sx, sy);
    ctx.lineTo(sx + Math.cos(ang) * len, sy + Math.sin(ang) * len);
    ctx.stroke();
  }

  for (let k = 0; k < 160; k++) {
    const px = S * 0.18 + rand() * S * 0.64;
    const py = S * 0.18 + rand() * S * 0.64;
    ctx.fillStyle = `rgba(12, 12, 10, ${0.12 + rand() * 0.18})`;
    ctx.fillRect(px, py, 1 + rand() * 2, 1 + rand() * 2);
  }

  return makeCanvasTexture(c, {
    srgb: true,
    wrapS: THREE.ClampToEdgeWrapping,
    wrapT: THREE.ClampToEdgeWrapping,
  });
}

/**
 * Soft radial mote for suspended airborne dust particles drifting through light cones.
 */
function createDustMoteTexture() {
  const S = 64;
  const c = document.createElement("canvas");
  c.width = c.height = S;
  const ctx = c.getContext("2d");
  const g = ctx.createRadialGradient(S / 2, S / 2, 0, S / 2, S / 2, S * 0.5);
  g.addColorStop(0.0, "rgba(255, 255, 255, 0.9)");
  g.addColorStop(0.3, "rgba(255, 255, 255, 0.42)");
  g.addColorStop(0.7, "rgba(255, 255, 255, 0.1)");
  g.addColorStop(1.0, "rgba(255, 255, 255, 0.0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, S, S);
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.generateMipmaps = false;
  tex.minFilter = THREE.LinearFilter;
  return tex;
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
  const W = 1;
  const H = 64;
  const c = document.createElement("canvas");
  c.width = W;
  c.height = H;
  const ctx = c.getContext("2d");
  const g = ctx.createLinearGradient(0, 0, 0, H);
  g.addColorStop(0.0, "rgba(5, 9, 20, 0.54)");
  g.addColorStop(0.32, "rgba(5, 9, 20, 0.26)");
  g.addColorStop(0.72, "rgba(5, 9, 20, 0.08)");
  g.addColorStop(1.0, "rgba(5, 9, 20, 0.0)");
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, W, H);
  const tex = new THREE.CanvasTexture(c);
  tex.generateMipmaps = false;
  tex.minFilter = THREE.LinearFilter;
  return tex;
}

function createLightShaftTexture() {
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
  const ductSteelMaps = buildDuctSteelMaps(maxAniso);
  const grimeDecalTex = createGrimeDecalTexture();
  const dustMoteTex = createDustMoteTexture();
  const contactShadowTex = createContactShadowTexture();
  const creviceAOTex = createCreviceAOTexture();
  const lightShaftTex = createLightShaftTexture();
  const glowTex = createGlowTexture();

  const textures = [
    carpetMaps.map, carpetMaps.normalMap, carpetMaps.roughnessMap,
    wallMaps.map, wallMaps.normalMap, wallMaps.roughnessMap,
    ceilMaps.map, ceilMaps.normalMap,
    oakMaps.map, oakMaps.normalMap, oakMaps.roughnessMap,
    feltMaps.map, feltMaps.normalMap,
    glassAlpha,
    ductSteelMaps.map, ductSteelMaps.normalMap, ductSteelMaps.roughnessMap,
    grimeDecalTex, dustMoteTex,
    contactShadowTex, creviceAOTex, lightShaftTex, glowTex,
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
      normalScale: new THREE.Vector2(0.36, 0.36),
      roughnessMap: wallMaps.roughnessMap,
      roughness: 0.84,
      metalness: 0.02,
      envMapIntensity: 0.48,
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
      normalScale: new THREE.Vector2(0.55, 0.55),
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
      normalScale: new THREE.Vector2(0.36, 0.36),
      roughnessMap: oakMaps.roughnessMap,
      roughness: 0.6,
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
      opacity: 0.075,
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
    ductSteel: new THREE.MeshStandardMaterial({
      map: ductSteelMaps.map,
      normalMap: ductSteelMaps.normalMap,
      normalScale: new THREE.Vector2(0.45, 0.45),
      roughnessMap: ductSteelMaps.roughnessMap,
      roughness: 0.62,
      metalness: 0.78,
      envMapIntensity: 1.35,
    }),
    scuffDecal: new THREE.MeshBasicMaterial({
      map: grimeDecalTex,
      transparent: true,
      opacity: 0.46,
      depthWrite: false,
      polygonOffset: true,
      polygonOffsetFactor: -1,
    }),
    exitSignRed: new THREE.MeshStandardMaterial({
      color: "#dc2626",
      emissive: "#ef4444",
      emissiveIntensity: 2.3,
      roughness: 0.28,
      metalness: 0.12,
      envMapIntensity: 1.0,
    }),
    dustMote: new THREE.MeshBasicMaterial({
      map: dustMoteTex,
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      opacity: 0.42,
      side: THREE.DoubleSide,
    }),
    flickerLightTile: new THREE.MeshStandardMaterial({
      color: "#d9f4ea",
      emissive: "#a7e8d8",
      emissiveIntensity: 1.55,
      roughness: 0.2,
      metalness: 0.04,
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
