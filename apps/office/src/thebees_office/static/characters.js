// Sculpted Severance-style articulated 3D office humans with shared geometry/material pools,
// merged static sub-trees, global instanced chairs/banker-boxes, blinking layered eyes,
// breathing motion, distance-tiered animation LOD, and zero per-frame allocations.

import * as THREE from "./vendor/three.module.min.js";
import { mergeColoredGeometries } from "./pbr.js";

// Reusable scratch objects (zero GC churn per frame!)
const _tmpLocal = new THREE.Vector3();
const _tmpMat = new THREE.Matrix4();
const _tmpPos = new THREE.Vector3();
const _tmpQuat = new THREE.Quaternion();
const _tmpEuler = new THREE.Euler(0, 0, 0, "YXZ");
const _tmpScale = new THREE.Vector3(1, 1, 1);
const _zeroScale = new THREE.Vector3(0, 0, 0);

// Module-level shared geometry & material caches (allocated once per session!)
const _MAT_CACHE = new Map();
let _SHARED_GEO = null;

function getMat(color, roughness = 0.72, metalness = 0.06, emissive = null, emissiveIntensity = 0) {
  const key = `${color}|${roughness}|${metalness}|${emissive || ""}|${emissiveIntensity}`;
  let m = _MAT_CACHE.get(key);
  if (!m) {
    const opts = { color, roughness, metalness, envMapIntensity: 0.9 };
    if (emissive) {
      opts.emissive = emissive;
      opts.emissiveIntensity = emissiveIntensity;
    }
    m = new THREE.MeshStandardMaterial(opts);
    m.userData.shared = true;
    _MAT_CACHE.set(key, m);
  }
  return m;
}

function getVertexMat(roughness = 0.74, metalness = 0.06, envMapIntensity = 0.85) {
  const key = `vcol|${roughness}|${metalness}|${envMapIntensity}`;
  let m = _MAT_CACHE.get(key);
  if (!m) {
    m = new THREE.MeshStandardMaterial({
      vertexColors: true,
      roughness,
      metalness,
      envMapIntensity,
    });
    m.userData.shared = true;
    _MAT_CACHE.set(key, m);
  }
  return m;
}

function getEmissiveVertexMat(intensity = 1.15) {
  const key = `vcol-em|${intensity}`;
  let m = _MAT_CACHE.get(key);
  if (!m) {
    m = new THREE.MeshBasicMaterial({ vertexColors: true });
    m.userData.shared = true;
    _MAT_CACHE.set(key, m);
  }
  return m;
}

function mat4(x = 0, y = 0, z = 0, rx = 0, ry = 0, rz = 0, sx = 1, sy = 1, sz = 1) {
  const m = new THREE.Matrix4();
  const q = new THREE.Quaternion().setFromEuler(new THREE.Euler(rx, ry, rz, "YXZ"));
  m.compose(new THREE.Vector3(x, y, z), q, new THREE.Vector3(sx, sy, sz));
  return m;
}

/**
 * Shared sculpted primitives built ONCE at module load.
 * Never disposed by per-floor _clearWorld() — marked with userData.shared = true.
 */
