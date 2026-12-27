// Stylized Severance-style articulated 3D office humans with boss-glance tracking,
// slacking->panic-typing transitions, thebees personality gear, and throw-hands reactions.

import * as THREE from "./vendor/three.module.min.js";

function mat(color, roughness = 0.72, metalness = 0.06, extra = {}) {
  return new THREE.MeshStandardMaterial({ color, roughness, metalness, ...extra });
}

export class OfficeWorkerRig {
  constructor(member) {
    this.member = member;
    this.root = new THREE.Group();
    this.chairPivot = new THREE.Group();
    this.root.add(this.chairPivot);

    this.spinVel = 0;
    this.spinAngle = 0;
    this.recoil = 0;
    this.panicTimer = 0;
    this.shockTimer = 0;
    this.bossNear = false;

    this._buildChair();
    this._buildHuman(member.appearance || {});
    this._buildBankerBox();
    this.applyMemberState(member);
  }

  _buildChair() {
    const darkPlastic = mat("#1d2430", 0.55, 0.2);
    const chrome = mat("#94a3b8", 0.25, 0.85);
    const seatFabric = mat("#263246", 0.9, 0.02);

    // 5-star caster base
    const base = new THREE.Group();
    for (let i = 0; i < 5; i++) {
      const a = (i / 5) * Math.PI * 2;
      const leg = new THREE.Mesh(new THREE.BoxGeometry(0.04, 0.03, 0.30), darkPlastic);
      leg.position.set(Math.sin(a) * 0.14, 0.055, Math.cos(a) * 0.14);
      leg.rotation.y = a;
      base.add(leg);
      const wheel = new THREE.Mesh(new THREE.CylinderGeometry(0.025, 0.025, 0.02, 8), darkPlastic);
      wheel.rotation.z = Math.PI / 2;
      wheel.position.set(Math.sin(a) * 0.27, 0.025, Math.cos(a) * 0.27);
      base.add(wheel);
    }
    const stem = new THREE.Mesh(new THREE.CylinderGeometry(0.028, 0.032, 0.38, 10), chrome);
    stem.position.y = 0.25;
    base.add(stem);
    this.root.add(base);

    // Seat + backrest on chairPivot (so the whole chair spins when slapped!)
    const cushion = new THREE.Mesh(new THREE.BoxGeometry(0.48, 0.07, 0.46), seatFabric);
    cushion.position.set(0, 0.46, 0);
    cushion.castShadow = true;
    this.chairPivot.add(cushion);

    const backPost = new THREE.Mesh(new THREE.BoxGeometry(0.06, 0.45, 0.04), darkPlastic);
    backPost.position.set(0, 0.66, 0.22);
    this.chairPivot.add(backPost);

    const backrest = new THREE.Mesh(new THREE.BoxGeometry(0.45, 0.52, 0.055), seatFabric);
    backrest.position.set(0, 0.84, 0.21);
    backrest.castShadow = true;
    this.chairPivot.add(backrest);

    // Armrests
    for (const side of [-1, 1]) {
      const armPost = new THREE.Mesh(new THREE.BoxGeometry(0.035, 0.22, 0.04), darkPlastic);
      armPost.position.set(side * 0.25, 0.58, 0.02);
      this.chairPivot.add(armPost);
      const armPad = new THREE.Mesh(new THREE.BoxGeometry(0.055, 0.03, 0.28), darkPlastic);
      armPad.position.set(side * 0.25, 0.69, -0.02);
      this.chairPivot.add(armPad);
    }
  }

