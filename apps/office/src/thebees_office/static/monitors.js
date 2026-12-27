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

export function createSignTexture(text, {
  bg = "#1b2434",
  fg = "#f4f7fb",
  accent = null,
  subtext = "",
  width = 512,
  height = 112,
} = {}) {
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
  tex.anisotropy = 4;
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

export class WorkerMonitorDisplay {
  constructor() {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 512;
    this.canvas.height = 320;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.anisotropy = 4;
    this._lastSig = "";
  }

  update(room, member) {
    const tail = member.log_tail || [];
    const sig = `${room.ultra}|${member.state}|${member.doing}|${member.cost_usd}|${member.verdict?.status || ""}|${tail[tail.length - 1] || ""}|${tail.length}`;
    if (sig === this._lastSig) return;
    this._lastSig = sig;

    const ctx = this.ctx;
    const W = this.canvas.width;
    const H = this.canvas.height;
    const st = STATE_META[member.state] || STATE_META.waiting;

    if (member.state === "retired" || member.state === "gone") {
      ctx.fillStyle = "#0b0f17";
      ctx.fillRect(0, 0, W, H);
      ctx.fillStyle = "#334155";
      ctx.font = `600 18px "SF Mono", ui-monospace, monospace`;
      ctx.textAlign = "center";
      ctx.fillText(member.state === "retired" ? "DESK RETIRED · SIGNAL ENDED" : "NO SIGNAL · OFFLINE", W / 2, H / 2 - 8);
      ctx.fillStyle = "#475569";
      ctx.font = `500 13px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(truncate(member.doing || member.agent, 42), W / 2, H / 2 + 20);
      this.texture.needsUpdate = true;
      return;
    }

    // Background matching Studio Hub's clean dark-slate + crisp cream report card footer
    ctx.fillStyle = room.ultra ? "#190c0a" : "#0e1520";
    ctx.fillRect(0, 0, W, H);

    // Top bar (teal/amber/crimson accent)
    ctx.fillStyle = room.ultra ? "#9a2c14" : "#153d47";
    ctx.fillRect(0, 0, W, 38);

    // Left room tag
    ctx.fillStyle = "#e2f5f8";
    ctx.textAlign = "left";
    ctx.font = `700 14px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(truncate((room.title || room.room).toUpperCase(), 20), 14, 24);

    // Right status pill
    roundRect(ctx, W - 166, 8, 152, 22, 6);
    ctx.fillStyle = st.bg;
    ctx.fill();
    ctx.strokeStyle = st.color;
    ctx.lineWidth = 1.5;
    ctx.stroke();
    ctx.fillStyle = st.color;
    ctx.textAlign = "center";
    ctx.font = `700 11px "SF Mono", ui-monospace, monospace`;
    ctx.fillText(st.label, W - 90, 23);

    // Worker identity strip
    ctx.textAlign = "left";
    ctx.fillStyle = "#f8fafc";
    ctx.font = `700 20px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText(truncate(member.agent, 22), 14, 66);

    ctx.fillStyle = "#94a3b8";
    ctx.font = `500 12px "SF Mono", ui-monospace, monospace`;
    const meta = [member.lens ? `lens:${member.lens}` : member.role, member.model || member.harness, `$${(member.cost_usd || 0).toFixed(2)}`]
      .filter(Boolean)
      .join(" · ");
    ctx.fillText(truncate(meta, 54), 14, 85);

    // Verdict badge if verifier
    if (member.verdict && member.verdict.status) {
      const ok = member.verdict.status === "PASS";
      roundRect(ctx, W - 134, 48, 120, 28, 6);
      ctx.fillStyle = ok ? "#064e3b" : "#7f1d1d";
      ctx.fill();
      ctx.fillStyle = ok ? "#6ee7b7" : "#fca5a5";
      ctx.textAlign = "center";
      ctx.font = `700 12px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(ok ? "VERDICT: PASS" : "CHANGES NEEDED", W - 74, 66);
    }

    // Live terminal log box
    roundRect(ctx, 12, 98, W - 24, 156, 8);
    ctx.fillStyle = "#070b12";
    ctx.fill();
    ctx.strokeStyle = "rgba(148,163,184,0.22)";
    ctx.lineWidth = 1;
    ctx.stroke();

    const visibleLines = tail.length ? tail.slice(-7) : [
      member.failure_reason ? `ERROR: ${member.failure_reason}` : `> ${member.doing || "Standing by for @mention..."}`,
    ];
    ctx.textAlign = "left";
    ctx.font = `500 12px "SF Mono", ui-monospace, monospace`;
    visibleLines.forEach((line, idx) => {
      const y = 119 + idx * 19;
      if (/ERROR|BLOCKED|FAIL|CHANGES_NEEDED/i.test(line)) {
        ctx.fillStyle = "#f87171";
      } else if (/PASS|ok|green|Resuming/i.test(line)) {
        ctx.fillStyle = "#4ade80";
      } else if (/Tool:|\[BOSS|\[NUDGE/i.test(line)) {
        ctx.fillStyle = "#60a5fa";
      } else {
        ctx.fillStyle = "#cbd5e1";
      }
      ctx.fillText(truncate(line, 62), 22, y);
    });

    // Bottom cream status card (signature visual nod to the xQc Studio Hub monitor!)
    roundRect(ctx, 12, 264, W - 24, 44, 6);
    ctx.fillStyle = member.state === "blocked" ? "#fee2e2" : "#f5efe0";
    ctx.fill();
    ctx.fillStyle = member.state === "blocked" ? "#991b1b" : "#1e293b";
    ctx.font = `600 13px "SF Pro Display", system-ui, sans-serif`;
    ctx.fillText(truncate(member.failure_reason || member.doing || "Awaiting assignment", 56), 22, 290);

    this.texture.needsUpdate = true;
  }
}

export class BayShowcaseDisplay {
  constructor() {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1024;
    this.canvas.height = 512;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.anisotropy = 4;
    this._lastSig = "";
  }

  update(room) {
    const posts = room.posts || [];
    const lastPost = posts[posts.length - 1];
    const sig = `${room.title}|${room.goal}|${room.ultra}|${room.cost_usd}|${JSON.stringify(room.counts)}|${JSON.stringify(room.verdicts)}|${lastPost?.id || ""}`;
    if (sig === this._lastSig) return;
    this._lastSig = sig;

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
  constructor() {
    this.canvas = document.createElement("canvas");
    this.canvas.width = 1024;
    this.canvas.height = 512;
    this.ctx = this.canvas.getContext("2d");
    this.texture = new THREE.CanvasTexture(this.canvas);
    this.texture.colorSpace = THREE.SRGBColorSpace;
    this.texture.anisotropy = 4;
    this._lastSig = "";
  }

  update(headroom, totals) {
    const sig = JSON.stringify({ headroom, totals });
    if (sig === this._lastSig) return;
    this._lastSig = sig;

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

    accounts.slice(0, 5).forEach((acct, i) => {
      const y = 112 + i * 74;
      roundRect(ctx, 32, y, W - 64, 60, 10);
      ctx.fillStyle = "#111c30";
      ctx.fill();
      ctx.strokeStyle = acct.blocked ? "#ef4444" : "rgba(125,211,252,0.22)";
      ctx.lineWidth = 1.5;
      ctx.stroke();

      ctx.textAlign = "left";
      ctx.fillStyle = "#f8fafc";
      ctx.font = `700 20px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(truncate(acct.name, 22), 52, y + 37);

      // 5h bar
      const drawBar = (bx, label, pct) => {
        ctx.fillStyle = "#94a3b8";
        ctx.font = `600 13px "SF Mono", ui-monospace, monospace`;
        ctx.fillText(label, bx, y + 22);
        roundRect(ctx, bx, y + 30, 190, 16, 5);
        ctx.fillStyle = "#1e293b";
        ctx.fill();
        if (pct !== null && pct !== undefined) {
          const fillW = Math.max(4, Math.min(190, (pct / 100) * 190));
          roundRect(ctx, bx, y + 30, fillW, 16, 5);
          ctx.fillStyle = pct > 80 ? "#f87171" : pct > 55 ? "#fbbf24" : "#34d399";
          ctx.fill();
          ctx.fillStyle = "#e2e8f0";
          ctx.fillText(`${Math.round(pct)}%`, bx + 198, y + 43);
        } else {
          ctx.fillStyle = "#64748b";
          ctx.fillText("n/a", bx + 198, y + 43);
        }
      };
      drawBar(330, "5-HOUR WINDOW", acct.pct_5h);
      drawBar(610, "7-DAY WINDOW", acct.pct_7d);

      ctx.textAlign = "right";
      ctx.fillStyle = acct.blocked ? "#f87171" : "#34d399";
      ctx.font = `700 18px "SF Mono", ui-monospace, monospace`;
      ctx.fillText(acct.blocked ? "BLOCKED" : `SCORE ${Number(acct.score || 0).toFixed(2)}`, W - 52, y + 37);
    });

    this.texture.needsUpdate = true;
  }
}