export function getSharedCharacterAssets() {
  if (_SHARED_GEO) return _SHARED_GEO;

  // 1. Ergonomic 5-star chair base + dual-wheel casters + chrome hydraulic stem (for 1 global InstancedMesh!)
  const baseParts = [];
  const legGeo = new THREE.BoxGeometry(0.036, 0.026, 0.29);
  const wheelGeo = new THREE.CylinderGeometry(0.024, 0.024, 0.028, 10);
  const hubGeo = new THREE.CylinderGeometry(0.052, 0.058, 0.06, 12);
  const stemGeo = new THREE.CylinderGeometry(0.024, 0.030, 0.37, 12);
  for (let i = 0; i < 5; i++) {
    const a = (i / 5) * Math.PI * 2;
    baseParts.push({
      geometry: legGeo,
      matrix: mat4(Math.sin(a) * 0.145, 0.056, Math.cos(a) * 0.145, -0.06, a, 0),
      color: "#1b222e",
    });
    baseParts.push({
      geometry: wheelGeo,
      matrix: mat4(Math.sin(a) * 0.275, 0.024, Math.cos(a) * 0.275, 0, a, Math.PI / 2),
      color: "#111620",
    });
  }
  baseParts.push({ geometry: hubGeo, matrix: mat4(0, 0.072, 0), color: "#1c2432" });
  baseParts.push({ geometry: stemGeo, matrix: mat4(0, 0.255, 0), color: "#9fb0c6" });
  const chairBaseGeo = mergeColoredGeometries(baseParts);
  [legGeo, wheelGeo, hubGeo, stemGeo].forEach((g) => g.dispose());

  // 2. Contoured ergonomic swivel top (beveled seat cushion + curved lumbar backrest + swept armrests)
  const swivelParts = [];
  const seatCoreGeo = new THREE.BoxGeometry(0.46, 0.065, 0.44);
  const seatFrontRollGeo = new THREE.CylinderGeometry(0.033, 0.033, 0.46, 10);
  const seatPanGeo = new THREE.BoxGeometry(0.44, 0.025, 0.42);
  const spineGeo = new THREE.BoxGeometry(0.062, 0.44, 0.036);
  const lumbarGeo = new THREE.BoxGeometry(0.44, 0.50, 0.048);
  const bolsterGeo = new THREE.CapsuleGeometry(0.028, 0.44, 4, 8);
  const armPostGeo = new THREE.BoxGeometry(0.032, 0.22, 0.038);
  const armPadGeo = new THREE.CapsuleGeometry(0.022, 0.24, 4, 8);

  swivelParts.push({ geometry: seatPanGeo, matrix: mat4(0, 0.422, 0.01), color: "#141a24" });
  swivelParts.push({ geometry: seatCoreGeo, matrix: mat4(0, 0.462, 0.01), color: "#27354c" });
  swivelParts.push({ geometry: seatFrontRollGeo, matrix: mat4(0, 0.462, -0.21, 0, 0, Math.PI / 2), color: "#2d3c56" });
  swivelParts.push({ geometry: spineGeo, matrix: mat4(0, 0.65, 0.235, 0.08, 0, 0), color: "#171e2b" });
  swivelParts.push({ geometry: lumbarGeo, matrix: mat4(0, 0.85, 0.215, 0.06, 0, 0), color: "#253349" });
  swivelParts.push({ geometry: bolsterGeo, matrix: mat4(-0.215, 0.85, 0.20, 0.06, 0, 0), color: "#2c3b54" });
  swivelParts.push({ geometry: bolsterGeo, matrix: mat4(0.215, 0.85, 0.20, 0.06, 0, 0), color: "#2c3b54" });
  for (const side of [-1, 1]) {
    swivelParts.push({ geometry: armPostGeo, matrix: mat4(side * 0.25, 0.57, 0.02), color: "#19202d" });
    swivelParts.push({ geometry: armPadGeo, matrix: mat4(side * 0.25, 0.69, -0.02, Math.PI / 2, 0, 0), color: "#1f2837" });
  }
  const chairSwivelGeo = mergeColoredGeometries(swivelParts);
  [seatCoreGeo, seatFrontRollGeo, seatPanGeo, spineGeo, lumbarGeo, bolsterGeo, armPostGeo, armPadGeo].forEach((g) => g.dispose());

  // 3. Banker box (for retired/gone desks — 1 global InstancedMesh!)
  const boxA = new THREE.BoxGeometry(0.38, 0.25, 0.30);
  const boxLid = new THREE.BoxGeometry(0.40, 0.048, 0.32);
  const boxSlot = new THREE.BoxGeometry(0.10, 0.028, 0.305);
  const bankerBoxGeo = mergeColoredGeometries([
    { geometry: boxA, matrix: mat4(0, 0.125, 0), color: "#d4be98" },
    { geometry: boxLid, matrix: mat4(0, 0.255, 0), color: "#c2a87e" },
    { geometry: boxSlot, matrix: mat4(0, 0.16, 0), color: "#6e5a3e" },
  ]);
  [boxA, boxLid, boxSlot].forEach((g) => g.dispose());

  // 3.5. Shared seated lower body (pelvis + belt + buckle + thighs + shins + sculpted dress shoes -> 1 global InstancedMesh!)
  const pelvisGeo = new THREE.BoxGeometry(0.34, 0.13, 0.25);
  const beltGeo = new THREE.BoxGeometry(0.352, 0.032, 0.262);
  const buckleGeo = new THREE.BoxGeometry(0.048, 0.036, 0.016);
  const thighGeo = new THREE.CapsuleGeometry(0.068, 0.23, 5, 10);
  const shinGeo = new THREE.CapsuleGeometry(0.054, 0.29, 5, 10);
  const shoeRearGeo = new THREE.BoxGeometry(0.092, 0.054, 0.12);
  const shoeToeGeo = new THREE.SphereGeometry(0.046, 10, 8);
  const soleGeo = new THREE.BoxGeometry(0.098, 0.016, 0.185);
  const pants = "#222a38";
  const shoe = "#141821";
  const lowerEntries = [
    { geometry: pelvisGeo, matrix: mat4(0, 0.535, 0.02), color: pants },
    { geometry: beltGeo, matrix: mat4(0, 0.60, 0.02), color: "#1a1412" },
    { geometry: buckleGeo, matrix: mat4(0, 0.60, -0.112), color: "#cbd5e1" },
  ];
  for (const side of [-1, 1]) {
    lowerEntries.push({ geometry: thighGeo, matrix: mat4(side * 0.104, 0.53, -0.17, Math.PI / 2, 0, 0), color: pants });
    lowerEntries.push({ geometry: shinGeo, matrix: mat4(side * 0.104, 0.28, -0.32), color: pants });
    lowerEntries.push({ geometry: shoeRearGeo, matrix: mat4(side * 0.104, 0.072, -0.33), color: shoe });
    lowerEntries.push({ geometry: shoeToeGeo, matrix: mat4(side * 0.104, 0.066, -0.405, 0, 0, 0, 1.0, 0.62, 1.25), color: shoe });
    lowerEntries.push({ geometry: soleGeo, matrix: mat4(side * 0.104, 0.044, -0.362), color: "#0b0e14" });
  }
  const lowerBodyGeo = mergeColoredGeometries(lowerEntries);
  [pelvisGeo, beltGeo, buckleGeo, thighGeo, shinGeo, shoeRearGeo, shoeToeGeo, soleGeo].forEach((g) => g.dispose());

  // 4. Sculpted layered eye (sclera + iris + pupil + crisp corneal catchlight = 1 draw call!)
  const sclera = new THREE.SphereGeometry(0.021, 12, 10);
  const iris = new THREE.CylinderGeometry(0.0115, 0.0115, 0.004, 12);
  const pupil = new THREE.CylinderGeometry(0.0068, 0.0068, 0.004, 10);
  const catchlight = new THREE.SphereGeometry(0.0032, 6, 6);
  const lid = new THREE.SphereGeometry(0.0225, 10, 8, 0, Math.PI * 2, 0, Math.PI * 0.38);
  const eyeGeo = mergeColoredGeometries([
    { geometry: sclera, matrix: mat4(0, 0, 0, 0, 0, 0, 1.0, 0.88, 0.58), color: "#f8fafc" },
    { geometry: iris, matrix: mat4(0, 0, -0.0115, Math.PI / 2, 0, 0), color: "#3b5978" },
    { geometry: pupil, matrix: mat4(0, 0, -0.013, Math.PI / 2, 0, 0), color: "#0c111b" },
    { geometry: catchlight, matrix: mat4(0.0045, 0.0045, -0.015), color: "#ffffff" },
    { geometry: lid, matrix: mat4(0, 0.002, -0.001, -0.18, 0, 0, 1.02, 0.92, 0.65), color: "#2b2020" },
  ]);
  [sclera, iris, pupil, catchlight, lid].forEach((g) => g.dispose());

  // 5. Shared sculpted brow, mouth, upper arm, forearm+cuff+mitten hand, phone
  const browGeo = new THREE.CapsuleGeometry(0.0055, 0.032, 3, 6);
  browGeo.rotateZ(Math.PI / 2);

  const mouthGeo = new THREE.CapsuleGeometry(0.0055, 0.032, 3, 6);
  mouthGeo.rotateZ(Math.PI / 2);

  const upperArmGeo = new THREE.CapsuleGeometry(0.047, 0.19, 6, 10);
  upperArmGeo.translate(0, -0.115, 0);

  const lowerArmSleeveGeo = new THREE.CapsuleGeometry(0.041, 0.16, 6, 10);
  const cuffGeo = new THREE.CylinderGeometry(0.043, 0.042, 0.032, 10);
  const palmGeo = new THREE.SphereGeometry(0.038, 10, 8);
  const thumbGeo = new THREE.CapsuleGeometry(0.012, 0.022, 3, 6);

  const phoneGeo = new THREE.BoxGeometry(0.056, 0.098, 0.009);

  // Reusable sculpted lathe profile for torso (sloped shoulders, tapered waist!)
  const torsoPts = [
    new THREE.Vector2(0.0, 0.0),
    new THREE.Vector2(0.145, 0.02),
    new THREE.Vector2(0.155, 0.12),
    new THREE.Vector2(0.175, 0.30),
    new THREE.Vector2(0.182, 0.40),
    new THREE.Vector2(0.135, 0.455),
    new THREE.Vector2(0.072, 0.475),
    new THREE.Vector2(0.0, 0.48),
  ];
  const torsoLathe = new THREE.LatheGeometry(torsoPts, 16);

  // Sculpted head profile (slight jaw taper + rounded cranium!)
  const headPts = [
    new THREE.Vector2(0.0, -0.135),
    new THREE.Vector2(0.068, -0.122),
    new THREE.Vector2(0.105, -0.075),
    new THREE.Vector2(0.124, -0.01),
    new THREE.Vector2(0.132, 0.045),
    new THREE.Vector2(0.118, 0.105),
    new THREE.Vector2(0.075, 0.136),
    new THREE.Vector2(0.0, 0.145),
  ];
  const headLathe = new THREE.LatheGeometry(headPts, 18);

  const shared = {
    chairBaseGeo,
    chairSwivelGeo,
    bankerBoxGeo,
    lowerBodyGeo,
    eyeGeo,
    browGeo,
    mouthGeo,
    upperArmGeo,
    lowerArmSleeveGeo,
    cuffGeo,
    palmGeo,
    thumbGeo,
    phoneGeo,
    torsoLathe,
    headLathe,
    chairMat: getVertexMat(0.68, 0.18, 0.95),
    bankerMat: getVertexMat(0.88, 0.02, 0.4),
    bodyMat: getVertexMat(0.76, 0.05, 0.72),
    eyeMat: getVertexMat(0.18, 0.08, 1.3),
    emissiveMat: getEmissiveVertexMat(1.15),
    mouthMat: getMat("#7a3c3c", 0.65, 0.02),
    phoneMat: getMat("#0f172a", 0.18, 0.45, "#38bdf8", 0.65),
  };
  for (const g of [chairBaseGeo, chairSwivelGeo, bankerBoxGeo, lowerBodyGeo, eyeGeo, browGeo, mouthGeo, upperArmGeo, phoneGeo]) {
    g.userData.shared = true;
  }
  _SHARED_GEO = shared;
  return shared;
}