  _buildHuman(app) {
    const skinMat = mat(app.skin || "#d9a57e", 0.68, 0.02);
    const shirtMat = mat(app.shirt || "#e5edf7", 0.82, 0.02);
    const tieMat = mat(app.tie || "#1e3a5f", 0.6, 0.05);
    const pantsMat = mat("#232b38", 0.88, 0.02);
    const shoeMat = mat("#151922", 0.5, 0.15);
    const hairMat = mat(app.hair || "#2a201b", 0.85, 0.04);

    this.bodyGroup = new THREE.Group();
    this.chairPivot.add(this.bodyGroup);

    // Seated pelvis & legs (facing -Z toward monitor)
    const pelvis = new THREE.Mesh(new THREE.BoxGeometry(0.35, 0.14, 0.26), pantsMat);
    pelvis.position.set(0, 0.54, 0.02);
    this.bodyGroup.add(pelvis);

    for (const side of [-1, 1]) {
      const thigh = new THREE.Mesh(new THREE.CapsuleGeometry(0.068, 0.24, 6, 10), pantsMat);
      thigh.rotation.x = Math.PI / 2;
      thigh.position.set(side * 0.105, 0.53, -0.17);
      this.bodyGroup.add(thigh);

      const shin = new THREE.Mesh(new THREE.CapsuleGeometry(0.056, 0.30, 6, 10), pantsMat);
      shin.position.set(side * 0.105, 0.28, -0.32);
      this.bodyGroup.add(shin);

      const shoe = new THREE.Mesh(new THREE.BoxGeometry(0.095, 0.06, 0.19), shoeMat);
      shoe.position.set(side * 0.105, 0.07, -0.36);
      this.bodyGroup.add(shoe);
    }

    // Upper torso pivot (leans forward when typing, leans back when slacking)
    this.torsoPivot = new THREE.Group();
    this.torsoPivot.position.set(0, 0.60, 0.02);
    this.bodyGroup.add(this.torsoPivot);

    const torso = new THREE.Mesh(new THREE.CapsuleGeometry(0.165, 0.26, 8, 14), shirtMat);
    torso.scale.set(1.12, 1.0, 0.72);
    torso.position.set(0, 0.24, 0);
    torso.castShadow = true;
    this.torsoPivot.add(torso);

    // Collar + Severance tie & ID lanyard
    const collar = new THREE.Mesh(new THREE.CylinderGeometry(0.088, 0.105, 0.06, 12), shirtMat);
    collar.position.set(0, 0.45, 0);
    this.torsoPivot.add(collar);

    const tie = new THREE.Mesh(new THREE.BoxGeometry(0.045, 0.26, 0.015), tieMat);
    tie.position.set(0, 0.28, -0.125);
    this.torsoPivot.add(tie);

    const badge = new THREE.Mesh(new THREE.BoxGeometry(0.055, 0.075, 0.008), mat("#f8fafc", 0.4, 0.1));
    badge.position.set(0.09, 0.24, -0.128);
    this.torsoPivot.add(badge);
    const badgeStripe = new THREE.Mesh(new THREE.BoxGeometry(0.055, 0.018, 0.01), mat(app.accent || "#38bdf8", 0.3, 0.1));
    badgeStripe.position.set(0.09, 0.268, -0.129);
    this.torsoPivot.add(badgeStripe);

    // Neck + Head pivot (smoothly tracks player!)
    this.neckPivot = new THREE.Group();
    this.neckPivot.position.set(0, 0.48, -0.01);
    this.torsoPivot.add(this.neckPivot);

    const neck = new THREE.Mesh(new THREE.CylinderGeometry(0.055, 0.064, 0.08, 10), skinMat);
    neck.position.set(0, 0.04, 0);
    this.neckPivot.add(neck);

    this.headGroup = new THREE.Group();
    this.headGroup.position.set(0, 0.17, 0);
    this.neckPivot.add(this.headGroup);

    const skull = new THREE.Mesh(new THREE.SphereGeometry(0.132, 18, 16), skinMat);
    skull.scale.set(0.92, 1.06, 0.96);
    skull.castShadow = true;
    this.headGroup.add(skull);

    // Ears
    for (const side of [-1, 1]) {
      const ear = new THREE.Mesh(new THREE.SphereGeometry(0.028, 8, 8), skinMat);
      ear.position.set(side * 0.12, -0.005, 0.01);
      this.headGroup.add(ear);
    }

    // Subtle nose
    const nose = new THREE.Mesh(new THREE.ConeGeometry(0.016, 0.036, 8), skinMat);
    nose.rotation.x = -Math.PI / 2;
    nose.position.set(0, -0.01, -0.132);
    this.headGroup.add(nose);

    // Expressive Eyes (sclera + pupils + brows)
    const scleraMat = mat("#f8fafc", 0.25, 0.0);
    const pupilMat = mat("#111827", 0.2, 0.1);
    this.eyeSockets = [];
    this.brows = [];
    for (const side of [-1, 1]) {
      const eye = new THREE.Group();
      eye.position.set(side * 0.044, 0.02, -0.114);
      const white = new THREE.Mesh(new THREE.SphereGeometry(0.02, 10, 10), scleraMat);
      white.scale.set(1.0, 0.85, 0.6);
      eye.add(white);
      const pupil = new THREE.Mesh(new THREE.SphereGeometry(0.011, 8, 8), pupilMat);
      pupil.position.set(0, 0, -0.011);
      eye.add(pupil);
      this.headGroup.add(eye);
      this.eyeSockets.push(eye);

      const brow = new THREE.Mesh(new THREE.BoxGeometry(0.044, 0.011, 0.012), hairMat);
      brow.position.set(side * 0.044, 0.052, -0.118);
      this.headGroup.add(brow);
      this.brows.push(brow);
    }

    // Mouth (flat normally, opens into "O" when shocked/slapped)
    this.mouth = new THREE.Mesh(new THREE.BoxGeometry(0.048, 0.012, 0.012), mat("#6b3232", 0.7, 0));
    this.mouth.position.set(0, -0.055, -0.116);
    this.headGroup.add(this.mouth);

    // Hair styles (tuck bangs cleanly under hats)
    const wearsHat = app.accessory === "beanie" || app.accessory === "chef";
    this._buildHair(app.hair_style || "short", hairMat, wearsHat);

    // Personality accessory + distinct model-family uniform gear
    this._buildAccessory(app.accessory || "", app.accent || "#ffd866");
    this._buildModelGear(app.model_family || "other", app.accessory || "");

    // Articulated Arms
    this.leftArm = this._buildArm(-1, shirtMat, skinMat);
    this.rightArm = this._buildArm(1, shirtMat, skinMat);
    this.torsoPivot.add(this.leftArm.shoulder);
    this.torsoPivot.add(this.rightArm.shoulder);

    // Slacking phone prop attached to right hand (shown only while waiting & unspotted)
    this.phoneProp = new THREE.Mesh(
      new THREE.BoxGeometry(0.055, 0.095, 0.01),
      mat("#0f172a", 0.2, 0.4, { emissive: "#38bdf8", emissiveIntensity: 0.55 }),
    );
    this.phoneProp.position.set(0, -0.22, -0.03);
    this.phoneProp.rotation.x = -0.7;
    this.phoneProp.visible = false;
    this.rightArm.forearm.add(this.phoneProp);
  }

