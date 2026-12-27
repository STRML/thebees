// App orchestration: SSE stream, 3D OfficeScene sync, FEED ONLINE inspect overlay, minimap & actions.

import { OfficeAudio } from "./audio.js";
import { OfficeScene } from "./office3d.js";

const CSRF_TOKEN = document.querySelector('meta[name="office-token"]')?.getAttribute("content") || "";

const SLAP_LINES = [
  "BACK TO WORK!",
  "NO BREAKS!",
  "SHIP IT!",
  "QUIT SLACKING!",
  "CHECK THAT DIFF!",
  "STOP HALLUCINATING!",
  "LOCK IN!",
];

const el = {
  canvas: document.getElementById("office-canvas"),
  crosshair: document.getElementById("crosshair"),
  connDot: document.getElementById("conn-dot"),
  modeBadge: document.getElementById("mode-badge"),
  hudStats: document.getElementById("hud-stats"),
  bayJump: document.getElementById("bay-jump"),
  btnModeToggle: document.getElementById("btn-mode-toggle"),
  btnMinimap: document.getElementById("btn-minimap"),
  btnMute: document.getElementById("btn-mute"),
  walkBanner: document.getElementById("walk-banner"),
  emptyCard: document.getElementById("empty-card"),
  emptyReason: document.getElementById("empty-reason"),
  btnEmptyDemo: document.getElementById("btn-empty-demo"),
  interactPrompt: document.getElementById("interact-prompt"),
  promptLabel: document.getElementById("prompt-label"),
  promptSub: document.getElementById("prompt-sub"),
  promptSlapHint: document.getElementById("prompt-slap-hint"),
  slapToast: document.getElementById("slap-toast"),
  minimapPanel: document.getElementById("minimap-panel"),
  minimapCanvas: document.getElementById("minimap-canvas"),

  inspectOverlay: document.getElementById("inspect-overlay"),
  inspRoom: document.getElementById("insp-room"),
  inspUltra: document.getElementById("insp-ultra"),
  inspClose: document.getElementById("insp-close"),
  inspStage: document.getElementById("insp-stage"),
  inspAgent: document.getElementById("insp-agent"),
  inspRole: document.getElementById("insp-role"),
  inspState: document.getElementById("insp-state"),
  inspHarness: document.getElementById("insp-harness"),
  inspModel: document.getElementById("insp-model"),
  inspCost: document.getElementById("insp-cost"),
  inspTokens: document.getElementById("insp-tokens"),
  inspVerdictRow: document.getElementById("insp-verdict-row"),
  inspVerdict: document.getElementById("insp-verdict"),
  inspDoing: document.getElementById("insp-doing"),
  inspCounter: document.getElementById("insp-counter"),
  actNudge: document.getElementById("act-nudge"),
  actRestart: document.getElementById("act-restart"),
  actUltra: document.getElementById("act-ultra"),
  actStop: document.getElementById("act-stop"),
  optSlapNudge: document.getElementById("opt-slap-nudge"),
  directiveForm: document.getElementById("directive-form"),
  directiveInput: document.getElementById("directive-input"),

  headroomOverlay: document.getElementById("headroom-overlay"),
  headroomList: document.getElementById("headroom-list"),
  headroomClose: document.getElementById("headroom-close"),
};

let latestSnapshot = null;
let inspectedRef = null; // { roomName, agentName }
let inspectedTab = "transcript"; // transcript | posts | notes
let inspectedPostIdx = 0;
let stopArmed = false;
let toastTimer = null;
let minimapOpen = false;
let slapNudgeEnabled = false;

const audio = new OfficeAudio();

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function showToast(text, duration = 1100) {
  el.slapToast.textContent = text;
  el.slapToast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.slapToast.classList.add("hidden"), duration);
}