/**
 * Helper: build a merged forearm+cuff+mitten geometry for a given shirt & skin color.
 */
function buildForearmMerged(assets, side, shirtCol, skinCol, cuffCol) {
  return mergeColoredGeometries([
    { geometry: assets.lowerArmSleeveGeo, matrix: mat4(0, -0.092, 0), color: shirtCol },
    { geometry: assets.cuffGeo, matrix: mat4(0, -0.175, 0), color: cuffCol },
    { geometry: assets.palmGeo, matrix: mat4(0, -0.215, -0.005, 0, 0, 0, 0.88, 1.15, 0.72), color: skinCol },
    { geometry: assets.thumbGeo, matrix: mat4(-side * 0.03, -0.205, -0.02, 0.35, 0, side * 0.5), color: skinCol },
  ]);
}

function darkenHex(hex, factor = 0.82) {
  const c = new THREE.Color(hex);
  c.multiplyScalar(factor);
  return `#${c.getHexString()}`;
}

export class OfficeWorkerRig {
  /**
   * @param {object} member
   * @param {object|null} chairHook Optional `{ swivelMesh, bankerMesh, index, deskX, deskZ, rotY }` for global instancing.
   */
  constructor(member, chairHook = null) {
    this.member = member;
    this.chairHook = chairHook;
    this.assets = getSharedCharacterAssets();
    this.root = new THREE.Group();
    this.chairPivot = new THREE.Group();
    this.root.add(this.chairPivot);

    this.spinVel = 0;
    this.spinAngle = 0;
    this._lastChairAngle = 999;
    this._lastEmpty = null;
    this.recoil = 0;
    this.panicTimer = 0;
    this.shockTimer = 0;
    this.bossNear = false;
    this._blinkTimer = 1.5 + ((member.appearance?.seed || 1) % 7) * 0.45;
    this._blinkDur = 0;

    // Fallback per-rig chair/box ONLY if constructed standalone without global instancing
    if (!chairHook) {
      const baseMesh = new THREE.Mesh(this.assets.chairBaseGeo, this.assets.chairMat);
      this.root.add(baseMesh);
      const swivelMesh = new THREE.Mesh(this.assets.chairSwivelGeo, this.assets.chairMat);
      swivelMesh.castShadow = true;
      this.chairPivot.add(swivelMesh);
      this.bankerBox = new THREE.Mesh(this.assets.bankerBoxGeo, this.assets.bankerMat);
      this.bankerBox.position.set(-0.22, 0.76, -0.68);
      this.bankerBox.visible = false;
      this.root.add(this.bankerBox);
    } else {
      this.bankerBox = null;
    }

    this._buildHuman(member.appearance || {});
    this.applyMemberState(member);
  }

