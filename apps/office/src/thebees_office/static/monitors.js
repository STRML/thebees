// Dynamic CanvasTexture generators for cubicle monitors, bay showcase walls, signage, and Headroom TV.

import * as THREE from "./vendor/three.module.min.js";

const STATE_META = {
  working: { label: "WORKING", color: "#34d399", bg: "#09261d" },
  waiting: { label: "WAITING · IDLE", color: "#fbbf24", bg: "#291e06" },
  blocked: { label: "BLOCKED · ALERT", color: "#f87171", bg: "#310b0e" },
  gone: { label: "OFFLINE", color: "#94a3b8", bg: "#171c26" },
  retired: { label: "RETIRED", color: "#64748b", bg: "#111620" },
};

function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + w - r, y);
  ctx.quadraticCurveTo(x + w, y, x + w, y + r);
  ctx.lineTo(x + w, y + h - r);
  ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  ctx.lineTo(x + r, y + h);
  ctx.quadraticCurveTo(x, y + h, x, y + h - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

function truncate(str, max) {
  if (!str) return "";
  return str.length > max ? `${str.slice(0, max - 1)}…` : str;
}

const _SIGN_CACHE = new Map();
const _OPEN_SEAT_CACHE = new Map();
const _PENDING_DISPLAYS = new Set();

export function flushDisplayQueue(cameraPos, maxPerFrame = 2) {
  if (_PENDING_DISPLAYS.size === 0) return 0;
  let flushed = 0;
  while (flushed < maxPerFrame && _PENDING_DISPLAYS.size > 0) {
    let best = null;
    let bestDistSq = Infinity;
    for (const disp of _PENDING_DISPLAYS) {
      let d2 = 0;
      if (cameraPos && disp.worldPos) {
        const dx = disp.worldPos.x - cameraPos.x;
        const dz = disp.worldPos.z - cameraPos.z;
        d2 = dx * dx + dz * dz;
      }
      if (d2 < bestDistSq) {
        bestDistSq = d2;
        best = disp;
      }
    }
    if (!best) break;
    _PENDING_DISPLAYS.delete(best);
    best._flushNow();
    flushed++;
  }
  return flushed;
}

export function clearDisplayQueue() {
  _PENDING_DISPLAYS.clear();
}

export function createSignTexture(text, {
  bg = "#1b2434",
  fg = "#f4f7fb",
  accent = null,
  subtext = "",
  width = 512,
  height = 112,
} = {}) {
  const cacheKey = `${text}|${bg}|${fg}|${accent || ""}|${subtext}|${width}x${height}`;
  const cached = _SIGN_CACHE.get(cacheKey);
  if (cached) return cached;

  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");

  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, width, height);

  if (accent) {
    ctx.fillStyle = accent;
    ctx.fillRect(0, 0, 12, height);
  }

  ctx.strokeStyle = "rgba(255,255,255,0.14)";
  ctx.lineWidth = 3;
  ctx.strokeRect(1.5, 1.5, width - 3, height - 3);

  ctx.fillStyle = fg;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  const label = truncate(text, 34);
  let mainSize = subtext ? Math.round(height * 0.38) : Math.round(height * 0.46);
  ctx.font = `700 ${mainSize}px "SF Pro Display", "Inter", system-ui, sans-serif`;
  const maxTextW = width - 48;
  while (mainSize > 16 && ctx.measureText(label).width > maxTextW) {
    mainSize -= 2;
    ctx.font = `700 ${mainSize}px "SF Pro Display", "Inter", system-ui, sans-serif`;
  }
  ctx.fillText(label, width / 2, subtext ? height * 0.39 : height * 0.52);

  if (subtext) {
    ctx.fillStyle = "rgba(210, 224, 245, 0.78)";
    ctx.font = `500 ${Math.round(height * 0.2)}px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(truncate(subtext, 40), width / 2, height * 0.74);
  }

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 8;
  tex.userData.shared = true;
  if (_SIGN_CACHE.size < 256) _SIGN_CACHE.set(cacheKey, tex);
  return tex;
}

export function createCarpetTexture() {
  const canvas = document.createElement("canvas");
  canvas.width = 256;
  canvas.height = 256;
  const ctx = canvas.getContext("2d");
  // Iconic Severance / Studio Hub cool periwinkle-blue carpet
  ctx.fillStyle = "#5c78e4";
  ctx.fillRect(0, 0, 256, 256);

  // Subtle velvety woven fiber speckle (hash-scattered to avoid diagonal moiré)
  let h = 2166136261;
  for (let i = 0; i < 6000; i++) {
    h = Math.imul(h ^ i, 16777619) >>> 0;
    const x = h & 255;
    const y = (h >>> 8) & 255;
    ctx.fillStyle = (h & 512) ? "rgba(255,255,255,0.035)" : "rgba(18,32,88,0.045)";
    ctx.fillRect(x, y, 2, 2);
  }
  ctx.strokeStyle = "rgba(25, 42, 110, 0.10)";
  ctx.lineWidth = 1;
  ctx.strokeRect(0.5, 0.5, 255, 255);

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = THREE.RepeatWrapping;
  tex.wrapT = THREE.RepeatWrapping;
  tex.repeat.set(22, 22);
  tex.anisotropy = 8;
  return tex;
}

export function createWallPanelTexture() {
  const canvas = document.createElement("canvas");
  canvas.width = 256;
  canvas.height = 256;
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#eef2f7";
  ctx.fillRect(0, 0, 256, 256);

  // Vertical architectural seam lines (Severance modular panels)
  ctx.fillStyle = "#d5dde9";
  ctx.fillRect(0, 0, 3, 256);
  ctx.fillRect(128, 0, 2, 256);
  // Baseboard shadow stripe near bottom
  ctx.fillStyle = "#cfd8e6";
  ctx.fillRect(0, 236, 256, 20);
  ctx.fillStyle = "#b8c4d6";
  ctx.fillRect(0, 234, 256, 2);

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = THREE.RepeatWrapping;
  tex.wrapT = THREE.ClampToEdgeWrapping;
  return tex;
}

const MODEL_BADGE = {
  claude: { label: "CLAUDE", bg: "#4a2012", fg: "#fdba74", border: "#f97316" },
  codex: { label: "CODEX", bg: "#063b2d", fg: "#6ee7b7", border: "#10b981" },
  gemini: { label: "GEMINI", bg: "#172554", fg: "#93c5fd", border: "#60a5fa" },
  deepseek: { label: "DEEPSEEK", bg: "#0c3547", fg: "#7dd3fc", border: "#38bdf8" },
  other: { label: "AGENT", bg: "#1e293b", fg: "#cbd5e1", border: "#64748b" },
};

function wrapLines(text, maxChars, maxRows) {
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  if (!clean) return [];
  const out = [];
  let rest = clean;
  while (rest.length > 0 && out.length < maxRows) {
    if (rest.length <= maxChars) {
      out.push(rest);
      break;
    }
    let cut = rest.lastIndexOf(" ", maxChars);
    if (cut < Math.floor(maxChars * 0.45)) cut = maxChars;
    out.push(rest.slice(0, cut).trimEnd());
    rest = rest.slice(cut).trimStart();
  }
  if (rest.length > 0 && out.length === maxRows) {
    const last = out[maxRows - 1];
    out[maxRows - 1] = last.length >= maxChars ? `${last.slice(0, maxChars - 1)}…` : `${last}…`;
  }
  return out;
}

function fmtCompactTok(n) {
  if (!n) return "0";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

export class WorkerMonitorDisplay {
  constructor(worldPos = null) {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1024;
    this.canvas.height = 640;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.generateMipmaps = false;
    this.texture.minFilter = THREE.LinearFilter;
    this.texture.magFilter = THREE.LinearFilter;
    this.texture.anisotropy = 8;
    this.worldPos = worldPos;
    this._lastSig = "";
    this._pendingArgs = null;
  }

  update(room, member, { immediate = false } = {}) {
    const tail = member.log_tail || [];
    const sig = `${room.ultra}|${member.state}|${member.doing}|${member.failure_reason || ""}|${member.cost_usd}|${member.input_tokens}|${member.output_tokens}|${member.verdict?.status || ""}|${member.verdict?.sha || ""}|${member.verdict?.body || ""}|${tail.slice(-18).join("\n")}`;
    if (sig === this._lastSig) return;
    this._lastSig = sig;
    this._pendingArgs = [room, member];
    if (immediate) {
      _PENDING_DISPLAYS.delete(this);
      this._flushNow();
    } else {
      _PENDING_DISPLAYS.add(this);
    }
  }

  _flushNow() {
    if (!this._pendingArgs) return;
    const [room, member] = this._pendingArgs;
    this._pendingArgs = null;
    const tail = member.log_tail || [];

    const ctx = this.ctx;
    const W = this.canvas.width;
    const H = this.canvas.height;
    const st = STATE_META[member.state] || STATE_META.waiting;
    const fam = MODEL_BADGE[member.appearance?.model_family || "other"] || MODEL_BADGE.other;

    if (member.state === "retired" || member.state === "gone") {
      ctx.fillStyle = "#0b0f17";
      ctx.fillRect(0, 0, W, H);
      ctx.fillStyle = "#475569";
      ctx.font = `700 32px "SF Mono", ui-monospace, monospace`;
      ctx.textAlign = "center";
      ctx.fillText(member.state === "retired" ? "DESK RETIRED · SIGNAL ENDED" : "NO SIGNAL · OFFLINE", W / 2, H / 2 - 18);
      ctx.fillStyle = "#64748b";
      ctx.font = `500 22px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(truncate(member.doing || member.agent, 56), W / 2, H / 2 + 28);
      this.texture.needsUpdate = true;
      return;
    }

    ctx.fillStyle = room.ultra ? "#190c0a" : "#0d1420";
    ctx.fillRect(0, 0, W, H);

    // Top bar
    ctx.fillStyle = room.ultra ? "#9a2c14" : "#143b46";
    ctx.fillRect(0, 0, W, 62);

    ctx.fillStyle = "#e2f5f8";
    ctx.textAlign = "left";
    ctx.font = `700 24px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(truncate((room.title || room.room).toUpperCase(), 28), 24, 40);

    // Model family badge in top bar
    roundRect(ctx, W - 444, 13, 146, 36, 8);
    ctx.fillStyle = fam.bg;
    ctx.fill();
    ctx.strokeStyle = fam.border;
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.fillStyle = fam.fg;
    ctx.textAlign = "center";
    ctx.font = `800 18px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(fam.label, W - 371, 37);

    // Right status pill
    roundRect(ctx, W - 282, 13, 258, 36, 8);
    ctx.fillStyle = st.bg;
    ctx.fill();
    ctx.strokeStyle = st.color;
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.fillStyle = st.color;
    ctx.font = `800 18px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(st.label, W - 153, 37);

    // Worker identity & full telemetry strip
    ctx.textAlign = "left";
    ctx.fillStyle = "#f8fafc";
    ctx.font = `800 34px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText(truncate(member.agent, 26), 24, 108);

    ctx.fillStyle = "#94a3b8";
    ctx.font = `500 19px "SF Mono", ui-monospace, monospace`;
    const tokLabel = `${fmtCompactTok(member.input_tokens)} in / ${fmtCompactTok(member.output_tokens)} out`;
    const meta = [
      member.lens ? `lens:${member.lens}` : member.role,
      member.model || member.harness,
      `$${(member.cost_usd || 0).toFixed(2)}`,
      tokLabel,
    ].filter(Boolean).join(" · ");
    ctx.fillText(truncate(meta, 74), 24, 138);

    if (member.verdict && member.verdict.status) {
      const ok = member.verdict.status === "PASS";
      roundRect(ctx, W - 266, 76, 242, 42, 8);
      ctx.fillStyle = ok ? "#064e3b" : "#7f1d1d";
      ctx.fill();
      ctx.strokeStyle = ok ? "#34d399" : "#f87171";
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.fillStyle = ok ? "#6ee7b7" : "#fecaca";
      ctx.textAlign = "center";
      ctx.font = `800 18px "SF Mono", ui-monospace, monospace`;
      const sha = member.verdict.sha ? ` ${(member.verdict.sha || "").slice(0, 7)}` : "";
      ctx.fillText((ok ? "PASS" : "CHANGES NEEDED") + sha, W - 145, 103);
    }

    // High-density wrapped terminal box (up to 15 wrapped rows!)
    roundRect(ctx, 20, 154, W - 40, 366, 10);
    ctx.fillStyle = "#070b12";
    ctx.fill();
    ctx.strokeStyle = "rgba(148,163,184,0.24)";
    ctx.lineWidth = 1.5;
    ctx.stroke();

    const rawLines = tail.length ? tail.slice(-18) : [
      member.failure_reason ? `ERROR: ${member.failure_reason}` : `> ${member.doing || "Standing by for @mention..."}`,
    ];
    const wrapped = [];
    for (const raw of rawLines) {
      let color = "#cbd5e1";
      if (/ERROR|BLOCKED|FAIL|CHANGES_NEEDED|\bP0\b|\bP1\b/i.test(raw)) color = "#fca5a5";
      else if (/PASS|ok\b|green|Resuming|VERDICT: PASS/i.test(raw)) color = "#6ee7b7";
      else if (/Tool:|\[BOSS|\[NUDGE|bash|Edit|Read/i.test(raw)) color = "#7dd3fc";
      for (const seg of wrapLines(raw, 80, 3)) {
        wrapped.push({ text: seg, color });
      }
    }
    const visible = wrapped.slice(-15);
    ctx.textAlign = "left";
    ctx.font = `500 19px "SF Mono", ui-monospace, monospace`;
    visible.forEach((row, idx) => {
      ctx.fillStyle = row.color;
      ctx.fillText(row.text, 34, 184 + idx * 23);
    });

    // Bottom 2-line wrapped cream status & E-rundown footer
    roundRect(ctx, 20, 532, W - 40, 88, 10);
    ctx.fillStyle = member.state === "blocked" ? "#fee2e2" : "#f5efe0";
    ctx.fill();
    ctx.fillStyle = member.state === "blocked" ? "#991b1b" : "#0f172a";
    ctx.font = `600 20px "SF Pro Display", system-ui, sans-serif`;
    const footerText = member.failure_reason || member.doing || (member.verdict?.body || "Awaiting assignment");
    const footerLines = wrapLines(footerText, 78, 2);
    footerLines.forEach((line, idx) => {
      ctx.fillText(line, 34, 564 + idx * 26);
    });
    ctx.textAlign = "right";
    ctx.fillStyle = "#475569";
    ctx.font = `700 15px "SF Mono", ui-monospace, monospace`;
    ctx.fillText("PRESS E FOR FULL RUNDOWN", W - 36, 608);

    this.texture.needsUpdate = true;
  }
}

export class BayShowcaseDisplay {
  constructor(worldPos = null) {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1024;
    this.canvas.height = 512;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.generateMipmaps = false;
    this.texture.minFilter = THREE.LinearFilter;
    this.texture.magFilter = THREE.LinearFilter;
    this.texture.anisotropy = 8;
    this.worldPos = worldPos;
    this._lastSig = "";
    this._pendingRoom = null;
  }

  update(room, { immediate = false } = {}) {
    const posts = room.posts || [];
    const lastPost = posts[posts.length - 1];
    const c = room.counts || {};
    const v = room.verdicts || {};
    const sig = `${room.title}|${room.goal}|${room.ultra}|${room.cost_usd}|${c.working || 0}:${c.waiting || 0}:${c.blocked || 0}|${v.pass || 0}:${v.total || 0}|${lastPost?.id || ""}`;
    if (sig === this._lastSig) return;
    this._lastSig = sig;
    this._pendingRoom = room;
    if (immediate) {
      _PENDING_DISPLAYS.delete(this);
      this._flushNow();
    } else {
      _PENDING_DISPLAYS.add(this);
    }
  }

  _flushNow() {
    if (!this._pendingRoom) return;
    const room = this._pendingRoom;
    this._pendingRoom = null;
    const posts = room.posts || [];

    const ctx = this.ctx;
    const W = this.canvas.width;
    const H = this.canvas.height;

    const grad = ctx.createLinearGradient(0, 0, W, H);
    if (room.ultra) {
      grad.addColorStop(0, "#240a07");
      grad.addColorStop(1, "#3b1409");
    } else {
      grad.addColorStop(0, "#0b1322");
      grad.addColorStop(1, "#132238");
    }
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, W, H);

    // Subtle grid lines
    ctx.strokeStyle = room.ultra ? "rgba(255, 132, 48, 0.1)" : "rgba(110, 168, 254, 0.08)";
    ctx.lineWidth = 1;
    for (let x = 0; x < W; x += 64) {
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke();
    }
    for (let y = 0; y < H; y += 64) {
      ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
    }

    // Header band
    ctx.fillStyle = room.ultra ? "rgba(234, 88, 12, 0.25)" : "rgba(30, 64, 110, 0.35)";
    ctx.fillRect(0, 0, W, 94);

    ctx.textAlign = "left";
    ctx.fillStyle = room.ultra ? "#fde68a" : "#f8fafc";
    ctx.font = `800 42px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText(truncate((room.title || room.room).toUpperCase(), 26), 34, 58);

    if (room.ultra) {
      roundRect(ctx, W - 260, 22, 226, 48, 10);
      ctx.fillStyle = "#dc2626";
      ctx.fill();
      ctx.fillStyle = "#fef3c7";
      ctx.textAlign = "center";
      ctx.font = `800 22px "SF Mono", ui-monospace, monospace`;
      ctx.fillText("★ ULTRA COOK", W - 147, 53);
    } else {
      ctx.textAlign = "right";
      ctx.fillStyle = "#93c5fd";
      ctx.font = `600 20px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(`$${(room.cost_usd || 0).toFixed(2)} · ${room.messages || 0} POSTS`, W - 34, 54);
    }

    // Goal text
    ctx.textAlign = "left";
    ctx.fillStyle = "#e2e8f0";
    ctx.font = `600 24px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText(truncate(room.goal || `Room: ${room.room}`, 64), 34, 138);

    // Status KPI chips
    const c = room.counts || {};
    const chips = [
      { label: `WORKING ${c.working || 0}`, col: "#34d399", bg: "#063b2b" },
      { label: `IDLE ${c.waiting || 0}`, col: "#fbbf24", bg: "#3b2705" },
      { label: `BLOCKED ${c.blocked || 0}`, col: "#f87171", bg: "#450a0a" },
      { label: `VERDICTS ${room.verdicts?.pass || 0}/${room.verdicts?.total || 0} PASS`, col: "#60a5fa", bg: "#0c2548" },
    ];
    let cx = 34;
    for (const chip of chips) {
      const w = 224;
      roundRect(ctx, cx, 162, w, 46, 8);
      ctx.fillStyle = chip.bg;
      ctx.fill();
      ctx.strokeStyle = chip.col;
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.fillStyle = chip.col;
      ctx.textAlign = "center";
      ctx.font = `700 17px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(chip.label, cx + w / 2, 191);
      cx += w + 18;
    }

    // Live Stream Ticker panel
    roundRect(ctx, 34, 228, W - 68, 250, 12);
    ctx.fillStyle = "rgba(6, 10, 18, 0.84)";
    ctx.fill();
    ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
    ctx.lineWidth = 1.5;
    ctx.stroke();

    ctx.textAlign = "left";
    ctx.fillStyle = "#64748b";
    ctx.font = `700 14px "SF Mono", ui-monospace, monospace`;
    ctx.fillText("LIVE ROOM STREAM", 54, 256);

    const recent = posts.slice(-5);
    if (!recent.length) {
      ctx.fillStyle = "#475569";
      ctx.font = `500 20px "SF Mono", ui-monospace, monospace`;
      ctx.fillText("No messages posted in this room yet.", 54, 310);
    } else {
      recent.forEach((p, i) => {
        const y = 294 + i * 38;
        ctx.fillStyle = p.kind === "verdict" ? "#34d399" : p.kind === "done" ? "#fbbf24" : "#60a5fa";
        ctx.font = `700 17px "SF Mono", ui-monospace, monospace`;
        const prefix = `${p.from} -> ${p.to}: `;
        ctx.fillText(truncate(prefix, 24), 54, y);
        const prefixW = Math.min(270, ctx.measureText(truncate(prefix, 24)).width + 6);
        ctx.fillStyle = "#e2e8f0";
        ctx.font = `500 17px "SF Pro Display", system-ui, sans-serif`;
        ctx.fillText(truncate(p.body.replace(/\s+/g, " "), 64), 54 + prefixW, y);
      });
    }

    this.texture.needsUpdate = true;
  }
}