  _buildHair(style, hairMat, wearsHat = false) {
    const cap = new THREE.Mesh(new THREE.SphereGeometry(0.136, 16, 12, 0, Math.PI * 2, 0, Math.PI * 0.46), hairMat);
    cap.scale.set(0.95, 1.04, 0.99);
    cap.position.set(0, 0.028, 0.012);
    this.headGroup.add(cap);

    if (style === "curly") {
      for (let i = 0; i < 8; i++) {
        const a = (i / 8) * Math.PI * 2;
        const puff = new THREE.Mesh(new THREE.SphereGeometry(0.048, 8, 8), hairMat);
        puff.position.set(Math.sin(a) * 0.098, 0.095 + (i % 2) * 0.02, Math.cos(a) * 0.088);
        this.headGroup.add(puff);
      }
    } else if (style === "bob") {
      for (const side of [-1, 1]) {
        const sideLock = new THREE.Mesh(new THREE.BoxGeometry(0.042, 0.16, 0.13), hairMat);
        sideLock.position.set(side * 0.118, -0.02, 0.028);
        this.headGroup.add(sideLock);
      }
      const back = new THREE.Mesh(new THREE.BoxGeometry(0.22, 0.17, 0.06), hairMat);
      back.position.set(0, -0.02, 0.11);
      this.headGroup.add(back);
    } else if (style === "bun") {
      const bun = new THREE.Mesh(new THREE.SphereGeometry(0.055, 10, 10), hairMat);
      bun.position.set(0, 0.11, 0.11);
      this.headGroup.add(bun);
    } else if (style === "parted" && !wearsHat) {
      const swoop = new THREE.Mesh(new THREE.BoxGeometry(0.15, 0.038, 0.08), hairMat);
      swoop.position.set(0.025, 0.118, -0.052);
      swoop.rotation.z = -0.16;
      this.headGroup.add(swoop);
    }
  }