async function postAction(payload) {
  const res = await fetch("/api/action", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Office-Token": CSRF_TOKEN,
    },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({ ok: false, error: "bad server response" }));
  if (!res.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

const scene = new OfficeScene(el.canvas, audio, {
  onPointerLockChange(locked) {
    el.crosshair.classList.toggle("hidden", !locked);
    el.walkBanner.classList.toggle("hidden", locked || !el.inspectOverlay.classList.contains("hidden"));
  },
  onTargetChange(target) {
    if (!target || !el.inspectOverlay.classList.contains("hidden") || !el.headroomOverlay.classList.contains("hidden")) {
      el.interactPrompt.classList.add("hidden");
      return;
    }
    el.promptLabel.textContent = target.label;
    el.promptSub.textContent = target.sub;
    el.promptSlapHint.classList.toggle("hidden", target.type !== "worker");
    el.interactPrompt.classList.remove("hidden");
  },
  onInteract(target) {
    if (target.type === "worker") {
      openWorkerInspect(target.data.room.room, target.data.member.agent);
    } else if (target.type === "headroom") {
      openHeadroomOverlay();
    } else if (target.type === "coffee") {
      const hasCup = scene.toggleCoffee();
      showToast(hasCup ? "☕ FRESH ESPRESSO POURED" : "MUG SET DOWN", 1300);
    }
  },
  async onSlapWorker(room, member) {
    const quip = SLAP_LINES[Math.floor(Math.random() * SLAP_LINES.length)];
    showToast(`${quip} (${member.agent})`, 1100);
    if (slapNudgeEnabled && !room.archived && member.state !== "retired") {
      try {
        await postAction({
          action: "nudge",
          room: room.room,
          agent: member.agent,
          body: `Boss dropped by your desk: ${quip}`,
        });
      } catch (err) {
        showToast(`Nudge failed: ${err.message}`, 1800);
      }
    }
  },
});

function findWorker(roomName, agentName) {
  if (!latestSnapshot) return null;
  const room = (latestSnapshot.rooms || []).find((r) => r.room === roomName);
  if (!room) return null;
  const member = (room.members || []).find((m) => m.agent === agentName);
  if (!member) return null;
  return { room, member };
}

function openWorkerInspect(roomName, agentName) {
  inspectedRef = { roomName, agentName };
  inspectedTab = "transcript";
  inspectedPostIdx = 0;
  stopArmed = false;
  el.actStop.textContent = "Stop Worker";
  scene.setInspecting(true);
  audio.playInspect(true);
  el.interactPrompt.classList.add("hidden");
  el.inspectOverlay.classList.remove("hidden");
  renderInspect();
}

function closeOverlays() {
  const wasOpen = !el.inspectOverlay.classList.contains("hidden") || !el.headroomOverlay.classList.contains("hidden");
  el.inspectOverlay.classList.add("hidden");
  el.headroomOverlay.classList.add("hidden");
  inspectedRef = null;
  stopArmed = false;
  scene.setInspecting(false);
  if (wasOpen) audio.playInspect(false);
}

function openHeadroomOverlay() {
  scene.setInspecting(true);
  audio.playInspect(true);
  el.interactPrompt.classList.add("hidden");
  el.headroomOverlay.classList.remove("hidden");
  renderHeadroomOverlay();
}

function renderHeadroomOverlay() {
  const accounts = latestSnapshot?.headroom?.accounts || [];
  if (!accounts.length) {
    el.headroomList.innerHTML = `<div class="muted">No cached headroom accounts found. Run <code>thebees headroom</code> first.</div>`;
    return;
  }
  el.headroomList.innerHTML = accounts.map((a) => {
    const bar = (label, pct) => {
      if (pct === null || pct === undefined) return `<div class="hr-bar-wrap"><span class="muted">${label}: n/a</span></div>`;
      const cls = pct > 80 ? "high" : pct > 55 ? "mid" : "";
      return `
        <div class="hr-bar-wrap">
          <span>${label}: ${Math.round(pct)}%</span>
          <div class="hr-bar"><div class="hr-fill ${cls}" style="width:${Math.min(100, Math.max(2, pct))}%"></div></div>
        </div>`;
    };
    return `
      <div class="hr-row">
        <div><strong>${escapeHtml(a.name)}</strong><div class="muted">${escapeHtml(a.provider || "")}</div></div>
        ${bar("5h", a.pct_5h)}
        ${bar("7d", a.pct_7d)}
        <div style="text-align:right;color:${a.blocked ? "#f87171" : "#34d399"}">
          ${a.blocked ? "BLOCKED" : Number(a.score || 0).toFixed(2)}
        </div>
      </div>`;
  }).join("");
}

function renderInspect() {
  if (!inspectedRef) return;
  const found = findWorker(inspectedRef.roomName, inspectedRef.agentName);
  if (!found) {
    closeOverlays();
    return;
  }
  const { room, member } = found;
  el.inspRoom.textContent = (room.title || room.room).toUpperCase();
  el.inspUltra.classList.toggle("hidden", !room.ultra);
  el.inspAgent.textContent = member.agent;
  el.inspRole.textContent = [member.role, member.track && `track:${member.track}`, member.lens && `lens:${member.lens}`]
    .filter(Boolean).join(" · ");
  el.inspState.textContent = (member.state || "waiting").toUpperCase();
  el.inspState.className = `state-chip ${member.state || "waiting"}`;
  el.inspHarness.textContent = member.harness || "-";
  el.inspModel.textContent = member.model || "-";
  el.inspCost.textContent = `$${Number(member.cost_usd || 0).toFixed(2)}`;
  const totTok = (member.input_tokens || 0) + (member.output_tokens || 0);
  el.inspTokens.textContent = totTok ? totTok.toLocaleString() : "0";

  if (member.verdict && member.verdict.status) {
    el.inspVerdictRow.classList.remove("hidden");
    el.inspVerdict.textContent = `${member.verdict.status} (${(member.verdict.sha || "").slice(0, 7)})`;
  } else {
    el.inspVerdictRow.classList.add("hidden");
  }

  el.inspDoing.textContent = member.failure_reason || member.doing || `Standing by in ${room.room}`;
  el.directiveInput.placeholder = `Send directive to @${member.agent}...`;

  document.querySelectorAll(".vtab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === inspectedTab);
  });

  if (inspectedTab === "transcript") {
    const lines = member.log_tail || [];
    if (!lines.length) {
      el.inspStage.innerHTML = `<div class="muted">(No live transcript lines for ${escapeHtml(member.agent)} yet.)</div>`;
    } else {
      el.inspStage.innerHTML = lines.map((line) => {
        let cls = "";
        if (/ERROR|BLOCKED|FAIL|CHANGES_NEEDED/i.test(line)) cls = "err";
        else if (/PASS|ok|green|Resuming/i.test(line)) cls = "ok";
        else if (/Tool:|\[BOSS|\[NUDGE/i.test(line)) cls = "tool";
        return `<div class="log-line ${cls}">${escapeHtml(line)}</div>`;
      }).join("");
      el.inspStage.scrollTop = el.inspStage.scrollHeight;
    }
    el.inspCounter.textContent = `${lines.length} lines`;
  } else if (inspectedTab === "posts") {
    const posts = member.recent_posts || [];
    if (!posts.length) {
      el.inspStage.innerHTML = `<div class="muted">No room posts involving ${escapeHtml(member.agent)} yet.</div>`;
      el.inspCounter.textContent = "0 / 0";
    } else {
      inspectedPostIdx = Math.max(0, Math.min(posts.length - 1, inspectedPostIdx));
      el.inspStage.innerHTML = posts.map((p, idx) => `
        <div class="post-card" style="${idx === inspectedPostIdx ? "border-color:#38bdf8;" : ""}">
          <div class="post-head">
            <span>${escapeHtml(p.from)} → ${escapeHtml(p.to)} ${p.kind !== "msg" ? `[${escapeHtml(p.kind)}]` : ""}</span>
            <span>${p.sha ? escapeHtml(p.sha.slice(0, 7)) : ""} ${p.status ? escapeHtml(p.status) : ""}</span>
          </div>
          <div class="post-body">${escapeHtml(p.body)}</div>
        </div>
      `).join("");
      el.inspCounter.textContent = `${inspectedPostIdx + 1} / ${posts.length}`;
    }
  } else {
    el.inspStage.innerHTML = `
      <div class="post-card">
        <div class="post-head"><span>PERSISTENT SCRATCHPAD NOTES</span></div>
        <div class="post-body">${escapeHtml(member.notes || "(empty)")}</div>
      </div>
      <div class="post-card">
        <div class="post-head"><span>WORKSPACE &amp; ROOM GOAL</span></div>
        <div class="post-body">Workspace: ${escapeHtml(member.workspace || "-")}\nRoom Goal: ${escapeHtml(room.goal || "-")}\nGroups: ${escapeHtml((member.groups || []).join(", ") || "-")}</div>
      </div>
    `;
    el.inspCounter.textContent = "Notes";
  }
}

function updateHud(snap) {
  latestSnapshot = snap;
  const isDemo = snap.mode === "demo";
  el.modeBadge.textContent = isDemo ? "DEMO FLOOR" : (snap.redis_available ? "LIVE REDIS" : "REDIS OFFLINE");
  el.modeBadge.classList.toggle("demo", isDemo);
  el.connDot.className = `pulse-dot ${isDemo ? "warn" : (snap.redis_available ? "" : "err")}`;
  el.btnModeToggle.textContent = isDemo ? "Switch to Live" : "Demo Floor";

  const t = snap.totals || {};
  el.hudStats.textContent =
    `${t.rooms || 0} rooms · ${t.working || 0} working · ${t.waiting || 0} idle · ${t.blocked || 0} blocked · $${Number(t.cost_usd || 0).toFixed(2)}`;

  // Populate bay jump dropdown
  const curVal = el.bayJump.value;
  el.bayJump.innerHTML = `<option value="">Jump to bay…</option>` +
    (snap.rooms || []).map((r, i) => `<option value="${i}">${String(i + 1).padStart(2, "0")} · ${escapeHtml(r.title || r.room)}</option>`).join("") +
    `<option value="kitchen">00 · Break Room (Headroom)</option>`;
  el.bayJump.value = curVal;

  // Show helpful empty-floor prompt if live mode has 0 rooms
  const showEmpty = !isDemo && (snap.rooms || []).length === 0;
  el.emptyCard.classList.toggle("hidden", !showEmpty);
  if (showEmpty && !snap.redis_available) {
    el.emptyReason.textContent = `Cannot reach Redis (${snap.redis_error || "connection refused"}). Start Redis or jump into the interactive Demo Floor!`;
  }

  scene.syncSnapshot(snap);
  if (inspectedRef) renderInspect();
  if (!el.headroomOverlay.classList.contains("hidden")) renderHeadroomOverlay();
}

function drawMinimap() {
  if (!minimapOpen) return;
  const ctx = el.minimapCanvas.getContext("2d");
  const W = el.minimapCanvas.width;
  const H = el.minimapCanvas.height;
  ctx.fillStyle = "#0b1322";
  ctx.fillRect(0, 0, W, H);

  const m = scene.getMinimapState();
  const spanX = Math.max(10, m.bounds.maxX - m.bounds.minX);
  const spanZ = Math.max(10, m.bounds.maxZ - m.bounds.minZ);
  const scale = Math.min((W - 24) / spanX, (H - 24) / spanZ);
  const toX = (x) => W / 2 + x * scale;
  const toY = (z) => 12 + (z - m.bounds.minZ) * scale;

  // Hallway
  ctx.fillStyle = "rgba(92, 120, 228, 0.35)";
  ctx.fillRect(toX(-2.6), toY(m.bounds.minZ + 1), 5.2 * scale, (m.bounds.maxZ - m.bounds.minZ - 2) * scale);

  // Bays
  for (const b of m.bays) {
    ctx.fillStyle = b.ultra ? "rgba(234, 88, 12, 0.28)" : "rgba(56, 189, 248, 0.16)";
    ctx.strokeStyle = b.ultra ? "#fb923c" : "#38bdf8";
    ctx.lineWidth = 1.2;
    const rx = toX(b.x - b.w / 2);
    const ry = toY(b.z - b.d / 2);
    ctx.fillRect(rx, ry, b.w * scale, b.d * scale);
    ctx.strokeRect(rx, ry, b.w * scale, b.d * scale);
    ctx.fillStyle = "#e2e8f0";
    ctx.font = `700 9px "SF Mono", monospace`;
    ctx.fillText(b.title.slice(0, 12), rx + 4, ry + 11);
  }

  // Workers
  for (const w of m.workers) {
    ctx.beginPath();
    ctx.arc(toX(w.x), toY(w.z), 4, 0, Math.PI * 2);
    ctx.fillStyle =
      w.state === "working" ? "#34d399"
      : w.state === "blocked" ? "#f87171"
      : w.state === "waiting" ? "#fbbf24"
      : "#64748b";
    ctx.fill();
  }

  // Player arrow
  const px = toX(m.player.x);
  const py = toY(m.player.z);
  ctx.save();
  ctx.translate(px, py);
  ctx.rotate(-m.player.yaw);
  ctx.fillStyle = "#ffffff";
  ctx.beginPath();
  ctx.moveTo(0, -7);
  ctx.lineTo(4.5, 5);
  ctx.lineTo(-4.5, 5);
  ctx.closePath();
  ctx.fill();
  ctx.restore();
}

// UI event wiring
el.inspClose.addEventListener("click", closeOverlays);
el.headroomClose.addEventListener("click", closeOverlays);

document.querySelectorAll(".vtab").forEach((btn) => {
  btn.addEventListener("click", () => {
    inspectedTab = btn.dataset.tab;
    renderInspect();
  });
});

el.optSlapNudge.addEventListener("change", () => {
  slapNudgeEnabled = el.optSlapNudge.checked;
});

el.directiveForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!inspectedRef) return;
  const body = el.directiveInput.value.trim();
  if (!body) return;
  el.directiveInput.value = "";
  try {
    await postAction({
      action: "send",
      room: inspectedRef.roomName,
      agent: inspectedRef.agentName,
      to: `@${inspectedRef.agentName}`,
      body,
    });
    showToast(`DIRECTIVE SENT TO @${inspectedRef.agentName.toUpperCase()}`, 1400);
  } catch (err) {
    showToast(`Send failed: ${err.message}`, 2000);
  }
});