  _buildHuman(app) {
    const skin = app.skin || "#d9a57e";
    const shirt = app.shirt || "#e5edf7";
    const tie = app.tie || "#1e3a5f";
    const hair = app.hair || "#2a201b";
    const accent = app.accent || "#38bdf8";
    const pants = "#222a38";
    const shoe = "#141821";
    const belt = "#1a1412";
    const cuffCol = darkenHex(shirt, 0.94);

    this.bodyGroup = new THREE.Group();
    this.chairPivot.add(this.bodyGroup);

    // 1. LOWER BODY: instanced globally via chairHook.lowerMesh (fallback mesh only if standalone)
    if (!this.chairHook?.lowerMesh) {
      const lowerMesh = new THREE.Mesh(this.assets.lowerBodyGeo, this.assets.bodyMat);
      lowerMesh.matrixAutoUpdate = false;
      lowerMesh.updateMatrix();
      this.bodyGroup.add(lowerMesh);
    }

    // 2. MERGED UPPER TORSO (contoured lathe torso + V-collar + knotted tapered tie + lanyard + ID badge + model vest/scarf = 1 draw call!)
    this.torsoPivot = new THREE.Group();
    this.torsoPivot.position.set(0, 0.60, 0.02);
    this.bodyGroup.add(this.torsoPivot);

    const torsoEntries = [];
    const torsoEmissive = [];
    const collarRingGeo = new THREE.CylinderGeometry(0.082, 0.102, 0.056, 12);
    const lapelGeo = new THREE.BoxGeometry(0.048, 0.072, 0.014);
    const tieKnotGeo = new THREE.BoxGeometry(0.036, 0.034, 0.022);
    const tieBladeGeo = new THREE.ConeGeometry(0.030, 0.25, 4);
    const lanyardGeo = new THREE.TorusGeometry(0.115, 0.0055, 5, 14, Math.PI * 1.15);
    const badgeGeo = new THREE.BoxGeometry(0.056, 0.076, 0.008);
    const badgeStripeGeo = new THREE.BoxGeometry(0.056, 0.018, 0.010);

    torsoEntries.push({ geometry: this.assets.torsoLathe, matrix: mat4(0, 0.0, 0, 0, 0, 0, 1.08, 1.0, 0.72), color: shirt });
    torsoEntries.push({ geometry: collarRingGeo, matrix: mat4(0, 0.455, -0.005), color: cuffCol });
    torsoEntries.push({ geometry: lapelGeo, matrix: mat4(-0.042, 0.435, -0.105, 0.2, 0.15, -0.35), color: "#f8fafc" });
    torsoEntries.push({ geometry: lapelGeo, matrix: mat4(0.042, 0.435, -0.105, 0.2, -0.15, 0.35), color: "#f8fafc" });
    torsoEntries.push({ geometry: tieKnotGeo, matrix: mat4(0, 0.42, -0.125), color: darkenHex(tie, 0.85) });
    torsoEntries.push({ geometry: tieBladeGeo, matrix: mat4(0, 0.285, -0.130, 0, Math.PI / 4, Math.PI, 0.9, 1.0, 0.28), color: tie });
    torsoEntries.push({ geometry: lanyardGeo, matrix: mat4(0.04, 0.38, -0.115, 0.25, 0.15, Math.PI), color: accent });
    torsoEntries.push({ geometry: badgeGeo, matrix: mat4(0.092, 0.235, -0.132), color: "#f8fafc" });
    torsoEntries.push({ geometry: badgeStripeGeo, matrix: mat4(0.092, 0.264, -0.134), color: accent });

    if (app.accessory === "scarf") {
      const scarfGeo = new THREE.TorusGeometry(0.096, 0.028, 8, 16);
      torsoEntries.push({ geometry: scarfGeo, matrix: mat4(0, 0.445, -0.01, Math.PI / 2, 0, 0), color: accent });
      scarfGeo.dispose();
    }

    const family = app.model_family || "other";
    if (family === "claude") {
      // Warm terracotta cardigan lapels + golden Claude starburst pin
      const cardGeo = new THREE.BoxGeometry(0.062, 0.36, 0.022);
      torsoEntries.push({ geometry: cardGeo, matrix: mat4(-0.105, 0.23, -0.115, 0, 0.2, 0), color: "#b45309" });
      torsoEntries.push({ geometry: cardGeo, matrix: mat4(0.105, 0.23, -0.115, 0, -0.2, 0), color: "#b45309" });
      cardGeo.dispose();
      const pinGeo = new THREE.OctahedronGeometry(0.024, 0);
      torsoEmissive.push({ geometry: pinGeo, matrix: mat4(-0.088, 0.32, -0.138), color: "#fbbf24" });
      pinGeo.dispose();
    } else if (family === "codex") {
      const vestGeo = new THREE.BoxGeometry(0.09, 0.36, 0.024);
      torsoEntries.push({ geometry: vestGeo, matrix: mat4(-0.096, 0.24, -0.116), color: "#0f766e" });
      torsoEntries.push({ geometry: vestGeo, matrix: mat4(0.096, 0.24, -0.116), color: "#0f766e" });
      vestGeo.dispose();
      const hexGeo = new THREE.CylinderGeometry(0.023, 0.023, 0.012, 6);
      torsoEmissive.push({ geometry: hexGeo, matrix: mat4(-0.092, 0.325, -0.136, Math.PI / 2, 0, 0), color: "#34d399" });
      hexGeo.dispose();
    } else if (family === "gemini") {
      const gemLapel = new THREE.BoxGeometry(0.058, 0.34, 0.020);
      torsoEntries.push({ geometry: gemLapel, matrix: mat4(-0.102, 0.24, -0.114), color: "#1d4ed8" });
      torsoEntries.push({ geometry: gemLapel, matrix: mat4(0.102, 0.24, -0.114), color: "#1d4ed8" });
      gemLapel.dispose();
      const gemPinGeo = new THREE.OctahedronGeometry(0.028, 0);
      torsoEmissive.push({ geometry: gemPinGeo, matrix: mat4(-0.088, 0.32, -0.138, 0, 0, 0, 1.0, 1.38, 0.45), color: "#93c5fd" });
      gemPinGeo.dispose();
    }

    const torsoGeo = mergeColoredGeometries(torsoEntries);
    [collarRingGeo, lapelGeo, tieKnotGeo, tieBladeGeo, lanyardGeo, badgeGeo, badgeStripeGeo].forEach((g) => g.dispose());
    const torsoMesh = new THREE.Mesh(torsoGeo, this.assets.bodyMat);
    torsoMesh.castShadow = true;
    torsoMesh.matrixAutoUpdate = false;
    torsoMesh.updateMatrix();
    this.torsoPivot.add(torsoMesh);

    if (torsoEmissive.length) {
      const emMesh = new THREE.Mesh(mergeColoredGeometries(torsoEmissive), this.assets.emissiveMat);
      emMesh.matrixAutoUpdate = false;
      emMesh.updateMatrix();
      this.torsoPivot.add(emMesh);
    }

    // 3. NECK + MERGED HEAD ASSEMBLY (sculpted lathe skull + neck + ears + nose + hair + accessories + model headgear = 1 draw call!)
    this.neckPivot = new THREE.Group();
    this.neckPivot.position.set(0, 0.48, -0.01);
    this.torsoPivot.add(this.neckPivot);

    this.headGroup = new THREE.Group();
    this.headGroup.position.set(0, 0.17, 0);
    this.neckPivot.add(this.headGroup);

    const headEntries = [];
    const headEmissive = [];
    const neckGeo = new THREE.CylinderGeometry(0.052, 0.062, 0.09, 12);
    const earGeo = new THREE.SphereGeometry(0.026, 8, 8);
    const noseGeo = new THREE.CapsuleGeometry(0.011, 0.024, 4, 8);
    const skinShadow = darkenHex(skin, 0.90);

    headEntries.push({ geometry: neckGeo, matrix: mat4(0, -0.13, 0), color: skinShadow });
    headEntries.push({ geometry: this.assets.headLathe, matrix: mat4(0, 0, 0, 0, 0, 0, 0.94, 1.02, 0.96), color: skin });
    for (const side of [-1, 1]) {
      headEntries.push({ geometry: earGeo, matrix: mat4(side * 0.122, -0.008, 0.012, 0, 0, 0, 0.65, 1.15, 0.85), color: skinShadow });
    }
    headEntries.push({ geometry: noseGeo, matrix: mat4(0, -0.014, -0.126, 0.35, 0, 0), color: skinShadow });

    const wearsHat = app.accessory === "beanie" || app.accessory === "chef";
    this._appendHairEntries(headEntries, app.hair_style || "short", hair, wearsHat);
    this._appendAccessoryEntries(headEntries, headEmissive, app.accessory || "", accent);
    this._appendModelHeadGear(headEntries, headEmissive, family, app.accessory || "");

    const headGeo = mergeColoredGeometries(headEntries);
    [neckGeo, earGeo, noseGeo].forEach((g) => g.dispose());
    const headMesh = new THREE.Mesh(headGeo, this.assets.bodyMat);
    headMesh.castShadow = true;
    headMesh.matrixAutoUpdate = false;
    headMesh.updateMatrix();
    this.headGroup.add(headMesh);

    if (headEmissive.length) {
      const hEm = new THREE.Mesh(mergeColoredGeometries(headEmissive), this.assets.emissiveMat);
      hEm.matrixAutoUpdate = false;
      hEm.updateMatrix();
      this.headGroup.add(hEm);
    }

    // 4. ANIMATED FACE GROUP (LOD-culled beyond 14m — saves 5 draw calls on distant workers!)
    this.faceGroup = new THREE.Group();
    this.headGroup.add(this.faceGroup);
    const browMat = getMat(hair, 0.82, 0.04);
    this.eyeSockets = [];
    this.brows = [];
    for (const side of [-1, 1]) {
      const eye = new THREE.Mesh(this.assets.eyeGeo, this.assets.eyeMat);
      eye.position.set(side * 0.043, 0.018, -0.114);
      this.faceGroup.add(eye);
      this.eyeSockets.push(eye);

      const brow = new THREE.Mesh(this.assets.browGeo, browMat);
      brow.position.set(side * 0.043, 0.050, -0.118);
      this.faceGroup.add(brow);
      this.brows.push(brow);
    }
    this.mouth = new THREE.Mesh(this.assets.mouthGeo, this.assets.mouthMat);
    this.mouth.position.set(0, -0.056, -0.114);
    this.faceGroup.add(this.mouth);

    // 5. ARTICULATED ARMS (4 draw calls total for both arms using pooled upperArmGeo + merged forearm/cuff/mitten!)
    const shirtMat = getMat(shirt, 0.78, 0.04);
    this.leftArm = this._buildArm(-1, shirtMat, shirt, skin, cuffCol);
    this.rightArm = this._buildArm(1, shirtMat, shirt, skin, cuffCol);
    this.torsoPivot.add(this.leftArm.shoulder);
    this.torsoPivot.add(this.rightArm.shoulder);

    // Shared slacking phone prop
    this.phoneProp = new THREE.Mesh(this.assets.phoneGeo, this.assets.phoneMat);
    this.phoneProp.position.set(0, -0.22, -0.03);
    this.phoneProp.rotation.x = -0.7;
    this.phoneProp.visible = false;
    this.rightArm.forearm.add(this.phoneProp);
  }

