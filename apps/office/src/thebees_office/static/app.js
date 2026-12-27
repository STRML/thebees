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
  btnAttention: document.getElementById("btn-attention"),
  bayJump: document.getElementById("bay-jump"),
  btnRundown: document.getElementById("btn-rundown"),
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
  inspFamily: document.getElementById("insp-family"),
  inspRole: document.getElementById("insp-role"),
  btnCopyLog: document.getElementById("btn-copy-log"),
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

  roomOverlay: document.getElementById("room-overlay"),
  rrRoom: document.getElementById("rr-room"),
  rrUltra: document.getElementById("rr-ultra"),
  rrClose: document.getElementById("rr-close"),
  rrRoster: document.getElementById("rr-roster"),
  rrStream: document.getElementById("rr-stream"),
  rrGoal: document.getElementById("rr-goal"),
  rrMeta: document.getElementById("rr-meta"),
  rrBroadcastForm: document.getElementById("rr-broadcast-form"),
  rrBroadcastInput: document.getElementById("rr-broadcast-input"),
  rrHireBtn: document.getElementById("rr-hire-btn"),

  voiceBar: document.getElementById("voice-bar"),
  voiceDot: document.getElementById("voice-dot"),
  voiceStatus: document.getElementById("voice-status"),
  voiceForm: document.getElementById("voice-form"),
  voiceInput: document.getElementById("voice-input"),
  voiceCancel: document.getElementById("voice-cancel"),

  hireOverlay: document.getElementById("hire-overlay"),
  hireRoomPill: document.getElementById("hire-room-pill"),
  hireClose: document.getElementById("hire-close"),
  hireForm: document.getElementById("hire-form"),
  hireAgent: document.getElementById("hire-agent"),
  hireRole: document.getElementById("hire-role"),
  hireLens: document.getElementById("hire-lens"),
  hireTrack: document.getElementById("hire-track"),
  hireWorkspace: document.getElementById("hire-workspace"),
  hireBrief: document.getElementById("hire-brief"),
  hireSubmit: document.getElementById("hire-submit"),

  kanbanOverlay: document.getElementById("kanban-overlay"),
  kbRoom: document.getElementById("kb-room"),
  kbCols: document.getElementById("kb-cols"),
  kbClose: document.getElementById("kb-close"),
};

let latestSnapshot = null;
let lastMode = null;
let inspectedRef = null; // { roomName, agentName, mode }
let inspectedDetail = null;
let inspectedTab = "rundown";
let inspectedPostIdx = 0;
let roomRundownName = null;
let roomRundownMode = null;
let roomRundownDetail = null;
let hireRoomName = null;
let hireMode = null;
let kanbanRoomName = null;
let attentionCursor = 0;
let pendingSlapAction = null; // { room, agent, mode, expiresAt }
let voiceTarget = null; // { room, agent, mode }
let speechRec = null;
let speechActive = false;
let stopArmed = false;
let restartArmed = false;
let lastBaySig = "";
let toastTimer = null;
let minimapOpen = false;
let slapNudgeEnabled = false;

const audio = new OfficeAudio();

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function showToast(text, duration = 1100) {
  el.slapToast.textContent = text;
  el.slapToast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.slapToast.classList.add("hidden"), duration);
}