el.actNudge.addEventListener("click", async () => {
  if (!inspectedRef) return;
  try {
    await postAction({ action: "nudge", room: inspectedRef.roomName, agent: inspectedRef.agentName });
    showToast(`NUDGED @${inspectedRef.agentName.toUpperCase()}`, 1300);
  } catch (err) {
    showToast(`Nudge failed: ${err.message}`, 2000);
  }
});

el.actRestart.addEventListener("click", async () => {
  if (!inspectedRef) return;
  try {
    await postAction({ action: "restart", room: inspectedRef.roomName, agent: inspectedRef.agentName });
    showToast(`RESTARTED ${inspectedRef.agentName.toUpperCase()}`, 1500);
  } catch (err) {
    showToast(`Restart: ${err.message}`, 2400);
  }
});

el.actUltra.addEventListener("click", async () => {
  if (!inspectedRef) return;
  const found = findWorker(inspectedRef.roomName, inspectedRef.agentName);
  if (!found) return;
  try {
    await postAction({ action: "ultra", room: found.room.room, enabled: !found.room.ultra });
    showToast(found.room.ultra ? "ULTRA COOK OFF" : "★ ULTRA COOK ENGAGED!", 1400);
  } catch (err) {
    showToast(`Ultra failed: ${err.message}`, 2000);
  }
});

