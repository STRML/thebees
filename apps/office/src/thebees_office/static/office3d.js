// Walkable Three.js Severance-style 3D Office floor, cubicles, collision, first-person hands & particles.

import * as THREE from "./vendor/three.module.min.js";
import { OfficeWorkerRig } from "./characters.js";
import {
  BayShowcaseDisplay,
  HeadroomTvDisplay,
  KanbanWhiteboardDisplay,
  WorkerMonitorDisplay,
  createCarpetTexture,
  createOpenSeatTexture,
  createSignTexture,
  createWallPanelTexture,
} from "./monitors.js";

const CEILING_Y = 3.45;
const EYE_Y = 1.62;
const HALL_HALF_W = 2.6;
const BAY_DEPTH = 10.0; // X extent from hallway wall to back showcase wall
const BAY_SPAN = 9.4;   // Z extent of each bay
const BAY_GAP = 0.6;
const DOOR_HALF_W = 1.55;
const PLAYER_RADIUS = 0.38;

const STICKY_COLORS = ["#fef08a", "#fca5a5", "#93c5fd", "#86efac", "#fdba74"];

function stdMat(color, roughness = 0.72, metalness = 0.08, extra = {}) {
  return new THREE.MeshStandardMaterial({ color, roughness, metalness, ...extra });
}

export class OfficeScene {
  constructor(canvas, audio, callbacks) {
    this.canvas = canvas;
    this.audio = audio;
    this.callbacks = callbacks;

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color("#dce5f2");
    this.scene.fog = new THREE.Fog("#dce5f2", 24, 62);

    this.camera = new THREE.PerspectiveCamera(70, window.innerWidth / window.innerHeight, 0.08, 90);
    this.camera.rotation.order = "YXZ";

    this.renderer = new THREE.WebGLRenderer({ canvas, antialias: true, powerPreference: "high-performance" });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(window.innerWidth, window.innerHeight);
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.08;

    // Shared materials & procedural textures
    this.carpetTex = createCarpetTexture();
    this.wallTex = createWallPanelTexture();
    this.mats = {
      carpet: new THREE.MeshStandardMaterial({ map: this.carpetTex, roughness: 0.94, metalness: 0.02 }),
      wall: new THREE.MeshStandardMaterial({ map: this.wallTex, roughness: 0.85, metalness: 0.04 }),
      ceiling: stdMat("#eef3fa", 0.88, 0.02, { emissive: "#d9e3f2", emissiveIntensity: 0.42 }),
      lightTile: new THREE.MeshStandardMaterial({
        color: "#ffffff",
        emissive: "#f4f9ff",
        emissiveIntensity: 1.15,
        roughness: 0.25,
      }),
      ultraLightTile: new THREE.MeshStandardMaterial({
        color: "#fff1e6",
        emissive: "#fb923c",
        emissiveIntensity: 1.25,
        roughness: 0.25,
      }),
      mullion: stdMat("#263143", 0.4, 0.55),
      glass: new THREE.MeshPhysicalMaterial({
        color: "#bfe0ff",
        transparent: true,
        opacity: 0.22,
        roughness: 0.08,
        metalness: 0.1,
        transmission: 0.2,
      }),
      divider: stdMat("#435063", 0.88, 0.04),
      dividerTrim: stdMat("#8292a8", 0.35, 0.65),
      deskTop: stdMat("#cfa574", 0.62, 0.05),
      deskMat: stdMat("#1f2937", 0.88, 0.02),
      blackMetal: stdMat("#151b24", 0.45, 0.35),
      cabinet: stdMat("#f1f5f9", 0.55, 0.08),
      counter: stdMat("#e2e8f0", 0.35, 0.15),
    };

    // Lighting
    this.scene.add(new THREE.HemisphereLight("#f4f8ff", "#6e86d6", 0.92));
    const dir = new THREE.DirectionalLight("#ffffff", 0.55);
    dir.position.set(8, 16, 10);
    dir.castShadow = true;
    dir.shadow.mapSize.set(1024, 1024);
    this.scene.add(dir);

    this.worldGroup = new THREE.Group();
    this.scene.add(this.worldGroup);

    // First-person hands + optional coffee mug attached to camera
    this._buildFirstPersonRig();
    this.scene.add(this.camera);

    // State
    this.colliders = []; // { minX, maxX, minZ, maxZ }
    this.desks = new Map(); // `${room}::${agent}` -> desk record
    this.bays = new Map(); // room -> bay record
    this.interactables = []; // { type, id, pos, label, sub, data }
    this.particles = [];
    this.stickyGeo = new THREE.PlaneGeometry(0.11, 0.11);
    this.stickyMats = STICKY_COLORS.map((col) => new THREE.MeshBasicMaterial({ color: col, side: THREE.DoubleSide }));
    this._ownedTextures = [];
    this.headroomTv = new HeadroomTvDisplay();
    this.layoutSig = "";
    this.floorBounds = { minX: -14, maxX: 14, minZ: -36, maxZ: 12 };
    this.bayTeleports = []; // [{ label, pos, yaw }]

    // Player controller state
    this.playerPos = new THREE.Vector3(0, EYE_Y, 2.8);
    this.yaw = 0; // looking along -Z down the central hallway
    this.pitch = -0.04;
    this.vel = new THREE.Vector3();
    this.keys = new Set();
    this.pointerLocked = false;
    this.bobTime = 0;
    this.inspecting = false;
    this.holdingCoffee = false;

    // Throw-hands animation state
    this.swingTimer = 0;
    this.swingSide = 1;
    this.cameraPunch = 0;
    this._glide = null; // { startPos, endPos, startYaw, endYaw, startPitch, endPitch, t, dur }

    this.activeTarget = null;
    this._clock = new THREE.Clock();
    this._running = true;

    this._bindEvents();
  }

  _buildFirstPersonRig() {
    this.fpRig = new THREE.Group();
    const skin = stdMat("#e2b38f", 0.65, 0.02);
    const sleeve = stdMat("#1f2a3c", 0.8, 0.05);
    const cuff = stdMat("#f1f5f9", 0.75, 0.02);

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
      const palm = new THREE.Mesh(new THREE.BoxGeometry(0.09, 0.045, 0.11), skin);
      palm.position.set(0, 0, -0.04);
      g.add(palm);
      g.position.set(side * 0.34, -0.38, -0.42);
      return g;
    };