async function postAction(payload) {
  const wire = payload.action === "set_mode"
    ? payload
    : { mode: payload.mode || latestSnapshot?.mode || "", ...payload };
  const res = await fetch("/api/action", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Office-Token": CSRF_TOKEN,
    },
    body: JSON.stringify(wire),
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
    el.walkBanner.classList.toggle("hidden", locked || isAnyOverlayOpen());
  },
  onTargetChange(target) {
    if (!target || isAnyOverlayOpen()) {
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
    } else if (target.type === "room") {
      openRoomRundown(target.data.room.room);
    } else if (target.type === "hire") {
      openHireModal(target.data.room.room);
    } else if (target.type === "kanban") {
      openKanbanModal(target.data.room.room);
    } else if (target.type === "headroom") {
      openHeadroomOverlay();
    } else if (target.type === "coffee") {
      const hasCup = scene.toggleCoffee();
      showToast(hasCup ? "☕ FRESH ESPRESSO POURED" : "MUG SET DOWN", 1300);
    }
  },
  async onSlapWorker(room, member) {
    pendingSlapAction = null;
    const quip = SLAP_LINES[Math.floor(Math.random() * SLAP_LINES.length)];
    if (!room.archived && member.state === "blocked") {
      showToast(`${quip} (${member.agent} BLOCKED) · Press E to Inspect / Restart`, 2400);
      return;
    }
    if (!room.archived && member.state === "waiting" && !slapNudgeEnabled) {
      pendingSlapAction = { room: room.room, agent: member.agent, mode: latestSnapshot?.mode || "", expiresAt: Date.now() + 5000 };
      showToast(`${quip} (${member.agent} IDLE) · Press G to Nudge`, 4800);
      return;
    }
    const willNudge = slapNudgeEnabled && !room.archived && member.state !== "retired";
    showToast(willNudge ? `${quip} · NUDGING @${member.agent.toUpperCase()}` : `${quip} (${member.agent})`, willNudge ? 1400 : 1100);
    if (willNudge) {
      try {
        await postAction({
          action: "nudge",
          mode: latestSnapshot?.mode || "",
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

function isAnyOverlayOpen() {
  return (
    !el.inspectOverlay.classList.contains("hidden")
    || !el.headroomOverlay.classList.contains("hidden")
    || !el.roomOverlay.classList.contains("hidden")
    || !el.hireOverlay.classList.contains("hidden")
    || !el.kanbanOverlay.classList.contains("hidden")
    || !el.voiceBar.classList.contains("hidden")
  );
}

function findWorker(roomName, agentName) {
  if (!latestSnapshot) return null;
  const room = (latestSnapshot.rooms || []).find((r) => r.room === roomName);
  if (!room) return null;
  const member = (room.members || []).find((m) => m.agent === agentName);
  if (!member) return null;
  return { room, member };
}

async function fetchWorkerDetail(roomName, agentName) {
  try {
    const url = `/api/worker?room=${encodeURIComponent(roomName)}&agent=${encodeURIComponent(agentName)}`;
    const res = await fetch(url);
    if (!res.ok) return;
    const data = await res.json();
    if (data.ok && inspectedRef && inspectedRef.roomName === roomName && inspectedRef.agentName === agentName) {
      inspectedDetail = data;
      renderInspect();
    }
  } catch {
    // keep snapshot fallback
  }
}

function openWorkerInspect(roomName, agentName, prefillDirective = "") {
  el.roomOverlay.classList.add("hidden");
  el.kanbanOverlay.classList.add("hidden");
  roomRundownName = null;
  roomRundownMode = null;
  kanbanRoomName = null;
  inspectedRef = { roomName, agentName, mode: latestSnapshot?.mode || "" };
  inspectedDetail = null;
  inspectedTab = "rundown";
  inspectedPostIdx = 0;
  stopArmed = false;
  restartArmed = false;
  el.actStop.textContent = "Stop Worker";
  el.actRestart.textContent = "Restart";
  scene.setInspecting(true);
  audio.playInspect(true);
  el.interactPrompt.classList.add("hidden");
  el.inspectOverlay.classList.remove("hidden");
  if (prefillDirective) {
    el.directiveInput.value = prefillDirective;
    setTimeout(() => el.directiveInput.focus(), 40);
  }
  renderInspect();
  fetchWorkerDetail(roomName, agentName);
}

function jumpToNextAttention() {
  const queue = latestSnapshot?.attention_queue || [];
  if (!queue.length) {
    showToast("ALL CLEAR · NO URGENT ALERTS", 1200);
    return;
  }
  const item = queue[attentionCursor % queue.length];
  attentionCursor = (attentionCursor + 1) % queue.length;
  closeOverlays();
  scene.glideToWorker(item.room, item.agent);
  showToast(`! ${item.label}: ${item.agent} (${item.room_title})`, 2200);
}

function openHireModal(roomName) {
  const target = roomName || nearestRoomName();
  if (!target) {
    showToast("NO ACTIVE ROOM TO HIRE INTO", 1200);
    return;
  }
  closeOverlays();
  hireRoomName = target;
  hireMode = latestSnapshot?.mode || "";
  el.hireRoomPill.textContent = `OPEN SEAT · ${target.toUpperCase()}`;
  el.hireAgent.value = "";
  el.hireTrack.value = "";
  el.hireWorkspace.value = "";
  el.hireBrief.value = "";
  el.hireLens.value = "";
  el.hireRole.value = "worker";
  scene.setInspecting(true);
  audio.playInspect(true);
  el.interactPrompt.classList.add("hidden");
  el.hireOverlay.classList.remove("hidden");
  setTimeout(() => el.hireAgent.focus(), 40);
}

function openKanbanModal(roomName) {
  const target = roomName || nearestRoomName();
  if (!target) return;
  closeOverlays();
  kanbanRoomName = target;
  scene.setInspecting(true);
  audio.playInspect(true);
  el.interactPrompt.classList.add("hidden");
  el.kanbanOverlay.classList.remove("hidden");
  renderKanbanModal();
}

function renderKanbanModal() {
  const rm = (latestSnapshot?.rooms || []).find((r) => r.room === kanbanRoomName);
  if (!rm) return;
  el.kbRoom.textContent = `${(rm.title || rm.room).toUpperCase()} · KANBAN`;
  const members = rm.members || [];
  const writers = members.filter((m) => m.role !== "coordinator" && m.role !== "verifier" && m.role !== "verifier-lite");
  const primaryWriter = writers[0]?.agent || members[0]?.agent || "";

  const cols = [
    { title: "WORKING", color: "#34d399", items: members.filter((m) => m.state === "working"), isVerdict: false },
    { title: "WAITING / Q", color: "#fbbf24", items: members.filter((m) => m.state === "waiting"), isVerdict: false },
    { title: "BLOCKED", color: "#f87171", items: members.filter((m) => m.state === "blocked"), isVerdict: false },
    { title: "VERDICTS", color: "#60a5fa", items: members.filter((m) => m.verdict && m.verdict.status), isVerdict: true },
  ];

  el.kbCols.innerHTML = cols.map((col) => `
    <div class="kb-col">
      <div class="kb-col-head" style="color:${col.color}">
        <span>${col.title}</span>
        <span>${col.items.length}</span>
      </div>
      ${col.items.length ? col.items.map((m) => {
        const isAlert = m.state === "blocked" || m.verdict?.status === "CHANGES_NEEDED";
        const fam = m.appearance?.model_family || "other";
        const famLabel = m.appearance?.model_label || "AGENT";
        const sub = col.isVerdict
          ? `${m.verdict.status} ${(m.verdict.sha || "").slice(0, 7)} · ${(m.verdict.body || "").slice(0, 80)}`
          : (m.attention?.reason || m.doing || m.role);
        return `
          <div class="kb-card ${isAlert ? "alert" : ""}" data-agent="${escapeHtml(m.agent)}" data-verdict="${col.isVerdict && m.verdict?.status === "CHANGES_NEEDED" ? "1" : "0"}">
            <div class="kb-card-title">
              <span>${escapeHtml(m.agent)}</span>
              <span class="family-pill ${escapeHtml(fam)}">${escapeHtml(famLabel)}</span>
            </div>
            <div class="kb-card-sub">${escapeHtml(sub)}</div>
          </div>`;
      }).join("") : '<div class="muted" style="font-size:12px;">None</div>'}
    </div>
  `).join("");

  el.kbCols.querySelectorAll(".kb-card").forEach((card) => {
    card.addEventListener("click", () => {
      const ag = card.dataset.agent;
      const isChanges = card.dataset.verdict === "1";
      const member = members.find((x) => x.agent === ag);
      if (isChanges && primaryWriter && primaryWriter !== ag) {
        const prefill = `Address CHANGES_NEEDED from @${ag}: ${(member?.verdict?.body || "").slice(0, 180)}`;
        scene.glideToWorker(rm.room, primaryWriter);
        openWorkerInspect(rm.room, primaryWriter, prefill);
      } else {
        scene.glideToWorker(rm.room, ag);
        openWorkerInspect(rm.room, ag);
      }
    });
  });
}

function startPushToTalk() {
  if (speechActive) return;
  let target = null;
  if (inspectedRef) {
    target = { room: inspectedRef.roomName, agent: inspectedRef.agentName };
  } else if (scene.activeTarget?.type === "worker") {
    target = { room: scene.activeTarget.data.room.room, agent: scene.activeTarget.data.member.agent };
  } else {
    // Pick nearest desk within 4m
    let best = null;
    let bestDist = 4.2;
    for (const d of scene.desks.values()) {
      const dist = Math.hypot(d.worldPos.x - scene.playerPos.x, d.worldPos.z - scene.playerPos.z);
      if (dist < bestDist) { bestDist = dist; best = d; }
    }
    if (best) target = { room: best.room.room, agent: best.member.agent };
  }
  if (!target) {
    showToast("WALK NEAR A WORKER TO TALK (HOLD V)", 1300);
    return;
  }

  voiceTarget = { ...target, mode: latestSnapshot?.mode || "" };
  scene.setInspecting(true);
  el.voiceBar.classList.remove("hidden");
  el.voiceInput.value = "";
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    el.voiceDot.classList.add("idle");
    el.voiceStatus.textContent = `Quick directive to @${target.agent} (Speech API unavailable — type & Enter):`;
    el.voiceInput.focus();
    return;
  }
  speechActive = true;
  el.voiceDot.classList.remove("idle");
  el.voiceStatus.textContent = `🎙 Listening to @${target.agent}... (release V to review & send)`;
  speechRec = new SR();
  speechRec.lang = "en-US";
  speechRec.interimResults = true;
  speechRec.continuous = true;
  speechRec.onresult = (ev) => {
    let text = "";
    for (let i = 0; i < ev.results.length; i++) {
      text += ev.results[i][0].transcript;
    }
    el.voiceInput.value = text.trim();
  };
  speechRec.onerror = () => {
    el.voiceDot.classList.add("idle");
    el.voiceStatus.textContent = `Mic fallback for @${target.agent} — edit & press Enter:`;
    speechActive = false;
  };
  try {
    speechRec.start();
  } catch {
    speechActive = false;
    el.voiceDot.classList.add("idle");
    el.voiceInput.focus();
  }
}

function stopPushToTalk() {
  if (!speechActive) return;
  speechActive = false;
  try { speechRec?.stop(); } catch {}
  speechRec = null;
  el.voiceDot.classList.add("idle");
  if (voiceTarget) {
    el.voiceStatus.textContent = `Review directive for @${voiceTarget.agent} — press Enter to send or Esc to cancel:`;
    el.voiceInput.focus();
  }
}

function nearestRoomName() {
  if (!latestSnapshot || !(latestSnapshot.rooms || []).length) return null;
  let best = latestSnapshot.rooms[0].room;
  let bestDist = Infinity;
  for (const [rName, bay] of scene.bays.entries()) {
    const d = Math.hypot(scene.playerPos.x - bay.midX, scene.playerPos.z - bay.centerZ);
    if (d < bestDist) {
      bestDist = d;
      best = rName;
    }
  }
  return best;
}

async function fetchRoomDetail(roomName) {
  try {
    const res = await fetch(`/api/room?room=${encodeURIComponent(roomName)}`);
    if (!res.ok) return;
    const data = await res.json();
    if (data.ok && roomRundownName === roomName) {
      roomRundownDetail = data.room;
      renderRoomRundown();
    }
  } catch {
    // keep snapshot fallback
  }
}

function openRoomRundown(roomName) {
  const target = roomName || nearestRoomName();
  if (!target) {
    showToast("NO ACTIVE ROOMS ON FLOOR", 1200);
    return;
  }
  el.inspectOverlay.classList.add("hidden");
  inspectedRef = null;
  roomRundownName = target;
  roomRundownMode = latestSnapshot?.mode || "";
  roomRundownDetail = (latestSnapshot?.rooms || []).find((r) => r.room === target) || null;
  scene.setInspecting(true);
  audio.playInspect(true);
  el.interactPrompt.classList.add("hidden");
  el.roomOverlay.classList.remove("hidden");
  renderRoomRundown();
  fetchRoomDetail(target);
}

function renderRoomRundown() {
  const rm = roomRundownDetail || (latestSnapshot?.rooms || []).find((r) => r.room === roomRundownName);
  if (!rm) return;
  el.rrRoom.textContent = `${(rm.title || rm.room).toUpperCase()} (${rm.room})`;
  el.rrUltra.classList.toggle("hidden", !rm.ultra);
  el.rrGoal.textContent = rm.goal || `Room: ${rm.room}`;
  el.rrMeta.textContent = `${rm.counts?.total || 0} workers · ${rm.counts?.working || 0} working · ${rm.counts?.blocked || 0} blocked · $${Number(rm.cost_usd || 0).toFixed(2)}`;

  el.rrRoster.innerHTML = (rm.members || []).map((m) => {
    const fam = m.appearance?.model_family || "other";
    const famLabel = m.appearance?.model_label || "AGENT";
    const verdictTxt = m.verdict?.status ? ` · ${m.verdict.status}` : "";
    return `
      <div class="rr-worker-row" data-agent="${escapeHtml(m.agent)}">
        <div class="rr-worker-top">
          <span>${escapeHtml(m.agent)}</span>
          <span class="state-chip ${escapeHtml(m.state || "waiting")}">${escapeHtml((m.state || "waiting").toUpperCase())}</span>
        </div>
        <div class="rr-worker-sub">
          <span class="family-pill ${escapeHtml(fam)}">${escapeHtml(famLabel)}</span>
          ${escapeHtml(m.model || m.harness || m.role)} · $${Number(m.cost_usd || 0).toFixed(2)}${escapeHtml(verdictTxt)}
        </div>
        <div class="rr-worker-sub">${escapeHtml((m.failure_reason || m.doing || "").slice(0, 110))}</div>
      </div>
    `;
  }).join("");

  el.rrRoster.querySelectorAll(".rr-worker-row").forEach((row) => {
    row.addEventListener("click", () => {
      openWorkerInspect(rm.room, row.dataset.agent);
    });
  });

  const posts = (rm.posts || []).slice().reverse();
  if (!posts.length) {
    el.rrStream.innerHTML = `<div class="muted">No messages posted in ${escapeHtml(rm.room)} yet.</div>`;
  } else {
    el.rrStream.innerHTML = posts.map((p) => `
      <div class="post-card">
        <div class="post-head">
          <span>${escapeHtml(p.from)} → ${escapeHtml(p.to)} ${p.kind !== "msg" ? `[${escapeHtml(p.kind)}]` : ""}</span>
          <span>${p.sha ? escapeHtml(p.sha.slice(0, 7)) : ""} ${p.status ? escapeHtml(p.status) : ""}</span>
        </div>
        <div class="post-body">${escapeHtml(p.body)}</div>
      </div>
    `).join("");
  }
}

function closeOverlays() {
  const wasOpen = isAnyOverlayOpen();
  el.inspectOverlay.classList.add("hidden");
  el.headroomOverlay.classList.add("hidden");
  el.roomOverlay.classList.add("hidden");
  el.hireOverlay.classList.add("hidden");
  el.kanbanOverlay.classList.add("hidden");
  el.voiceBar.classList.add("hidden");
  if (speechActive) stopPushToTalk();
  inspectedRef = null;
  inspectedDetail = null;
  roomRundownName = null;
  roomRundownMode = null;
  roomRundownDetail = null;
  hireRoomName = null;
  hireMode = null;
  kanbanRoomName = null;
  voiceTarget = null;
  stopArmed = false;
  restartArmed = false;
  scene.setInspecting(false);
  el.walkBanner.classList.toggle("hidden", scene.pointerLocked);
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
        <div style="text-align:right;color:${a.blocked ? "#f87171" : a.score === null || a.score === undefined ? "#94a3b8" : "#34d399"}">
          ${a.blocked ? "BLOCKED" : a.score === null || a.score === undefined ? "n/a" : Number(a.score).toFixed(2)}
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
  const { room, member: snapMember } = found;
  const member = inspectedDetail?.member || snapMember;
  const fullLines = inspectedDetail?.log_full || member.log_tail || [];
  const fullPosts = inspectedDetail?.posts || member.recent_posts || [];
  const fam = member.appearance?.model_family || "other";
  const famLabel = member.appearance?.model_label || "AGENT";

  el.inspRoom.textContent = (room.title || room.room).toUpperCase();
  el.inspUltra.classList.toggle("hidden", !room.ultra);
  el.inspAgent.textContent = member.agent;
  el.inspFamily.textContent = famLabel;
  el.inspFamily.className = `family-pill ${fam}`;
  el.inspRole.textContent = [member.role, member.track && `track:${member.track}`, member.lens && `lens:${member.lens}`]
    .filter(Boolean).join(" · ");
  el.inspState.textContent = (member.state || "waiting").toUpperCase();
  el.inspState.className = `state-chip ${member.state || "waiting"}`;
  el.inspHarness.textContent = member.harness || "-";
  el.inspModel.textContent = member.model || "-";
  el.inspCost.textContent = `$${Number(member.cost_usd || 0).toFixed(2)}`;
  const totTok = (member.input_tokens || 0) + (member.output_tokens || 0);
  el.inspTokens.textContent = totTok ? `${(member.input_tokens || 0).toLocaleString()} in / ${(member.output_tokens || 0).toLocaleString()} out` : "0";

  if (member.verdict && member.verdict.status) {
    el.inspVerdictRow.classList.remove("hidden");
    el.inspVerdict.textContent = `${member.verdict.status} (${(member.verdict.sha || "").slice(0, 7)})`;
  } else {
    el.inspVerdictRow.classList.add("hidden");
  }

  el.inspDoing.textContent = member.failure_reason || member.doing || `Standing by in ${room.room}`;
  el.directiveInput.placeholder = `Send directive to @${member.agent}...`;

  document.querySelectorAll(".vtab[data-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === inspectedTab);
  });

  const renderLogHtml = (lines) => lines.map((line) => {
    let cls = "";
    if (/ERROR|BLOCKED|FAIL|CHANGES_NEEDED|\bP0\b|\bP1\b/i.test(line)) cls = "err";
    else if (/PASS|ok\b|green|Resuming/i.test(line)) cls = "ok";
    else if (/Tool:|\[BOSS|\[NUDGE|bash|Edit|Read/i.test(line)) cls = "tool";
    return `<div class="log-line ${cls}">${escapeHtml(line)}</div>`;
  }).join("");

  if (inspectedTab === "rundown") {
    const sections = [];
    if (member.verdict && member.verdict.status) {
      sections.push(`
        <div class="rundown-section">
          <h4>Latest Verdict · ${escapeHtml(member.verdict.status)} ${escapeHtml((member.verdict.sha || "").slice(0, 12))}</h4>
          <div class="rundown-text">${escapeHtml(member.verdict.body || "(no body)")}</div>
        </div>
      `);
    }
    if (member.failure_reason) {
      sections.push(`
        <div class="rundown-section" style="border-color:#ef4444;">
          <h4>Failure / Block Reason</h4>
          <div class="rundown-text">${escapeHtml(member.failure_reason)}</div>
        </div>
      `);
    }
    sections.push(`
      <div class="rundown-section">
        <h4>Current Assignment &amp; Room Goal</h4>
        <div class="rundown-text">${escapeHtml(member.doing || "(idle)")}\nGoal: ${escapeHtml(room.goal || "-")}\nWorkspace: ${escapeHtml(member.workspace || "-")}</div>
      </div>
    `);
    if (fullPosts.length) {
      const latestPost = fullPosts[0];
      sections.push(`
        <div class="rundown-section">
          <h4>Latest Post (${escapeHtml(latestPost.from)} → ${escapeHtml(latestPost.to)})</h4>
          <div class="rundown-text">${escapeHtml(latestPost.body)}</div>
        </div>
      `);
    }
    sections.push(`
      <div class="rundown-section">
        <h4>Recent Log Tail (${fullLines.length} lines loaded)</h4>
        <div>${fullLines.length ? renderLogHtml(fullLines.slice(-30)) : '<div class="muted">(no log lines yet)</div>'}</div>
      </div>
    `);
    el.inspStage.innerHTML = sections.join("");
    el.inspCounter.textContent = `${fullLines.length} log · ${fullPosts.length} posts`;
  } else if (inspectedTab === "transcript") {
    if (!fullLines.length) {
      el.inspStage.innerHTML = `<div class="muted">(No live transcript lines for ${escapeHtml(member.agent)} yet.)</div>`;
    } else {
      const wasAtBottom = (el.inspStage.scrollHeight - el.inspStage.scrollTop - el.inspStage.clientHeight) < 40;
      const prevTop = el.inspStage.scrollTop;
      el.inspStage.innerHTML = renderLogHtml(fullLines);
      el.inspStage.scrollTop = wasAtBottom ? el.inspStage.scrollHeight : prevTop;
    }
    el.inspCounter.textContent = `${fullLines.length} lines`;
  } else if (inspectedTab === "posts") {
    if (!fullPosts.length) {
      el.inspStage.innerHTML = `<div class="muted">No room posts involving ${escapeHtml(member.agent)} yet.</div>`;
      el.inspCounter.textContent = "0 / 0";
    } else {
      inspectedPostIdx = Math.max(0, Math.min(fullPosts.length - 1, inspectedPostIdx));
      el.inspStage.innerHTML = fullPosts.map((p, idx) => `
        <div class="post-card" style="${idx === inspectedPostIdx ? "border-color:#38bdf8;" : ""}">
          <div class="post-head">
            <span>${escapeHtml(p.from)} → ${escapeHtml(p.to)} ${p.kind !== "msg" ? `[${escapeHtml(p.kind)}]` : ""}</span>
            <span>${p.sha ? escapeHtml(p.sha.slice(0, 7)) : ""} ${p.status ? escapeHtml(p.status) : ""}</span>
          </div>
          <div class="post-body">${escapeHtml(p.body)}</div>
        </div>
      `).join("");
      el.inspCounter.textContent = `${inspectedPostIdx + 1} / ${fullPosts.length}`;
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
  if (lastMode !== null && snap.mode !== lastMode) {
    pendingSlapAction = null;
    if (isAnyOverlayOpen()) closeOverlays();
  }
  lastMode = snap.mode;
  latestSnapshot = snap;
  const isDemo = snap.mode === "demo";
  el.modeBadge.textContent = isDemo ? "DEMO FLOOR" : (snap.redis_available ? "LIVE REDIS" : "REDIS OFFLINE");
  el.modeBadge.classList.toggle("demo", isDemo);
  el.connDot.className = `pulse-dot ${isDemo ? "warn" : (snap.redis_available ? "" : "err")}`;
  el.btnModeToggle.textContent = isDemo ? "Switch to Live" : "Demo Floor";

  const t = snap.totals || {};
  el.hudStats.textContent =
    `${t.rooms || 0} rooms · ${t.working || 0} working · ${t.waiting || 0} idle · ${t.blocked || 0} blocked · $${Number(t.cost_usd || 0).toFixed(2)}`;

  const attQueue = snap.attention_queue || [];
  el.btnAttention.classList.toggle("hidden", attQueue.length === 0);
  if (attQueue.length > 0) {
    el.btnAttention.textContent = `! ${attQueue.length} Blocked [N]`;
  }

  scene.syncSnapshot(snap);

  const baySig = scene.bayTeleports.map((tp) => `${tp.room}:${tp.label}`).join("|");
  if (baySig !== lastBaySig) {
    lastBaySig = baySig;
    const curVal = el.bayJump.value;
    el.bayJump.innerHTML = `<option value="">Jump to bay…</option>` +
      scene.bayTeleports.map((tp) => `<option value="${escapeHtml(tp.room)}">${escapeHtml(tp.label)}</option>`).join("") +
      `<option value="kitchen">00 · Break Room (Headroom)</option>`;
    el.bayJump.value = curVal;
  }

  const showEmpty = !isDemo && (snap.rooms || []).length === 0;
  el.emptyCard.classList.toggle("hidden", !showEmpty);
  if (showEmpty) {
    el.emptyReason.textContent = snap.redis_available
      ? "No live thebees rooms are running in Redis right now. Spin up a swarm or load the interactive 3-room Demo Floor to walk around."
      : `Cannot reach Redis (${snap.redis_error || "connection refused"}). Start Redis or jump into the interactive Demo Floor!`;
  }

  if (inspectedRef) {
    renderInspect();
    if (inspectedRef) {
      fetchWorkerDetail(inspectedRef.roomName, inspectedRef.agentName);
    }
  }
  if (roomRundownName) {
    fetchRoomDetail(roomRundownName);
  }
  if (kanbanRoomName) {
    renderKanbanModal();
  }
  if (!el.headroomOverlay.classList.contains("hidden")) renderHeadroomOverlay();
}

let minimapCtx = null;

function drawMinimap() {
  if (!minimapOpen) return;
  if (!minimapCtx) minimapCtx = el.minimapCanvas.getContext("2d");
  const ctx = minimapCtx;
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
el.rrClose.addEventListener("click", closeOverlays);
el.hireClose.addEventListener("click", closeOverlays);
el.kbClose.addEventListener("click", closeOverlays);
el.voiceCancel.addEventListener("click", closeOverlays);
el.btnRundown.addEventListener("click", () => openRoomRundown(null));
el.btnAttention.addEventListener("click", jumpToNextAttention);
el.rrHireBtn.addEventListener("click", () => openHireModal(roomRundownName));

el.voiceForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!voiceTarget) return;
  const body = el.voiceInput.value.trim();
  if (!body) return;
  const target = voiceTarget;
  closeOverlays();
  try {
    await postAction({ action: "send", mode: target.mode, room: target.room, agent: target.agent, to: `@${target.agent}`, body });
    showToast(`🎙 SENT TO @${target.agent.toUpperCase()}`, 1500);
  } catch (err) {
    showToast(`Send failed: ${err.message}`, 2000);
  }
});

el.hireForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!hireRoomName) return;
  el.hireSubmit.disabled = true;
  el.hireSubmit.textContent = "Spawning...";
  try {
    const res = await postAction({
      action: "spawn",
      mode: hireMode,
      room: hireRoomName,
      agent: el.hireAgent.value.trim(),
      role: el.hireRole.value,
      lens: el.hireLens.value,
      track: el.hireTrack.value.trim(),
      workspace: el.hireWorkspace.value.trim(),
      brief: el.hireBrief.value.trim(),
    });
    const spawned = res.spawned || el.hireAgent.value.trim();
    const room = hireRoomName;
    closeOverlays();
    showToast(`HIRED ${spawned.toUpperCase()} IN ${room.toUpperCase()}!`, 1800);
  } catch (err) {
    showToast(`Spawn failed: ${err.message}`, 2600);
  } finally {
    el.hireSubmit.disabled = false;
    el.hireSubmit.textContent = "Spawn at Desk";
  }
});

el.btnCopyLog.addEventListener("click", async () => {
  const text = el.inspStage.innerText || "";
  try {
    await navigator.clipboard.writeText(text);
    showToast("COPIED RUNDOWN", 1000);
  } catch {
    showToast("COPY UNAVAILABLE", 1000);
  }
});

el.rrBroadcastForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!roomRundownName) return;
  const body = el.rrBroadcastInput.value.trim();
  if (!body) return;
  el.rrBroadcastInput.value = "";
  try {
    await postAction({ action: "send", mode: roomRundownMode, room: roomRundownName, to: "all", body });
    showToast(`BROADCAST SENT TO ${roomRundownName.toUpperCase()}`, 1400);
    fetchRoomDetail(roomRundownName);
  } catch (err) {
    showToast(`Broadcast failed: ${err.message}`, 2000);
  }
});