el.actStop.addEventListener("click", async () => {
  if (!inspectedRef) return;
  if (!stopArmed) {
    stopArmed = true;
    el.actStop.textContent = "Confirm Stop?";
    return;
  }
  stopArmed = false;
  el.actStop.textContent = "Stop Worker";
  try {
    await postAction({ action: "stop", room: inspectedRef.roomName, agent: inspectedRef.agentName });
    showToast(`STOPPED ${inspectedRef.agentName.toUpperCase()}`, 1600);
  } catch (err) {
    showToast(`Stop failed: ${err.message}`, 2000);
  }
});

async function switchMode(targetMode) {
  try {
    await postAction({ action: "set_mode", mode: targetMode });
    showToast(targetMode === "demo" ? "DEMO FLOOR LOADED" : "LIVE REDIS CONNECTED", 1300);
  } catch (err) {
    showToast(`Switch failed: ${err.message}`, 1800);
  }
}

el.btnModeToggle.addEventListener("click", () => {
  const next = latestSnapshot?.mode === "demo" ? "live" : "demo";
  switchMode(next);
});
el.btnEmptyDemo.addEventListener("click", () => switchMode("demo"));

el.bayJump.addEventListener("change", () => {
  const val = el.bayJump.value;
  if (val === "kitchen") {
    scene.teleportToKitchenette();
  } else if (val !== "") {
    scene.teleportToBay(Number(val));
  }
  el.bayJump.blur();
});