  _appendHairEntries(entries, style, hairCol, wearsHat) {
    const hairHi = darkenHex(hairCol, 1.12);
    const capGeo = new THREE.SphereGeometry(0.136, 16, 12, 0, Math.PI * 2, 0, Math.PI * 0.50);
    entries.push({ geometry: capGeo, matrix: mat4(0, 0.026, 0.014, -0.08, 0, 0, 0.96, 1.03, 1.0), color: hairCol });
    capGeo.dispose();

    // Sculpted sideburns for natural hairline framing
    const burnGeo = new THREE.CapsuleGeometry(0.014, 0.05, 3, 6);
    for (const side of [-1, 1]) {
      entries.push({ geometry: burnGeo, matrix: mat4(side * 0.114, 0.02, -0.02), color: hairCol });
    }
    burnGeo.dispose();

    if (style === "curly") {
      const puffGeo = new THREE.SphereGeometry(0.046, 8, 8);
      for (let i = 0; i < 9; i++) {
        const a = (i / 9) * Math.PI * 2;
        entries.push({
          geometry: puffGeo,
          matrix: mat4(Math.sin(a) * 0.095, 0.095 + (i % 2) * 0.022, Math.cos(a) * 0.088),
          color: i % 2 === 0 ? hairCol : hairHi,
        });
      }
      puffGeo.dispose();
    } else if (style === "bob") {
      const lockGeo = new THREE.CapsuleGeometry(0.032, 0.14, 5, 8);
      for (const side of [-1, 1]) {
        entries.push({ geometry: lockGeo, matrix: mat4(side * 0.115, -0.01, 0.028, 0, 0, side * 0.08, 0.8, 1.0, 1.5), color: hairCol });
      }
      const backGeo = new THREE.CapsuleGeometry(0.068, 0.12, 5, 10);
      entries.push({ geometry: backGeo, matrix: mat4(0, -0.015, 0.098, 0, 0, 0, 1.65, 1.0, 0.72), color: hairCol });
      lockGeo.dispose();
      backGeo.dispose();
    } else if (style === "bun") {
      const bunGeo = new THREE.SphereGeometry(0.056, 10, 10);
      const bandGeo = new THREE.TorusGeometry(0.042, 0.008, 6, 12);
      entries.push({ geometry: bunGeo, matrix: mat4(0, 0.112, 0.112), color: hairCol });
      entries.push({ geometry: bandGeo, matrix: mat4(0, 0.096, 0.088, 0.65, 0, 0), color: "#334155" });
      bunGeo.dispose();
      bandGeo.dispose();
    } else if (style === "parted" && !wearsHat) {
      const swoopGeo = new THREE.CapsuleGeometry(0.026, 0.12, 4, 8);
      entries.push({ geometry: swoopGeo, matrix: mat4(0.024, 0.116, -0.055, 0, 0.12, Math.PI / 2 - 0.18, 1.0, 1.0, 1.3), color: hairHi });
      swoopGeo.dispose();
    }
  }