    this.fpLeft = makeHand(-1);
    this.fpRight = makeHand(1);
    this.fpRig.add(this.fpLeft, this.fpRight);

    // Held coffee mug (toggled at Kitchenette!)
    this.coffeeMug = new THREE.Group();
    const cup = new THREE.Mesh(new THREE.CylinderGeometry(0.045, 0.038, 0.105, 14), stdMat("#f8fafc", 0.3, 0.08));
    const coffee = new THREE.Mesh(new THREE.CylinderGeometry(0.04, 0.04, 0.01, 12), stdMat("#3b1f12", 0.2, 0.1));
    coffee.position.y = 0.045;
    const handle = new THREE.Mesh(new THREE.TorusGeometry(0.026, 0.008, 6, 12), stdMat("#f8fafc", 0.3, 0.08));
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

    // Drag-to-look fallback when Pointer Lock isn't active (great for trackpads/Playwright)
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
      }
    });

    window.addEventListener("keyup", (e) => {
      this.keys.delete(e.code);
    });
  }

  requestPointerLock() {
    this.audio.unlock();
    this.canvas.requestPointerLock?.();
  }

  exitPointerLock() {
    if (document.pointerLockElement) {
      document.exitPointerLock?.();
    }
  }

  setInspecting(flag) {
    this.inspecting = flag;
    this.keys.clear();
    if (flag) {
      this.exitPointerLock();
    }
  }

  toggleCoffee() {
    this.holdingCoffee = !this.holdingCoffee;
    this.coffeeMug.visible = this.holdingCoffee;
    if (this.holdingCoffee) {
      this.audio.playCoffee();
    }
    return this.holdingCoffee;
  }

  teleportToBay(index) {
    const tp = this.bayTeleports[index];
    if (!tp) return false;
    this._glide = null;
    this.playerPos.copy(tp.pos);
    this.yaw = tp.yaw;
    this.pitch = -0.04;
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
    // Shortest angular delta for smooth glide
    let dyaw = ((endYaw - this.yaw + Math.PI * 3) % (Math.PI * 2)) - Math.PI;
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

  _addBox(w, h, d, x, y, z, material, { collide = false, shadow = false, parent = this.worldGroup } = {}) {
    const mesh = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), material);
    mesh.position.set(x, y, z);
    if (shadow) {
      mesh.castShadow = true;
      mesh.receiveShadow = true;
    }
    parent.add(mesh);
    if (collide) {
      this.colliders.push({
        minX: x - w / 2,
        maxX: x + w / 2,
        minZ: z - d / 2,
        maxZ: z + d / 2,
      });
    }
    return mesh;
  }

  _clearWorld() {
    const sharedMats = new Set([...Object.values(this.mats), ...this.stickyMats]);
    const sharedTex = new Set([this.carpetTex, this.wallTex, this.headroomTv.texture]);
    this.worldGroup.traverse((obj) => {
      if (obj.geometry && !obj.isSprite && obj.geometry !== this.stickyGeo) {
        obj.geometry.dispose();
      }
      if (obj.material) {
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
        for (const m of mats) {
          if (m.map && !sharedTex.has(m.map)) m.map.dispose();
          if (!sharedMats.has(m)) m.dispose();
        }
      }
    });
    while (this.worldGroup.children.length) {
      this.worldGroup.remove(this.worldGroup.children[0]);
    }
    this.particles = [];
    this.colliders = [];
    this.desks.clear();
    this.bays.clear();
    this.interactables = [];
    this.bayTeleports = [];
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

    if (sig !== this.layoutSig) {
      const firstBuild = this.layoutSig === "";
      this.layoutSig = sig;
      this._rebuildFloor(rooms, archived);
      if (firstBuild) {
        if (snap.focus_room) {
          const idx = rooms.findIndex((r) => r.room === snap.focus_room);
          if (idx >= 0) this.teleportToBay(idx);
        } else if (rooms.length > 0) {
          // Spawn right inside the main hallway looking cleanly at Bay 01 & down the corridor!
          this.playerPos.set(0, EYE_Y, 1.8);
          this.yaw = 0.28;
          this.pitch = -0.05;
        }
      }
    }

    for (const room of rooms) {
      const bay = this.bays.get(room.room);
      if (bay) {
        bay.showcase.update(room);
        bay.kanban?.update(room);
      }
      for (const member of room.members || []) {
        const key = `${room.room}::${member.agent}`;
        const desk = this.desks.get(key);
        if (desk) {
          desk.room = room;
          desk.member = member;
          desk.monitor.update(room, member);
          desk.rig.applyMemberState(member);
          const ledCol =
            member.state === "working" ? "#22c55e"
            : member.state === "blocked" ? "#ef4444"
            : member.state === "waiting" ? "#f59e0b"
            : "#334155";
          desk.ledMat.color.set(ledCol);
          desk.ledMat.emissive.set(ledCol);
          desk.beacon.visible = member.state === "blocked";
          const att = member.attention;
          if (desk.attentionBeam) {
            desk.attentionBeam.visible = Boolean(att);
            if (att) {
              const bCol = att.kind === "blocked" ? "#ef4444" : att.kind === "changes_needed" ? "#f97316" : "#38bdf8";
              desk.attentionBeamMat.color.set(bCol);
              desk.attentionBeamMat.emissive.set(bCol);
              if (desk._attLabel !== att.label && desk.attentionBeam.children[2]) {
                desk._attLabel = att.label;
                const spr = desk.attentionBeam.children[2];
                spr.material.map?.dispose();
                spr.material.map = createSignTexture(`! ${att.label}`, { bg: bCol, fg: "#ffffff", width: 256, height: 64 });
                spr.material.needsUpdate = true;
              }
            }
          }
          const attTag = att ? ` · ! ${att.label}` : "";
          desk.interactable.sub = `${member.lens ? `lens:${member.lens}` : member.role} · ${member.state.toUpperCase()}${attTag}`;
          desk.interactable.data = { room, member };
        }
      }
    }

    this.headroomTv.update(snap.headroom, snap.totals);
  }

  _rebuildFloor(rooms, archived) {
    this._clearWorld();

    const rowsCount = Math.max(1, Math.ceil(rooms.length / 2));
    const northZ = -(rowsCount * (BAY_SPAN + BAY_GAP) + 3.2);
    const southZ = 9.4;
    const totalLen = southZ - northZ;
    const centerZ = (northZ + southZ) / 2;

    this.floorBounds = { minX: -(HALL_HALF_W + BAY_DEPTH + 1), maxX: HALL_HALF_W + BAY_DEPTH + 1, minZ: northZ - 1, maxZ: southZ + 1 };

    // Continuous blue Severance carpet across hallway + bays
    const floorW = (HALL_HALF_W + BAY_DEPTH) * 2 + 2;
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(floorW, totalLen + 2), this.mats.carpet);
    floor.rotation.x = -Math.PI / 2;
    floor.position.set(0, 0, centerZ);
    floor.receiveShadow = true;
    this.worldGroup.add(floor);

    // Continuous ceiling slab
    const ceiling = new THREE.Mesh(new THREE.PlaneGeometry(floorW, totalLen + 2), this.mats.ceiling);
    ceiling.rotation.x = Math.PI / 2;
    ceiling.position.set(0, CEILING_Y, centerZ);
    this.worldGroup.add(ceiling);

    // Recessed fluorescent hallway light grid
    for (let z = southZ - 2; z > northZ + 1.5; z -= 4.2) {
      const panel = new THREE.Mesh(new THREE.PlaneGeometry(2.6, 1.3), this.mats.lightTile);
      panel.rotation.x = Math.PI / 2;
      panel.position.set(0, CEILING_Y - 0.015, z);
      this.worldGroup.add(panel);

      const pt = new THREE.PointLight("#eef5ff", 0.52, 11, 1.6);
      pt.position.set(0, CEILING_Y - 0.35, z);
      this.worldGroup.add(pt);
    }

    // Build South Kitchenette & Headroom Lounge
    this._buildKitchenette(southZ);

    // Build North Archive Wing / Severed Elevator
    this._buildArchiveWing(northZ, archived);

    // Build Room Bays (alternating left/right down the corridor)
    const occupiedSlots = new Set();
    rooms.forEach((room, idx) => {
      const row = Math.floor(idx / 2);
      const side = idx % 2 === 0 ? -1 : 1; // -1 left, +1 right
      occupiedSlots.add(`${row}:${side}`);
      const bayCenterZ = -(row * (BAY_SPAN + BAY_GAP) + BAY_SPAN / 2 + 1.2);
      this._buildBay(room, idx, side, bayCenterZ);
    });

    // Seal unused hallway sides with clean Severance paneled corridor walls + wayfinding signs
    for (let row = 0; row < rowsCount; row++) {
      const bayCenterZ = -(row * (BAY_SPAN + BAY_GAP) + BAY_SPAN / 2 + 1.2);
      for (const side of [-1, 1]) {
        if (!occupiedSlots.has(`${row}:${side}`)) {
          this._addBox(0.24, CEILING_Y, BAY_SPAN + BAY_GAP, side * HALL_HALF_W, CEILING_Y / 2, bayCenterZ, this.mats.wall, { collide: true });
          const signTex = createSignTexture(
            side === -1 ? "← LOUNGE / HEADROOM" : "THEBEES FLOOR 01",
            { bg: "#1d293e", fg: "#e2ecff", accent: "#60a5fa", width: 512, height: 96 },
          );
          const sign = new THREE.Mesh(new THREE.PlaneGeometry(2.4, 0.45), new THREE.MeshBasicMaterial({ map: signTex }));
          sign.position.set(side * (HALL_HALF_W - 0.14), 2.15, bayCenterZ);
          sign.rotation.y = side === -1 ? Math.PI / 2 : -Math.PI / 2;
          this.worldGroup.add(sign);
        }
      }
    }

    // Short corridor walls connecting bays to kitchenette/archive ends
    for (const side of [-1, 1]) {
      this._addBox(0.24, CEILING_Y, 3.0, side * HALL_HALF_W, CEILING_Y / 2, 0.4, this.mats.wall, { collide: true });
      this._addBox(0.24, CEILING_Y, 3.4, side * HALL_HALF_W, CEILING_Y / 2, northZ + 1.7, this.mats.wall, { collide: true });
    }
  }

  _buildKitchenette(southZ) {
    // Open south lounge spanning X = -5.6 to +5.6, Z = 2.0 to southZ
    const loungeHalfW = 5.6;
    // South back wall
    this._addBox(loungeHalfW * 2, CEILING_Y, 0.25, 0, CEILING_Y / 2, southZ, this.mats.wall, { collide: true });
    // Side walls of lounge
    this._addBox(0.25, CEILING_Y, southZ - 1.9, -loungeHalfW, CEILING_Y / 2, (southZ + 1.9) / 2, this.mats.wall, { collide: true });
    this._addBox(0.25, CEILING_Y, southZ - 1.9, loungeHalfW, CEILING_Y / 2, (southZ + 1.9) / 2, this.mats.wall, { collide: true });
    // Wing walls connecting hallway (2.6) to lounge (5.6) at Z = 1.9
    this._addBox(loungeHalfW - HALL_HALF_W, CEILING_Y, 0.25, -(HALL_HALF_W + (loungeHalfW - HALL_HALF_W) / 2), CEILING_Y / 2, 1.9, this.mats.wall, { collide: true });
    this._addBox(loungeHalfW - HALL_HALF_W, CEILING_Y, 0.25, HALL_HALF_W + (loungeHalfW - HALL_HALF_W) / 2, CEILING_Y / 2, 1.9, this.mats.wall, { collide: true });

    // Overhead signage
    const loungeSignTex = createSignTexture("BREAK ROOM · HEADROOM & COFFEE", {
      bg: "#162436", fg: "#e0f2fe", accent: "#38bdf8", width: 768, height: 112,
    });
    const loungeSign = new THREE.Mesh(new THREE.PlaneGeometry(3.4, 0.5), new THREE.MeshBasicMaterial({ map: loungeSignTex }));
    loungeSign.position.set(0, CEILING_Y - 0.35, 2.05);
    this.worldGroup.add(loungeSign);

    const tvScreen = new THREE.Mesh(
      new THREE.PlaneGeometry(4.18, 2.08),
      new THREE.MeshBasicMaterial({ map: this.headroomTv.texture }),
    );
    tvScreen.position.set(-1.2, 1.85, southZ - 0.28);
    tvScreen.rotation.y = Math.PI;
    this.worldGroup.add(tvScreen);
    this._addBox(4.4, 2.25, 0.14, -1.2, 1.85, southZ - 0.2, this.mats.blackMetal);

    this.interactables.push({
      type: "headroom",
      id: "headroom-tv",
      pos: new THREE.Vector3(-1.2, 1.5, southZ - 1.1),
      label: "Inspect / Headroom Quota Board",
      sub: "Live 5h & 7d subscription windows",
      data: {},
    });

    // White Severance Kitchenette counter on right side (X = +2.4..+5.3, Z = southZ - 0.9)
    this._addBox(3.0, 0.92, 0.85, 3.6, 0.46, southZ - 0.65, this.mats.cabinet, { collide: true });
    this._addBox(3.08, 0.06, 0.9, 3.6, 0.95, southZ - 0.65, this.mats.counter);
    // Upper white wall cabinets
    this._addBox(2.9, 0.8, 0.42, 3.6, 2.45, southZ - 0.35, this.mats.cabinet);

    // Espresso / Coffee machine (interactive!)
    this._addBox(0.38, 0.44, 0.34, 3.2, 1.20, southZ - 0.62, this.mats.blackMetal);
    const coffeeGlow = new THREE.Mesh(
      new THREE.BoxGeometry(0.18, 0.05, 0.02),
      new THREE.MeshStandardMaterial({ color: "#34d399", emissive: "#34d399", emissiveIntensity: 1.4 }),
    );
    coffeeGlow.position.set(3.2, 1.32, southZ - 0.80);
    this.worldGroup.add(coffeeGlow);

    this._addBox(0.56, 0.34, 0.36, 4.35, 1.15, southZ - 0.62, stdMat("#e2e8f0", 0.35, 0.25));
    this._addBox(0.32, 0.22, 0.02, 4.28, 1.15, southZ - 0.81, this.mats.blackMetal);
    for (let i = 0; i < 4; i++) {
      const mug = new THREE.Mesh(new THREE.CylinderGeometry(0.042, 0.038, 0.095, 10), stdMat("#f97316", 0.45, 0.05));
      mug.position.set(2.55 + (i % 2) * 0.12, 1.03 + Math.floor(i / 2) * 0.10, southZ - 0.66);
      this.worldGroup.add(mug);
    }

    this.interactables.push({
      type: "coffee",
      id: "coffee-machine",
      pos: new THREE.Vector3(3.2, 1.15, southZ - 1.2),
      label: "Pour Coffee / Espresso",
      sub: "Fuel up before micromanaging",
      data: {},
    });

    // Fluorescent lounge lights
    for (const lx of [-2.4, 2.4]) {
      const tile = new THREE.Mesh(new THREE.PlaneGeometry(2.2, 1.3), this.mats.lightTile);
      tile.rotation.x = Math.PI / 2;
      tile.position.set(lx, CEILING_Y - 0.015, southZ - 2.6);
      this.worldGroup.add(tile);
    }
  }

  _buildArchiveWing(northZ, archived) {
    // North endcap wall with Severed Floor brushed-steel elevator doors
    this._addBox(HALL_HALF_W * 2 + 0.4, CEILING_Y, 0.25, 0, CEILING_Y / 2, northZ, this.mats.wall, { collide: true });

    const steel = stdMat("#94a3b8", 0.28, 0.78);
    const darkTrim = this.mats.mullion;
    this._addBox(2.2, 2.55, 0.12, 0, 1.28, northZ + 0.14, darkTrim);
    this._addBox(0.95, 2.4, 0.08, -0.5, 1.22, northZ + 0.19, steel);
    this._addBox(0.95, 2.4, 0.08, 0.5, 1.22, northZ + 0.19, steel);

    const elevSign = createSignTexture(
      archived.length ? `ARCHIVE ELEVATOR · ${archived.length} PAST RUNS` : "SEVERED FLOOR 01 · ELEVATOR",
      { bg: "#111827", fg: "#fde68a", accent: "#f59e0b", width: 768, height: 100 },
    );
    const signMesh = new THREE.Mesh(new THREE.PlaneGeometry(2.6, 0.36), new THREE.MeshBasicMaterial({ map: elevSign }));
    signMesh.position.set(0, 2.82, northZ + 0.16);
    this.worldGroup.add(signMesh);

    // Mount archived run plaques beside the elevator
    archived.slice(0, 2).forEach((arch, i) => {
      const side = i === 0 ? -1 : 1;
      const pTex = createSignTexture(arch.title || arch.room, {
        bg: "#1e293b",
        fg: "#cbd5e1",
        subtext: `${arch.messages || 0} posts · $${(arch.cost_usd || 0).toFixed(2)}`,
        accent: "#64748b",
        width: 512,
        height: 128,
      });
      const plaque = new THREE.Mesh(new THREE.PlaneGeometry(1.15, 0.36), new THREE.MeshBasicMaterial({ map: pTex }));
      plaque.position.set(side * 1.85, 1.65, northZ + 0.16);
      this.worldGroup.add(plaque);
    });
  }

  _buildBay(room, bayIdx, side, centerZ) {
    // side = -1 (left of hallway, extends X from -2.6 to -12.6)
    // side = +1 (right of hallway, extends X from +2.6 to +12.6)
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

    // Outer back wall (holds giant showcase screen)
    this._addBox(0.26, CEILING_Y, BAY_SPAN + 0.25, outerX, CEILING_Y / 2, centerZ, this.mats.wall, { collide: true });
    // North & South bay dividing walls
    this._addBox(BAY_DEPTH, CEILING_Y, 0.24, midX, CEILING_Y / 2, minZ, this.mats.wall, { collide: true });
    this._addBox(BAY_DEPTH, CEILING_Y, 0.24, midX, CEILING_Y / 2, maxZ, this.mats.wall, { collide: true });

    // Front glass partition wall facing hallway with wide open center doorway
    const glassSideLen = (BAY_SPAN / 2) - DOOR_HALF_W;
    for (const zDir of [-1, 1]) {
      const segZ = centerZ + zDir * (DOOR_HALF_W + glassSideLen / 2);
      // Lower half-wall knee panel
      this._addBox(0.18, 0.96, glassSideLen, innerX, 0.48, segZ, this.mats.wall, { collide: true });
      // Glass pane above knee wall
      const pane = new THREE.Mesh(new THREE.BoxGeometry(0.04, 1.55, glassSideLen - 0.1), this.mats.glass);
      pane.position.set(innerX, 1.75, segZ);
      this.worldGroup.add(pane);
      // Charcoal mullions
      this._addBox(0.12, 0.08, glassSideLen, innerX, 0.98, segZ, this.mats.mullion);
      this._addBox(0.12, 0.08, glassSideLen, innerX, 2.52, segZ, this.mats.mullion);
      this._addBox(0.12, CEILING_Y, 0.12, innerX, CEILING_Y / 2, centerZ + zDir * DOOR_HALF_W, this.mats.mullion);
    }

    // Header lintel above doorway + crisp Department Banner facing hallway
    this._addBox(0.24, CEILING_Y - 2.52, BAY_SPAN, innerX, 2.52 + (CEILING_Y - 2.52) / 2, centerZ, this.mats.wall);
    const bannerTex = createSignTexture(
      room.ultra ? `★ ${(room.title || room.room).toUpperCase()} · ULTRA COOK` : (room.title || room.room).toUpperCase(),
      {
        bg: room.ultra ? "#7c1d12" : "#1a2538",
        fg: room.ultra ? "#fef08a" : "#f8fafc",
        accent: room.ultra ? "#f97316" : "#38bdf8",
        width: 768,
        height: 112,
      },
    );
    const banner = new THREE.Mesh(new THREE.PlaneGeometry(3.2, 0.52), new THREE.MeshBasicMaterial({ map: bannerTex }));
    banner.position.set(innerX - side * 0.14, 2.95, centerZ);
    banner.rotation.y = side === -1 ? Math.PI / 2 : -Math.PI / 2;
    this.worldGroup.add(banner);

    // Bay number pillar badge ("01", "02", "03")
    const numTex = createSignTexture(String(bayIdx + 1).padStart(2, "0"), {
      bg: "#111827", fg: "#93c5fd", width: 128, height: 128,
    });
    const numBadge = new THREE.Mesh(new THREE.PlaneGeometry(0.42, 0.42), new THREE.MeshBasicMaterial({ map: numTex }));
    numBadge.position.set(innerX - side * 0.14, 2.25, centerZ - DOOR_HALF_W - 0.32);
    numBadge.rotation.y = side === -1 ? Math.PI / 2 : -Math.PI / 2;
    this.worldGroup.add(numBadge);

    // Ceiling fluorescent light tiles (molten orange in ultra_mode!)
    const tileMat = room.ultra ? this.mats.ultraLightTile : this.mats.lightTile;
    for (const dx of [3.0, 7.0]) {
      for (const dz of [-2.2, 2.2]) {
        const tile = new THREE.Mesh(new THREE.PlaneGeometry(2.1, 1.25), tileMat);
        tile.rotation.x = Math.PI / 2;
        tile.position.set(innerX + side * dx, CEILING_Y - 0.015, centerZ + dz);
        this.worldGroup.add(tile);
      }
    }
    const bayLight = new THREE.PointLight(room.ultra ? "#fb923c" : "#f0f7ff", room.ultra ? 0.95 : 0.65, 13, 1.5);
    bayLight.position.set(midX, CEILING_Y - 0.35, centerZ);
    this.worldGroup.add(bayLight);

    // Giant Back-Wall Showcase Screen (facing inward toward hallway)
    const showcase = new BayShowcaseDisplay();
    showcase.update(room);
    const screenX = outerX - side * 0.18;
    this._addBox(0.14, 2.45, 4.9, screenX, 1.72, centerZ, this.mats.blackMetal);
    const screenMesh = new THREE.Mesh(
      new THREE.PlaneGeometry(4.65, 2.26),
      new THREE.MeshBasicMaterial({ map: showcase.texture }),
    );
    screenMesh.position.set(screenX - side * 0.08, 1.72, centerZ);
    screenMesh.rotation.y = side === -1 ? Math.PI / 2 : -Math.PI / 2;
    this.worldGroup.add(screenMesh);

    // Bay Kanban Whiteboard mounted on inner glass-side wall next to entrance
    const kanban = new KanbanWhiteboardDisplay();
    kanban.update(room);
    const wbX = innerX + side * 0.16;
    const wbZ = centerZ - DOOR_HALF_W - 1.55;
    this._addBox(0.08, 1.34, 2.24, wbX, 1.72, wbZ, this.mats.dividerTrim);
    const wbMesh = new THREE.Mesh(
      new THREE.PlaneGeometry(2.14, 1.22),
      new THREE.MeshBasicMaterial({ map: kanban.texture }),
    );
    wbMesh.position.set(wbX + side * 0.05, 1.72, wbZ);
    wbMesh.rotation.y = side === -1 ? -Math.PI / 2 : Math.PI / 2;
    this.worldGroup.add(wbMesh);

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
      light: bayLight,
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
        this._buildCubicle(room, members[i], deskX, deskZ, rotY);
      } else {
        this._buildOpenSeatCubicle(room, deskX, deskZ, rotY);
      }
    }
  }

  _buildOpenSeatCubicle(room, x, z, rotY) {
    const group = new THREE.Group();
    group.position.set(x, 0, z);
    group.rotation.y = rotY;
    this.worldGroup.add(group);

    const partH = 1.38;
    const partW = 1.76;
    const partD = 1.05;
    const backDiv = new THREE.Mesh(new THREE.BoxGeometry(partW, partH, 0.07), this.mats.divider);
    backDiv.position.set(0, partH / 2, -0.52);
    group.add(backDiv);
    const backCap = new THREE.Mesh(new THREE.BoxGeometry(partW + 0.02, 0.04, 0.085), this.mats.dividerTrim);
    backCap.position.set(0, partH + 0.01, -0.52);
    group.add(backCap);

    for (const s of [-1, 1]) {
      const sideDiv = new THREE.Mesh(new THREE.BoxGeometry(0.07, partH, partD), this.mats.divider);
      sideDiv.position.set(s * (partW / 2 - 0.03), partH / 2, -0.52 + partD / 2);
      group.add(sideDiv);
    }

    const plateTex = createSignTexture("+ OPEN SEAT", {
      bg: "#0b292e", fg: "#5eead4", subtext: "Press E to hire worker", accent: "#14b8a6", width: 384, height: 88,
    });
    const plate = new THREE.Mesh(new THREE.BoxGeometry(0.82, 0.19, 0.03), [
      this.mats.blackMetal, this.mats.blackMetal,
      this.mats.blackMetal, this.mats.blackMetal,
      new THREE.MeshBasicMaterial({ map: plateTex }),
      new THREE.MeshBasicMaterial({ map: plateTex }),
    ]);
    plate.position.set(0, partH + 0.20, -0.52);
    group.add(plate);

    const desk = new THREE.Mesh(new THREE.BoxGeometry(1.64, 0.055, 0.80), this.mats.deskTop);
    desk.position.set(0, 0.74, -0.09);
    group.add(desk);

    const openTex = createOpenSeatTexture(room.title || room.room);
    const bezel = new THREE.Mesh(new THREE.BoxGeometry(0.86, 0.54, 0.032), this.mats.blackMetal);
    bezel.position.set(-0.08, 1.09, -0.28);
    group.add(bezel);
    const screen = new THREE.Mesh(new THREE.PlaneGeometry(0.81, 0.49), new THREE.MeshBasicMaterial({ map: openTex }));
    screen.position.set(-0.08, 1.09, -0.262);
    group.add(screen);

    const cosR = Math.cos(rotY);
    const sinR = Math.sin(rotY);
    const deskWorldX = x + (-0.09) * sinR;
    const deskWorldZ = z + (-0.09) * cosR;
    this.colliders.push({
      minX: deskWorldX - 0.88,
      maxX: deskWorldX + 0.88,
      minZ: deskWorldZ - 0.56,
      maxZ: deskWorldZ + 0.56,
    });

    const worldPos = new THREE.Vector3(-0.08, 1.1, 0.55).applyAxisAngle(new THREE.Vector3(0, 1, 0), rotY).add(new THREE.Vector3(x, 0, z));
    this.interactables.push({
      type: "hire",
      id: `hire::${room.room}`,
      pos: worldPos,
      label: `Hire Worker / ${room.title || room.room}`,
      sub: "Spawn a new thebees worker at this desk",
      data: { room },
    });
  }

  _buildCubicle(room, member, x, z, rotY) {
    const group = new THREE.Group();
    group.position.set(x, 0, z);
    group.rotation.y = rotY;
    this.worldGroup.add(group);

    // Cubicle privacy partitions (back + left/right wings) matching the video!
    const partH = 1.38;
    const partW = 1.76;
    const partD = 1.05;
    const backDiv = new THREE.Mesh(new THREE.BoxGeometry(partW, partH, 0.07), this.mats.divider);
    backDiv.position.set(0, partH / 2, -0.52);
    group.add(backDiv);
    const backCap = new THREE.Mesh(new THREE.BoxGeometry(partW + 0.02, 0.04, 0.085), this.mats.dividerTrim);
    backCap.position.set(0, partH + 0.01, -0.52);
    group.add(backCap);

    for (const s of [-1, 1]) {
      const sideDiv = new THREE.Mesh(new THREE.BoxGeometry(0.07, partH, partD), this.mats.divider);
      sideDiv.position.set(s * (partW / 2 - 0.03), partH / 2, -0.52 + partD / 2);
      group.add(sideDiv);
      const sideCap = new THREE.Mesh(new THREE.BoxGeometry(0.085, 0.04, partD + 0.02), this.mats.dividerTrim);
      sideCap.position.set(s * (partW / 2 - 0.03), partH + 0.01, -0.52 + partD / 2);
      group.add(sideCap);
    }

    const modelTag = member.appearance?.model_label || "";
    const subLabel = [modelTag, member.track || member.lens || member.role].filter(Boolean).join(" · ");
    const nameTex = createSignTexture(member.agent, {
      bg: "#172030",
      fg: "#f8fafc",
      subtext: subLabel,
      accent: member.appearance?.accent || "#38bdf8",
      width: 448,
      height: 96,
    });
    const plate = new THREE.Mesh(new THREE.BoxGeometry(0.84, 0.20, 0.03), [
      this.mats.blackMetal, this.mats.blackMetal,
      this.mats.blackMetal, this.mats.blackMetal,
      new THREE.MeshBasicMaterial({ map: nameTex }),
      new THREE.MeshBasicMaterial({ map: nameTex }),
    ]);
    plate.position.set(0, partH + 0.20, -0.52);
    group.add(plate);
    for (const px of [-0.28, 0.28]) {
      const post = new THREE.Mesh(new THREE.CylinderGeometry(0.012, 0.012, 0.14, 6), this.mats.dividerTrim);
      post.position.set(px, partH + 0.07, -0.52);
      group.add(post);
    }

    // Warm oak desktop + steel legs
    const desk = new THREE.Mesh(new THREE.BoxGeometry(1.64, 0.055, 0.80), this.mats.deskTop);
    desk.position.set(0, 0.74, -0.09);
    desk.castShadow = true;
    desk.receiveShadow = true;
    group.add(desk);

    // Desk mat, keyboard, mouse
    const matMesh = new THREE.Mesh(new THREE.BoxGeometry(0.84, 0.008, 0.36), this.mats.deskMat);
    matMesh.position.set(-0.08, 0.772, 0.05);
    group.add(matMesh);
    const kb = new THREE.Mesh(new THREE.BoxGeometry(0.42, 0.018, 0.14), stdMat("#e2e8f0", 0.5, 0.1));
    kb.position.set(-0.14, 0.784, 0.08);
    group.add(kb);
    const mouse = new THREE.Mesh(new THREE.BoxGeometry(0.06, 0.02, 0.095), stdMat("#f1f5f9", 0.4, 0.1));
    mouse.position.set(0.20, 0.784, 0.09);
    group.add(mouse);

    // Live Monitor + Stand
    const standBase = new THREE.Mesh(new THREE.BoxGeometry(0.24, 0.018, 0.16), this.mats.blackMetal);
    standBase.position.set(-0.08, 0.778, -0.28);
    group.add(standBase);
    const standNeck = new THREE.Mesh(new THREE.BoxGeometry(0.055, 0.22, 0.04), this.mats.blackMetal);
    standNeck.position.set(-0.08, 0.89, -0.32);
    group.add(standNeck);

    const monitor = new WorkerMonitorDisplay();
    monitor.update(room, member);
    const bezel = new THREE.Mesh(new THREE.BoxGeometry(0.90, 0.56, 0.032), this.mats.blackMetal);
    bezel.position.set(-0.08, 1.10, -0.28);
    group.add(bezel);
    const screen = new THREE.Mesh(
      new THREE.PlaneGeometry(0.85, 0.52),
      new THREE.MeshBasicMaterial({ map: monitor.texture }),
    );
    screen.position.set(-0.08, 1.10, -0.262);
    group.add(screen);

    for (const sx of [-0.59, 0.43]) {
      const spk = new THREE.Mesh(new THREE.BoxGeometry(0.09, 0.15, 0.10), this.mats.blackMetal);
      spk.position.set(sx, 0.85, -0.26);
      group.add(spk);
    }

    // Black PC Tower with live state LED strip
    const pc = new THREE.Mesh(new THREE.BoxGeometry(0.22, 0.46, 0.44), this.mats.blackMetal);
    pc.position.set(0.62, 0.99, -0.15);
    group.add(pc);
    const ledMat = new THREE.MeshStandardMaterial({ color: "#22c55e", emissive: "#22c55e", emissiveIntensity: 1.5 });
    const led = new THREE.Mesh(new THREE.BoxGeometry(0.018, 0.34, 0.015), ledMat);
    led.position.set(0.62, 0.99, 0.075);
    group.add(led);

    // Desk props: potted plant, ceramic mug, sticky notes pinned to divider wall
    const pot = new THREE.Mesh(new THREE.CylinderGeometry(0.06, 0.045, 0.10, 10), stdMat("#c26d48", 0.8, 0.05));
    pot.position.set(-0.68, 0.82, -0.22);
    group.add(pot);
    const foliage = new THREE.Mesh(new THREE.DodecahedronGeometry(0.09, 0), stdMat("#2f855a", 0.85, 0.02));
    foliage.position.set(-0.68, 0.93, -0.22);
    group.add(foliage);

    const mug = new THREE.Mesh(new THREE.CylinderGeometry(0.036, 0.032, 0.08, 10), stdMat("#f8fafc", 0.35, 0.05));
    mug.position.set(-0.62, 0.81, 0.06);
    group.add(mug);

    for (let s = 0; s < 3; s++) {
      const note = new THREE.Mesh(
        new THREE.PlaneGeometry(0.11, 0.11),
        new THREE.MeshBasicMaterial({ color: STICKY_COLORS[(s + (member.appearance?.seed || 0)) % STICKY_COLORS.length] }),
      );
      note.position.set(-0.64 + s * 0.14, 1.12 + (s % 2) * 0.06, -0.478);
      note.rotation.z = (s - 1) * 0.08;
      group.add(note);
    }

    const beacon = new THREE.Mesh(
      new THREE.CylinderGeometry(0.065, 0.075, 0.11, 12),
      new THREE.MeshStandardMaterial({ color: "#ef4444", emissive: "#ef4444", emissiveIntensity: 2.2 }),
    );
    beacon.position.set(0.68, partH + 0.09, -0.52);
    beacon.visible = member.state === "blocked";
    group.add(beacon);

    const att = member.attention;
    const initAttCol = att?.kind === "blocked" ? "#ef4444" : att?.kind === "changes_needed" ? "#f97316" : "#38bdf8";
    const attentionBeamMat = new THREE.MeshStandardMaterial({
      color: initAttCol,
      emissive: initAttCol,
      emissiveIntensity: 1.6,
      transparent: true,
      opacity: 0.34,
      depthWrite: false,
    });
    const attentionBeam = new THREE.Group();
    const pillar = new THREE.Mesh(new THREE.CylinderGeometry(0.06, 0.18, 1.7, 10, 1, true), attentionBeamMat);
    pillar.position.set(-0.08, 2.35, 0.12);
    const diamond = new THREE.Mesh(new THREE.OctahedronGeometry(0.16, 0), attentionBeamMat);
    diamond.position.set(-0.08, 2.25, 0.12);
    const attTagTex = createSignTexture(att ? `! ${att.label}` : "! ALERT", {
      bg: initAttCol, fg: "#ffffff", width: 256, height: 64,
    });
    const attTag = new THREE.Sprite(new THREE.SpriteMaterial({ map: attTagTex, transparent: true }));
    attTag.scale.set(0.68, 0.17, 1);
    attTag.position.set(-0.08, 2.62, 0.12);
    attentionBeam.add(pillar, diamond, attTag);
    attentionBeam.visible = Boolean(att);
    group.add(attentionBeam);

    // Articulated stylized Severance office human seated at desk
    const rig = new OfficeWorkerRig(member);
    rig.root.position.set(-0.08, 0, 0.52);
    group.add(rig.root);

    // Desk AABB collider (leaves room behind chair to walk close!)
    const cosR = Math.cos(rotY);
    const sinR = Math.sin(rotY);
    const deskWorldX = x + (-0.09) * sinR;
    const deskWorldZ = z + (-0.09) * cosR;
    this.colliders.push({
      minX: deskWorldX - 0.88,
      maxX: deskWorldX + 0.88,
      minZ: deskWorldZ - 0.56,
      maxZ: deskWorldZ + 0.56,
    });

    const worldInteractPos = new THREE.Vector3(-0.08, 1.1, 0.55).applyAxisAngle(new THREE.Vector3(0, 1, 0), rotY).add(new THREE.Vector3(x, 0, z));
    const interactable = {
      type: "worker",
      id: `${room.room}::${member.agent}`,
      pos: worldInteractPos,
      label: `Inspect / ${member.agent}`,
      sub: `${member.lens ? `lens:${member.lens}` : member.role} · ${member.state.toUpperCase()}`,
      data: { room, member },
    };
    this.interactables.push(interactable);

    this.desks.set(interactable.id, {
      room,
      member,
      group,
      monitor,
      rig,
      ledMat,
      beacon,
      attentionBeam,
      attentionBeamMat,
      worldPos: worldInteractPos,
      interactable,
    });
  }

  _spawnStickyBurst(origin) {
    for (let i = 0; i < 14; i++) {
      const mesh = new THREE.Mesh(this.stickyGeo, this.stickyMats[i % this.stickyMats.length]);
      mesh.position.copy(origin).add(new THREE.Vector3((Math.random() - 0.5) * 0.4, 0.2 + Math.random() * 0.2, (Math.random() - 0.5) * 0.4));
      this.worldGroup.add(mesh);
      this.particles.push({
        mesh,
        vel: new THREE.Vector3((Math.random() - 0.5) * 3.4, 1.8 + Math.random() * 2.2, (Math.random() - 0.5) * 3.4),
        rot: new THREE.Vector3((Math.random() - 0.5) * 12, (Math.random() - 0.5) * 12, (Math.random() - 0.5) * 12),
        life: 1.6 + Math.random() * 0.7,
      });
    }
  }

  throwHands() {
    if (this.swingTimer > 0.14) return;
    this.swingTimer = 0.30;
    this.swingSide *= -1;
    this.cameraPunch = 0.08;

    // Check if a worker is right in front of the player within reach!
    const forward = new THREE.Vector3(0, 0, -1).applyEuler(new THREE.Euler(0, this.yaw, 0, "YXZ"));
    let hitDesk = null;
    let bestScore = Infinity;
    for (const desk of this.desks.values()) {
      const toDesk = desk.worldPos.clone().sub(this.playerPos);
      toDesk.y = 0;
      const dist = toDesk.length();
      if (dist > 2.75) continue;
      const dot = toDesk.normalize().dot(forward);
      if (dot > 0.42 && dist < bestScore) {
        bestScore = dist;
        hitDesk = desk;
      }
    }

    if (hitDesk) {
      this.audio.playSwing(true);
      hitDesk.rig.triggerSlap(1.0);
      this._spawnStickyBurst(hitDesk.worldPos);
      this.callbacks.onSlapWorker?.(hitDesk.room, hitDesk.member);
    } else {
      this.audio.playSwing(false);
    }
  }

  _resolveCollisions(pos) {
    pos.x = THREE.MathUtils.clamp(pos.x, this.floorBounds.minX + 0.5, this.floorBounds.maxX - 0.5);
    pos.z = THREE.MathUtils.clamp(pos.z, this.floorBounds.minZ + 0.5, this.floorBounds.maxZ - 0.5);
    for (const box of this.colliders) {
      const cx = THREE.MathUtils.clamp(pos.x, box.minX, box.maxX);
      const cz = THREE.MathUtils.clamp(pos.z, box.minZ, box.maxZ);
      const dx = pos.x - cx;
      const dz = pos.z - cz;
      const distSq = dx * dx + dz * dz;
      if (distSq < PLAYER_RADIUS * PLAYER_RADIUS) {
        const dist = Math.sqrt(distSq);
        if (dist > 0.0001) {
          const push = PLAYER_RADIUS - dist;
          pos.x += (dx / dist) * push;
          pos.z += (dz / dist) * push;
        } else {
          // Inside box edge fallback: push along shallowest axis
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
    const moveDir = new THREE.Vector3();
    if (fwd !== 0 || strafe !== 0) {
      const sin = Math.sin(this.yaw);
      const cos = Math.cos(this.yaw);
      moveDir.x = -sin * fwd + cos * strafe;
      moveDir.z = -cos * fwd - sin * strafe;
      moveDir.normalize().multiplyScalar(speed);
    }

    this.vel.lerp(moveDir, Math.min(1, dt * 13));
    this.playerPos.x += this.vel.x * dt;
    this.playerPos.z += this.vel.z * dt;
    this._resolveCollisions(this.playerPos);

    const horizSpeed = Math.hypot(this.vel.x, this.vel.z);
    if (horizSpeed > 0.35) {
      this.bobTime += dt * (horizSpeed * 2.35);
      if (Math.sin(this.bobTime) < -0.92) {
        this.audio.playFootstep();
      }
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
      const t = 1 - this.swingTimer / 0.30; // 0..1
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
    const forward = new THREE.Vector3(0, 0, -1).applyEuler(new THREE.Euler(0, this.yaw, 0, "YXZ"));
    let best = null;
    let bestDist = Infinity;
    for (const item of this.interactables) {
      const delta = item.pos.clone().sub(this.playerPos);
      delta.y = 0;
      const dist = delta.length();
      const maxDist = item.type === "headroom" || item.type === "room" ? 3.8 : 2.65;
      if (dist > maxDist) continue;
      const dot = delta.normalize().dot(forward);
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
    for (let i = this.particles.length - 1; i >= 0; i--) {
      const p = this.particles[i];
      p.life -= dt;
      if (p.life <= 0) {
        this.worldGroup.remove(p.mesh);
        this.particles.splice(i, 1);
        continue;
      }
      p.vel.y -= 4.8 * dt;
      p.vel.multiplyScalar(Math.exp(-1.1 * dt));
      p.mesh.position.addScaledVector(p.vel, dt);
      if (p.mesh.position.y < 0.04) {
        p.mesh.position.y = 0.04;
        p.vel.set(0, 0, 0);
      }
      p.mesh.rotation.x += p.rot.x * dt;
      p.mesh.rotation.y += p.rot.y * dt;
      p.mesh.rotation.z += p.rot.z * dt;
    }
  }

  getMinimapState() {
    const workers = [];
    for (const d of this.desks.values()) {
      workers.push({
        agent: d.member.agent,
        room: d.room.room,
        state: d.member.state,
        x: d.worldPos.x,
        z: d.worldPos.z,
      });
    }
    const bays = [];
    for (const b of this.bays.values()) {
      bays.push({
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
    return {
      player: { x: this.playerPos.x, z: this.playerPos.z, yaw: this.yaw },
      bounds: this.floorBounds,
      bays,
      workers,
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

      for (const desk of this.desks.values()) {
        desk.rig.update(dt, elapsed, this.playerPos);
        if (desk.beacon.visible) {
          desk.beacon.material.emissiveIntensity = 1.1 + Math.abs(Math.sin(elapsed * 6.5)) * 2.1;
        }
        if (desk.attentionBeam?.visible) {
          const d = desk.attentionBeam.children[1];
          if (d) {
            d.rotation.y = elapsed * 2.2;
            d.position.y = 2.22 + Math.sin(elapsed * 3.5) * 0.10;
          }
          desk.attentionBeamMat.opacity = 0.24 + Math.abs(Math.sin(elapsed * 3.0)) * 0.24;
        }
      }

      // Pulse ultra bay lights subtly
      for (const bay of this.bays.values()) {
        if (bay.room.ultra) {
          bay.light.intensity = 0.85 + Math.sin(elapsed * 3.8) * 0.18;
        }
      }

      this.renderer.render(this.scene, this.camera);
    };
    tick();
  }
}