  _buildAccessory(kind, accentHex) {
    if (!kind) return;
    const accentMat = mat(accentHex, 0.5, 0.15);
    if (kind === "specs") {
      const frameMat = mat("#1e293b", 0.3, 0.6);
      for (const side of [-1, 1]) {
        const ring = new THREE.Mesh(new THREE.TorusGeometry(0.028, 0.0045, 8, 16), frameMat);
        ring.position.set(side * 0.044, 0.02, -0.132);
        this.headGroup.add(ring);
      }
      const bridge = new THREE.Mesh(new THREE.BoxGeometry(0.032, 0.005, 0.005), frameMat);
      bridge.position.set(0, 0.024, -0.132);
      this.headGroup.add(bridge);
    } else if (kind === "beanie") {
      const dome = new THREE.Mesh(new THREE.SphereGeometry(0.148, 14, 10, 0, Math.PI * 2, 0, Math.PI * 0.46), accentMat);
      dome.position.set(0, 0.05, 0.008);
      this.headGroup.add(dome);
      const cuff = new THREE.Mesh(new THREE.TorusGeometry(0.136, 0.018, 8, 20), accentMat);
      cuff.rotation.x = Math.PI / 2;
      cuff.position.set(0, 0.072, 0.008);
      this.headGroup.add(cuff);
      const pom = new THREE.Mesh(new THREE.SphereGeometry(0.034, 8, 8), mat("#f8fafc", 0.9, 0));
      pom.position.set(0, 0.20, 0.01);
      this.headGroup.add(pom);
    } else if (kind === "crown") {
      const gold = mat("#facc15", 0.25, 0.85, { emissive: "#ca8a04", emissiveIntensity: 0.28 });
      const band = new THREE.Mesh(new THREE.CylinderGeometry(0.092, 0.085, 0.045, 12), gold);
      band.position.set(0, 0.165, 0);
      this.headGroup.add(band);
      for (let i = 0; i < 5; i++) {
        const a = (i / 5) * Math.PI * 2;
        const tip = new THREE.Mesh(new THREE.ConeGeometry(0.02, 0.05, 5), gold);
        tip.position.set(Math.sin(a) * 0.075, 0.205, Math.cos(a) * 0.075);
        this.headGroup.add(tip);
      }
    } else if (kind === "chef") {
      const white = mat("#ffffff", 0.7, 0.02, { emissive: "#fef3c7", emissiveIntensity: 0.12 });
      const band = new THREE.Mesh(new THREE.CylinderGeometry(0.105, 0.105, 0.07, 14), white);
      band.position.set(0, 0.17, 0);
      this.headGroup.add(band);
      for (let i = 0; i < 4; i++) {
        const a = (i / 4) * Math.PI * 2;
        const puff = new THREE.Mesh(new THREE.SphereGeometry(0.068, 10, 10), white);
        puff.position.set(Math.sin(a) * 0.05, 0.23, Math.cos(a) * 0.05);
        this.headGroup.add(puff);
      }
    } else if (kind === "halo") {
      const halo = new THREE.Mesh(
        new THREE.TorusGeometry(0.11, 0.01, 8, 24),
        mat("#fde047", 0.2, 0.5, { emissive: "#facc15", emissiveIntensity: 0.75 }),
      );
      halo.rotation.x = Math.PI / 2;
      halo.position.set(0, 0.22, 0);
      this.headGroup.add(halo);
    } else if (kind === "scarf") {
      const scarf = new THREE.Mesh(new THREE.TorusGeometry(0.095, 0.028, 8, 16), accentMat);
      scarf.rotation.x = Math.PI / 2;
      scarf.position.set(0, 0.44, -0.01);
      this.torsoPivot.add(scarf);
    } else if (kind === "bow") {
      const bow = new THREE.Mesh(new THREE.BoxGeometry(0.09, 0.036, 0.025), accentMat);
      bow.position.set(0.09, 0.13, -0.05);
      bow.rotation.z = -0.35;
      this.headGroup.add(bow);
    }
  }