el.btnMinimap.addEventListener("click", () => {
  minimapOpen = !minimapOpen;
  el.minimapPanel.classList.toggle("hidden", !minimapOpen);
});

el.btnMute.addEventListener("click", () => {
  const muted = audio.toggleMute();
  el.btnMute.textContent = muted ? "SFX Off" : "SFX On";
});

window.addEventListener("keydown", (e) => {
  const inInput = e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA");
  if (e.code === "Escape" && (!el.inspectOverlay.classList.contains("hidden") || !el.headroomOverlay.classList.contains("hidden"))) {
    e.preventDefault();
    closeOverlays();
    return;
  }
  if (!inInput && e.code === "KeyE" && (!el.inspectOverlay.classList.contains("hidden") || !el.headroomOverlay.classList.contains("hidden"))) {
    e.preventDefault();
    closeOverlays();
    return;
  }
  if (!inInput && !el.inspectOverlay.classList.contains("hidden")) {
    const order = ["transcript", "posts", "notes"];
    if (e.code === "KeyD" || e.code === "ArrowRight") {
      if (inspectedTab === "posts") {
        inspectedPostIdx += 1;
      } else {
        inspectedTab = order[(order.indexOf(inspectedTab) + 1) % order.length];
      }
      renderInspect();
    } else if (e.code === "KeyA" || e.code === "ArrowLeft") {
      if (inspectedTab === "posts" && inspectedPostIdx > 0) {
        inspectedPostIdx -= 1;
      } else {
        inspectedTab = order[(order.indexOf(inspectedTab) + order.length - 1) % order.length];
      }
      renderInspect();
    }
    return;
  }
  if (!inInput && e.code === "Tab") {
    e.preventDefault();
    minimapOpen = !minimapOpen;
    el.minimapPanel.classList.toggle("hidden", !minimapOpen);
  } else if (!inInput && e.code === "KeyM") {
    const muted = audio.toggleMute();
    el.btnMute.textContent = muted ? "SFX Off" : "SFX On";
  }
});

// Connect SSE stream + initial snapshot fallback
async function bootstrap() {
  try {
    const res = await fetch("/api/snapshot");
    if (res.ok) updateHud(await res.json());
  } catch {
    // SSE below will retry automatically
  }

  const es = new EventSource("/api/events");
  es.addEventListener("snapshot", (ev) => {
    try {
      updateHud(JSON.parse(ev.data));
    } catch {
      // ignore malformed frame
    }
  });
  es.onerror = () => {
    el.connDot.className = "pulse-dot err";
  };
}

scene.start();
setInterval(drawMinimap, 120);
bootstrap();

// Expose clean debug hook for automated visual QA
window.__thebeesOffice = {
  scene,
  openWorkerInspect,
  closeOverlays,
  getSnapshot: () => latestSnapshot,
};