export class HeadroomTvDisplay {
  constructor(worldPos = null) {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1024;
    this.canvas.height = 512;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.generateMipmaps = false;
    this.texture.minFilter = THREE.LinearFilter;
    this.texture.magFilter = THREE.LinearFilter;
    this.texture.anisotropy = 8;
    this.worldPos = worldPos;
    this._lastSig = "";
    this._pendingArgs = null;
  }

  update(headroom, totals, { immediate = false } = {}) {
    const accts = (headroom && headroom.accounts) || [];
    const acctSig = accts.map((a) => `${a.name}:${a.score}:${a.pct_5h}:${a.pct_7d}:${a.blocked ? 1 : 0}`).join("|");
    const sig = `${totals?.working || 0}|${totals?.cost_usd || 0}|${acctSig}`;
    if (sig === this._lastSig) return;
    this._lastSig = sig;
    this._pendingArgs = [headroom, totals];
    if (immediate) {
      _PENDING_DISPLAYS.delete(this);
      this._flushNow();
    } else {
      _PENDING_DISPLAYS.add(this);
    }
  }

  _flushNow() {
    if (!this._pendingArgs) return;
    const [headroom, totals] = this._pendingArgs;
    this._pendingArgs = null;

    const ctx = this.ctx;
    const W = this.canvas.width;
    const H = this.canvas.height;

    ctx.fillStyle = "#0b1220";
    ctx.fillRect(0, 0, W, H);

    ctx.fillStyle = "#12263a";
    ctx.fillRect(0, 0, W, 82);
    ctx.textAlign = "left";
    ctx.fillStyle = "#7dd3fc";
    ctx.font = `800 32px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText("HEADROOM QUOTA BOARD · BREAK ROOM", 32, 52);

    ctx.textAlign = "right";
    ctx.fillStyle = "#e2e8f0";
    ctx.font = `600 18px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(`${totals?.working || 0} WORKING · $${(totals?.cost_usd || 0).toFixed(2)} SPENT`, W - 32, 50);

    const accounts = (headroom && headroom.accounts) || [];
    if (!accounts.length) {
      ctx.textAlign = "center";
      ctx.fillStyle = "#64748b";
      ctx.font = `600 24px "SF Mono", ui-monospace, monospace`;
      ctx.fillText("Run `thebees headroom` to populate live seat quotas", W / 2, H / 2);
      this.texture.needsUpdate = true;
      return;
    }

    accounts.slice(0, 8).forEach((acct, i) => {
      const col = i % 2;
      const row = Math.floor(i / 2);
      const cardW = 472;
      const cardH = 92;
      const x = 28 + col * (cardW + 24);
      const y = 98 + row * (cardH + 12);

      roundRect(ctx, x, y, cardW, cardH, 10);
      ctx.fillStyle = "#111c30";
      ctx.fill();
      ctx.strokeStyle = acct.blocked ? "#ef4444" : "rgba(125,211,252,0.24)";
      ctx.lineWidth = 1.5;
      ctx.stroke();

      ctx.textAlign = "left";
      ctx.fillStyle = "#f8fafc";
      ctx.font = `700 18px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(truncate(acct.name, 26), x + 16, y + 28);

      ctx.textAlign = "right";
      ctx.fillStyle = acct.blocked ? "#f87171" : acct.score === null || acct.score === undefined ? "#94a3b8" : Number(acct.score) < 0 ? "#fbbf24" : "#34d399";
      ctx.font = `700 16px "SF Mono", ui-monospace, monospace`;
      const scoreTxt = acct.blocked ? "BLOCKED" : acct.score === null || acct.score === undefined ? "n/a" : `${Number(acct.score).toFixed(2)}`;
      ctx.fillText(scoreTxt, x + cardW - 16, y + 28);

      const drawBar = (bx, label, pct) => {
        ctx.textAlign = "left";
        ctx.fillStyle = "#94a3b8";
        ctx.font = `600 12px "SF Mono", ui-monospace, monospace`;
        ctx.fillText(label, bx, y + 52);
        roundRect(ctx, bx, y + 60, 152, 14, 4);
        ctx.fillStyle = "#1e293b";
        ctx.fill();
        if (pct !== null && pct !== undefined) {
          const fillW = Math.max(4, Math.min(152, (pct / 100) * 152));
          roundRect(ctx, bx, y + 60, fillW, 14, 4);
          ctx.fillStyle = pct > 80 ? "#f87171" : pct > 55 ? "#fbbf24" : "#34d399";
          ctx.fill();
          ctx.fillStyle = "#e2e8f0";
          ctx.fillText(`${Math.round(pct)}%`, bx + 160, y + 72);
        } else {
          ctx.fillStyle = "#64748b";
          ctx.fillText("n/a", bx + 160, y + 72);
        }
      };
      drawBar(x + 16, "5H", acct.pct_5h);
      drawBar(x + 240, "7D", acct.pct_7d);
    });

    this.texture.needsUpdate = true;
  }
}

export function createOpenSeatTexture(roomTitle) {
  const key = String(roomTitle || "ROOM").toUpperCase();
  const cached = _OPEN_SEAT_CACHE.get(key);
  if (cached) return cached;

  const canvas = document.createElement("canvas");
  canvas.width = 512;
  canvas.height = 320;
  const ctx = canvas.getContext("2d");

  const grad = ctx.createLinearGradient(0, 0, 512, 320);
  grad.addColorStop(0, "#0b2229");
  grad.addColorStop(1, "#12343f");
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, 512, 320);

  ctx.strokeStyle = "#2dd4bf";
  ctx.lineWidth = 4;
  ctx.setLineDash([12, 8]);
  ctx.strokeRect(18, 18, 476, 284);
  ctx.setLineDash([]);

  ctx.fillStyle = "#5eead4";
  ctx.textAlign = "center";
  ctx.font = `800 32px "SF Pro Display", system-ui, sans-serif`;
  ctx.fillText("+ OPEN SEAT", 256, 118);

  ctx.fillStyle = "#e2f5f8";
  ctx.font = `600 18px "SF Mono", ui-monospace, monospace`;
  ctx.fillText(truncate(key, 26), 256, 158);

  roundRect(ctx, 118, 194, 276, 48, 10);
  ctx.fillStyle = "#14b8a6";
  ctx.fill();
  ctx.fillStyle = "#042f2e";
  ctx.font = `800 18px "SF Mono", ui-monospace, monospace`;
  ctx.fillText("PRESS E TO HIRE WORKER", 256, 224);

  const tex = new THREE.CanvasTexture(canvas);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.anisotropy = 8;
  tex.userData.shared = true;
  if (_OPEN_SEAT_CACHE.size < 64) _OPEN_SEAT_CACHE.set(key, tex);
  return tex;
}

export class KanbanWhiteboardDisplay {
  constructor(worldPos = null) {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1024;
    this.canvas.height = 576;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.generateMipmaps = false;
    this.texture.minFilter = THREE.LinearFilter;
    this.texture.magFilter = THREE.LinearFilter;
    this.texture.anisotropy = 8;
    this.worldPos = worldPos;
    this._lastSig = "";
    this._pendingRoom = null;
  }

  update(room, { immediate = false } = {}) {
    const members = room.members || [];
    const sig = `${room.title}|${members.map((m) => `${m.agent}:${m.state}:${m.doing || ""}:${m.failure_reason || ""}:${m.verdict?.status || ""}:${m.verdict?.sha || ""}:${m.attention?.kind || ""}:${m.attention?.label || ""}`).join("|")}`;
    if (sig === this._lastSig) return;
    this._lastSig = sig;
    this._pendingRoom = room;
    if (immediate) {
      _PENDING_DISPLAYS.delete(this);
      this._flushNow();
    } else {
      _PENDING_DISPLAYS.add(this);
    }
  }

  _flushNow() {
    if (!this._pendingRoom) return;
    const room = this._pendingRoom;
    this._pendingRoom = null;
    const members = room.members || [];

    const ctx = this.ctx;
    const W = this.canvas.width;
    const H = this.canvas.height;

    // Glossy white dry-erase board surface
    ctx.fillStyle = "#f8fafc";
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = "#cbd5e1";
    ctx.lineWidth = 4;
    ctx.strokeRect(4, 4, W - 8, H - 8);

    // Header strip
    ctx.fillStyle = "#0f172a";
    ctx.fillRect(0, 0, W, 64);
    ctx.textAlign = "left";
    ctx.fillStyle = "#f8fafc";
    ctx.font = `800 26px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText(`${truncate((room.title || room.room).toUpperCase(), 24)} · TASK & VERDICT BOARD`, 24, 41);
    ctx.textAlign = "right";
    ctx.fillStyle = "#94a3b8";
    ctx.font = `700 16px "SF Mono", ui-monospace, monospace`;
    ctx.fillText("PRESS E TO OPEN KANBAN", W - 24, 39);

    const cols = [
      { title: "WORKING", color: "#059669", cardBg: "#d1fae5", items: members.filter((m) => m.state === "working") },
      { title: "WAITING / Q", color: "#d97706", cardBg: "#fef3c7", items: members.filter((m) => m.state === "waiting") },
      { title: "BLOCKED", color: "#dc2626", cardBg: "#fee2e2", items: members.filter((m) => m.state === "blocked") },
      {
        title: "VERDICTS",
        color: "#2563eb",
        cardBg: "#dbeafe",
        items: members.filter((m) => m.verdict && m.verdict.status),
      },
    ];

    const colW = (W - 56) / 4;
    cols.forEach((col, ci) => {
      const cx = 16 + ci * (colW + 8);
      ctx.fillStyle = "#eef2f7";
      roundRect(ctx, cx, 78, colW, H - 94, 8);
      ctx.fill();

      ctx.fillStyle = col.color;
      roundRect(ctx, cx, 78, colW, 38, 8);
      ctx.fill();
      ctx.textAlign = "center";
      ctx.fillStyle = "#ffffff";
      ctx.font = `800 16px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(`${col.title} (${col.items.length})`, cx + colW / 2, 103);

      col.items.slice(0, 5).forEach((m, ri) => {
        const cy = 126 + ri * 84;
        const isAlert = m.attention?.kind === "blocked" || m.verdict?.status === "CHANGES_NEEDED";
        roundRect(ctx, cx + 10, cy, colW - 20, 74, 6);
        ctx.fillStyle = isAlert ? "#fecaca" : col.cardBg;
        ctx.fill();
        ctx.strokeStyle = isAlert ? "#dc2626" : "rgba(15,23,42,0.16)";
        ctx.lineWidth = isAlert ? 2.5 : 1;
        ctx.stroke();

        ctx.textAlign = "left";
        ctx.fillStyle = "#0f172a";
        ctx.font = `800 16px "SF Pro Display", system-ui, sans-serif`;
        ctx.fillText(truncate(m.agent, 18), cx + 18, cy + 25);

        ctx.fillStyle = "#334155";
        ctx.font = `600 12px "SF Mono", ui-monospace, monospace`;
        const sub = ci === 3
          ? `${m.verdict?.status || ""} ${(m.verdict?.sha || "").slice(0, 7)}`
          : (m.attention?.label || m.appearance?.model_label || m.role);
        ctx.fillText(truncate(sub, 24), cx + 18, cy + 45);

        ctx.fillStyle = "#475569";
        ctx.font = `500 12px "SF Pro Display", system-ui, sans-serif`;
        ctx.fillText(truncate(m.failure_reason || m.doing || "", 26), cx + 18, cy + 63);
      });
    });

    this.texture.needsUpdate = true;
  }
}