  _buildModelGear(family, existingAccessory) {
    if (family === "claude") {
      // Warm terracotta cardigan lapel + golden Claude starburst pin + round specs
      const gold = mat("#fbbf24", 0.25, 0.7, { emissive: "#f59e0b", emissiveIntensity: 0.45 });
      const pin = new THREE.Mesh(new THREE.OctahedronGeometry(0.022, 0), gold);
      pin.position.set(-0.085, 0.31, -0.13);
      this.torsoPivot.add(pin);
      if (existingAccessory !== "specs") {
        const wire = mat("#b45309", 0.3, 0.75);
        for (const side of [-1, 1]) {
          const ring = new THREE.Mesh(new THREE.TorusGeometry(0.027, 0.004, 8, 16), wire);
          ring.position.set(side * 0.044, 0.02, -0.132);
          this.headGroup.add(ring);
        }
        const bridge = new THREE.Mesh(new THREE.BoxGeometry(0.032, 0.004, 0.004), wire);
        bridge.position.set(0, 0.024, -0.132);
        this.headGroup.add(bridge);
      }
    } else if (family === "codex") {
      // Emerald tech vest trim + green hexagonal emblem + sleek comms headset
      const vestMat = mat("#0f766e", 0.65, 0.12);
      for (const side of [-1, 1]) {
        const panel = new THREE.Mesh(new THREE.BoxGeometry(0.085, 0.34, 0.02), vestMat);
        panel.position.set(side * 0.095, 0.25, -0.116);
        this.torsoPivot.add(panel);
      }
      const hex = new THREE.Mesh(
        new THREE.CylinderGeometry(0.022, 0.022, 0.01, 6),
        mat("#34d399", 0.3, 0.4, { emissive: "#10b981", emissiveIntensity: 0.55 }),
      );
      hex.rotation.x = Math.PI / 2;
      hex.position.set(-0.09, 0.32, -0.132);
      this.torsoPivot.add(hex);
      const ear = new THREE.Mesh(new THREE.CylinderGeometry(0.028, 0.028, 0.018, 10), mat("#0f172a", 0.3, 0.5));
      ear.rotation.z = Math.PI / 2;
      ear.position.set(0.136, 0.0, 0.0);
      this.headGroup.add(ear);
      const mic = new THREE.Mesh(new THREE.BoxGeometry(0.01, 0.01, 0.11), mat("#10b981", 0.3, 0.5));
      mic.position.set(0.11, -0.045, -0.075);
      mic.rotation.y = 0.45;
      this.headGroup.add(mic);
    } else if (family === "gemini") {
      // Cosmic indigo lapels + glowing 4-point Gemini star chest pin & shoulder emblem
      const starMat = mat("#93c5fd", 0.2, 0.6, { emissive: "#60a5fa", emissiveIntensity: 0.95 });
      const gemPin = new THREE.Mesh(new THREE.OctahedronGeometry(0.028, 0), starMat);
      gemPin.scale.set(1.0, 1.35, 0.45);
      gemPin.position.set(-0.085, 0.31, -0.132);
      this.torsoPivot.add(gemPin);
      const twinStar = new THREE.Mesh(
        new THREE.OctahedronGeometry(0.022, 0),
        mat("#c4b5fd", 0.2, 0.5, { emissive: "#a78bfa", emissiveIntensity: 0.85 }),
      );
      twinStar.position.set(0.15, 0.15, -0.04);
      this.headGroup.add(twinStar);
    } else if (family === "deepseek") {
      // Local Studio over-ear headphones with glowing cyan rings
      const band = new THREE.Mesh(
        new THREE.TorusGeometry(0.142, 0.016, 8, 22, Math.PI),
        mat("#0f172a", 0.4, 0.4),
      );
      band.position.set(0, 0.02, 0.005);
      this.headGroup.add(band);
      const cupMat = mat("#1e293b", 0.35, 0.45);
      const ringMat = mat("#38bdf8", 0.2, 0.5, { emissive: "#0ea5e9", emissiveIntensity: 0.9 });
      for (const side of [-1, 1]) {
        const cup = new THREE.Mesh(new THREE.CylinderGeometry(0.046, 0.046, 0.032, 12), cupMat);
        cup.rotation.z = Math.PI / 2;
        cup.position.set(side * 0.142, 0.0, 0.005);
        this.headGroup.add(cup);
        const ring = new THREE.Mesh(new THREE.TorusGeometry(0.036, 0.006, 6, 16), ringMat);
        ring.rotation.y = Math.PI / 2;
        ring.position.set(side * 0.159, 0.0, 0.005);
        this.headGroup.add(ring);
      }
    }
  }