  _appendAccessoryEntries(entries, emissives, kind, accentHex) {
    if (!kind) return;
    if (kind === "specs") {
      const ringGeo = new THREE.TorusGeometry(0.028, 0.0042, 6, 16);
      const bridgeGeo = new THREE.BoxGeometry(0.032, 0.0045, 0.0045);
      const armGeo = new THREE.BoxGeometry(0.004, 0.004, 0.12);
      for (const side of [-1, 1]) {
        entries.push({ geometry: ringGeo, matrix: mat4(side * 0.043, 0.018, -0.132), color: "#1e293b" });
        entries.push({ geometry: armGeo, matrix: mat4(side * 0.098, 0.022, -0.068, 0, side * 0.22, 0), color: "#1e293b" });
      }
      entries.push({ geometry: bridgeGeo, matrix: mat4(0, 0.022, -0.132), color: "#1e293b" });
      [ringGeo, bridgeGeo, armGeo].forEach((g) => g.dispose());
    } else if (kind === "beanie") {
      const domeGeo = new THREE.SphereGeometry(0.146, 14, 10, 0, Math.PI * 2, 0, Math.PI * 0.48);
      const cuffGeo = new THREE.TorusGeometry(0.135, 0.019, 8, 20);
      const pomGeo = new THREE.SphereGeometry(0.034, 8, 8);
      entries.push({ geometry: domeGeo, matrix: mat4(0, 0.05, 0.008), color: accentHex });
      entries.push({ geometry: cuffGeo, matrix: mat4(0, 0.072, 0.008, Math.PI / 2, 0, 0), color: darkenHex(accentHex, 0.84) });
      entries.push({ geometry: pomGeo, matrix: mat4(0, 0.20, 0.01), color: "#f8fafc" });
      [domeGeo, cuffGeo, pomGeo].forEach((g) => g.dispose());
    } else if (kind === "crown") {
      const bandGeo = new THREE.CylinderGeometry(0.092, 0.084, 0.044, 12);
      const tipGeo = new THREE.ConeGeometry(0.019, 0.048, 5);
      entries.push({ geometry: bandGeo, matrix: mat4(0, 0.165, 0), color: "#facc15" });
      for (let i = 0; i < 5; i++) {
        const a = (i / 5) * Math.PI * 2;
        entries.push({ geometry: tipGeo, matrix: mat4(Math.sin(a) * 0.075, 0.205, Math.cos(a) * 0.075), color: "#fde047" });
      }
      [bandGeo, tipGeo].forEach((g) => g.dispose());
    } else if (kind === "chef") {
      const bandGeo = new THREE.CylinderGeometry(0.105, 0.105, 0.07, 14);
      const puffGeo = new THREE.SphereGeometry(0.068, 10, 10);
      entries.push({ geometry: bandGeo, matrix: mat4(0, 0.17, 0), color: "#ffffff" });
      for (let i = 0; i < 4; i++) {
        const a = (i / 4) * Math.PI * 2;
        entries.push({ geometry: puffGeo, matrix: mat4(Math.sin(a) * 0.05, 0.23, Math.cos(a) * 0.05), color: "#fefce8" });
      }
      [bandGeo, puffGeo].forEach((g) => g.dispose());
    } else if (kind === "halo") {
      const haloGeo = new THREE.TorusGeometry(0.11, 0.010, 8, 22);
      emissives.push({ geometry: haloGeo, matrix: mat4(0, 0.225, 0, Math.PI / 2, 0, 0), color: "#fde047" });
      haloGeo.dispose();
    } else if (kind === "bow") {
      const wingGeo = new THREE.ConeGeometry(0.022, 0.05, 4);
      entries.push({ geometry: wingGeo, matrix: mat4(0.075, 0.13, -0.05, 0, 0, Math.PI / 2 - 0.35), color: accentHex });
      entries.push({ geometry: wingGeo, matrix: mat4(0.108, 0.12, -0.05, 0, 0, -Math.PI / 2 - 0.35), color: accentHex });
      wingGeo.dispose();
    }
  }

