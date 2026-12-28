// Walkable Three.js office floor with instanced architecture/chairs, PMREM studio IBL, and pooled particles.

import * as THREE from "./vendor/three.module.min.js";
import { OfficeWorkerRig, getSharedCharacterAssets } from "./characters.js";
import {
  BayShowcaseDisplay,
  HeadroomTvDisplay,
  KanbanWhiteboardDisplay,
  WorkerMonitorDisplay,
  clearDisplayQueue,
  createOpenSeatTexture,
  createSignTexture,
  flushDisplayQueue,
} from "./monitors.js";
import {
  InstancedBatchBuilder,
  SignAtlas,
  createOfficeEnvironment,
  createPBRMaterials,
  mergeColoredGeometries,
} from "./pbr.js";

const CEILING_Y = 3.45;
const EYE_Y = 1.62;
const HALL_HALF_W = 2.6;
const BAY_DEPTH = 10.0;
const BAY_SPAN = 9.4;
const BAY_GAP = 0.6;
const DOOR_HALF_W = 1.55;
const PLAYER_RADIUS = 0.38;

const STICKY_COLORS = ["#fef08a", "#fca5a5", "#93c5fd", "#86efac", "#fdba74"];
const MAX_STICKY_PARTICLES = 28;
const ANIM_SHADOW_INTERVAL = 0.16;
const DUST_MOTE_COUNT = 160;
const DUST_SPAN = 16;
const DUST_HALF_SPAN = 8;
const DUST_Y_MIN = 0.15;
const DUST_Y_SPAN = 3.2;

function nearestTroffer(troffers, pos) {
  let best = null;
  let bestD2 = Infinity;
  for (let i = 0; i < troffers.length; i++) {
    const t = troffers[i];
    const dx = t.x - pos.x;
    const dz = t.z - pos.z;
    const d2 = dx * dx + dz * dz;
    if (d2 < bestD2) {
      bestD2 = d2;
      best = t;
    }
  }
  return best;
}

// Reusable scratch math objects (zero GC allocations per frame!)
const _scratchForward = new THREE.Vector3();
const _scratchDelta = new THREE.Vector3();
const _scratchMove = new THREE.Vector3();
const _scratchEuler = new THREE.Euler(0, 0, 0, "YXZ");
const _scratchMat = new THREE.Matrix4();
const _scratchPos = new THREE.Vector3();
const _scratchQuat = new THREE.Quaternion();
const _scratchScale = new THREE.Vector3(1, 1, 1);
const _scratchZero = new THREE.Vector3(0, 0, 0);
const _scratchCol = new THREE.Color();
const _scratchRight = new THREE.Vector3();
const _scratchTarget = new THREE.Vector3();
const _upAxis = new THREE.Vector3(0, 1, 0);

// Non-shadow tactical flashlight uses an aliased constructor; only hallSpot/baySpot cast shadows.
const SpotLightCtor = THREE.SpotLight;

function ballastSag(elapsed, phase) {
  // Deterministic fluorescent ballast hum with an occasional smooth voltage sag (never rapid strobe).
  const t = elapsed + phase;
  let level = 0.965 + 0.035 * Math.sin(t * 1.9) + 0.012 * Math.sin(t * 6.7 + 1.3);
  const period = 5.8;
  const u = ((t % period) + period) % period;
  if (u < 0.95) {
    const envelope = Math.sin((u / 0.95) * Math.PI);
    const dip = 0.44 + 0.10 * Math.sin(t * 0.27 + 0.8);
    level *= 1 - envelope * envelope * dip;
  }
  return Math.max(0.42, Math.min(1.0, level));
}

function buildSharedPrimitives() {
  const unitBox = new THREE.BoxGeometry(1, 1, 1);
  const unitPlane = new THREE.PlaneGeometry(1, 1);
  const cyl10 = new THREE.CylinderGeometry(0.5, 0.5, 1, 10);
  const potGeo = new THREE.CylinderGeometry(0.062, 0.045, 0.105, 12);
  const mugGeo = new THREE.CylinderGeometry(0.036, 0.032, 0.082, 12);
  const beaconGeo = new THREE.CylinderGeometry(0.065, 0.075, 0.11, 12);
  const pillarGeo = new THREE.CylinderGeometry(0.06, 0.18, 1.7, 10, 1, true);
  const diamondGeo = new THREE.OctahedronGeometry(0.16, 0);

  // Sculpted 6-frond potted desk plant
  const leaf = new THREE.SphereGeometry(0.055, 7, 6);
  const entries = [];
  for (let i = 0; i < 6; i++) {
    const a = (i / 6) * Math.PI * 2;
    const m = new THREE.Matrix4();
    const q = new THREE.Quaternion().setFromEuler(new THREE.Euler(0.45, a, 0, "YXZ"));
    m.compose(
      new THREE.Vector3(Math.sin(a) * 0.042, 0.048 + (i % 2) * 0.024, Math.cos(a) * 0.042),
      q,
      new THREE.Vector3(0.55, 0.25, 1.45),
    );
    entries.push({ geometry: leaf, matrix: m, color: i % 2 === 0 ? "#2e8b57" : "#226b44" });
  }
  const centerLeaf = new THREE.Matrix4().compose(
    new THREE.Vector3(0, 0.09, 0),
    new THREE.Quaternion(),
    new THREE.Vector3(0.7, 1.1, 0.7),
  );
  entries.push({ geometry: leaf, matrix: centerLeaf, color: "#3aa368" });
  const plantFoliage = mergeColoredGeometries(entries);
  leaf.dispose();

  // Architectural floor fiddle-leaf fig tree in sleek charcoal planter (1 instanced draw call for all bays!)
  const planterPot = new THREE.CylinderGeometry(0.24, 0.19, 0.42, 14);
  const soil = new THREE.CylinderGeometry(0.22, 0.22, 0.02, 12);
  const trunk = new THREE.CylinderGeometry(0.026, 0.038, 0.92, 8);
  const figLeaf = new THREE.SphereGeometry(0.16, 8, 6);
  const treeEntries = [
    { geometry: planterPot, matrix: new THREE.Matrix4().makeTranslation(0, 0.21, 0), color: "#1d2534" },
    { geometry: soil, matrix: new THREE.Matrix4().makeTranslation(0, 0.415, 0), color: "#3b2c20" },
    { geometry: trunk, matrix: new THREE.Matrix4().makeTranslation(0, 0.85, 0), color: "#5c4028" },
  ];
  for (let tier = 0; tier < 3; tier++) {
    const n = tier === 2 ? 4 : 6;
    const ty = 1.05 + tier * 0.24;
    const rad = 0.26 - tier * 0.06;
    for (let i = 0; i < n; i++) {
      const a = (i / n) * Math.PI * 2 + tier * 0.55;
      const m = new THREE.Matrix4().compose(
        new THREE.Vector3(Math.sin(a) * rad, ty, Math.cos(a) * rad),
        new THREE.Quaternion().setFromEuler(new THREE.Euler(0.35, a, 0, "YXZ")),
        new THREE.Vector3(0.75, 0.22, 1.35),
      );
      treeEntries.push({ geometry: figLeaf, matrix: m, color: (i + tier) % 2 === 0 ? "#246b45" : "#2f8556" });
    }
  }
  const floorTreeGeo = mergeColoredGeometries(treeEntries);
  [planterPot, soil, trunk, figLeaf].forEach((g) => g.dispose());

  // Architect desk lamp
  const lBase = new THREE.CylinderGeometry(0.068, 0.072, 0.016, 12);
  const lStem = new THREE.CylinderGeometry(0.008, 0.009, 0.34, 8);
  const lArm = new THREE.CylinderGeometry(0.007, 0.007, 0.18, 8);
  const lShade = new THREE.ConeGeometry(0.065, 0.095, 12, 1, false);
  const deskLampGeo = mergeColoredGeometries([
    { geometry: lBase, matrix: new THREE.Matrix4().makeTranslation(0, 0.008, 0), color: "#192130" },
    { geometry: lStem, matrix: new THREE.Matrix4().compose(new THREE.Vector3(0, 0.17, 0.015), new THREE.Quaternion().setFromEuler(new THREE.Euler(-0.14, 0, 0)), new THREE.Vector3(1, 1, 1)), color: "#d4a853" },
    { geometry: lArm, matrix: new THREE.Matrix4().compose(new THREE.Vector3(0, 0.355, -0.055), new THREE.Quaternion().setFromEuler(new THREE.Euler(1.15, 0, 0)), new THREE.Vector3(1, 1, 1)), color: "#d4a853" },
    { geometry: lShade, matrix: new THREE.Matrix4().compose(new THREE.Vector3(0, 0.34, -0.125), new THREE.Quaternion().setFromEuler(new THREE.Euler(0.32, 0, 0)), new THREE.Vector3(1, 1, 1)), color: "#1c2536" },
  ]);
  [lBase, lStem, lArm, lShade].forEach((g) => g.dispose());

  const geos = { unitBox, unitPlane, cyl10, potGeo, mugGeo, beaconGeo, pillarGeo, diamondGeo, plantFoliage, floorTreeGeo, deskLampGeo };
  for (const g of Object.values(geos)) g.userData.shared = true;
  return geos;
}

function makeScreenMaterial(map) {
  // Anti-glare OLED display glass: dark glass body prevents ambient gray washout,
  // emissiveMap drives pure screen contrast, and matte roughness prevents PointLight hotspots.
  return new THREE.MeshStandardMaterial({
    color: "#060910",
    map,
    emissiveMap: map,
    emissive: new THREE.Color("#ffffff"),
    emissiveIntensity: 1.06,
    roughness: 0.36,
    metalness: 0.02,
    envMapIntensity: 0.32,
  });
}

function makeWhiteboardMaterial(map) {
  return new THREE.MeshStandardMaterial({
    map,
    roughness: 0.24,
    metalness: 0.04,
    envMapIntensity: 1.15,
  });
}