  _buildArm(side, shirtMat, skinMat) {
    const shoulder = new THREE.Group();
    shoulder.position.set(side * 0.22, 0.40, -0.01);

    const upper = new THREE.Mesh(new THREE.CapsuleGeometry(0.048, 0.20, 6, 10), shirtMat);
    upper.position.set(0, -0.12, 0);
    shoulder.add(upper);

    const forearm = new THREE.Group();
    forearm.position.set(0, -0.23, 0);
    shoulder.add(forearm);

    const lower = new THREE.Mesh(new THREE.CapsuleGeometry(0.042, 0.18, 6, 10), shirtMat);
    lower.position.set(0, -0.10, 0);
    forearm.add(lower);

    const hand = new THREE.Mesh(new THREE.SphereGeometry(0.042, 10, 10), skinMat);
    hand.position.set(0, -0.22, 0);
    forearm.add(hand);

    return { shoulder, forearm, hand };
  }

  _buildBankerBox() {
    // Placed on the desk (relative to chair) when worker is retired/gone
    this.bankerBox = new THREE.Group();
    const cardboard = mat("#d6c29f", 0.9, 0.0);
    const lidMat = mat("#c5ae86", 0.88, 0.0);
    const box = new THREE.Mesh(new THREE.BoxGeometry(0.38, 0.26, 0.30), cardboard);
    box.position.set(0, 0.13, 0);
    this.bankerBox.add(box);
    const lid = new THREE.Mesh(new THREE.BoxGeometry(0.40, 0.05, 0.32), lidMat);
    lid.position.set(0, 0.26, 0);
    this.bankerBox.add(lid);
    this.bankerBox.position.set(-0.22, 0.76, -0.68);
    this.bankerBox.visible = false;
    this.root.add(this.bankerBox);
  }

  applyMemberState(member) {
    this.member = member;
    const empty = member.state === "retired" || member.state === "gone";
    this.bodyGroup.visible = !empty;
    this.bankerBox.visible = empty;
  }

  triggerSlap(impulse = 1.0) {
    this.spinVel = (Math.random() > 0.5 ? 1 : -1) * (11.5 + Math.random() * 4.5) * impulse;
    this.recoil = 0.42;
    this.shockTimer = 1.4;
    this.panicTimer = 6.5;
  }