  _appendModelHeadGear(entries, emissives, family, existingAccessory) {
    if (family === "claude" && existingAccessory !== "specs") {
      const ringGeo = new THREE.TorusGeometry(0.027, 0.0038, 6, 16);
      const bridgeGeo = new THREE.BoxGeometry(0.032, 0.004, 0.004);
      for (const side of [-1, 1]) {
        entries.push({ geometry: ringGeo, matrix: mat4(side * 0.043, 0.018, -0.132), color: "#d97706" });
      }
      entries.push({ geometry: bridgeGeo, matrix: mat4(0, 0.022, -0.132), color: "#d97706" });
      [ringGeo, bridgeGeo].forEach((g) => g.dispose());
    } else if (family === "codex") {
      const earGeo = new THREE.CylinderGeometry(0.028, 0.028, 0.018, 10);
      const micGeo = new THREE.CapsuleGeometry(0.005, 0.095, 3, 6);
      entries.push({ geometry: earGeo, matrix: mat4(0.136, 0, 0, 0, 0, Math.PI / 2), color: "#0f172a" });
      entries.push({ geometry: micGeo, matrix: mat4(0.108, -0.044, -0.072, Math.PI / 2, 0.45, 0), color: "#10b981" });
      [earGeo, micGeo].forEach((g) => g.dispose());
    } else if (family === "gemini") {
      const starGeo = new THREE.OctahedronGeometry(0.022, 0);
      emissives.push({ geometry: starGeo, matrix: mat4(0.15, 0.15, -0.04, 0, 0, 0, 1.0, 1.35, 0.6), color: "#c4b5fd" });
      starGeo.dispose();
    } else if (family === "deepseek") {
      const bandGeo = new THREE.TorusGeometry(0.144, 0.015, 8, 22, Math.PI);
      const cupGeo = new THREE.CylinderGeometry(0.046, 0.044, 0.034, 14);
      const padGeo = new THREE.TorusGeometry(0.036, 0.010, 6, 14);
      const ringGeo = new THREE.TorusGeometry(0.036, 0.0055, 6, 16);
      entries.push({ geometry: bandGeo, matrix: mat4(0, 0.02, 0.005), color: "#0f172a" });
      for (const side of [-1, 1]) {
        entries.push({ geometry: cupGeo, matrix: mat4(side * 0.144, 0, 0.005, 0, 0, Math.PI / 2), color: "#1e293b" });
        entries.push({ geometry: padGeo, matrix: mat4(side * 0.128, 0, 0.005, 0, Math.PI / 2, 0), color: "#0b111c" });
        emissives.push({ geometry: ringGeo, matrix: mat4(side * 0.161, 0, 0.005, 0, Math.PI / 2, 0), color: "#38bdf8" });
      }
      [bandGeo, cupGeo, padGeo, ringGeo].forEach((g) => g.dispose());
    }
  }

  _buildArm(side, shirtMat, shirtCol, skinCol, cuffCol) {
    const shoulder = new THREE.Group();
    shoulder.position.set(side * 0.215, 0.40, -0.01);

    const upper = new THREE.Mesh(this.assets.upperArmGeo, shirtMat);
    upper.matrixAutoUpdate = false;
    upper.updateMatrix();
    shoulder.add(upper);

    const forearm = new THREE.Group();
    forearm.position.set(0, -0.225, 0);
    shoulder.add(forearm);

    const forearmGeo = buildForearmMerged(this.assets, side, shirtCol, skinCol, cuffCol);
    const lowerMesh = new THREE.Mesh(forearmGeo, this.assets.bodyMat);
    lowerMesh.matrixAutoUpdate = false;
    lowerMesh.updateMatrix();
    forearm.add(lowerMesh);

    return { shoulder, forearm };
  }

  _syncInstancedChair(angle, empty) {
    if (!this.chairHook) return;
    const angleChanged = Math.abs(angle - this._lastChairAngle) > 0.0008;
    const emptyChanged = empty !== this._lastEmpty;
    if (angleChanged || emptyChanged) {
      this._lastChairAngle = angle;
      _tmpPos.set(this.chairHook.worldX, 0, this.chairHook.worldZ);
      _tmpEuler.set(0, this.chairHook.rotY + angle, 0, "YXZ");
      _tmpQuat.setFromEuler(_tmpEuler);
      if (angleChanged) {
        _tmpMat.compose(_tmpPos, _tmpQuat, _tmpScale);
        this.chairHook.swivelMesh.setMatrixAt(this.chairHook.index, _tmpMat);
        this.chairHook.swivelDirty();
      }
      if (this.chairHook.lowerMesh) {
        _tmpMat.compose(_tmpPos, _tmpQuat, empty ? _zeroScale : _tmpScale);
        this.chairHook.lowerMesh.setMatrixAt(this.chairHook.index, _tmpMat);
        this.chairHook.lowerDirty();
      }
    }
    if (emptyChanged) {
      this._lastEmpty = empty;
      _tmpPos.set(this.chairHook.boxWorldX, 0.76, this.chairHook.boxWorldZ);
      _tmpEuler.set(0, this.chairHook.rotY, 0, "YXZ");
      _tmpQuat.setFromEuler(_tmpEuler);
      _tmpMat.compose(_tmpPos, _tmpQuat, empty ? _tmpScale : _zeroScale);
      this.chairHook.bankerMesh.setMatrixAt(this.chairHook.index, _tmpMat);
      this.chairHook.bankerDirty();
    }
  }

  applyMemberState(member) {
    this.member = member;
    const empty = member.state === "retired" || member.state === "gone";
    this.bodyGroup.visible = !empty;
    if (this.bankerBox) this.bankerBox.visible = empty;
    this._syncInstancedChair(this.spinAngle, empty);
  }

  triggerSlap(impulse = 1.0) {
    this.spinVel = (Math.random() > 0.5 ? 1 : -1) * (11.5 + Math.random() * 4.5) * impulse;
    this.recoil = 0.42;
    this.shockTimer = 1.4;
    this.panicTimer = 6.5;
  }