export class OfficeScene {
  constructor(canvas, audio, callbacks) {
    this.canvas = canvas;
    this.audio = audio;
    this.callbacks = callbacks;

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color("#141c24");
    this.scene.fog = new THREE.Fog("#141c24", 11, 44);

    this.camera = new THREE.PerspectiveCamera(70, window.innerWidth / window.innerHeight, 0.08, 100);
    this.camera.rotation.order = "YXZ";

    this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true, powerPreference: "high-performance" });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(window.innerWidth, window.innerHeight);
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.renderer.shadowMap.autoUpdate = false;
    this.renderer.shadowMap.needsUpdate = true;
    this.renderer.toneMapping = THREE.AgXToneMapping;
    this.renderer.toneMappingExposure = 0.96;

    // Studio Severance HDRI environment map (gives glass, mullions, chrome & monitors physical reflections!)
    this.envRT = createOfficeEnvironment(this.renderer);
    this.scene.environment = this.envRT.texture;

    // Shared procedural PBR materials & primitive geometries
    const pbr = createPBRMaterials(this.renderer);
    this.mats = pbr.mats;
    this._maxAniso = pbr.maxAniso;
    this._pbrTextures = new Set(pbr.textures);
    this._carpetMaps = pbr.carpetMaps;
    this._ceilMaps = pbr.ceilMaps;
    this.geos = buildSharedPrimitives();
    this.charAssets = getSharedCharacterAssets();
    this.foliageMat = new THREE.MeshStandardMaterial({
      vertexColors: true,
      roughness: 0.55,
      metalness: 0.02,
      envMapIntensity: 0.75,
    });
    this.lampMat = new THREE.MeshStandardMaterial({
      vertexColors: true,
      roughness: 0.28,
      metalness: 0.72,
      envMapIntensity: 1.45,
    });
    this.sharedMats = new Set([
      ...Object.values(this.mats),
      this.foliageMat,
      this.lampMat,
      this.charAssets.chairMat,
      this.charAssets.bankerMat,
      this.charAssets.bodyMat,
      this.charAssets.eyeMat,
      this.charAssets.emissiveMat,
      this.charAssets.mouthMat,
      this.charAssets.phoneMat,
    ]);

    this.hemiLight = new THREE.HemisphereLight("#8fb2be", "#0a121a", 0.15);
    this.scene.add(this.hemiLight);

    this.sunLight = new THREE.DirectionalLight("#c5dceb", 0.72);
    this.sunLight.position.set(11, 13, 9);
    this.sunLight.castShadow = true;
    this.sunLight.shadow.mapSize.set(2048, 2048);
    this.sunLight.shadow.camera.left = -15;
    this.sunLight.shadow.camera.right = 15;
    this.sunLight.shadow.camera.top = 15;
    this.sunLight.shadow.camera.bottom = -15;
    this.sunLight.shadow.camera.near = 1;
    this.sunLight.shadow.camera.far = 42;
    this.sunLight.shadow.bias = -0.0003;
    this.sunLight.shadow.normalBias = 0.022;
    this.sunLight.shadow.radius = 3.0;
    this.scene.add(this.sunLight);
    this.scene.add(this.sunLight.target);
    this._lastShadowSnapX = 9999;
    this._lastShadowSnapZ = 9999;

    this.hallSpot = new THREE.SpotLight("#d8f0ec", 28, 18, 1.04, 0.72, 1.72);
    this.hallSpot.position.set(0, CEILING_Y - 0.14, 0);
    this.baySpot = new THREE.SpotLight("#d8f0ec", 28, 19, 1.08, 0.72, 1.68);
    this.baySpot.position.set(-5, CEILING_Y - 0.14, -5);
    for (const [spot, far] of [[this.hallSpot, 16], [this.baySpot, 17]]) {
      spot.castShadow = true;
      spot.shadow.mapSize.set(1024, 1024);
      spot.shadow.camera.near = 0.25;
      spot.shadow.camera.far = far;
      spot.shadow.bias = -0.0004;
      spot.shadow.normalBias = 0.02;
      spot.shadow.radius = 3.2;
      this.scene.add(spot);
      this.scene.add(spot.target);
    }

    this.bayAccentLight = new THREE.PointLight("#dcebff", 2.2, 15, 1.75);
    this.bayAccentLight.position.set(0, 2.7, 0);
    this.scene.add(this.bayAccentLight);

    this.flashlightOn = false;
    this.flashlight = new SpotLightCtor("#e8f4ff", 0, 18, 0.44, 0.58, 1.55);
    this.flashlight.castShadow = false;
    this.flashlight.position.set(0, EYE_Y, 0);
    this.scene.add(this.flashlight);
    this.scene.add(this.flashlight.target);

    this._hallTroffers = [];
    this._bayTroffers = [];
    this._activeHallTroffer = null;
    this._activeBayTroffer = null;
    this._shadowAnimTimer = 0;

    this.worldGroup = new THREE.Group();
    this.scene.add(this.worldGroup);

    // Pooled instanced sticky-note burst particles (1 draw call, zero allocation on slap!)
    this.particlePool = new THREE.InstancedMesh(this.geos.unitPlane, this.mats.stickyNote, MAX_STICKY_PARTICLES);
    this.particlePool.frustumCulled = false;
    this.particlePool.matrixAutoUpdate = false;
    this.particlePool.updateMatrix();
    this.particleState = [];
    for (let i = 0; i < MAX_STICKY_PARTICLES; i++) {
      this.particlePool.setMatrixAt(i, _scratchMat.compose(_scratchPos.set(0, -10, 0), _scratchQuat.identity(), _scratchZero));
      this.particlePool.setColorAt(i, _scratchCol.set(STICKY_COLORS[i % STICKY_COLORS.length]));
      this.particleState.push({
        active: false,
        pos: new THREE.Vector3(),
        vel: new THREE.Vector3(),
        rot: new THREE.Euler(),
        rotVel: new THREE.Vector3(),
        life: 0,
      });
    }
    this.particlePool.instanceMatrix.needsUpdate = true;
    this.particlePool.instanceColor.needsUpdate = true;
    this.particlePool.visible = false;
    this.scene.add(this.particlePool);
    this._activeParticleCount = 0;

    // Pooled drifting dust motes wrapped seamlessly around the player (1 draw call, zero per-frame GC).
    this._dustMat = this.mats.dustMote || this.mats.glowHalo;
    this._dustMesh = new THREE.InstancedMesh(this.geos.unitPlane, this._dustMat, DUST_MOTE_COUNT);
    this._dustMesh.frustumCulled = false;
    this._dustMesh.matrixAutoUpdate = false;
    this._dustMesh.updateMatrix();
    this._dustMesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    this._dustBase = new Float32Array(DUST_MOTE_COUNT * 3);
    this._dustPhase = new Float32Array(DUST_MOTE_COUNT * 2);
    let dustSeed = 0x1f123bb5;
    const dustRand = () => {
      dustSeed = (dustSeed + 0x6d2b79f5) >>> 0;
      let t = dustSeed;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
    for (let i = 0; i < DUST_MOTE_COUNT; i++) {
      this._dustBase[i * 3] = dustRand() * DUST_SPAN;
      this._dustBase[i * 3 + 1] = DUST_Y_MIN + dustRand() * DUST_Y_SPAN;
      this._dustBase[i * 3 + 2] = dustRand() * DUST_SPAN;
      this._dustPhase[i * 2] = dustRand() * Math.PI * 2;
      this._dustPhase[i * 2 + 1] = dustRand();
      _scratchMat.compose(_scratchPos.set(0, -20, 0), _scratchQuat.identity(), _scratchZero);
      this._dustMesh.setMatrixAt(i, _scratchMat);
    }
    this._dustMesh.instanceMatrix.needsUpdate = true;
    this.scene.add(this._dustMesh);

    // First-person hands + optional coffee mug attached to camera
    this._buildFirstPersonRig();
    this.scene.add(this.camera);

    // World state
    this.colliders = [];
    this.desks = new Map();
    this.bays = new Map();
    this.interactables = [];
    this.headroomTv = new HeadroomTvDisplay();
    this.layoutSig = "";
    this.floorBounds = { minX: -14, maxX: 14, minZ: -36, maxZ: 12 };
    this.bayTeleports = [];
    this._pcLedMesh = null;
    this._screenGlowMesh = null;
    this._chairSwivelMesh = null;
    this._lowerBodyMesh = null;
    this._bankerBoxMesh = null;
    this._cameraLedIndices = [];
    this._cameraLedOn = null;
    this._chairSwivelNeedsUpload = false;
    this._lowerBodyNeedsUpload = false;
    this._bankerBoxNeedsUpload = false;
    this._blockedSignTex = createSignTexture("! BLOCKED", {
      bg: "#dc2626", fg: "#ffffff", width: 256, height: 64,
    });
    this._blockedSpriteMat = new THREE.SpriteMaterial({ map: this._blockedSignTex, transparent: true });
    this.sharedMats.add(this._blockedSpriteMat);
    this._beaconMat = new THREE.MeshStandardMaterial({
      color: "#ef4444",
      emissive: "#ef4444",
      emissiveIntensity: 2.0,
      roughness: 0.25,
    });
    this.sharedMats.add(this._beaconMat);

    // Fallback-safe cross-track materials (pbr.js adds these keys in a sibling track).
    this._ductMat = this.mats.ductSteel || this.mats.brushedSteel;
    this._ductKey = this.mats.ductSteel ? "ductSteel" : "brushedSteel";
    this._conduitKey = "conduitPipe";
    this._cameraLensKey = "cameraLens";
    this._scuffMat = this.mats.scuffDecal || this.mats.contactShadow;
    this._scuffKey = this.mats.scuffDecal ? "scuffDecal" : "contactShadow";
    this._exitRedMat = this.mats.exitSignRed || this._beaconMat;
    this._exitKey = "exitSignRed";
    this._exitBoxKey = "exitSignRedBox";
    this._flickerTileMat =
      this.mats.flickerLightTile && this.mats.flickerLightTile !== this.mats.lightTile
        ? this.mats.flickerLightTile
        : null;
    this._flickerTileBase = this._flickerTileMat ? this._flickerTileMat.emissiveIntensity : 0;
    this._attentionBeamMat = new THREE.MeshStandardMaterial({
      color: "#ef4444",
      emissive: "#ef4444",
      emissiveIntensity: 1.5,
      transparent: true,
      opacity: 0.30,
      depthWrite: false,
    });
    this.sharedMats.add(this._attentionBeamMat);

    // Player controller state
    this.playerPos = new THREE.Vector3(0, EYE_Y, 2.8);
    this.yaw = 0;
    this.pitch = -0.04;
    this.vel = new THREE.Vector3();
    this.keys = new Set();
    this.pointerLocked = false;
    this.bobTime = 0;
    this.inspecting = false;
    this.holdingCoffee = false;

    this.swingTimer = 0;
    this.swingSide = 1;
    this.cameraPunch = 0;
    this._glide = null;
    this.activeTarget = null;
    this._clock = new THREE.Clock();
    this._running = true;

    // Reusable minimap payload cache
    this._minimapWorkers = [];
    this._minimapBays = [];

    this._bindEvents();
  }

  _buildFirstPersonRig() {
    this.fpRig = new THREE.Group();
    const skin = new THREE.MeshStandardMaterial({ color: "#e2b38f", roughness: 0.62, metalness: 0.02 });
    const sleeve = new THREE.MeshStandardMaterial({ color: "#1d2738", roughness: 0.78, metalness: 0.05 });
    const cuff = new THREE.MeshStandardMaterial({ color: "#f1f5f9", roughness: 0.68, metalness: 0.02 });

    const makeHand = (side) => {
      const g = new THREE.Group();
      const arm = new THREE.Mesh(new THREE.CapsuleGeometry(0.045, 0.24, 6, 10), sleeve);
      arm.rotation.x = Math.PI / 2;
      arm.position.set(0, 0, 0.16);
      g.add(arm);
      const c = new THREE.Mesh(new THREE.CylinderGeometry(0.048, 0.048, 0.04, 10), cuff);
      c.rotation.x = Math.PI / 2;
      c.position.set(0, 0, 0.04);
      g.add(c);
      const palm = new THREE.Mesh(new THREE.BoxGeometry(0.088, 0.042, 0.108), skin);
      palm.position.set(0, 0, -0.04);
      g.add(palm);
      g.position.set(side * 0.34, -0.38, -0.42);
      return g;
    };

    this.fpLeft = makeHand(-1);
    this.fpRight = makeHand(1);
    this.fpRig.add(this.fpLeft, this.fpRight);

    this.coffeeMug = new THREE.Group();
    const cup = new THREE.Mesh(new THREE.CylinderGeometry(0.045, 0.038, 0.105, 14), this.mats.ceramic);
    const coffee = new THREE.Mesh(
      new THREE.CylinderGeometry(0.04, 0.04, 0.01, 12),
      new THREE.MeshStandardMaterial({ color: "#3b1f12", roughness: 0.16, metalness: 0.08 }),
    );
    coffee.position.y = 0.045;
    const handle = new THREE.Mesh(new THREE.TorusGeometry(0.026, 0.008, 6, 12), this.mats.ceramic);
    handle.position.set(0.045, 0, 0);
    this.coffeeMug.add(cup, coffee, handle);
    this.coffeeMug.position.set(-0.26, -0.22, -0.44);
    this.coffeeMug.visible = false;
    this.fpRig.add(this.coffeeMug);

    this.camera.add(this.fpRig);
  }

  _bindEvents() {
    window.addEventListener("resize", () => {
      this.camera.aspect = window.innerWidth / window.innerHeight;
      this.camera.updateProjectionMatrix();
      this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      this.renderer.setSize(window.innerWidth, window.innerHeight);
    });

    document.addEventListener("pointerlockchange", () => {
      this.pointerLocked = document.pointerLockElement === this.canvas;
      this.callbacks.onPointerLockChange?.(this.pointerLocked);
    });

    window.addEventListener("mousemove", (e) => {
      if (!this.pointerLocked || this.inspecting) return;
      const sens = 0.0021;
      this.yaw -= e.movementX * sens;
      this.pitch = THREE.MathUtils.clamp(this.pitch - e.movementY * sens, -1.2, 1.2);
    });

    let dragging = false;
    let lastX = 0;
    let lastY = 0;
    this.canvas.addEventListener("mousedown", (e) => {
      this.audio.unlock();
      if (this.inspecting) return;
      if (e.button === 0) {
        if (this.pointerLocked) {
          this.throwHands();
        } else {
          dragging = true;
          lastX = e.clientX;
          lastY = e.clientY;
          this.canvas.requestPointerLock?.();
        }
      }
    });
    window.addEventListener("mouseup", () => { dragging = false; });
    window.addEventListener("mousemove", (e) => {
      if (!dragging || this.pointerLocked || this.inspecting) return;
      this.yaw -= (e.clientX - lastX) * 0.004;
      this.pitch = THREE.MathUtils.clamp(this.pitch - (e.clientY - lastY) * 0.004, -1.2, 1.2);
      lastX = e.clientX;
      lastY = e.clientY;
    });

    window.addEventListener("keydown", (e) => {
      if (this.inspecting) return;
      if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA")) return;
      this.keys.add(e.code);
      if (e.code === "KeyF") {
        this.audio.unlock();
        this.throwHands();
      } else if (e.code >= "Digit1" && e.code <= "Digit9") {
        const idx = Number(e.code.slice(5)) - 1;
        this.teleportToBay(idx);
      } else if (e.code === "Digit0") {
        this.teleportToKitchenette();
      } else if (e.code === "KeyL") {
        this.audio.unlock();
        this.toggleFlashlight();
      }
    });

    window.addEventListener("keyup", (e) => {
      this.keys.delete(e.code);
    });
  }

  exitPointerLock() {
    if (document.pointerLockElement) {
      document.exitPointerLock?.();
    }
  }

  setInspecting(flag) {
    this.inspecting = flag;
    this.keys.clear();
    if (flag) this.exitPointerLock();
  }

  toggleCoffee() {
    this.holdingCoffee = !this.holdingCoffee;
    this.coffeeMug.visible = this.holdingCoffee;
    if (this.holdingCoffee) this.audio.playCoffee();
    return this.holdingCoffee;
  }

  toggleFlashlight() {
    this.flashlightOn = !this.flashlightOn;
    this.flashlight.intensity = this.flashlightOn ? 18 : 0;
    this.audio.playFlashlightClick?.();
    return this.flashlightOn;
  }

  teleportToBay(index) {
    const tp = this.bayTeleports[index];
    if (!tp) return false;
    this._glide = null;
    this.playerPos.copy(tp.pos);
    this.yaw = tp.yaw;
    this.pitch = -0.04;
    this._syncSunShadow(true);
    return true;
  }

  teleportToRoom(roomName) {
    const idx = this.bayTeleports.findIndex((t) => t.room === roomName);
    return idx >= 0 ? this.teleportToBay(idx) : false;
  }

  teleportToKitchenette() {
    this._glide = null;
    this.playerPos.set(0, EYE_Y, 4.4);
    this.yaw = Math.PI;
    this.pitch = -0.04;
    this._syncSunShadow(true);
  }

  glideToWorker(roomName, agentName) {
    const desk = this.desks.get(`${roomName}::${agentName}`);
    if (!desk) {
      const bay = this.bays.get(roomName);
      if (!bay) return false;
      const idx = this.bayTeleports.findIndex((t) => t.room === roomName);
      return idx >= 0 ? this.teleportToBay(idx) : false;
    }
    const bay = this.bays.get(roomName);
    const dirZ = bay ? (Math.sign(bay.centerZ - desk.worldPos.z) || 1) : 1;
    const endPos = new THREE.Vector3(desk.worldPos.x + 0.22, EYE_Y, desk.worldPos.z + dirZ * 1.48);
    const endYaw = Math.atan2(-(desk.worldPos.x - endPos.x), -(desk.worldPos.z - endPos.z));
    const dyaw = ((endYaw - this.yaw + Math.PI * 3) % (Math.PI * 2)) - Math.PI;
    this._glide = {
      startPos: this.playerPos.clone(),
      endPos,
      startYaw: this.yaw,
      endYaw: this.yaw + dyaw,
      startPitch: this.pitch,
      endPitch: -0.14,
      t: 0,
      dur: 0.42,
    };
    return true;
  }

  _addCollider(x, z, w, d) {
    this.colliders.push({
      minX: x - w / 2,
      maxX: x + w / 2,
      minZ: z - d / 2,
      maxZ: z + d / 2,
    });
  }

  _addStaticBox(batch, key, w, h, d, x, y, z, material, { collide = false, rotY = 0, color = null } = {}) {
    batch.addBox(key, this.geos.unitBox, material, w, h, d, x, y, z, rotY, {
      color,
      castShadow: true,
      receiveShadow: true,
    });
    if (collide) this._addCollider(x, z, w, d);
  }

  _addCreviceAO(batch, x, z, length, width, rotY) {
    // Strip lies flat on floor at y=0.007; local -Z edge touches wall (dark), +Z fades into carpet
    batch.addTRS("creviceAO", this.geos.unitPlane, this.mats.creviceAO, x, 0.007, z, -Math.PI / 2, rotY, 0, length, width, 1);
  }

  _addLocalBox(batch, key, cx, cz, rotY, lx, ly, lz, w, h, d, material, opts = { castShadow: true, receiveShadow: true }) {
    const cos = Math.cos(rotY);
    const sin = Math.sin(rotY);
    const wx = cx + lx * cos + lz * sin;
    const wz = cz - lx * sin + lz * cos;
    return batch.addBox(key, this.geos.unitBox, material, w, h, d, wx, ly, wz, rotY + (opts.rotY || 0), opts);
  }

  _addLocalTRS(batch, key, geo, cx, cz, rotY, lx, ly, lz, rx, ry, rz, sx, sy, sz, material, opts = {}) {
    const cos = Math.cos(rotY);
    const sin = Math.sin(rotY);
    const wx = cx + lx * cos + lz * sin;
    const wz = cz - lx * sin + lz * cos;
    return batch.addTRS(key, geo, material, wx, ly, wz, rx, rotY + ry, rz, sx, sy, sz, opts);
  }

  _addStaticPlane(w, h, x, y, z, rotY, material) {
    const mesh = new THREE.Mesh(this.geos.unitPlane, material);
    mesh.position.set(x, y, z);
    mesh.rotation.y = rotY;
    mesh.scale.set(w, h, 1);
    mesh.matrixAutoUpdate = false;
    mesh.updateMatrix();
    this.worldGroup.add(mesh);
    return mesh;
  }

  _addSign(signAtlas, text, opts, worldW, worldH, x, y, z, rotY) {
    if (signAtlas.addSignQuad(text, opts, worldW, worldH, x, y, z, rotY)) return;
    // Overflow fallback for extreme (>100 worker) floors
    const tex = createSignTexture(text, opts);
    this._addStaticPlane(worldW, worldH, x, y, z, rotY, makeScreenMaterial(tex));
  }

  _clearWorld() {
    // Keep persistent headroomTv queued across floor rebuilds so pending updates are never dropped.
    clearDisplayQueue(this.headroomTv);
    this.worldGroup.traverse((obj) => {
      // Release per-instance GPU matrix/color buffers without touching shared geometry or materials.
      if (obj.isInstancedMesh) {
        obj.dispose();
      }
      if (obj.geometry && !obj.isSprite && !obj.geometry.userData?.shared) {
        obj.geometry.dispose();
      }
      if (obj.material) {
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
        for (const m of mats) {
          if (m.map && !this._pbrTextures.has(m.map) && m.map !== this.headroomTv.texture && !m.map.userData?.shared) {
            m.map.dispose();
          }
          if (!this.sharedMats.has(m) && !m.userData?.shared) m.dispose();
        }
      }
    });
    while (this.worldGroup.children.length) {
      this.worldGroup.remove(this.worldGroup.children[0]);
    }
    this.colliders = [];
    this.desks.clear();
    this.bays.clear();
    this.interactables = [];
    this.bayTeleports = [];
    this._pcLedMesh = null;
    this._screenGlowMesh = null;
    this._chairSwivelMesh = null;
    this._lowerBodyMesh = null;
    this._bankerBoxMesh = null;
    this._cameraLedIndices = [];
    this._cameraLedOn = null;
    this._hallTroffers = [];
    this._bayTroffers = [];
    this._activeHallTroffer = null;
    this._activeBayTroffer = null;
    this._minimapWorkers = [];
    this._minimapBays = [];
  }

  syncSnapshot(snap) {
    const rooms = snap.rooms || [];
    const archived = snap.archived_rooms || [];
    const sig = JSON.stringify({
      rooms: rooms.map((r) => ({
        room: r.room,
        ultra: r.ultra,
        members: (r.members || []).map((m) => m.agent).sort(),
      })).sort((a, b) => a.room.localeCompare(b.room)),
      archived: archived.map((a) => a.archive_id || a.room).sort(),
    });

    let rebuilt = false;
    if (sig !== this.layoutSig) {
      const firstBuild = this.layoutSig === "";
      this.layoutSig = sig;
      rebuilt = true;
      this._rebuildFloor(rooms, archived);
      if (firstBuild) {
        if (snap.focus_room) {
          const idx = rooms.findIndex((r) => r.room === snap.focus_room);
          if (idx >= 0) this.teleportToBay(idx);
        } else if (rooms.length > 0) {
          this.playerPos.set(0, EYE_Y, 1.8);
          this.yaw = 0.28;
          this.pitch = -0.05;
        }
        this._syncSunShadow(true);
      }
    }

    let ledDirty = false;
    let glowDirty = false;
    let stateChanged = false;
    for (const room of rooms) {
      const bay = this.bays.get(room.room);
      if (bay) {
        bay.showcase.update(room, { immediate: rebuilt });
        bay.kanban?.update(room, { immediate: rebuilt });
      }
      for (const member of room.members || []) {
        const key = `${room.room}::${member.agent}`;
        const desk = this.desks.get(key);
        if (desk) {
          if (desk.member?.state !== member.state) stateChanged = true;
          desk.room = room;
          desk.member = member;
          desk.monitor.update(room, member, { immediate: rebuilt });
          desk.rig.applyMemberState(member);

          const ledHex =
            member.state === "working" ? "#22c55e"
            : member.state === "blocked" ? "#ef4444"
            : member.state === "waiting" ? "#f59e0b"
            : "#334155";
          if (desk.lastLedHex !== ledHex && this._pcLedMesh) {
            desk.lastLedHex = ledHex;
            this._pcLedMesh.setColorAt(desk.ledIdx, _scratchCol.set(ledHex));
            ledDirty = true;
            if (this._screenGlowMesh) {
              const glowHex =
                member.state === "working" ? "#38bdf8"
                : member.state === "blocked" ? "#f87171"
                : member.state === "waiting" ? "#fbbf24"
                : "#000000";
              this._screenGlowMesh.setColorAt(desk.glowIdx, _scratchCol.set(glowHex));
              glowDirty = true;
            }
          }

          desk.beacon.visible = member.state === "blocked";
          const att = member.attention;
          if (desk.attentionBeam) desk.attentionBeam.visible = Boolean(att);
          const attTag = att ? ` · ! ${att.label}` : "";
          desk.interactable.sub = `${member.lens ? `lens:${member.lens}` : member.role} · ${member.state.toUpperCase()}${attTag}`;
          desk.interactable.data = { room, member };
        }
      }
    }
    if (ledDirty && this._pcLedMesh?.instanceColor) this._pcLedMesh.instanceColor.needsUpdate = true;
    if (glowDirty && this._screenGlowMesh?.instanceColor) this._screenGlowMesh.instanceColor.needsUpdate = true;

    this.headroomTv.update(snap.headroom, snap.totals, { immediate: rebuilt });
    if (rebuilt || stateChanged) this.renderer.shadowMap.needsUpdate = true;
  }

  _rebuildFloor(rooms, archived) {
    this._clearWorld();

    const batch = new InstancedBatchBuilder();
    const signAtlas = new SignAtlas(this._maxAniso);
    const pendingRigs = [];

    const rowsCount = Math.max(1, Math.ceil(rooms.length / 2));
    const northZ = -(rowsCount * (BAY_SPAN + BAY_GAP) + 3.2);
    const southZ = 9.4;
    const totalLen = southZ - northZ;
    const centerZ = (northZ + southZ) / 2;
    const floorW = (HALL_HALF_W + BAY_DEPTH) * 2 + 2;

    this.floorBounds = {
      minX: -(HALL_HALF_W + BAY_DEPTH + 1),
      maxX: HALL_HALF_W + BAY_DEPTH + 1,
      minZ: northZ - 1,
      maxZ: southZ + 1,
    };

    // World-scaled PBR carpet & drop-ceiling T-grid tiling (zero UV stretching!)
    const repX = floorW / 1.6;
    const repZ = (totalLen + 2) / 1.6;
    this._carpetMaps.map.repeat.set(repX, repZ);
    this._carpetMaps.normalMap.repeat.set(repX, repZ);
    this._carpetMaps.roughnessMap.repeat.set(repX, repZ);
    this._ceilMaps.map.repeat.set(floorW / 2.4, (totalLen + 2) / 2.4);
    this._ceilMaps.normalMap.repeat.set(floorW / 2.4, (totalLen + 2) / 2.4);

    // Continuous refined carpet floor
    const floor = new THREE.Mesh(this.geos.unitPlane, this.mats.carpet);
    floor.rotation.x = -Math.PI / 2;
    floor.position.set(0, 0, centerZ);
    floor.scale.set(floorW, totalLen + 2, 1);
    floor.receiveShadow = true;
    floor.matrixAutoUpdate = false;
    floor.updateMatrix();
    this.worldGroup.add(floor);

    // Suspended acoustic drop-ceiling slab
    const ceiling = new THREE.Mesh(this.geos.unitPlane, this.mats.ceiling);
    ceiling.rotation.x = Math.PI / 2;
    ceiling.position.set(0, CEILING_Y, centerZ);
    ceiling.scale.set(floorW, totalLen + 2, 1);
    ceiling.matrixAutoUpdate = false;
    ceiling.updateMatrix();
    this.worldGroup.add(ceiling);

    // Recessed architectural hallway light troffers (frame + diffuser + glow halo + subtle volumetric shaft)
    for (let z = southZ - 2; z > northZ + 1.5; z -= 4.2) {
      this._addTroffer(batch, 0, z, 2.55, 1.22, false, "hall");
    }

    this._addIndustrialCeiling(batch, northZ);

    // Build South Kitchenette & Headroom Lounge
    this._buildKitchenette(batch, signAtlas, southZ);

    // Build North Archive Wing / Severed Elevator
    this._buildArchiveWing(batch, signAtlas, northZ, archived);

    // Build Room Bays (alternating left/right down the corridor)
    const occupiedSlots = new Set();
    rooms.forEach((room, idx) => {
      const row = Math.floor(idx / 2);
      const side = idx % 2 === 0 ? -1 : 1;
      occupiedSlots.add(`${row}:${side}`);
      const bayCenterZ = -(row * (BAY_SPAN + BAY_GAP) + BAY_SPAN / 2 + 1.2);
      this._buildBay(batch, signAtlas, pendingRigs, room, idx, side, bayCenterZ);
    });

    // Seal unused hallway sides with clean Severance paneled walls + wayfinding signs
    for (let row = 0; row < rowsCount; row++) {
      const bayCenterZ = -(row * (BAY_SPAN + BAY_GAP) + BAY_SPAN / 2 + 1.2);
      for (const side of [-1, 1]) {
        if (!occupiedSlots.has(`${row}:${side}`)) {
          this._addStaticBox(batch, "wall", 0.24, CEILING_Y, BAY_SPAN + BAY_GAP, side * HALL_HALF_W, CEILING_Y / 2, bayCenterZ, this.mats.wall, { collide: true });
          this._addSign(
            signAtlas,
            side === -1 ? "← LOUNGE / HEADROOM" : "THEBEES FLOOR 01",
            { bg: "#162235", fg: "#e2ecff", accent: "#60a5fa", width: 320, height: 64 },
            2.4, 0.45, side * (HALL_HALF_W - 0.14), 2.15, bayCenterZ, side === -1 ? Math.PI / 2 : -Math.PI / 2,
          );
        }
      }
    }

    // Short corridor walls connecting bays to kitchenette/archive ends + floor baseboard crevice AO
    for (const side of [-1, 1]) {
      this._addStaticBox(batch, "wall", 0.24, CEILING_Y, 3.0, side * HALL_HALF_W, CEILING_Y / 2, 0.4, this.mats.wall, { collide: true });
      this._addStaticBox(batch, "wall", 0.24, CEILING_Y, 3.4, side * HALL_HALF_W, CEILING_Y / 2, northZ + 1.7, this.mats.wall, { collide: true });
      this._addCreviceAO(batch, side * (HALL_HALF_W - 0.36), 0.4, 3.0, 0.48, side === -1 ? Math.PI / 2 : -Math.PI / 2);
      this._addCreviceAO(batch, side * (HALL_HALF_W - 0.36), northZ + 1.7, 3.4, 0.48, side === -1 ? Math.PI / 2 : -Math.PI / 2);
    }

    this._addCorridorFixtures(batch, signAtlas, northZ, southZ, rowsCount);

    // Flush ALL batched static architecture, cubicles, desks, props, chairs, lower bodies, LEDs, and AO decals!
    const instanced = batch.flush(this.worldGroup);
    const signMesh = signAtlas.buildMesh();
    if (signMesh) this.worldGroup.add(signMesh);

    this._pcLedMesh = instanced.get("pcLed") || null;
    this._screenGlowMesh = instanced.get("screenGlow") || null;
    this._chairSwivelMesh = instanced.get("chairSwivel") || null;
    this._lowerBodyMesh = instanced.get("lowerBody") || null;
    this._bankerBoxMesh = instanced.get("bankerBox") || null;

    const swivelDirty = () => { this._chairSwivelNeedsUpload = true; };
    const lowerDirty = () => { this._lowerBodyNeedsUpload = true; };
    const bankerDirty = () => { this._bankerBoxNeedsUpload = true; };
    for (const entry of pendingRigs) {
      const hook = {
        swivelMesh: this._chairSwivelMesh,
        lowerMesh: this._lowerBodyMesh,
        bankerMesh: this._bankerBoxMesh,
        index: entry.chairIdx,
        worldX: entry.chairWorldX,
        worldZ: entry.chairWorldZ,
        boxWorldX: entry.boxWorldX,
        boxWorldZ: entry.boxWorldZ,
        rotY: entry.rotY,
        swivelDirty,
        lowerDirty,
        bankerDirty,
      };
      const rig = new OfficeWorkerRig(entry.member, hook);
      rig.root.position.set(-0.08, 0, 0.52);
      entry.group.add(rig.root);
      entry.deskRec.rig = rig;
    }

    // Rebuild cached minimap bay array
    this._minimapBays = [];
    for (const b of this.bays.values()) {
      this._minimapBays.push({
        room: b.room.room,
        title: b.room.title || b.room.room,
        ultra: b.room.ultra,
        side: b.side,
        x: b.midX,
        z: b.centerZ,
        w: BAY_DEPTH,
        d: BAY_SPAN,
      });
    }
    this._minimapWorkers = [];
    for (const d of this.desks.values()) {
      this._minimapWorkers.push({
        desk: d,
        agent: d.member.agent,
        room: d.room.room,
        state: d.member.state,
        x: d.worldPos.x,
        z: d.worldPos.z,
      });
    }
  }

  _addTroffer(batch, x, z, w, d, ultra, zone = "bay") {
    const list = zone === "hall" ? this._hallTroffers : this._bayTroffers;
    const idx = list.length;
    const flicker = zone === "hall" ? idx % 3 === 1 : (zone === "bay" && !ultra && idx % 4 === 3);
    const phase = idx * 1.37 + (zone === "hall" ? 0 : 2.1);
    if (zone === "hall") {
      this._hallTroffers.push({ x, z, flicker, phase });
    } else {
      this._bayTroffers.push({ x, z, ultra: Boolean(ultra), warm: zone === "lounge", flicker, phase });
    }
    batch.addBox("trofferFrame", this.geos.unitBox, this.mats.trofferFrame, w + 0.14, 0.045, d + 0.14, x, CEILING_Y - 0.012, z, 0);
    const useFlickerMat = flicker && this._flickerTileMat;
    batch.addTRS(
      useFlickerMat ? "flickerLightTile" : ultra ? "ultraLightTile" : "lightTile",
      this.geos.unitPlane,
      useFlickerMat ? this._flickerTileMat : ultra ? this.mats.ultraLightTile : this.mats.lightTile,
      x, CEILING_Y - 0.036, z,
      Math.PI / 2, 0, 0,
      w, d, 1,
    );
    batch.addTRS(
      "trofferGlow",
      this.geos.unitPlane,
      this.mats.glowHalo,
      x, CEILING_Y - 0.05, z,
      Math.PI / 2, 0, 0,
      w * 2.1, d * 2.1, 1,
      { color: ultra ? "#fb923c" : zone === "lounge" ? "#ffebd2" : "#dceeff" },
    );
    batch.addTRS(
      "floorLightPool",
      this.geos.unitPlane,
      this.mats.floorLightPool,
      x, 0.009, z,
      -Math.PI / 2, 0, 0,
      w * 2.3, d * 2.5, 1,
      { color: ultra ? "#fdba74" : zone === "lounge" ? "#ffe9c8" : "#cfe4ff" },
    );
    // Crossed light-shaft planes under each troffer
    const shaftColor = ultra ? "#fb923c" : zone === "lounge" ? "#ffe4be" : "#cfe5ff";
    const shaftH = 2.65;
    batch.addTRS("lightShaft", this.geos.unitPlane, this.mats.lightShaft, x, CEILING_Y - shaftH / 2 - 0.04, z, 0, 0, 0, w * 1.45, shaftH, 1, { color: shaftColor });
    batch.addTRS("lightShaft", this.geos.unitPlane, this.mats.lightShaft, x, CEILING_Y - shaftH / 2 - 0.04, z, 0, Math.PI / 2, 0, d * 1.65, shaftH, 1, { color: shaftColor });
  }

  _addExitBulkhead(batch, signAtlas, x, y, z, rotY) {
    const nx = Math.sin(rotY);
    const nz = Math.cos(rotY);
    batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.92, 0.30, 0.12, x, y, z, rotY, { castShadow: true });
    batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.08, 0.16, 0.08, x, y + 0.23, z, rotY);
    batch.addTRS(this._exitKey, this.geos.unitPlane, this._exitRedMat, x + nx * 0.064, y, z + nz * 0.064, 0, rotY, 0, 0.76, 0.21, 1);
    batch.addTRS("glowHalo", this.geos.unitPlane, this.mats.glowHalo, x + nx * 0.070, y, z + nz * 0.070, 0, rotY, 0, 1.5, 0.52, 1, { color: "#ef4444" });
    signAtlas.addSignQuad(
      "EXIT",
      { bg: "#3f0a0a", fg: "#fee2e2", accent: "#ef4444", width: 160, height: 56 },
      0.60, 0.20, x + nx * 0.078, y, z + nz * 0.078, rotY,
    );
  }

  _addIndustrialCeiling(batch, northZ) {
    const startZ = northZ + 0.35;
    const endZ = 1.82;
    const len = Math.max(0.5, endZ - startZ);
    const midZ = (startZ + endZ) / 2;
    const ductX = -1.85;
    const ductY = CEILING_Y - 0.14;

    // Galvanized rectangular HVAC main trunk + seam flanges + hanger straps + bottom return grilles
    batch.addTRS(this._ductKey, this.geos.unitBox, this._ductMat, ductX, ductY, midZ, 0, 0, 0, 0.50, 0.24, len, { castShadow: true, receiveShadow: true });
    for (let z = startZ + 0.9; z < endZ - 0.4; z += 2.7) {
      batch.addTRS(this._ductKey, this.geos.unitBox, this._ductMat, ductX, ductY, z, 0, 0, 0, 0.56, 0.28, 0.06, { castShadow: true, receiveShadow: true });
      for (const dx of [-0.24, 0.24]) {
        batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.035, 0.16, 0.035, ductX + dx, CEILING_Y - 0.07, z, 0, { castShadow: true });
      }
    }
    for (let z = startZ + 1.8; z < endZ - 0.6; z += 5.4) {
      batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.34, 0.022, 0.26, ductX, ductY - 0.13, z, 0, { castShadow: true });
      for (let k = -2; k <= 2; k++) {
        batch.addBox("brushedSteel", this.geos.unitBox, this.mats.brushedSteel, 0.30, 0.012, 0.022, ductX, ductY - 0.145, z + k * 0.045, 0, { castShadow: false });
      }
    }

    // Twin parallel electrical conduit pipes + junction clamps
    const conduitY = CEILING_Y - 0.14;
    for (const cx of [1.74, 1.90]) {
      batch.addTRS(this._conduitKey, this.geos.cyl10, this._ductMat, cx, conduitY, midZ, Math.PI / 2, 0, 0, 0.064, len, 0.064, { castShadow: true });
    }
    for (let z = startZ + 1.2; z < endZ - 0.4; z += 3.1) {
      batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.28, 0.075, 0.06, 1.82, conduitY, z, 0, { castShadow: true });
    }

    // Recessed ceiling return-air vent grilles between hallway troffers
    for (const t of this._hallTroffers) {
      const vz = t.z - 2.1;
      if (vz < northZ + 1.1 || vz > 1.4) continue;
      batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.88, 0.03, 0.48, 0, CEILING_Y - 0.02, vz, 0, { castShadow: false });
      for (let k = -2; k <= 2; k++) {
        batch.addBox("brushedSteel", this.geos.unitBox, this.mats.brushedSteel, 0.78, 0.018, 0.035, 0, CEILING_Y - 0.037, vz + k * 0.08, 0, { castShadow: false });
      }
    }
  }

  _addCorridorFixtures(batch, signAtlas, northZ, southZ, rowsCount) {
    const northFace = northZ + 0.125;
    const exitMat = this._exitRedMat;
    const exitBoxKey = this._exitBoxKey;
    const ductKey = this._ductKey;
    const ductMat = this._ductMat;
    const scuffKey = this._scuffKey;
    const scuffMat = this._scuffMat;

    // Glowing red EXIT bulkheads above Archive Elevator and Break Room archway
    this._addExitBulkhead(batch, signAtlas, 0, 3.16, northZ + 0.18, 0);
    this._addExitBulkhead(batch, signAtlas, 0, 3.14, 1.86, Math.PI);

    // Corner ceiling security cameras with blinking recording LEDs
    const cameras = [{ x: -1.95, z: northZ + 1.25, dir: 1 }];
    for (let row = 1; row < rowsCount; row++) {
      cameras.push({
        x: row % 2 === 0 ? 1.95 : -1.95,
        z: -(row * (BAY_SPAN + BAY_GAP) + 0.9),
        dir: row % 2 === 0 ? -1 : 1,
      });
    }
    cameras.push({ x: 1.95, z: 1.55, dir: -1 });
    for (const cam of cameras) {
      const cy = CEILING_Y - 0.36;
      batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.045, 0.34, 0.045, cam.x, CEILING_Y - 0.17, cam.z, 0, { castShadow: true });
      batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.16, 0.13, 0.30, cam.x, cy, cam.z, 0, { castShadow: true });
      batch.addTRS(this._cameraLensKey, this.geos.cyl10, this.mats.glass, cam.x, cy - 0.005, cam.z + cam.dir * 0.15, Math.PI / 2, 0, 0, 0.11, 0.06, 0.11, { castShadow: false });
      const ledRef = batch.addBox("pcLed", this.geos.unitBox, this.mats.pcLed, 0.028, 0.028, 0.022, cam.x + 0.055, cy + 0.035, cam.z + cam.dir * 0.145, 0, { color: "#ef4444" });
      this._cameraLedIndices.push(ledRef.index);
    }

    // Access-control badge readers beside bay doorways
    for (const bay of this.bays.values()) {
      const side = bay.side;
      const padX = side * (HALL_HALF_W - 0.085);
      const padZ = bay.centerZ - DOOR_HALF_W;
      this._addStaticBox(batch, "blackMetal", 0.065, 0.17, 0.11, padX, 1.34, padZ, this.mats.blackMetal);
      this._addStaticBox(batch, "brushedSteel", 0.02, 0.10, 0.075, padX - side * 0.038, 1.35, padZ, this.mats.brushedSteel);
      batch.addBox("pcLed", this.geos.unitBox, this.mats.pcLed, 0.022, 0.022, 0.022, padX - side * 0.050, 1.395, padZ, 0, { color: bay.room.ultra ? "#ef4444" : "#34d399" });
    }

    // Fire-alarm pull station + extinguisher cabinets on corridor/end walls
    batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.20, 0.30, 0.05, 2.05, 1.45, northFace + 0.03, 0, { castShadow: true });
    batch.addBox(exitBoxKey, this.geos.unitBox, exitMat, 0.13, 0.20, 0.045, 2.05, 1.45, northFace + 0.06, 0, { castShadow: true });
    batch.addBox("brushedSteel", this.geos.unitBox, this.mats.brushedSteel, 0.07, 0.035, 0.05, 2.05, 1.42, northFace + 0.09, 0, { castShadow: true });
    batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.38, 0.66, 0.14, -2.05, 1.25, northFace + 0.075, 0, { castShadow: true });
    batch.addBox(exitBoxKey, this.geos.unitBox, exitMat, 0.30, 0.56, 0.025, -2.05, 1.25, northFace + 0.155, 0, { castShadow: false });
    batch.addBox("brushedSteel", this.geos.unitBox, this.mats.brushedSteel, 0.045, 0.22, 0.035, -1.90, 1.22, northFace + 0.175, 0, { castShadow: false });
    batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.38, 0.66, 0.14, -4.5, 1.25, southZ - 0.20, 0, { castShadow: true });
    batch.addBox(exitBoxKey, this.geos.unitBox, exitMat, 0.30, 0.56, 0.025, -4.5, 1.25, southZ - 0.27, 0, { castShadow: false });
    batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.20, 0.30, 0.05, 4.9, 1.45, 2.06, 0, { castShadow: true });
    batch.addBox(exitBoxKey, this.geos.unitBox, exitMat, 0.13, 0.20, 0.045, 4.9, 1.45, 2.09, 0, { castShadow: true });

    // Grounded floor grime / scuff decals at high-traffic choke points
    const addGrime = (x, z, sx, sy, rot) => {
      batch.addTRS(scuffKey, this.geos.unitPlane, scuffMat, x, 0.0085, z, -Math.PI / 2, rot, 0, sx, sy, 1);
    };
    addGrime(0, northZ + 1.05, 1.8, 1.25, 0.15);
    addGrime(-1.7, northZ + 1.6, 0.9, 0.7, -0.4);
    addGrime(1.7, northZ + 1.5, 0.85, 0.75, 0.55);
    addGrime(3.6, southZ - 1.45, 2.6, 1.25, 0.08);
    addGrime(3.2, southZ - 1.75, 1.0, 0.8, 0.5);
    addGrime(-1.7, 1.55, 1.0, 0.75, -0.25);
    addGrime(1.75, 1.45, 0.95, 0.7, 0.35);
    let gi = 0;
    for (let z = southZ - 4.2; z > northZ + 2.2; z -= 4.2) {
      const gx = gi % 2 === 0 ? -(HALL_HALF_W - 0.5) : HALL_HALF_W - 0.5;
      addGrime(gx, z, 0.95 + (gi % 3) * 0.18, 0.72 + ((gi + 1) % 2) * 0.16, (gi % 2 === 0 ? 1 : -1) * 0.32);
      gi++;
    }
    for (const bay of this.bays.values()) {
      const dx = bay.side * (HALL_HALF_W - 0.24);
      addGrime(dx, bay.centerZ + 0.45, 1.15, 0.8, bay.side * 0.18);
      addGrime(dx, bay.centerZ - 0.5, 1.05, 0.78, -bay.side * 0.24);
    }

    // Corridor clutter: supply crates + banker-box stacks tucked against walls/alcoves
    const addCrate = (x, z, w, h, d, rotY, stack) => {
      for (let i = 0; i < stack; i++) {
        const y = h / 2 + i * h;
        const jx = i === 0 ? 0 : 0.04 * (i % 2 === 0 ? 1 : -1);
        const jz = i === 0 ? 0 : 0.03 * i;
        const ry = rotY + i * 0.11;
        batch.addBox(ductKey, this.geos.unitBox, ductMat, w, h, d, x + jx, y, z + jz, ry, { castShadow: true, receiveShadow: true });
        batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, w + 0.024, 0.05, d + 0.024, x + jx, y, z + jz, ry, { castShadow: true });
      }
    };
    const addBankerStack = (x, z, count, rotY) => {
      for (let i = 0; i < count; i++) {
        const y = 0.135 + i * 0.275;
        const ox = i % 2 === 0 ? -0.015 : 0.02;
        const oz = i % 3 === 0 ? 0.02 : -0.015;
        batch.addBox("cabinet", this.geos.unitBox, this.mats.cabinet, 0.46, 0.27, 0.36, x + ox, y, z + oz, rotY + i * 0.07, { castShadow: true, receiveShadow: true });
        batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, 0.22, 0.012, 0.20, x + ox, y + 0.141, z + oz, rotY + i * 0.07, { castShadow: false });
      }
    };
    addCrate(-2.16, northZ + 0.62, 0.56, 0.44, 0.52, 0.18, 2);
    addCrate(-2.18, northZ + 1.38, 0.48, 0.38, 0.44, -0.22, 1);
    addBankerStack(2.16, northZ + 0.62, 3, -0.15);
    addBankerStack(-4.85, southZ - 0.58, 2, 0.12);
    let ci = 0;
    for (const bay of this.bays.values()) {
      if (ci % 2 === 0) {
        const cz = bay.centerZ + (bay.side === -1 ? 2.85 : -2.85);
        addCrate(bay.side * (HALL_HALF_W - 0.44), cz, 0.5, 0.38, 0.46, bay.side * 0.16, ci % 4 === 0 ? 2 : 1);
      }
      ci++;
    }

    // Dark floor cable-protector ramps near Archive / Break Room walls
    const addCableRamp = (x, z, length) => {
      batch.addBox("blackMetal", this.geos.unitBox, this.mats.blackMetal, length, 0.035, 0.24, x, 0.0175, z, 0, { castShadow: true, receiveShadow: true });
      for (const off of [-0.32, 0, 0.32]) {
        batch.addBox("brushedSteel", this.geos.unitBox, this.mats.brushedSteel, 0.028, 0.014, 0.22, x + off, 0.040, z, 0, { castShadow: false });
      }
    };
    addCableRamp(0, northZ + 2.25, 2.6);
    addCableRamp(4.0, 2.22, 2.4);
  }

  _buildKitchenette(batch, signAtlas, southZ) {
    const loungeHalfW = 5.6;
    this._addStaticBox(batch, "wall", loungeHalfW * 2, CEILING_Y, 0.25, 0, CEILING_Y / 2, southZ, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "wall", 0.25, CEILING_Y, southZ - 1.9, -loungeHalfW, CEILING_Y / 2, (southZ + 1.9) / 2, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "wall", 0.25, CEILING_Y, southZ - 1.9, loungeHalfW, CEILING_Y / 2, (southZ + 1.9) / 2, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "wall", loungeHalfW - HALL_HALF_W, CEILING_Y, 0.25, -(HALL_HALF_W + (loungeHalfW - HALL_HALF_W) / 2), CEILING_Y / 2, 1.9, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "wall", loungeHalfW - HALL_HALF_W, CEILING_Y, 0.25, HALL_HALF_W + (loungeHalfW - HALL_HALF_W) / 2, CEILING_Y / 2, 1.9, this.mats.wall, { collide: true });

    this._addSign(signAtlas, "BREAK ROOM · HEADROOM & COFFEE", {
      bg: "#122132", fg: "#e0f2fe", accent: "#38bdf8", width: 460, height: 72,
    }, 3.4, 0.5, 0, CEILING_Y - 0.35, 2.05, 0);

    // Mid-century fiddle-leaf fig planters flanking the Break Room lounge entrance
    for (const px of [-4.8, 4.8]) {
      batch.addTRS("floorTree", this.geos.floorTreeGeo, this.foliageMat, px, 0, 2.55, 0, px > 0 ? 1.2 : 0.3, 0, 1, 1, 1, { castShadow: true });
      batch.addTRS("contactShadow", this.geos.unitPlane, this.mats.contactShadow, px, 0.008, 2.55, -Math.PI / 2, 0, 0, 0.9, 0.9, 1);
    }

    this.headroomTv.worldPos = new THREE.Vector3(-1.2, 1.85, southZ - 0.28);
    this._addStaticPlane(4.18, 2.08, -1.2, 1.85, southZ - 0.28, Math.PI, makeScreenMaterial(this.headroomTv.texture));
    this._addStaticBox(batch, "blackMetal", 4.4, 2.25, 0.14, -1.2, 1.85, southZ - 0.2, this.mats.blackMetal);
    batch.addTRS("contactShadow", this.geos.unitPlane, this.mats.contactShadow, -1.2, 1.80, southZ - 0.135, 0, Math.PI, 0, 5.1, 2.75, 1);

    this.interactables.push({
      type: "headroom",
      id: "headroom-tv",
      pos: new THREE.Vector3(-1.2, 1.5, southZ - 1.1),
      label: "Inspect / Headroom Quota Board",
      sub: "Live 5h & 7d subscription windows",
      data: {},
    });

    this._addStaticBox(batch, "cabinet", 3.0, 0.92, 0.85, 3.6, 0.46, southZ - 0.65, this.mats.cabinet, { collide: true });
    this._addStaticBox(batch, "counter", 3.08, 0.06, 0.92, 3.6, 0.95, southZ - 0.65, this.mats.counter);
    this._addStaticBox(batch, "cabinet", 2.9, 0.8, 0.42, 3.6, 2.45, southZ - 0.35, this.mats.cabinet);
    // Under-cabinet backsplash AO shadow strip + warm under-cabinet counter wash
    batch.addTRS("creviceAO", this.geos.unitPlane, this.mats.creviceAO, 3.6, 1.82, southZ - 0.135, 0, Math.PI, 0, 3.05, 0.46, 1);
    batch.addTRS("lampPool", this.geos.unitPlane, this.mats.lampPool, 3.6, 0.985, southZ - 0.60, -Math.PI / 2, 0, 0, 2.8, 0.85, 1, { color: "#ffe7c2" });
    for (const hx of [2.6, 3.3, 4.0, 4.7]) {
      this._addStaticBox(batch, "brushedSteel", 0.22, 0.02, 0.03, hx, 0.78, southZ - 1.09, this.mats.brushedSteel);
      this._addStaticBox(batch, "brushedSteel", 0.02, 0.18, 0.03, hx, 2.18, southZ - 0.58, this.mats.brushedSteel);
    }
    batch.addTRS("contactShadow", this.geos.unitPlane, this.mats.contactShadow, 3.6, 0.008, southZ - 0.85, -Math.PI / 2, 0, 0, 3.8, 1.6, 1);

    // Espresso machine + chrome drip tray + glowing ready LED
    this._addStaticBox(batch, "blackMetal", 0.38, 0.44, 0.34, 3.2, 1.20, southZ - 0.62, this.mats.blackMetal);
    this._addStaticBox(batch, "brushedSteel", 0.34, 0.03, 0.16, 3.2, 0.995, southZ - 0.74, this.mats.brushedSteel);
    batch.addBox("pcLed", this.geos.unitBox, this.mats.pcLed, 0.18, 0.045, 0.02, 3.2, 1.32, southZ - 0.80, 0, { color: "#34d399" });

    // Brushed-steel microwave + stacked orange ceramic mugs
    this._addStaticBox(batch, "brushedSteel", 0.56, 0.34, 0.36, 4.35, 1.15, southZ - 0.62, this.mats.brushedSteel);
    this._addStaticBox(batch, "blackMetal", 0.32, 0.22, 0.02, 4.28, 1.15, southZ - 0.81, this.mats.blackMetal);
    for (let i = 0; i < 4; i++) {
      batch.addTRS(
        "ceramicMug",
        this.geos.mugGeo,
        this.mats.ceramic,
        2.55 + (i % 2) * 0.12, 1.03 + Math.floor(i / 2) * 0.09, southZ - 0.66,
        0, 0, 0, 1.15, 1.15, 1.15,
        { color: "#f97316" },
      );
    }

    this.interactables.push({
      type: "coffee",
      id: "coffee-machine",
      pos: new THREE.Vector3(3.2, 1.15, southZ - 1.2),
      label: "Pour Coffee / Espresso",
      sub: "Fuel up before micromanaging",
      data: {},
    });

    this._addCreviceAO(batch, 0, southZ - 0.36, loungeHalfW * 2, 0.50, Math.PI);
    this._addCreviceAO(batch, -loungeHalfW + 0.36, (southZ + 1.9) / 2, southZ - 1.9, 0.50, Math.PI / 2);
    this._addCreviceAO(batch, loungeHalfW - 0.36, (southZ + 1.9) / 2, southZ - 1.9, 0.50, -Math.PI / 2);

    for (const lx of [-2.4, 2.4]) {
      this._addTroffer(batch, lx, southZ - 2.6, 2.15, 1.22, false, "lounge");
    }
  }

  _buildArchiveWing(batch, signAtlas, northZ, archived) {
    this._addStaticBox(batch, "wall", HALL_HALF_W * 2 + 0.4, CEILING_Y, 0.25, 0, CEILING_Y / 2, northZ, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "mullion", 2.26, 2.58, 0.12, 0, 1.29, northZ + 0.14, this.mats.mullion);
    this._addStaticBox(batch, "brushedSteel", 0.96, 2.42, 0.08, -0.50, 1.22, northZ + 0.19, this.mats.brushedSteel);
    this._addStaticBox(batch, "brushedSteel", 0.96, 2.42, 0.08, 0.50, 1.22, northZ + 0.19, this.mats.brushedSteel);
    // Elevator call panel + glowing floor indicator arrow
    this._addStaticBox(batch, "mullion", 0.14, 0.26, 0.04, 1.32, 1.22, northZ + 0.14, this.mats.mullion);
    batch.addBox("pcLed", this.geos.unitBox, this.mats.pcLed, 0.05, 0.05, 0.02, 1.32, 1.26, northZ + 0.165, 0, { color: "#38bdf8" });

    this._addSign(
      signAtlas,
      archived.length ? `ARCHIVE ELEVATOR · ${archived.length} PAST RUNS` : "SEVERED FLOOR 01 · ELEVATOR",
      { bg: "#0d1320", fg: "#fde68a", accent: "#f59e0b", width: 460, height: 64 },
      2.6, 0.36, 0, 2.82, northZ + 0.16, 0,
    );

    archived.slice(0, 2).forEach((arch, i) => {
      const side = i === 0 ? -1 : 1;
      this._addSign(signAtlas, arch.title || arch.room, {
        bg: "#162032",
        fg: "#cbd5e1",
        subtext: `${arch.messages || 0} posts · $${(arch.cost_usd || 0).toFixed(2)}`,
        accent: "#64748b",
        width: 300,
        height: 84,
      }, 1.15, 0.36, side * 1.85, 1.65, northZ + 0.16, 0);
    });
  }

  _buildBay(batch, signAtlas, pendingRigs, room, bayIdx, side, centerZ) {
    const innerX = side * HALL_HALF_W;
    const outerX = side * (HALL_HALF_W + BAY_DEPTH);
    const midX = (innerX + outerX) / 2;
    const minZ = centerZ - BAY_SPAN / 2;
    const maxZ = centerZ + BAY_SPAN / 2;

    this.bayTeleports.push({
      room: room.room,
      label: `${String(bayIdx + 1).padStart(2, "0")} ${room.title || room.room}`,
      pos: new THREE.Vector3(side * (HALL_HALF_W - 0.3), EYE_Y, centerZ),
      yaw: side === -1 ? Math.PI / 2 : -Math.PI / 2,
    });

    // Bay perimeter walls + baseboard crevice AO strips
    this._addStaticBox(batch, "wall", 0.26, CEILING_Y, BAY_SPAN + 0.25, outerX, CEILING_Y / 2, centerZ, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "wall", BAY_DEPTH, CEILING_Y, 0.24, midX, CEILING_Y / 2, minZ, this.mats.wall, { collide: true });
    this._addStaticBox(batch, "wall", BAY_DEPTH, CEILING_Y, 0.24, midX, CEILING_Y / 2, maxZ, this.mats.wall, { collide: true });
    this._addCreviceAO(batch, outerX - side * 0.38, centerZ, BAY_SPAN, 0.52, side === -1 ? Math.PI / 2 : -Math.PI / 2);
    this._addCreviceAO(batch, midX, minZ + 0.36, BAY_DEPTH, 0.48, 0);
    this._addCreviceAO(batch, midX, maxZ - 0.36, BAY_DEPTH, 0.48, Math.PI);

    // Front glass partition wall facing hallway with etched privacy stripe & dark anodized mullions
    const glassSideLen = (BAY_SPAN / 2) - DOOR_HALF_W;
    for (const zDir of [-1, 1]) {
      const segZ = centerZ + zDir * (DOOR_HALF_W + glassSideLen / 2);
      this._addStaticBox(batch, "wall", 0.18, 0.96, glassSideLen, innerX, 0.48, segZ, this.mats.wall, { collide: true });
      this._addCreviceAO(batch, innerX - side * 0.34, segZ, glassSideLen, 0.46, side === -1 ? Math.PI / 2 : -Math.PI / 2);
      batch.addBox("glass", this.geos.unitBox, this.mats.glass, 0.032, 1.54, glassSideLen - 0.1, innerX, 1.75, segZ, 0);
      this._addStaticBox(batch, "mullion", 0.12, 0.075, glassSideLen, innerX, 0.98, segZ, this.mats.mullion);
      this._addStaticBox(batch, "mullion", 0.12, 0.075, glassSideLen, innerX, 2.52, segZ, this.mats.mullion);
      this._addStaticBox(batch, "mullion", 0.12, CEILING_Y, 0.12, innerX, CEILING_Y / 2, centerZ + zDir * DOOR_HALF_W, this.mats.mullion);
    }

    // Header lintel + crisp Department Banner facing hallway (atlas-packed!)
    this._addStaticBox(batch, "wall", 0.24, CEILING_Y - 2.52, BAY_SPAN, innerX, 2.52 + (CEILING_Y - 2.52) / 2, centerZ, this.mats.wall);
    this._addSign(
      signAtlas,
      room.ultra ? `★ ${(room.title || room.room).toUpperCase()} · ULTRA COOK` : (room.title || room.room).toUpperCase(),
      {
        bg: room.ultra ? "#7c1d12" : "#111b2b",
        fg: room.ultra ? "#fef08a" : "#f8fafc",
        accent: room.ultra ? "#f97316" : "#38bdf8",
        width: 440,
        height: 68,
      },
      3.2, 0.52, innerX - side * 0.14, 2.95, centerZ, side === -1 ? Math.PI / 2 : -Math.PI / 2,
    );

    this._addSign(signAtlas, String(bayIdx + 1).padStart(2, "0"), {
      bg: "#0e1523", fg: "#93c5fd", width: 84, height: 84,
    }, 0.42, 0.42, innerX - side * 0.14, 2.25, centerZ - DOOR_HALF_W - 0.32, side === -1 ? Math.PI / 2 : -Math.PI / 2);

    // Sculptural floor fiddle-leaf tree inside bay corner by the glass entrance
    const treeX = innerX + side * 0.72;
    const treeZ = centerZ + DOOR_HALF_W + 2.5;
    batch.addTRS("floorTree", this.geos.floorTreeGeo, this.foliageMat, treeX, 0, treeZ, 0, bayIdx * 0.9, 0, 1, 1, 1, { castShadow: true });
    batch.addTRS("contactShadow", this.geos.unitPlane, this.mats.contactShadow, treeX, 0.008, treeZ, -Math.PI / 2, 0, 0, 0.92, 0.92, 1);

    for (const dx of [3.0, 7.0]) {
      for (const dz of [-2.2, 2.2]) {
        this._addTroffer(batch, innerX + side * dx, centerZ + dz, 2.05, 1.20, Boolean(room.ultra));
      }
    }

    // Giant Back-Wall Showcase Screen (glass-lit emissive StandardMaterial!)
    const screenX = outerX - side * 0.18;
    const showcase = new BayShowcaseDisplay(new THREE.Vector3(screenX, 1.72, centerZ));
    showcase.update(room, { immediate: true });
    this._addStaticBox(batch, "blackMetal", 0.14, 2.45, 4.9, screenX, 1.72, centerZ, this.mats.blackMetal);
    batch.addTRS("contactShadow", this.geos.unitPlane, this.mats.contactShadow, outerX - side * 0.14, 1.68, centerZ, 0, side === -1 ? Math.PI / 2 : -Math.PI / 2, 0, 5.6, 2.95, 1);
    this._addStaticPlane(4.65, 2.26, screenX - side * 0.08, 1.72, centerZ, side === -1 ? Math.PI / 2 : -Math.PI / 2, makeScreenMaterial(showcase.texture));

    // Glossy Dry-Erase Kanban Whiteboard mounted on inner glass-side wall
    const wbX = innerX + side * 0.16;
    const wbZ = centerZ - DOOR_HALF_W - 1.55;
    const kanban = new KanbanWhiteboardDisplay(new THREE.Vector3(wbX, 1.72, wbZ));
    kanban.update(room, { immediate: true });
    this._addStaticBox(batch, "dividerTrim", 0.08, 1.34, 2.24, wbX, 1.72, wbZ, this.mats.dividerTrim);
    // Dry-erase marker tray beneath board
    this._addStaticBox(batch, "brushedSteel", 0.12, 0.035, 1.4, wbX + side * 0.05, 1.03, wbZ, this.mats.brushedSteel);
    this._addStaticPlane(2.14, 1.22, wbX + side * 0.05, 1.72, wbZ, side === -1 ? -Math.PI / 2 : Math.PI / 2, makeWhiteboardMaterial(kanban.texture));

    this.interactables.push({
      type: "kanban",
      id: `kanban::${room.room}`,
      pos: new THREE.Vector3(wbX + side * 0.85, 1.6, wbZ),
      label: `Kanban Board / ${room.title || room.room}`,
      sub: "Tracks, blockers & verifier verdicts",
      data: { room },
    });

    this.bays.set(room.room, {
      room,
      side,
      centerZ,
      midX,
      showcase,
      kanban,
    });

    this.interactables.push({
      type: "room",
      id: `room::${room.room}`,
      pos: new THREE.Vector3(screenX - side * 1.1, 1.6, centerZ),
      label: `Room Rundown / ${room.title || room.room}`,
      sub: `${room.counts?.working || 0} working · ${room.messages || 0} posts`,
      data: { room },
    });

    const members = room.members || [];
    const hasOpenSeat = !room.archived && members.length < 8;
    const totalSlots = Math.min(members.length + (hasOpenSeat ? 1 : 0), 8);
    const perWall = Math.ceil(totalSlots / 2);
    const spacing = Math.min(2.25, (BAY_DEPTH - 2.6) / Math.max(1, perWall));
    const startOffset = 2.0;

    for (let i = 0; i < totalSlots; i++) {
      const wallSide = i % 2 === 0 ? -1 : 1;
      const col = Math.floor(i / 2);
      const deskX = innerX + side * (startOffset + col * spacing);
      const deskZ = centerZ + wallSide * (BAY_SPAN / 2 - 0.95);
      const rotY = wallSide === -1 ? 0 : Math.PI;
      if (i < members.length) {
        this._buildCubicle(batch, signAtlas, pendingRigs, room, members[i], deskX, deskZ, rotY);
      } else {
        this._buildOpenSeatCubicle(batch, signAtlas, room, deskX, deskZ, rotY);
      }
    }
  }

  _addCubicleShell(batch, x, z, rotY) {
    const partH = 1.38;
    const partW = 1.76;
    const partD = 1.05;
    this._addLocalBox(batch, "divider", x, z, rotY, 0, partH / 2, -0.52, partW, partH, 0.07, this.mats.divider);
    this._addLocalBox(batch, "dividerTrim", x, z, rotY, 0, partH + 0.01, -0.52, partW + 0.02, 0.04, 0.085, this.mats.dividerTrim);
    for (const s of [-1, 1]) {
      this._addLocalBox(batch, "divider", x, z, rotY, s * (partW / 2 - 0.03), partH / 2, -0.52 + partD / 2, 0.07, partH, partD, this.mats.divider);
      this._addLocalBox(batch, "dividerTrim", x, z, rotY, s * (partW / 2 - 0.03), partH + 0.01, -0.52 + partD / 2, 0.085, 0.04, partD + 0.02, this.mats.dividerTrim);
    }

    this._addLocalBox(batch, "deskTop", x, z, rotY, 0, 0.74, -0.09, 1.64, 0.052, 0.80, this.mats.deskTop);
    for (const lx of [-0.74, 0.74]) {
      this._addLocalBox(batch, "brushedSteel", x, z, rotY, lx, 0.36, -0.10, 0.045, 0.71, 0.055, this.mats.brushedSteel);
      this._addLocalBox(batch, "brushedSteel", x, z, rotY, lx, 0.02, -0.10, 0.055, 0.035, 0.68, this.mats.brushedSteel);
    }
    this._addLocalBox(batch, "blackMetal", x, z, rotY, 0, 0.65, -0.36, 1.38, 0.09, 0.06, this.mats.blackMetal);

    this._addLocalBox(batch, "blackMetal", x, z, rotY, 0, partH + 0.20, -0.52, 0.84, 0.20, 0.03, this.mats.blackMetal);
    for (const px of [-0.28, 0.28]) {
      this._addLocalTRS(batch, "dividerTrimCyl", this.geos.cyl10, x, z, rotY, px, partH + 0.07, -0.52, 0, 0, 0, 0.024, 0.14, 0.024, this.mats.dividerTrim, { castShadow: true });
    }

    // Floor contact AO + under-desk shadow cave
    this._addLocalTRS(batch, "contactShadow", this.geos.unitPlane, x, z, rotY, 0, 0.008, 0.06, -Math.PI / 2, 0, 0, 2.15, 1.75, 1, this.mats.contactShadow);
    this._addLocalTRS(batch, "contactShadow", this.geos.unitPlane, x, z, rotY, 0, 0.009, -0.12, -Math.PI / 2, 0, 0, 1.72, 0.95, 1, this.mats.contactShadow);
  }

  _buildOpenSeatCubicle(batch, signAtlas, room, x, z, rotY) {
    const partH = 1.38;
    this._addCubicleShell(batch, x, z, rotY);

    const cos = Math.cos(rotY);
    const sin = Math.sin(rotY);
    const openOpts = { bg: "#082227", fg: "#5eead4", subtext: "Press E to hire worker", accent: "#14b8a6", width: 256, height: 60 };
    this._addSign(signAtlas, "+ OPEN SEAT", openOpts, 0.82, 0.19, x + (-0.504) * sin, partH + 0.20, z + (-0.504) * cos, rotY);
    this._addSign(signAtlas, "+ OPEN SEAT", openOpts, 0.82, 0.19, x + (-0.536) * sin, partH + 0.20, z + (-0.536) * cos, rotY + Math.PI);

    // Monitor stand + bezel + glowing open-seat screen
    this._addLocalBox(batch, "blackMetal", x, z, rotY, -0.08, 0.778, -0.28, 0.24, 0.018, 0.16, this.mats.blackMetal);
    this._addLocalBox(batch, "blackMetal", x, z, rotY, -0.08, 0.89, -0.32, 0.055, 0.22, 0.04, this.mats.blackMetal);
    this._addLocalBox(batch, "blackMetal", x, z, rotY, -0.08, 1.09, -0.28, 0.86, 0.54, 0.032, this.mats.blackMetal);

    const openTex = createOpenSeatTexture(room.title || room.room);
    const sx = x + (-0.08) * cos + (-0.262) * sin;
    const sz = z - (-0.08) * sin + (-0.262) * cos;
    this._addStaticPlane(0.81, 0.49, sx, 1.09, sz, rotY, makeScreenMaterial(openTex));

    const deskWorldX = x + (-0.09) * sin;
    const deskWorldZ = z + (-0.09) * cos;
    this._addCollider(deskWorldX, deskWorldZ, 1.76, 1.12);

    const worldPos = new THREE.Vector3(-0.08, 1.1, 0.55).applyAxisAngle(_upAxis, rotY).add(new THREE.Vector3(x, 0, z));
    this.interactables.push({
      type: "hire",
      id: `hire::${room.room}`,
      pos: worldPos,
      label: `Hire Worker / ${room.title || room.room}`,
      sub: "Spawn a new thebees worker at this desk",
      data: { room },
    });
  }

  _buildCubicle(batch, signAtlas, pendingRigs, room, member, x, z, rotY) {
    const partH = 1.38;
    const cos = Math.cos(rotY);
    const sin = Math.sin(rotY);

    this._addCubicleShell(batch, x, z, rotY);

    const modelTag = member.appearance?.model_label || "";
    const subLabel = [modelTag, member.track || member.lens || member.role].filter(Boolean).join(" · ");
    const plateOpts = {
      bg: "#101827",
      fg: "#f8fafc",
      subtext: subLabel,
      accent: member.appearance?.accent || "#38bdf8",
      width: 280,
      height: 64,
    };
    this._addSign(signAtlas, member.agent, plateOpts, 0.82, 0.19, x + (-0.504) * sin, partH + 0.20, z + (-0.504) * cos, rotY);
    this._addSign(signAtlas, member.agent, plateOpts, 0.82, 0.19, x + (-0.536) * sin, partH + 0.20, z + (-0.536) * cos, rotY + Math.PI);

    this._addLocalBox(batch, "deskMat", x, z, rotY, -0.08, 0.771, 0.05, 0.84, 0.008, 0.36, this.mats.deskMat, { receiveShadow: true });
    this._addLocalBox(batch, "keyboard", x, z, rotY, -0.14, 0.783, 0.08, 0.42, 0.016, 0.14, this.mats.keyboard);
    this._addLocalBox(batch, "keyboard", x, z, rotY, 0.20, 0.783, 0.09, 0.058, 0.018, 0.095, this.mats.keyboard);
    this._addLocalBox(batch, "blackMetal", x, z, rotY, -0.08, 0.778, -0.28, 0.24, 0.018, 0.16, this.mats.blackMetal);
    this._addLocalBox(batch, "blackMetal", x, z, rotY, -0.08, 0.89, -0.32, 0.055, 0.22, 0.04, this.mats.blackMetal);
    this._addLocalBox(batch, "blackMetal", x, z, rotY, -0.08, 1.10, -0.28, 0.90, 0.56, 0.032, this.mats.blackMetal);
    for (const sx of [-0.59, 0.43]) {
      this._addLocalBox(batch, "blackMetal", x, z, rotY, sx, 0.85, -0.26, 0.09, 0.15, 0.10, this.mats.blackMetal);
    }
    this._addLocalBox(batch, "blackMetal", x, z, rotY, 0.62, 0.99, -0.15, 0.22, 0.46, 0.44, this.mats.blackMetal);
    const ledRef = this._addLocalBox(batch, "pcLed", x, z, rotY, 0.62, 0.99, 0.075, 0.018, 0.34, 0.015, this.mats.pcLed, { color: "#22c55e" });

    const glowRef = this._addLocalTRS(
      batch, "screenGlow", this.geos.unitPlane, x, z, rotY,
      -0.08, 0.778, -0.02, -Math.PI / 2, 0, 0, 1.15, 0.72, 1,
      this.mats.glowHalo, { color: "#38bdf8" },
    );

    // Desk props, lamp pool, and desktop contact AO pads
    this._addLocalTRS(batch, "terracottaPot", this.geos.potGeo, x, z, rotY, -0.68, 0.82, -0.22, 0, 0, 0, 1, 1, 1, this.mats.terracotta, { castShadow: true, receiveShadow: true });
    this._addLocalTRS(batch, "plantFoliage", this.geos.plantFoliage, x, z, rotY, -0.68, 0.87, -0.22, 0, (member.appearance?.seed || 0) * 1.1, 0, 1, 1, 1, this.foliageMat, { castShadow: true, receiveShadow: true });
    this._addLocalTRS(batch, "deskLamp", this.geos.deskLampGeo, x, z, rotY, 0.44, 0.768, -0.34, 0, -0.55, 0, 1, 1, 1, this.lampMat, { castShadow: true, receiveShadow: true });
    this._addLocalBox(batch, "pcLed", x, z, rotY, 0.38, 1.07, -0.24, 0.055, 0.012, 0.055, this.mats.pcLed, { color: "#ffe1a6" });
    this._addLocalTRS(batch, "lampPool", this.geos.unitPlane, x, z, rotY, 0.32, 0.770, -0.18, -Math.PI / 2, 0, 0, 0.68, 0.68, 1, this.mats.lampPool, { color: "#ffcf85" });
    this._addLocalTRS(batch, "ceramicMug", this.geos.mugGeo, x, z, rotY, -0.62, 0.81, 0.06, 0, 0, 0, 1, 1, 1, this.mats.ceramic, { color: "#f8fafc", castShadow: true, receiveShadow: true });

    this._addLocalTRS(batch, "contactShadow", this.geos.unitPlane, x, z, rotY, -0.08, 0.768, -0.27, -Math.PI / 2, 0, 0, 0.42, 0.28, 1, this.mats.contactShadow);
    this._addLocalTRS(batch, "contactShadow", this.geos.unitPlane, x, z, rotY, 0.62, 0.768, -0.15, -Math.PI / 2, 0, 0, 0.38, 0.58, 1, this.mats.contactShadow);
    this._addLocalTRS(batch, "contactShadow", this.geos.unitPlane, x, z, rotY, -0.68, 0.768, -0.22, -Math.PI / 2, 0, 0, 0.22, 0.22, 1, this.mats.contactShadow);
    this._addLocalTRS(batch, "contactShadow", this.geos.unitPlane, x, z, rotY, -0.62, 0.768, 0.06, -Math.PI / 2, 0, 0, 0.14, 0.14, 1, this.mats.contactShadow);

    for (let s = 0; s < 3; s++) {
      this._addLocalTRS(
        batch, "stickyNote", this.geos.unitPlane, x, z, rotY,
        -0.64 + s * 0.14, 1.12 + (s % 2) * 0.06, -0.478,
        0, 0, (s - 1) * 0.08, 0.11, 0.11, 1,
        this.mats.stickyNote,
        { color: STICKY_COLORS[(s + (member.appearance?.seed || 0)) % STICKY_COLORS.length] },
      );
    }

    const monWorldX = x + (-0.08) * cos + (-0.262) * sin;
    const monWorldZ = z - (-0.08) * sin + (-0.262) * cos;
    const monitor = new WorkerMonitorDisplay(new THREE.Vector3(monWorldX, 1.10, monWorldZ));
    monitor.update(room, member, { immediate: true });
    this._addStaticPlane(0.85, 0.52, monWorldX, 1.10, monWorldZ, rotY, makeScreenMaterial(monitor.texture));

    const chairWorldX = x + (-0.08) * cos + 0.52 * sin;
    const chairWorldZ = z - (-0.08) * sin + 0.52 * cos;
    const boxWorldX = x + (-0.30) * cos + (-0.16) * sin;
    const boxWorldZ = z - (-0.30) * sin + (-0.16) * cos;
    batch.addTRS("chairBase", this.charAssets.chairBaseGeo, this.charAssets.chairMat, chairWorldX, 0, chairWorldZ, 0, rotY, 0, 1, 1, 1, { castShadow: true, receiveShadow: true });
    const swivelRef = batch.addTRS("chairSwivel", this.charAssets.chairSwivelGeo, this.charAssets.chairMat, chairWorldX, 0, chairWorldZ, 0, rotY, 0, 1, 1, 1, { castShadow: true, receiveShadow: true });
    const isRetired = member.state === "retired" || member.state === "gone";
    batch.addTRS("lowerBody", this.charAssets.lowerBodyGeo, this.charAssets.bodyMat, chairWorldX, 0, chairWorldZ, 0, rotY, 0, isRetired ? 0 : 1, isRetired ? 0 : 1, isRetired ? 0 : 1, { castShadow: true, receiveShadow: true });
    batch.addTRS("bankerBox", this.charAssets.bankerBoxGeo, this.charAssets.bankerMat, boxWorldX, 0.76, boxWorldZ, 0, rotY, 0, isRetired ? 1 : 0, isRetired ? 1 : 0, isRetired ? 1 : 0, { castShadow: true, receiveShadow: true });

    const group = new THREE.Group();
    group.position.set(x, 0, z);
    group.rotation.y = rotY;
    group.matrixAutoUpdate = false;
    group.updateMatrix();
    this.worldGroup.add(group);

    const beacon = new THREE.Mesh(this.geos.beaconGeo, this._beaconMat);
    beacon.position.set(0.68, partH + 0.09, -0.52);
    beacon.visible = member.state === "blocked";
    beacon.matrixAutoUpdate = false;
    beacon.updateMatrix();
    group.add(beacon);

    const attentionBeam = new THREE.Group();
    const pillar = new THREE.Mesh(this.geos.pillarGeo, this._attentionBeamMat);
    pillar.position.set(-0.08, 2.35, 0.12);
    pillar.matrixAutoUpdate = false;
    pillar.updateMatrix();
    const diamond = new THREE.Mesh(this.geos.diamondGeo, this._attentionBeamMat);
    diamond.position.set(-0.08, 2.25, 0.12);
    const attTag = new THREE.Sprite(this._blockedSpriteMat);
    attTag.scale.set(0.68, 0.17, 1);
    attTag.position.set(-0.08, 2.62, 0.12);
    attentionBeam.add(pillar, diamond, attTag);
    attentionBeam.visible = Boolean(member.attention);
    group.add(attentionBeam);

    const deskWorldX = x + (-0.09) * sin;
    const deskWorldZ = z + (-0.09) * cos;
    this._addCollider(deskWorldX, deskWorldZ, 1.76, 1.12);

    const worldInteractPos = new THREE.Vector3(-0.08, 1.1, 0.55).applyAxisAngle(_upAxis, rotY).add(new THREE.Vector3(x, 0, z));
    const interactable = {
      type: "worker",
      id: `${room.room}::${member.agent}`,
      pos: worldInteractPos,
      label: `Inspect / ${member.agent}`,
      sub: `${member.lens ? `lens:${member.lens}` : member.role} · ${member.state.toUpperCase()}`,
      data: { room, member },
    };
    this.interactables.push(interactable);

    const deskRec = {
      room,
      member,
      group,
      monitor,
      rig: null,
      ledIdx: ledRef.index,
      glowIdx: glowRef.index,
      lastLedHex: "#22c55e",
      beacon,
      attentionBeam,
      attentionDiamond: diamond,
      worldPos: worldInteractPos,
      interactable,
    };
    this.desks.set(interactable.id, deskRec);

    pendingRigs.push({
      member,
      group,
      deskRec,
      chairIdx: swivelRef.index,
      chairWorldX,
      chairWorldZ,
      boxWorldX,
      boxWorldZ,
      rotY,
    });
  }

  _spawnStickyBurst(origin) {
    const initParticle = (p) => {
      if (!p.active) this._activeParticleCount++;
      p.active = true;
      p.pos.set(
        origin.x + (Math.random() - 0.5) * 0.4,
        origin.y + 0.2 + Math.random() * 0.2,
        origin.z + (Math.random() - 0.5) * 0.4,
      );
      p.vel.set((Math.random() - 0.5) * 3.4, 1.8 + Math.random() * 2.2, (Math.random() - 0.5) * 3.4);
      p.rot.set(Math.random() * 3, Math.random() * 3, Math.random() * 3);
      p.rotVel.set((Math.random() - 0.5) * 12, (Math.random() - 0.5) * 12, (Math.random() - 0.5) * 12);
      p.life = 1.6 + Math.random() * 0.7;
    };
    let spawned = 0;
    for (let i = 0; i < MAX_STICKY_PARTICLES && spawned < 14; i++) {
      if (!this.particleState[i].active) {
        initParticle(this.particleState[i]);
        spawned++;
      }
    }
    for (let i = 0; i < MAX_STICKY_PARTICLES && spawned < 14; i++) {
      initParticle(this.particleState[i]);
      spawned++;
    }
    this.particlePool.visible = true;
  }

  throwHands() {
    if (this.swingTimer > 0.14) return;
    this.swingTimer = 0.30;
    this.swingSide *= -1;
    this.cameraPunch = 0.08;

    _scratchEuler.set(0, this.yaw, 0, "YXZ");
    _scratchForward.set(0, 0, -1).applyEuler(_scratchEuler);
    let hitDesk = null;
    let bestScore = Infinity;
    for (const desk of this.desks.values()) {
      _scratchDelta.subVectors(desk.worldPos, this.playerPos);
      _scratchDelta.y = 0;
      const dist = _scratchDelta.length();
      if (dist > 2.75) continue;
      const dot = _scratchDelta.divideScalar(Math.max(0.0001, dist)).dot(_scratchForward);
      if (dot > 0.42 && dist < bestScore) {
        bestScore = dist;
        hitDesk = desk;
      }
    }

    if (hitDesk) {
      this.audio.playSwing(true);
      hitDesk.rig.triggerSlap(1.0);
      this._spawnStickyBurst(hitDesk.worldPos);
      this.renderer.shadowMap.needsUpdate = true;
      this.callbacks.onSlapWorker?.(hitDesk.room, hitDesk.member);
    } else {
      this.audio.playSwing(false);
    }
  }

  _resolveCollisions(pos) {
    pos.x = THREE.MathUtils.clamp(pos.x, this.floorBounds.minX + 0.5, this.floorBounds.maxX - 0.5);
    pos.z = THREE.MathUtils.clamp(pos.z, this.floorBounds.minZ + 0.5, this.floorBounds.maxZ - 0.5);
    const r2 = PLAYER_RADIUS * PLAYER_RADIUS;
    for (let i = 0; i < this.colliders.length; i++) {
      const box = this.colliders[i];
      const cx = THREE.MathUtils.clamp(pos.x, box.minX, box.maxX);
      const cz = THREE.MathUtils.clamp(pos.z, box.minZ, box.maxZ);
      const dx = pos.x - cx;
      const dz = pos.z - cz;
      const distSq = dx * dx + dz * dz;
      if (distSq < r2) {
        const dist = Math.sqrt(distSq);
        if (dist > 0.0001) {
          const push = PLAYER_RADIUS - dist;
          pos.x += (dx / dist) * push;
          pos.z += (dz / dist) * push;
        } else {
          const dl = Math.abs(pos.x - box.minX);
          const dr = Math.abs(box.maxX - pos.x);
          const dt = Math.abs(pos.z - box.minZ);
          const db = Math.abs(box.maxZ - pos.z);
          const m = Math.min(dl, dr, dt, db);
          if (m === dl) pos.x = box.minX - PLAYER_RADIUS;
          else if (m === dr) pos.x = box.maxX + PLAYER_RADIUS;
          else if (m === dt) pos.z = box.minZ - PLAYER_RADIUS;
          else pos.z = box.maxZ + PLAYER_RADIUS;
        }
      }
    }
  }

  _syncSunShadow(force = false) {
    // Snap directional shadow frustum to 3m grid around player so shadows cover the entire active zone crisply!
    const snapX = Math.round(this.playerPos.x / 3) * 3;
    const snapZ = Math.round(this.playerPos.z / 3) * 3;
    if (force || snapX !== this._lastShadowSnapX || snapZ !== this._lastShadowSnapZ) {
      this._lastShadowSnapX = snapX;
      this._lastShadowSnapZ = snapZ;
      this.sunLight.target.position.set(snapX, 0, snapZ);
      this.sunLight.position.set(snapX + 11, 13, snapZ + 9);
      this.sunLight.target.updateMatrixWorld();
      this.renderer.shadowMap.needsUpdate = true;
    }
  }

  _snapSpotToTroffer(troffers, spot, prev) {
    const next = nearestTroffer(troffers, this.playerPos);
    if (next && next !== prev) {
      spot.position.set(next.x, CEILING_Y - 0.14, next.z);
      spot.target.position.set(next.x, 0, next.z);
      spot.target.updateMatrixWorld();
      this.renderer.shadowMap.needsUpdate = true;
    }
    return next;
  }

  _updateInteriorLights(elapsed) {
    // Re-render shadows only when the active troffer changes.
    this._activeHallTroffer = this._snapSpotToTroffer(this._hallTroffers, this.hallSpot, this._activeHallTroffer);
    const activeHall = this._activeHallTroffer;
    if (activeHall) {
      const sag = activeHall.flicker ? ballastSag(elapsed, activeHall.phase) : 1;
      this.hallSpot.intensity = 28 * sag;
    }

    const prevBay = this._activeBayTroffer;
    const nextBay = this._snapSpotToTroffer(this._bayTroffers, this.baySpot, prevBay);
    if (nextBay) {
      this._activeBayTroffer = nextBay;
      if (nextBay !== prevBay) {
        this.baySpot.color.set(nextBay.ultra ? "#ff9e4a" : nextBay.warm ? "#ffebd2" : "#d8f0ec");
      }
      const baseIntensity = nextBay.ultra ? (30 + Math.sin(elapsed * 3.8) * 3.8) : nextBay.warm ? 25 : 28;
      const sag = nextBay.flicker ? ballastSag(elapsed, nextBay.phase) : 1;
      this.baySpot.intensity = baseIntensity * sag;
    }

    if (this._flickerTileMat) {
      let sag = 1;
      if (activeHall?.flicker) sag = ballastSag(elapsed, activeHall.phase);
      else if (nextBay?.flicker) sag = ballastSag(elapsed, nextBay.phase);
      this._flickerTileMat.emissiveIntensity = this._flickerTileBase * (0.84 + 0.16 * sag);
    }

    // Keep bounce fill elevated to avoid eye-level specular hotspots on wall screens.
    let nearest = null;
    let bestD2 = Infinity;
    for (const bay of this.bays.values()) {
      const dx = bay.midX - this.playerPos.x;
      const dz = bay.centerZ - this.playerPos.z;
      const d2 = dx * dx + dz * dz;
      if (d2 < bestD2) {
        bestD2 = d2;
        nearest = bay;
      }
    }
    if (nearest && bestD2 < 144) {
      this.bayAccentLight.position.set(nearest.midX, 2.75, nearest.centerZ);
      if (nearest.room.ultra) {
        this.bayAccentLight.color.set("#fb923c");
        this.bayAccentLight.intensity = 2.8 + Math.sin(elapsed * 3.8) * 0.35;
      } else {
        this.bayAccentLight.color.set("#dcebff");
        this.bayAccentLight.intensity = 2.0;
      }
    } else {
      this.bayAccentLight.position.set(this.playerPos.x, 2.8, this.playerPos.z);
      this.bayAccentLight.color.set("#e2eeff");
      this.bayAccentLight.intensity = 1.8;
    }
  }

  _updateMovement(dt) {
    if (this.inspecting) return;

    if (this._glide) {
      this._glide.t += dt;
      const u = Math.min(1, this._glide.t / this._glide.dur);
      const ease = 1 - Math.pow(1 - u, 3);
      this.playerPos.lerpVectors(this._glide.startPos, this._glide.endPos, ease);
      this.yaw = THREE.MathUtils.lerp(this._glide.startYaw, this._glide.endYaw, ease);
      this.pitch = THREE.MathUtils.lerp(this._glide.startPitch, this._glide.endPitch, ease);
      this.camera.position.copy(this.playerPos);
      this.camera.rotation.set(this.pitch, this.yaw, 0, "YXZ");
      this._syncSunShadow(false);
      if (u >= 1) this._glide = null;
      return;
    }

    let fwd = 0;
    let strafe = 0;
    if (this.keys.has("KeyW") || this.keys.has("ArrowUp")) fwd += 1;
    if (this.keys.has("KeyS") || this.keys.has("ArrowDown")) fwd -= 1;
    if (this.keys.has("KeyD") || this.keys.has("ArrowRight")) strafe += 1;
    if (this.keys.has("KeyA") || this.keys.has("ArrowLeft")) strafe -= 1;

    const speed = (this.keys.has("ShiftLeft") || this.keys.has("ShiftRight")) ? 6.4 : 3.9;
    _scratchMove.set(0, 0, 0);
    if (fwd !== 0 || strafe !== 0) {
      const sin = Math.sin(this.yaw);
      const cos = Math.cos(this.yaw);
      _scratchMove.x = -sin * fwd + cos * strafe;
      _scratchMove.z = -cos * fwd - sin * strafe;
      _scratchMove.normalize().multiplyScalar(speed);
    }

    this.vel.lerp(_scratchMove, Math.min(1, dt * 13));
    this.playerPos.x += this.vel.x * dt;
    this.playerPos.z += this.vel.z * dt;
    this._resolveCollisions(this.playerPos);
    this._syncSunShadow(false);

    const horizSpeed = Math.hypot(this.vel.x, this.vel.z);
    if (horizSpeed > 0.35) {
      this.bobTime += dt * (horizSpeed * 2.35);
      if (Math.sin(this.bobTime) < -0.92) this.audio.playFootstep();
    }

    this.cameraPunch = Math.max(0, this.cameraPunch - dt * 0.45);
    const bobOffset = horizSpeed > 0.25 ? Math.sin(this.bobTime) * 0.032 : 0;
    this.camera.position.set(this.playerPos.x, EYE_Y + bobOffset, this.playerPos.z);
    this.camera.rotation.set(
      this.pitch + this.cameraPunch * 0.35,
      this.yaw + this.cameraPunch * this.swingSide * 0.4,
      0,
      "YXZ",
    );
  }

  _updateFirstPersonHands(dt, elapsed) {
    if (this.swingTimer > 0) {
      this.swingTimer = Math.max(0, this.swingTimer - dt);
      const t = 1 - this.swingTimer / 0.30;
      const arc = Math.sin(t * Math.PI);
      const activeHand = this.swingSide > 0 ? this.fpRight : this.fpLeft;
      const idleHand = this.swingSide > 0 ? this.fpLeft : this.fpRight;

      activeHand.position.set(
        this.swingSide * (0.34 - arc * 0.38),
        -0.36 + arc * 0.24,
        -0.40 - arc * 0.26,
      );
      activeHand.rotation.set(arc * 0.35, -this.swingSide * arc * 0.9, this.swingSide * arc * 0.55);

      idleHand.position.set(-this.swingSide * 0.34, -0.42, -0.42);
      idleHand.rotation.set(0, 0, 0);
    } else {
      const idleBob = Math.sin(elapsed * 2.2) * 0.008;
      this.fpLeft.position.set(-0.34, -0.44 + idleBob, -0.42);
      this.fpLeft.rotation.set(0, 0, 0);
      this.fpRight.position.set(0.34, -0.44 - idleBob, -0.42);
      this.fpRight.rotation.set(0, 0, 0);
    }
    if (this.holdingCoffee) {
      this.coffeeMug.position.y = -0.22 + Math.sin(elapsed * 2.4) * 0.006;
    }
  }

  _updateTargetPrompt() {
    _scratchEuler.set(0, this.yaw, 0, "YXZ");
    _scratchForward.set(0, 0, -1).applyEuler(_scratchEuler);
    let best = null;
    let bestDist = Infinity;
    for (let i = 0; i < this.interactables.length; i++) {
      const item = this.interactables[i];
      _scratchDelta.subVectors(item.pos, this.playerPos);
      _scratchDelta.y = 0;
      const dist = _scratchDelta.length();
      const maxDist = item.type === "headroom" || item.type === "room" ? 3.8 : 2.65;
      if (dist > maxDist) continue;
      const dot = _scratchDelta.divideScalar(Math.max(0.0001, dist)).dot(_scratchForward);
      if (dot > 0.35 && dist < bestDist) {
        bestDist = dist;
        best = item;
      }
    }
    if ((best?.id || null) !== (this.activeTarget?.id || null)) {
      this.activeTarget = best;
      this.callbacks.onTargetChange?.(best);
    }
  }

  _updateParticles(dt) {
    if (this._activeParticleCount === 0) return;
    let active = 0;
    const damp = Math.exp(-1.1 * dt);
    for (let i = 0; i < MAX_STICKY_PARTICLES; i++) {
      const p = this.particleState[i];
      if (!p.active) continue;
      p.life -= dt;
      if (p.life <= 0) {
        p.active = false;
        this.particlePool.setMatrixAt(i, _scratchMat.compose(_scratchPos.set(0, -10, 0), _scratchQuat.identity(), _scratchZero));
        continue;
      }
      active++;
      p.vel.y -= 4.8 * dt;
      p.vel.multiplyScalar(damp);
      p.pos.addScaledVector(p.vel, dt);
      if (p.pos.y < 0.04) {
        p.pos.y = 0.04;
        p.vel.set(0, 0, 0);
      }
      p.rot.x += p.rotVel.x * dt;
      p.rot.y += p.rotVel.y * dt;
      p.rot.z += p.rotVel.z * dt;
      _scratchQuat.setFromEuler(p.rot);
      _scratchScale.set(0.11, 0.11, 1);
      this.particlePool.setMatrixAt(i, _scratchMat.compose(p.pos, _scratchQuat, _scratchScale));
    }
    this._activeParticleCount = active;
    this.particlePool.instanceMatrix.needsUpdate = true;
    if (active === 0) this.particlePool.visible = false;
  }

  _updateDustMotes(elapsed) {
    const mesh = this._dustMesh;
    if (!mesh) return;
    const px = this.playerPos.x;
    const pz = this.playerPos.z;
    const base = this._dustBase;
    const phase = this._dustPhase;
    _scratchQuat.copy(this.camera.quaternion);
    for (let i = 0; i < DUST_MOTE_COUNT; i++) {
      const i3 = i * 3;
      const i2 = i * 2;
      const ph = phase[i2];
      const freq = phase[i2 + 1];
      const driftX =
        Math.sin(elapsed * (0.16 + freq * 0.14) + ph) * 0.34 +
        Math.sin(elapsed * 0.09 + ph * 2.3) * 0.20;
      const driftY = Math.sin(elapsed * (0.22 + freq * 0.10) + ph * 1.7) * 0.16;
      const driftZ =
        Math.cos(elapsed * (0.14 + freq * 0.13) + ph * 0.9) * 0.34 +
        Math.cos(elapsed * 0.08 + ph * 1.4) * 0.20;
      let relX = base[i3] - px + driftX;
      relX = ((relX % DUST_SPAN) + DUST_SPAN) % DUST_SPAN - DUST_HALF_SPAN;
      let relZ = base[i3 + 2] - pz + driftZ;
      relZ = ((relZ % DUST_SPAN) + DUST_SPAN) % DUST_SPAN - DUST_HALF_SPAN;
      let y = base[i3 + 1] + driftY;
      y = DUST_Y_MIN + (((y - DUST_Y_MIN) % DUST_Y_SPAN) + DUST_Y_SPAN) % DUST_Y_SPAN;
      const size = 0.018 + ((i * 7) % 11) * 0.0022;
      _scratchPos.set(px + relX, y, pz + relZ);
      _scratchScale.set(size, size, 1);
      _scratchMat.compose(_scratchPos, _scratchQuat, _scratchScale);
      mesh.setMatrixAt(i, _scratchMat);
    }
    mesh.instanceMatrix.needsUpdate = true;
  }

  _updateFlashlight() {
    if (this.flashlight.intensity <= 0) return;
    _scratchEuler.set(this.pitch, this.yaw, 0, "YXZ");
    _scratchForward.set(0, 0, -1).applyEuler(_scratchEuler);
    _scratchRight.set(Math.cos(this.yaw), 0, -Math.sin(this.yaw));
    this.flashlight.position.copy(this.camera.position).addScaledVector(_scratchRight, 0.24);
    this.flashlight.position.y -= 0.16;
    _scratchTarget.copy(this.flashlight.position).addScaledVector(_scratchForward, 7.0);
    this.flashlight.target.position.copy(_scratchTarget);
    this.flashlight.target.updateMatrixWorld();
  }

  _updateCameraLeds(elapsed) {
    const indices = this._cameraLedIndices;
    if (!indices || indices.length === 0 || !this._pcLedMesh?.instanceColor) return;
    const on = Math.sin(elapsed * 4.2) > 0.15;
    if (on === this._cameraLedOn) return;
    this._cameraLedOn = on;
    _scratchCol.setRGB(on ? 1.0 : 0.12, on ? 0.22 : 0.02, on ? 0.22 : 0.02);
    for (let i = 0; i < indices.length; i++) {
      this._pcLedMesh.setColorAt(indices[i], _scratchCol);
    }
    this._pcLedMesh.instanceColor.needsUpdate = true;
  }

  getMinimapState() {
    for (let i = 0; i < this._minimapWorkers.length; i++) {
      const w = this._minimapWorkers[i];
      w.state = w.desk.member.state;
    }
    return {
      player: { x: this.playerPos.x, z: this.playerPos.z, yaw: this.yaw },
      bounds: this.floorBounds,
      bays: this._minimapBays,
      workers: this._minimapWorkers,
    };
  }

  start() {
    const tick = () => {
      if (!this._running) return;
      requestAnimationFrame(tick);
      const dt = Math.min(0.05, this._clock.getDelta());
      const elapsed = this._clock.elapsedTime;

      this._updateMovement(dt);
      this._updateFirstPersonHands(dt, elapsed);
      this._updateTargetPrompt();
      this._updateParticles(dt);
      this._updateDustMotes?.(elapsed);
      this._updateFlashlight?.();
      this._updateCameraLeds?.(elapsed);
      this._updateInteriorLights(elapsed);

      // Flush up to 2 dirty display canvas uploads per frame (nearest to camera first!)
      flushDisplayQueue(this.playerPos, 2);

      // Shared pulsing materials (1 uniform update for all blocked desks!)
      this._beaconMat.emissiveIntensity = 1.1 + Math.abs(Math.sin(elapsed * 6.5)) * 2.1;
      this._attentionBeamMat.opacity = 0.24 + Math.abs(Math.sin(elapsed * 3.0)) * 0.24;

      let anyChairSpun = false;
      let anyNearAnimated = false;
      for (const desk of this.desks.values()) {
        const dx = desk.worldPos.x - this.playerPos.x;
        const dz = desk.worldPos.z - this.playerPos.z;
        const distSq = dx * dx + dz * dz;
        desk.rig.update(dt, elapsed, this.playerPos, distSq);
        if (Math.abs(desk.rig.spinVel) > 0.05) anyChairSpun = true;
        if (distSq < 144 && desk.member.state !== "retired" && desk.member.state !== "gone") {
          anyNearAnimated = true;
        }
        if (desk.attentionBeam?.visible && desk.attentionDiamond) {
          desk.attentionDiamond.rotation.y = elapsed * 2.2;
          desk.attentionDiamond.position.y = 2.22 + Math.sin(elapsed * 3.5) * 0.10;
        }
      }

      // Bounded 6 Hz shadow refresh while nearby workers animate arms/postures
      if (anyNearAnimated) {
        this._shadowAnimTimer = (this._shadowAnimTimer || 0) + dt;
        if (this._shadowAnimTimer >= ANIM_SHADOW_INTERVAL) {
          this._shadowAnimTimer = 0;
          this.renderer.shadowMap.needsUpdate = true;
        }
      }

      if (this._chairSwivelNeedsUpload && this._chairSwivelMesh) {
        this._chairSwivelMesh.instanceMatrix.needsUpdate = true;
        this._chairSwivelNeedsUpload = false;
        if (anyChairSpun) this.renderer.shadowMap.needsUpdate = true;
      }
      if (this._lowerBodyNeedsUpload && this._lowerBodyMesh) {
        this._lowerBodyMesh.instanceMatrix.needsUpdate = true;
        this._lowerBodyNeedsUpload = false;
      }
      if (this._bankerBoxNeedsUpload && this._bankerBoxMesh) {
        this._bankerBoxMesh.instanceMatrix.needsUpdate = true;
        this._bankerBoxNeedsUpload = false;
        // Occupancy transition (active <-> retired) adds/removes worker shadow casters.
        this.renderer.shadowMap.needsUpdate = true;
      }

      this.renderer.render(this.scene, this.camera);
    };
    tick();
  }
}