  update(dt, time, playerWorldPos) {
    const empty = this.member.state === "retired" || this.member.state === "gone";

    // Chair spin damping (works even on empty chair!)
    if (Math.abs(this.spinVel) > 0.01) {
      this.spinAngle += this.spinVel * dt;
      this.spinVel *= Math.exp(-3.4 * dt);
    } else if (Math.abs(this.spinAngle) > 0.005) {
      // Gently self-center swivel chair back toward monitor
      this.spinAngle = THREE.MathUtils.lerp(this.spinAngle, 0, Math.min(1, dt * 2.2));
    }
    this.chairPivot.rotation.y = this.spinAngle;

    if (empty) {
      // Subtle eerie empty chair drift
      this.chairPivot.rotation.y = this.spinAngle + Math.sin(time * 0.45) * 0.14;
      return;
    }

    this.recoil = Math.max(0, this.recoil - dt * 1.8);
    this.shockTimer = Math.max(0, this.shockTimer - dt);
    this.panicTimer = Math.max(0, this.panicTimer - dt);

    const localPlayer = this.root.worldToLocal(playerWorldPos.clone());
    const dist = localPlayer.length();
    const nearNow = dist < 3.1;
    if (nearNow && !this.bossNear && this.member.state === "waiting") {
      this.panicTimer = Math.max(this.panicTimer, 4.2);
    }
    this.bossNear = nearNow;

    const phase = (this.member.appearance?.phase || 0) * Math.PI * 2;
    const effectivelyWorking = this.member.state === "working" || this.panicTimer > 0;
    const blocked = this.member.state === "blocked" && this.panicTimer <= 0;
    const slacking = this.member.state === "waiting" && this.panicTimer <= 0;

    // 1. Torso posture (negative X leans forward toward -Z desk; positive X reclines back)
    let targetTorsoX = -0.08;
    if (blocked) {
      targetTorsoX = -0.28; // slumped forward over desk
    } else if (slacking) {
      targetTorsoX = 0.18; // leaning back chilling
    } else if (effectivelyWorking) {
      targetTorsoX = -0.14 - Math.sin(time * (this.panicTimer > 0 ? 18 : 7) + phase) * 0.025;
    }
    targetTorsoX += this.recoil * 0.75;
    this.torsoPivot.rotation.x = THREE.MathUtils.lerp(this.torsoPivot.rotation.x, targetTorsoX, Math.min(1, dt * 9));

    // 2. Arms & Phone prop (positive X swings -Y arm FORWARD toward -Z keyboard!)
    this.phoneProp.visible = slacking;
    if (this.shockTimer > 0.7) {
      // Hands up defensively in the air after getting slapped!
      this.leftArm.shoulder.rotation.set(2.35, 0, -0.45);
      this.leftArm.forearm.rotation.set(0.45, 0, 0);
      this.rightArm.shoulder.rotation.set(2.35, 0, 0.45);
      this.rightArm.forearm.rotation.set(0.45, 0, 0);
    } else if (blocked) {
      // Elbows forward on desk, hands up by head in despair
      this.leftArm.shoulder.rotation.set(1.15, -0.22, -0.14);
      this.leftArm.forearm.rotation.set(1.55, 0, 0);
      this.rightArm.shoulder.rotation.set(1.15, 0.22, 0.14);
      this.rightArm.forearm.rotation.set(1.55, 0, 0);
    } else if (slacking) {
      // Reclined: left arm resting on armrest, right hand holding glowing phone in front of chest
      this.leftArm.shoulder.rotation.set(0.28, 0, -0.08);
      this.leftArm.forearm.rotation.set(1.05, 0, 0);
      this.rightArm.shoulder.rotation.set(0.58, 0.25, 0.10);
      this.rightArm.forearm.rotation.set(1.38 + Math.sin(time * 2.2 + phase) * 0.05, 0, 0);
    } else {
      // Active typing right on top of the keyboard & mouse!
      const spd = this.panicTimer > 0 ? 28 : 13;
      const amp = this.panicTimer > 0 ? 0.14 : 0.07;
      this.leftArm.shoulder.rotation.set(0.46 + Math.sin(time * spd + phase) * amp, -0.14, -0.06);
      this.leftArm.forearm.rotation.set(1.08 + Math.cos(time * spd + phase) * amp, 0, 0);
      this.rightArm.shoulder.rotation.set(0.46 + Math.cos(time * spd + phase + 1.1) * amp, 0.14, 0.06);
      this.rightArm.forearm.rotation.set(1.08 + Math.sin(time * spd + phase + 1.1) * amp, 0, 0);
    }

    let targetYaw = Math.sin(time * 0.9 + phase) * 0.08;
    let targetPitch = blocked ? 0.35 : slacking ? 0.14 : 0.05;
    if (nearNow && this.shockTimer <= 0.6) {
      const dx = localPlayer.x;
      const dy = localPlayer.y - 1.28;
      const dz = localPlayer.z;
      const rawYaw = Math.atan2(-dx, -dz);
      targetYaw = THREE.MathUtils.clamp(rawYaw, -2.15, 2.15);
      const horiz = Math.max(0.4, Math.hypot(dx, dz));
      targetPitch = THREE.MathUtils.clamp(-Math.atan2(dy, horiz), -0.58, 0.42);
    }
    this.neckPivot.rotation.y = THREE.MathUtils.lerp(this.neckPivot.rotation.y, targetYaw, Math.min(1, dt * 8.5));
    this.neckPivot.rotation.x = THREE.MathUtils.lerp(this.neckPivot.rotation.x, targetPitch, Math.min(1, dt * 8.5));

    // 4. Facial expressions (wide nervous eyes when watched or shocked, O-mouth on slap)
    const eyeScale = this.shockTimer > 0 ? 1.45 : nearNow ? 1.22 : 1.0;
    for (const eye of this.eyeSockets) {
      eye.scale.setScalar(eyeScale);
    }
    this.brows[0].rotation.z = blocked ? 0.28 : this.shockTimer > 0 ? 0.32 : nearNow ? 0.14 : 0;
    this.brows[1].rotation.z = blocked ? -0.28 : this.shockTimer > 0 ? -0.32 : nearNow ? -0.14 : 0;
    if (this.shockTimer > 0) {
      this.mouth.scale.set(0.75, 2.6, 1.0);
    } else if (nearNow) {
      this.mouth.scale.set(0.85, 0.85, 1.0);
    } else {
      this.mouth.scale.set(1.0, 1.0, 1.0);
    }
  }
}