  update(dt, time, playerWorldPos, distSq = 0) {
    const empty = this.member.state === "retired" || this.member.state === "gone";

    // Chair spin damping (works even on empty chair!)
    if (Math.abs(this.spinVel) > 0.01) {
      this.spinAngle += this.spinVel * dt;
      this.spinVel *= Math.exp(-3.4 * dt);
    } else if (Math.abs(this.spinAngle) > 0.005) {
      this.spinAngle = THREE.MathUtils.lerp(this.spinAngle, 0, Math.min(1, dt * 2.2));
    }

    if (empty) {
      const a = this.spinAngle + Math.sin(time * 0.45) * 0.14;
      this.chairPivot.rotation.y = a;
      this._syncInstancedChair(a, true);
      return;
    }

    this.chairPivot.rotation.y = this.spinAngle;
    this._syncInstancedChair(this.spinAngle, false);

    // Distance-tiered animation & facial LOD (saves huge CPU + 5 draw calls/worker beyond 10m!)
    const showFace = distSq < 100; // 10m^2
    if (this.faceGroup.visible !== showFace) {
      this.faceGroup.visible = showFace;
    }

    // Beyond 26m and not spinning/shocked, skip per-frame skeleton updates
    if (distSq > 676 && this.shockTimer <= 0 && this.panicTimer <= 0 && Math.abs(this.spinVel) <= 0.01) {
      return;
    }

    this.recoil = Math.max(0, this.recoil - dt * 1.8);
    this.shockTimer = Math.max(0, this.shockTimer - dt);
    this.panicTimer = Math.max(0, this.panicTimer - dt);

    // Zero-alloc player distance check (only invert root matrix when within 4.5m!)
    let nearNow = false;
    if (distSq < 20.25) {
      _tmpLocal.copy(playerWorldPos);
      this.root.worldToLocal(_tmpLocal);
      nearNow = _tmpLocal.lengthSq() < 9.61; // 3.1m^2
    }
    if (nearNow && !this.bossNear && this.member.state === "waiting") {
      this.panicTimer = Math.max(this.panicTimer, 4.2);
    }
    this.bossNear = nearNow;

    const phase = (this.member.appearance?.phase || 0) * Math.PI * 2;
    const effectivelyWorking = this.member.state === "working" || this.panicTimer > 0;
    const blocked = this.member.state === "blocked" && this.panicTimer <= 0;
    const slacking = this.member.state === "waiting" && this.panicTimer <= 0;

    // 1. Torso posture + subtle breathing life
    const breath = Math.sin(time * 2.1 + phase) * 0.012;
    let targetTorsoX = -0.08 + breath;
    if (blocked) {
      targetTorsoX = -0.28 + breath;
    } else if (slacking) {
      targetTorsoX = 0.18 + breath;
    } else if (effectivelyWorking) {
      targetTorsoX = -0.14 - Math.sin(time * (this.panicTimer > 0 ? 18 : 7) + phase) * 0.025;
    }
    targetTorsoX += this.recoil * 0.75;
    this.torsoPivot.rotation.x = THREE.MathUtils.lerp(this.torsoPivot.rotation.x, targetTorsoX, Math.min(1, dt * 9));

    // 2. Arms & Phone prop
    this.phoneProp.visible = slacking;
    if (this.shockTimer > 0.7) {
      this.leftArm.shoulder.rotation.set(2.35, 0, -0.45);
      this.leftArm.forearm.rotation.set(0.45, 0, 0);
      this.rightArm.shoulder.rotation.set(2.35, 0, 0.45);
      this.rightArm.forearm.rotation.set(0.45, 0, 0);
    } else if (blocked) {
      this.leftArm.shoulder.rotation.set(1.15, -0.22, -0.14);
      this.leftArm.forearm.rotation.set(1.55, 0, 0);
      this.rightArm.shoulder.rotation.set(1.15, 0.22, 0.14);
      this.rightArm.forearm.rotation.set(1.55, 0, 0);
    } else if (slacking) {
      this.leftArm.shoulder.rotation.set(0.28, 0, -0.08);
      this.leftArm.forearm.rotation.set(1.05, 0, 0);
      this.rightArm.shoulder.rotation.set(0.58, 0.25, 0.10);
      this.rightArm.forearm.rotation.set(1.38 + Math.sin(time * 2.2 + phase) * 0.05, 0, 0);
    } else {
      const spd = this.panicTimer > 0 ? 28 : 13;
      const amp = this.panicTimer > 0 ? 0.14 : 0.07;
      this.leftArm.shoulder.rotation.set(0.46 + Math.sin(time * spd + phase) * amp, -0.14, -0.06);
      this.leftArm.forearm.rotation.set(1.08 + Math.cos(time * spd + phase) * amp, 0, 0);
      this.rightArm.shoulder.rotation.set(0.46 + Math.cos(time * spd + phase + 1.1) * amp, 0.14, 0.06);
      this.rightArm.forearm.rotation.set(1.08 + Math.sin(time * spd + phase + 1.1) * amp, 0, 0);
    }

    // 3. Head tracking (glances up smoothly at player when nearby!)
    let targetYaw = Math.sin(time * 0.9 + phase) * 0.08;
    let targetPitch = blocked ? 0.35 : slacking ? 0.14 : 0.05;
    if (nearNow && this.shockTimer <= 0.6) {
      const dx = _tmpLocal.x;
      const dy = _tmpLocal.y - 1.28;
      const dz = _tmpLocal.z;
      const rawYaw = Math.atan2(-dx, -dz);
      targetYaw = THREE.MathUtils.clamp(rawYaw, -2.15, 2.15);
      const horiz = Math.max(0.4, Math.hypot(dx, dz));
      targetPitch = THREE.MathUtils.clamp(-Math.atan2(dy, horiz), -0.58, 0.42);
    }
    this.neckPivot.rotation.y = THREE.MathUtils.lerp(this.neckPivot.rotation.y, targetYaw, Math.min(1, dt * 8.5));
    this.neckPivot.rotation.x = THREE.MathUtils.lerp(this.neckPivot.rotation.x, targetPitch, Math.min(1, dt * 8.5));

    // 4. Facial expressions + natural periodic eye blinking (only when face LOD visible)
    if (showFace) {
      this._blinkTimer -= dt;
      if (this._blinkTimer <= 0) {
        this._blinkDur = 0.11;
        this._blinkTimer = 2.8 + Math.random() * 3.4;
      }
      if (this._blinkDur > 0) this._blinkDur = Math.max(0, this._blinkDur - dt);
      const blinkScaleY = this._blinkDur > 0 ? 0.12 : 1.0;

      const eyeScale = this.shockTimer > 0 ? 1.38 : nearNow ? 1.18 : 1.0;
      for (let i = 0; i < 2; i++) {
        this.eyeSockets[i].scale.set(eyeScale, eyeScale * blinkScaleY, eyeScale);
      }
      this.brows[0].rotation.z = blocked ? 0.28 : this.shockTimer > 0 ? 0.32 : nearNow ? 0.14 : 0;
      this.brows[1].rotation.z = blocked ? -0.28 : this.shockTimer > 0 ? -0.32 : nearNow ? -0.14 : 0;
      if (this.shockTimer > 0) {
        this.mouth.scale.set(0.75, 2.5, 1.0);
      } else if (nearNow) {
        this.mouth.scale.set(0.85, 0.85, 1.0);
      } else {
        this.mouth.scale.set(1.0, 1.0, 1.0);
      }
    }
  }
}