document.querySelectorAll(".vtab[data-tab]").forEach((btn) => {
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
      mode: inspectedRef.mode,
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
    await postAction({ action: "nudge", mode: inspectedRef.mode, room: inspectedRef.roomName, agent: inspectedRef.agentName });
    showToast(`NUDGED @${inspectedRef.agentName.toUpperCase()}`, 1300);
  } catch (err) {
    showToast(`Nudge failed: ${err.message}`, 2000);
  }
});

el.actRestart.addEventListener("click", async () => {
  if (!inspectedRef) return;
  if (!restartArmed) {
    restartArmed = true;
    el.actRestart.textContent = "Confirm Restart?";
    return;
  }
  restartArmed = false;
  el.actRestart.textContent = "Restart";
  try {
    await postAction({ action: "restart", mode: inspectedRef.mode, room: inspectedRef.roomName, agent: inspectedRef.agentName });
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
    const res = await postAction({ action: "ultra", mode: inspectedRef.mode, room: found.room.room, enabled: !found.room.ultra });
    showToast(res.ultra ? "★ ULTRA COOK ENGAGED!" : "ULTRA COOK OFF", 1400);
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
  restartArmed = false;
  el.actStop.textContent = "Stop Worker";
  el.actRestart.textContent = "Restart";
  try {
    await postAction({ action: "stop", mode: inspectedRef.mode, room: inspectedRef.roomName, agent: inspectedRef.agentName });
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
    scene.teleportToRoom(val);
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
  if (e.code === "Escape" && isAnyOverlayOpen()) {
    e.preventDefault();
    closeOverlays();
    return;
  }
  if (!inInput && e.code === "KeyR") {
    e.preventDefault();
    if (!el.roomOverlay.classList.contains("hidden")) {
      closeOverlays();
    } else if (!isAnyOverlayOpen()) {
      openRoomRundown(null);
    }
    return;
  }
  if (!inInput && e.code === "KeyN" && !isAnyOverlayOpen()) {
    e.preventDefault();
    jumpToNextAttention();
    return;
  }
  if (!inInput && e.code === "KeyV" && !e.repeat && el.voiceBar.classList.contains("hidden")) {
    e.preventDefault();
    startPushToTalk();
    return;
  }
  if (!inInput && e.code === "KeyG" && !isAnyOverlayOpen() && pendingSlapAction && Date.now() < pendingSlapAction.expiresAt) {
    e.preventDefault();
    const act = pendingSlapAction;
    pendingSlapAction = null;
    postAction({ action: "nudge", mode: act.mode, room: act.room, agent: act.agent })
      .then(() => showToast(`NUDGED ${act.agent.toUpperCase()}`, 1500))
      .catch((err) => showToast(`Nudge failed: ${err.message}`, 2200));
    return;
  }
  if (!inInput && e.code === "KeyE") {
    e.preventDefault();
    if (isAnyOverlayOpen()) {
      closeOverlays();
    } else if (scene.activeTarget) {
      audio.unlock();
      scene.callbacks.onInteract?.(scene.activeTarget);
    }
    return;
  }
  if (!inInput && !el.inspectOverlay.classList.contains("hidden")) {
    const order = ["rundown", "transcript", "posts", "notes"];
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

window.addEventListener("keyup", (e) => {
  if (e.code === "KeyV" && speechActive) {
    stopPushToTalk();
  }
});

// Coalesce burst SSE snapshots to at most once per animation frame
let _pendingSnap = null;
let _snapRafScheduled = false;
function scheduleHudUpdate(snap) {
  _pendingSnap = snap;
  if (_snapRafScheduled) return;
  _snapRafScheduled = true;
  requestAnimationFrame(() => {
    _snapRafScheduled = false;
    const next = _pendingSnap;
    _pendingSnap = null;
    if (next) {
      try {
        updateHud(next);
      } catch {
        // ignore malformed snapshot
      }
    }
  });
}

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
      scheduleHudUpdate(JSON.parse(ev.data));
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
