"""Live Redis and demo state snapshots + safe management actions for thebees Office."""

from __future__ import annotations

import copy
import math
import os
import subprocess
import sys
import threading
import time
import zlib
from typing import Any

from thebees import board, config as thebees_config, hive, personality, store

MAX_LIVE_ROOMS = 12
MAX_ARCHIVED_ROOMS = 4
MAX_POSTS_PER_ROOM = 30
MAX_RUNDOWN_POSTS = 80
MAX_LOG_LINES = 40
MAX_RUNDOWN_LOG_LINES = 400
MAX_BODY_CHARS = 4000
ALLOWED_SPAWN_ROLES = frozenset({"worker", "deep", "simple", "verifier", "verifier-lite"})
ALLOWED_SPAWN_LENSES = frozenset({
    "executor", "state", "grounder", "cartographer", "pentester",
    "simplifier", "architect", "operator", "skeptic", "deslop", "chaos",
})

SKIN_TONES = ("#f1c7a6", "#e0ac84", "#c68b61", "#9b6441", "#70422b", "#f6d6be")
HAIR_TONES = ("#1a1817", "#3b281c", "#6c4a2e", "#9e7744", "#2a2b30", "#7b2e26", "#c9b38c")
SHIRT_TONES = ("#e8eef7", "#c7dcf2", "#d8e9dc", "#f0e3d1", "#dce0f5", "#e7d8e8", "#c8e4e6", "#f4f6fa")
TIE_TONES = ("#1e3a5f", "#7c2d36", "#1d5b4c", "#4b3869", "#8c5319", "#2c4c7e", "#364152")
HAIR_STYLES = ("short", "parted", "curly", "bob", "buzz", "bun")

MODEL_FAMILY_PALETTES = {
    "claude": {"label": "CLAUDE", "shirt": "#d97757", "tie": "#fef3c7", "accent": "#f59e0b"},
    "codex": {"label": "CODEX", "shirt": "#e8f8f2", "tie": "#0f766e", "accent": "#10b981"},
    "gemini": {"label": "GEMINI", "shirt": "#3b5bdb", "tie": "#93c5fd", "accent": "#60a5fa"},
    "deepseek": {"label": "DEEPSEEK", "shirt": "#0284c7", "tie": "#0f172a", "accent": "#38bdf8"},
    "other": {"label": "AGENT", "shirt": "#e8eef7", "tie": "#1e3a5f", "accent": "#94a3b8"},
}


def model_family_for(model: str, harness: str) -> str:
    """Classify a seat's model/harness into a distinct visual uniform family."""
    blob = f"{model} {harness}".lower()
    if any(k in blob for k in ("claude", "opus", "sonnet", "haiku", "anthropic")):
        return "claude"
    if any(k in blob for k in ("gpt", "codex", "openai", "o1-", "o3-", "o4-")):
        return "codex"
    if any(k in blob for k in ("gemini", "agy", "helium", "neon", "hydrogen", "google")):
        return "gemini"
    if any(k in blob for k in ("deepseek", "omp", "studio", "qwen", "llama", "mlx", "local")):
        return "deepseek"
    return "other"


def _valid_path_id(raw: str) -> str | None:
    """Validate a room/agent identifier and reject traversal or CLI-flag tokens."""
    val = str(raw or "").strip()
    if not val or val in (".", "..") or val.startswith("-"):
        return None
    try:
        ident = store.ident(val)
    except Exception:  # noqa: BLE001
        return None
    if ident in (".", "..") or ident.startswith("-") or "/" in ident or "\\" in ident:
        return None
    return ident


def _is_live_room(r, room: str) -> bool:
    if r.exists(store.k_stream(room), store.k_meta(room)):
        return True
    for _ in r.scan_iter(match=store.k_member(room, "*"), count=store.SCAN_COUNT):
        return True
    for _ in r.scan_iter(match=store.k_presence(room, "*"), count=store.SCAN_COUNT):
        return True
    return False


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(val: Any) -> float:
    try:
        num = float(val or 0.0)
        return num if math.isfinite(num) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _appearance_for(
    room: str,
    agent: str,
    *,
    coordinator: bool = False,
    ultra: bool = False,
    model: str = "",
    harness: str = "",
) -> dict[str, Any]:
    who = personality.person(room, agent)
    pick = lambda n: personality.draw(who.seed, n)
    family = model_family_for(model, harness)
    pal = MODEL_FAMILY_PALETTES[family]
    accessory = "crown" if coordinator else personality.ACCESSORIES[who.dress]
    if ultra and not coordinator:
        accessory = "chef"
    return {
        "seed": who.seed,
        "model_family": family,
        "model_label": pal["label"],
        "skin": SKIN_TONES[pick(21) % len(SKIN_TONES)],
        "hair": HAIR_TONES[pick(22) % len(HAIR_TONES)],
        "hair_style": HAIR_STYLES[pick(23) % len(HAIR_STYLES)],
        "shirt": pal["shirt"] if family != "other" else SHIRT_TONES[pick(24) % len(SHIRT_TONES)],
        "tie": pal["tie"] if family != "other" else TIE_TONES[pick(25) % len(TIE_TONES)],
        "accent": pal["accent"] if family != "other" else personality.ACCENTS[who.accent],
        "accessory": accessory,
        "temper": who.temper,
        "blink": who.blink,
        "phase": who.phase,
    }


def _read_member_log(room: str, agent: str, *, max_lines: int = MAX_LOG_LINES, max_chars: int = 360) -> list[str]:
    valid_room = _valid_path_id(room)
    valid_agent = _valid_path_id(agent)
    if not valid_room or not valid_agent:
        return []
    try:
        path = store.room_file(valid_room, f"{valid_agent}.log")
        lines = board.read_log_tail(path)
        return [board.clean(line)[:max_chars] for line in lines[-max_lines:]]
    except OSError:
        return []


def _read_member_notes(r, room: str, agent: str) -> str:
    try:
        body = r.hget(store.k_notes(room, agent), "body")
        return board.clean(body or "")[:2000]
    except Exception:  # noqa: BLE001
        return ""


def _parse_posts(
    entries: list[tuple[str, dict[str, str]]],
    *,
    limit: int = MAX_POSTS_PER_ROOM,
    body_limit: int = 2000,
) -> list[dict[str, Any]]:
    posts: list[dict[str, Any]] = []
    for entry_id, fields in entries[-limit:]:
        body = fields.get("body", "")
        if body == store.SHUTDOWN:
            body = "[SHUTDOWN]"
        ts_ms = store.ms_of(entry_id) or 0
        posts.append({
            "id": entry_id,
            "from": fields.get("from", ""),
            "to": fields.get("to", "all"),
            "cc": fields.get("cc", ""),
            "kind": fields.get("kind", "msg"),
            "topic": fields.get("topic", ""),
            "sha": fields.get("sha", ""),
            "status": fields.get("status", ""),
            "body": body if body_limit <= 0 else body[:body_limit],
            "ts_ms": ts_ms,
        })
    return posts


def _member_posts(posts: list[dict[str, Any]], agent: str) -> list[dict[str, Any]]:
    out = []
    for post in reversed(posts):
        to_tokens = {tok.strip().lstrip("@") for tok in post.get("to", "").split(",") if tok.strip()}
        if post.get("from") == agent or agent in to_tokens or "all" in to_tokens:
            out.append(post)
        if len(out) >= 12:
            break
    return out


def _member_attention(member: dict[str, Any], room_posts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Determine whether this worker needs boss attention (blocked, CHANGES_NEEDED, or unanswered question)."""
    agent = member["agent"]
    if member.get("state") == "blocked":
        reason = member.get("failure_reason") or member.get("doing") or "Worker is blocked"
        return {"priority": 1, "kind": "blocked", "label": "BLOCKED", "reason": reason[:140]}
    verdict = member.get("verdict") or {}
    if verdict.get("status") == "CHANGES_NEEDED":
        reason = verdict.get("body") or f"CHANGES_NEEDED on {(verdict.get('sha') or '')[:7]}"
        return {"priority": 2, "kind": "changes_needed", "label": "CHANGES NEEDED", "reason": reason[:140]}
    for idx in range(len(room_posts) - 1, -1, -1):
        p = room_posts[idx]
        if p.get("from") == agent and p.get("kind") == "question":
            replied = False
            for later in room_posts[idx + 1:]:
                if later.get("from") == agent:
                    continue
                to_tokens = {tok.strip().lstrip("@") for tok in later.get("to", "").split(",") if tok.strip()}
                if agent in to_tokens or "all" in to_tokens:
                    replied = True
                    break
            if not replied:
                return {
                    "priority": 3,
                    "kind": "question",
                    "label": "QUESTION",
                    "reason": (p.get("body") or "Waiting on your answer")[:140],
                }
            break
    return None


def _collect_attention_queue(rooms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    queue: list[dict[str, Any]] = []
    for rm in rooms:
        for m in rm.get("members") or []:
            att = m.get("attention")
            if att:
                queue.append({
                    "room": rm["room"],
                    "room_title": rm.get("title") or rm["room"],
                    "agent": m["agent"],
                    "state": m.get("state", ""),
                    **att,
                })
    queue.sort(key=lambda item: (item["priority"], item["room"], item["agent"]))
    return queue


def _task_progress(members: list[dict[str, Any]]) -> dict[str, int]:
    actionable = [
        m for m in members
        if m.get("role") != "coordinator" and m.get("role") not in hive.READONLY_ROLES
    ]
    done = sum(1 for m in actionable if m.get("state") == "retired")
    return {"done": done, "total": len(actionable)}


def _build_room_payload(r, room_name: str, *, archive_id: str | None = None, base_row: dict | None = None) -> dict[str, Any]:
    title, ultra, goal, goal_subtitle = board.fetch_meta_header(r, room_name, archive_id=archive_id)
    members_map = board.fetch_members(r, room_name, archive_id=archive_id)
    stream = store.archive_stream(archive_id) if archive_id else store.k_stream(room_name)
    try:
        raw_entries = r.xrevrange(stream, count=MAX_POSTS_PER_ROOM)
        raw_entries.reverse()
    except Exception:  # noqa: BLE001
        raw_entries = []
    posts = _parse_posts(raw_entries)

    verdict_by_agent: dict[str, dict[str, Any]] = {}
    verdict_summary = {"pass": 0, "changes_needed": 0, "pending": 0, "total": 0}
    if not archive_id:
        try:
            latest = store.latest_verdict_by_verifier(r, room_name)
            for agent_id, v in latest.items():
                if isinstance(v, dict):
                    st = v.get("status", "")
                    verdict_by_agent[agent_id] = {
                        "status": st,
                        "sha": v.get("sha", ""),
                        "body": (v.get("body") or "")[:300],
                    }
                    verdict_summary["total"] += 1
                    if st == "PASS":
                        verdict_summary["pass"] += 1
                    elif st == "CHANGES_NEEDED":
                        verdict_summary["changes_needed"] += 1
                    else:
                        verdict_summary["pending"] += 1
        except (store.redis_errors("RedisError"), KeyError, TypeError, ValueError):
            verdict_by_agent = {}

    members_list: list[dict[str, Any]] = []
    total_cost = 0.0
    total_tokens = 0
    for agent_name, info in members_map.items():
        present = bool(info.get("present"))
        shown = "retired" if archive_id else store.shown_state(info.get("state"), present)
        role = info.get("role", "worker") or "worker"
        is_coord = role == "coordinator"
        cost_usd = _safe_float(info.get("cost_usd"))
        in_tok = _safe_int(info.get("input_tokens"))
        out_tok = _safe_int(info.get("output_tokens"))
        total_cost += cost_usd
        total_tokens += in_tok + out_tok
        log_lines = [] if archive_id else _read_member_log(room_name, agent_name)
        notes = "" if archive_id else _read_member_notes(r, room_name, agent_name)
        member_dict = {
            "agent": agent_name,
            "role": role,
            "track": info.get("track", "") or "",
            "harness": info.get("harness", "") or "",
            "model": info.get("model", "") or "",
            "effort": info.get("effort", "") or "",
            "lens": info.get("lens", "") or "",
            "workspace": info.get("workspace", "") or "",
            "state": shown,
            "present": present,
            "doing": info.get("doing", "") or "",
            "cost_usd": round(cost_usd, 4),
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "failure_kind": info.get("failure_kind", "") or "",
            "failure_reason": info.get("failure_reason", "") or "",
            "groups": info.get("groups", []),
            "verdict": verdict_by_agent.get(agent_name),
            "appearance": _appearance_for(
                room_name,
                agent_name,
                coordinator=is_coord,
                ultra=ultra,
                model=info.get("model", "") or "",
                harness=info.get("harness", "") or "",
            ),
            "log_tail": log_lines,
            "notes": notes,
            "recent_posts": _member_posts(posts, agent_name),
        }
        member_dict["attention"] = None if archive_id else _member_attention(member_dict, posts)
        members_list.append(member_dict)

    members_list.sort(
        key=lambda m: (
            0 if m["role"] == "coordinator" else 1,
            hive.STATUS_ORDER.get(m["state"], 9),
            m["track"],
            m["agent"],
        )
    )
    counts = {
        "working": sum(1 for m in members_list if m["state"] == "working"),
        "waiting": sum(1 for m in members_list if m["state"] == "waiting"),
        "blocked": sum(1 for m in members_list if m["state"] == "blocked"),
        "gone": sum(1 for m in members_list if m["state"] == "gone"),
        "retired": sum(1 for m in members_list if m["state"] == "retired"),
        "total": len(members_list),
    }
    return {
        "room": room_name,
        "archive_id": archive_id,
        "archived": bool(archive_id),
        "title": title or (base_row or {}).get("title", "") or room_name,
        "goal": goal,
        "goal_subtitle": goal_subtitle,
        "ultra": bool(ultra),
        "stalled": bool((base_row or {}).get("stalled", False)),
        "messages": _safe_int((base_row or {}).get("messages", len(posts))),
        "last_activity": (base_row or {}).get("last_activity") or "",
        "counts": counts,
        "task_progress": _task_progress(members_list),
        "verdicts": verdict_summary,
        "cost_usd": round(total_cost, 4),
        "total_tokens": total_tokens,
        "members": members_list,
        "posts": posts,
    }


_HEADROOM_LOCK = threading.Lock()
_HEADROOM_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_HEADROOM_TTL_S = 5.0


def _extract_window_pcts(windows: Any) -> tuple[float | None, float | None]:
    """Extract (5h_used_pct, 7d_used_pct) from headroom.envelope()'s list of window dicts."""
    pct_5h: float | None = None
    pct_7d: float | None = None
    if isinstance(windows, list):
        for w in windows:
            if not isinstance(w, dict):
                continue
            length_h = _safe_float(w.get("length_h"))
            used = w.get("used")
            if used is None:
                continue
            pct = round(_safe_float(used), 1)
            if length_h <= 12.0 and pct_5h is None:
                pct_5h = pct
            elif length_h > 12.0 and pct_7d is None:
                pct_7d = pct
    elif isinstance(windows, dict):
        w5 = windows.get("5h")
        w7 = windows.get("7d")
        if isinstance(w5, dict) and w5.get("used_pct") is not None:
            pct_5h = round(_safe_float(w5.get("used_pct")), 1)
        if isinstance(w7, dict) and w7.get("used_pct") is not None:
            pct_7d = round(_safe_float(w7.get("used_pct")), 1)
    return pct_5h, pct_7d


def _summarize_headroom_envelope(env: dict[str, Any]) -> dict[str, Any]:
    accounts = []
    for acct in (env.get("accounts") or [])[:8]:
        if not isinstance(acct, dict):
            continue
        pct_5h, pct_7d = _extract_window_pcts(acct.get("windows"))
        label = acct.get("name") or acct.get("id") or "seat"
        subtitle = acct.get("subtitle") or ""
        if subtitle and subtitle not in label:
            label = f"{label} · {subtitle}"
        raw_score = acct.get("score")
        score_val = round(_safe_float(raw_score), 2) if raw_score is not None else None
        accounts.append({
            "name": label,
            "provider": acct.get("kind") or acct.get("vendor") or "",
            "score": score_val,
            "pct_5h": pct_5h,
            "pct_7d": pct_7d,
            "blocked": bool(acct.get("blocked")),
            "status": acct.get("state") or acct.get("status") or "",
        })
    return {"ok": bool(accounts), "accounts": accounts}


def _safe_headroom_summary() -> dict[str, Any]:
    """Read cached local headroom accounts without triggering live network/CLI refreshes."""
    now = time.time()
    with _HEADROOM_LOCK:
        if _HEADROOM_CACHE["data"] is not None and (now - _HEADROOM_CACHE["at"]) < _HEADROOM_TTL_S:
            return _HEADROOM_CACHE["data"]
        try:
            from thebees import headroom

            cfg = thebees_config.load()
            readings = headroom.read_clouds(cfg, now, allow_live=False, commands=False)
            rows = headroom.propagate_reserved(cfg, readings)
            env = headroom.envelope(cfg, rows, now)
            summary = _summarize_headroom_envelope(env)
            _HEADROOM_CACHE["at"] = now
            _HEADROOM_CACHE["data"] = summary
            return summary
        except Exception:  # noqa: BLE001
            return {"ok": False, "accounts": []}


def build_live_snapshot(
    r,
    *,
    room_filter: str | None = None,
    include_archived: bool = True,
    include_headroom: bool = True,
) -> dict[str, Any]:
    """Build a JSON-serializable snapshot of the live thebees office floor."""
    live_rows = [row for row in store.list_rooms(r) if _valid_path_id(row.get("room", ""))]
    resolved_filter = ""
    if room_filter:
        valid_filter = _valid_path_id(room_filter)
        if not valid_filter:
            live_rows = []
        else:
            resolved_filter = store.moved_to(r, valid_filter)
            filtered = [row for row in live_rows if row["room"] == resolved_filter]
            if filtered:
                live_rows = filtered
            elif _is_live_room(r, resolved_filter):
                live_rows = [{"room": resolved_filter, "title": "", "messages": 0, "stalled": False}]
            else:
                live_rows = []

    rooms = [
        _build_room_payload(r, row["room"], base_row=row)
        for row in live_rows[:MAX_LIVE_ROOMS]
    ]

    archived_rooms: list[dict[str, Any]] = []
    if include_archived and not room_filter:
        try:
            for row in store.list_archived(r)[:MAX_ARCHIVED_ROOMS]:
                archived_rooms.append(
                    _build_room_payload(r, row["room"], archive_id=row["archive_id"], base_row=row)
                )
        except (store.redis_errors("RedisError"), KeyError, ValueError):
            archived_rooms = []

    totals = {
        "rooms": len(rooms),
        "archived_rooms": len(archived_rooms),
        "workers": sum(rm["counts"]["total"] for rm in rooms),
        "working": sum(rm["counts"]["working"] for rm in rooms),
        "waiting": sum(rm["counts"]["waiting"] for rm in rooms),
        "blocked": sum(rm["counts"]["blocked"] for rm in rooms),
        "cost_usd": round(sum(rm["cost_usd"] for rm in rooms), 4),
    }
    return {
        "mode": "live",
        "ts_ms": int(time.time() * 1000),
        "focus_room": resolved_filter or "",
        "totals": totals,
        "attention_queue": _collect_attention_queue(rooms),
        "rooms": rooms,
        "archived_rooms": archived_rooms,
        "headroom": _safe_headroom_summary() if include_headroom else {"ok": False, "accounts": []},
    }


class DemoFloor:
    """Interactive in-memory demo office so users can explore even with zero active swarms."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 100
        self._started = time.time()
        self._rooms = self._initial_rooms()
        self._archived = self._initial_archived()

    def _next_id(self) -> str:
        self._seq += 1
        return f"{int(time.time() * 1000)}-{self._seq}"

    def _initial_rooms(self) -> list[dict[str, Any]]:
        now_ms = int(time.time() * 1000)

        def make_member(
            room: str,
            agent: str,
            role: str,
            track: str,
            harness: str,
            model: str,
            state: str,
            doing: str,
            cost: float,
            in_tok: int,
            out_tok: int,
            log_tail: list[str],
            notes: str,
            *,
            lens: str = "",
            ultra: bool = False,
            verdict: dict | None = None,
            failure_reason: str = "",
        ) -> dict[str, Any]:
            return {
                "agent": agent,
                "role": role,
                "track": track,
                "harness": harness,
                "model": model,
                "effort": "high",
                "lens": lens,
                "workspace": f"/workspace/{room}/{agent}",
                "state": state,
                "present": state not in ("gone", "retired"),
                "doing": doing,
                "cost_usd": cost,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "failure_kind": "rate_limit" if state == "blocked" else "",
                "failure_reason": failure_reason,
                "groups": [track] if track else [],
                "verdict": verdict,
                "appearance": _appearance_for(
                    room, agent, coordinator=(role == "coordinator"), ultra=ultra, model=model, harness=harness,
                ),
                "log_tail": list(log_tail),
                "notes": notes,
                "recent_posts": [],
            }

        r1_posts = [
            {
                "id": f"{now_ms - 180000}-1",
                "from": "coordinator",
                "to": "all",
                "cc": "",
                "kind": "msg",
                "topic": "kickoff",
                "sha": "",
                "status": "",
                "body": "Phase 1 kickoff: wire lighting pass, shader pipeline, and hub telemetry. Keep diffs surgical.",
                "ts_ms": now_ms - 180000,
            },
            {
                "id": f"{now_ms - 95000}-2",
                "from": "hub-dev",
                "to": "@coordinator",
                "cc": "v-chaos",
                "kind": "msg",
                "topic": "hub",
                "sha": "4f8a91c",
                "status": "",
                "body": "Landed zero-copy frame capture in Hub/v6. Frame time dropped 3.4ms -> 1.1ms; running regression check.",
                "ts_ms": now_ms - 95000,
            },
            {
                "id": f"{now_ms - 42000}-3",
                "from": "v-chaos",
                "to": "@hub-dev",
                "cc": "coordinator",
                "kind": "verdict",
                "topic": "review",
                "sha": "4f8a91c",
                "status": "PASS",
                "body": "VERDICT: PASS 4f8a91c — verified ring buffer wraparound and resize recovery under load.",
                "ts_ms": now_ms - 42000,
            },
            {
                "id": f"{now_ms - 18000}-4",
                "from": "fx-dev",
                "to": "@coordinator",
                "cc": "",
                "kind": "question",
                "topic": "shaders",
                "sha": "",
                "status": "",
                "body": "Waiting on sign-off for bloom threshold 0.82 vs 0.90 before baking specular LUTs.",
                "ts_ms": now_ms - 18000,
            },
        ]

        r1_members = [
            make_member(
                "rootfall", "coordinator", "coordinator", "lead", "claude", "claude-opus-4-6",
                "working", "Orchestrating Hub + FX tracks and verifying release gate",
                1.42, 184000, 12900,
                [
                    "[14:52:04] turn #9 woke by @hub-dev",
                    "[14:52:06] Tool: Read src/hub/capture.rs (140 lines)",
                    "[14:52:11] Checking verdict quorum for 4f8a91c...",
                    "[14:52:14] 1/2 verifiers PASS; awaiting fx-dev bloom check",
                ],
                "Ship target: 60fps @ 1440p with zero frame drops on room transition.",
            ),
            make_member(
                "rootfall", "hub-dev", "worker", "hub", "codex", "gpt-5.4",
                "working", "Profiling Hub/v6 capture pipeline and zero-copy texture upload",
                0.88, 129000, 9400,
                [
                    "[14:53:01] Tool: Edit src/hub/capture.rs (+42 -18)",
                    "[14:53:09] Tool: Bash cargo test --release hub::capture",
                    "[14:53:14] test hub::capture::ring_wrap ... ok (0.14s)",
                    "[14:53:18] test hub::capture::resize_race ... ok (0.31s)",
                    "[14:53:22] Benchmark p99 frame upload: 1.09ms (target < 2.0ms)",
                ],
                "Keep staging buffers 256-byte aligned for Metal/WebGPU parity.",
            ),
            make_member(
                "rootfall", "fx-dev", "worker", "effects", "agy", "gemini-3-pro",
                "waiting", "Idle after shipping AimSwing shaders — sipping coffee",
                0.61, 91000, 7200,
                [
                    "[14:49:10] Tool: Edit shaders/aim_swing.wgsl (+28 -6)",
                    "[14:49:44] Posted question to @coordinator about bloom threshold",
                    "[14:49:46] state -> waiting (0 tokens/s while idle)",
                ],
                "Waiting for bloom threshold decision.",
            ),
            make_member(
                "rootfall", "v-chaos", "verifier", "verify", "claude", "claude-sonnet-4-6",
                "waiting", "Verified 4f8a91c PASS — standing by for next SHA",
                0.39, 64000, 4100,
                [
                    "[14:51:02] Lens: chaos (adversarial race & crash audit)",
                    "[14:51:19] Checked lock ordering across capture + resize paths",
                    "[14:51:38] VERDICT: PASS 4f8a91c",
                ],
                "No race conditions found on 4f8a91c.",
                lens="chaos",
                verdict={"status": "PASS", "sha": "4f8a91c", "body": "VERDICT: PASS 4f8a91c"},
            ),
        ]

        r2_posts = [
            {
                "id": f"{now_ms - 140000}-1",
                "from": "coordinator",
                "to": "all",
                "cc": "",
                "kind": "msg",
                "topic": "ultra",
                "sha": "",
                "status": "",
                "body": "ULTRA COOK ENGAGED: Close the ledger idempotency race before tonight's cut.",
                "ts_ms": now_ms - 140000,
            },
            {
                "id": f"{now_ms - 55000}-2",
                "from": "ledger-1",
                "to": "@v-state",
                "cc": "coordinator",
                "kind": "msg",
                "topic": "fix",
                "sha": "9c21de0",
                "status": "",
                "body": "Moved idempotency key lock inside serializable txn; added 200-worker fuzz test.",
                "ts_ms": now_ms - 55000,
            },
            {
                "id": f"{now_ms - 21000}-3",
                "from": "v-state",
                "to": "@ledger-1",
                "cc": "coordinator",
                "kind": "verdict",
                "topic": "review",
                "sha": "9c21de0",
                "status": "CHANGES_NEEDED",
                "body": "VERDICT: CHANGES_NEEDED 9c21de0 — retry after partial commit still skips refund ledger row.",
                "ts_ms": now_ms - 21000,
            },
        ]

        r2_members = [
            make_member(
                "payment-core", "ledger-1", "worker", "ledger", "claude", "claude-opus-4-6",
                "working", "Fixing partial-commit refund idempotency row on 9c21de0",
                2.15, 248000, 19800,
                [
                    "[14:54:02] Addressing v-state CHANGES_NEEDED on 9c21de0",
                    "[14:54:08] Tool: Edit src/ledger/refund.py (+34 -11)",
                    "[14:54:19] Tool: Bash pytest tests/test_ledger_fuzz.py -k partial_commit",
                    "[14:54:25] 48/48 property scenarios green (Hypothesis 500 examples)",
                ],
                "Double-check Postgres advisory lock release on timeout.",
                ultra=True,
            ),
            make_member(
                "payment-core", "stripe-sync", "worker", "webhooks", "codex", "gpt-5.4",
                "blocked", "Blocked: upstream seat hit 5h rate-limit cooldown",
                0.94, 141000, 8100,
                [
                    "[14:48:11] Tool: Edit src/webhooks/replay.py (+19 -4)",
                    "[14:48:33] ERROR: HTTP 429 rate_limit_exceeded (reset in 14m)",
                    "[14:48:34] state -> blocked (awaiting failover or manual kick)",
                ],
                "Ready to failover to spare seat.",
                ultra=True,
                failure_reason="HTTP 429 rate_limit_exceeded — seat cooling down",
            ),
            make_member(
                "payment-core", "v-state", "verifier", "verify", "agy", "gemini-3-pro",
                "working", "Auditing refund state machine invariants on 9c21de0",
                0.72, 112000, 6400,
                [
                    "[14:54:12] Lens: state (state machine & crash-recovery audit)",
                    "[14:54:18] Tracing crash window between debit_commit and refund_emit",
                    "[14:54:27] Checking newly pushed idempotency guard...",
                ],
                "Verify replay idempotency across crash-restart boundary.",
                lens="state",
                ultra=True,
                verdict={"status": "CHANGES_NEEDED", "sha": "9c21de0", "body": "partial commit refund gap"},
            ),
        ]

        r3_posts = [
            {
                "id": f"{now_ms - 300000}-1",
                "from": "docs-writer",
                "to": "all",
                "cc": "",
                "kind": "done",
                "topic": "docs",
                "sha": "e17b044",
                "status": "",
                "body": "Refreshed CLI reference, codemaps, and migration guide. Signing off!",
                "ts_ms": now_ms - 300000,
            },
        ]

        r3_members = [
            make_member(
                "black-gold", "walkproof", "worker", "playtest", "omp", "deepseek-v4",
                "waiting", "Checked doorway and path to Black Gold screen — chilling",
                0.22, 58000, 4900,
                [
                    "[14:41:02] Verified doorway navmesh clearance: 2.2m",
                    "[14:41:19] Screenshot saved: Walkproof/doorway_check.png",
                    "[14:41:22] state -> waiting (awaiting next directive)",
                ],
                "Doorway and oil-field intro verified.",
            ),
            make_member(
                "black-gold", "build-bot", "worker", "build", "codex", "gpt-5.4-mini",
                "retired", "Packaged BlackGold release artifact and packed up desk",
                0.18, 42000, 3100,
                [
                    "[14:35:00] Build artifact verified: sha256=e17b044",
                    "[14:35:12] Received __SHUTDOWN__ — retiring cleanly.",
                ],
                "Release package uploaded.",
            ),
        ]

        rooms = [
            self._pack_room("rootfall", "ROOTFALL", "Ship Hub/v6 capture + AimSwing shader pass", "Sprint 14 · 60fps target", False, r1_members, r1_posts),
            self._pack_room("payment-core", "PAYMENT CORE", "Close refund ledger idempotency race", "P0 release blocker", True, r2_members, r2_posts),
            self._pack_room("black-gold", "BLACK GOLD", "Playtest doorway walkproof & release build", "QA sweep", False, r3_members, r3_posts),
        ]
        return rooms

    def _initial_archived(self) -> list[dict[str, Any]]:
        now_ms = int(time.time() * 1000)
        return [
            {
                "room": "queens-hub-v2",
                "archive_id": f"queens-hub-v2:{now_ms - 86400000}",
                "archived": True,
                "title": "QUEENS HUB V2",
                "goal": "Local SQLite Queens mesh & SSE reconnect",
                "goal_subtitle": "Archived · 4/4 PASS",
                "ultra": False,
                "stalled": False,
                "messages": 64,
                "last_activity": "Yesterday",
                "counts": {"working": 0, "waiting": 0, "blocked": 0, "gone": 0, "retired": 4, "total": 4},
                "task_progress": {"done": 3, "total": 3},
                "verdicts": {"pass": 2, "changes_needed": 0, "pending": 0, "total": 2},
                "cost_usd": 3.84,
                "total_tokens": 512000,
                "members": [],
                "posts": [],
            },
            {
                "room": "panel-gauntlet-pr111",
                "archive_id": f"panel-gauntlet-pr111:{now_ms - 172800000}",
                "archived": True,
                "title": "PR #111 GAUNTLET",
                "goal": "Archive agy worker transcripts after read-only turns",
                "goal_subtitle": "Archived · 3/3 PASS",
                "ultra": False,
                "stalled": False,
                "messages": 41,
                "last_activity": "2d ago",
                "counts": {"working": 0, "waiting": 0, "blocked": 0, "gone": 0, "retired": 3, "total": 3},
                "task_progress": {"done": 1, "total": 1},
                "verdicts": {"pass": 3, "changes_needed": 0, "pending": 0, "total": 3},
                "cost_usd": 1.92,
                "total_tokens": 274000,
                "members": [],
                "posts": [],
            },
        ]

    def _pack_room(
        self,
        room: str,
        title: str,
        goal: str,
        subtitle: str,
        ultra: bool,
        members: list[dict[str, Any]],
        posts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        for m in members:
            m["recent_posts"] = _member_posts(posts, m["agent"])
            m["attention"] = _member_attention(m, posts)
        counts = {
            "working": sum(1 for m in members if m["state"] == "working"),
            "waiting": sum(1 for m in members if m["state"] == "waiting"),
            "blocked": sum(1 for m in members if m["state"] == "blocked"),
            "gone": sum(1 for m in members if m["state"] == "gone"),
            "retired": sum(1 for m in members if m["state"] == "retired"),
            "total": len(members),
        }
        v_pass = sum(1 for m in members if (m.get("verdict") or {}).get("status") == "PASS")
        v_chg = sum(1 for m in members if (m.get("verdict") or {}).get("status") == "CHANGES_NEEDED")
        return {
            "room": room,
            "archive_id": None,
            "archived": False,
            "title": title,
            "goal": goal,
            "goal_subtitle": subtitle,
            "ultra": ultra,
            "stalled": False,
            "messages": len(posts),
            "last_activity": "just now",
            "counts": counts,
            "task_progress": _task_progress(members),
            "verdicts": {"pass": v_pass, "changes_needed": v_chg, "pending": 0, "total": v_pass + v_chg},
            "cost_usd": round(sum(m["cost_usd"] for m in members), 4),
            "total_tokens": sum(m["input_tokens"] + m["output_tokens"] for m in members),
            "members": members,
            "posts": posts,
        }

    def _recompute(self, rm: dict[str, Any]) -> None:
        members = rm["members"]
        posts = rm["posts"]
        for m in members:
            m["recent_posts"] = _member_posts(posts, m["agent"])
            m["attention"] = _member_attention(m, posts)
            is_coord = m["role"] == "coordinator"
            m["appearance"] = _appearance_for(
                rm["room"],
                m["agent"],
                coordinator=is_coord,
                ultra=rm["ultra"],
                model=m.get("model", ""),
                harness=m.get("harness", ""),
            )
        rm["counts"] = {
            "working": sum(1 for m in members if m["state"] == "working"),
            "waiting": sum(1 for m in members if m["state"] == "waiting"),
            "blocked": sum(1 for m in members if m["state"] == "blocked"),
            "gone": sum(1 for m in members if m["state"] == "gone"),
            "retired": sum(1 for m in members if m["state"] == "retired"),
            "total": len(members),
        }
        rm["messages"] = len(posts)
        rm["task_progress"] = _task_progress(members)
        rm["cost_usd"] = round(sum(m["cost_usd"] for m in members), 4)
        rm["total_tokens"] = sum(m["input_tokens"] + m["output_tokens"] for m in members)

    def snapshot(self, *, focus_room: str = "") -> dict[str, Any]:
        with self._lock:
            tick = int((time.time() - self._started) // 4)
            rooms = copy.deepcopy(self._rooms)
            # Subtle live ticker activity on working demo agents so monitors feel genuinely alive.
            live_lines = (
                "Tool: Read src/pipeline/frame.rs (88 lines)",
                "Tool: Grep invariant_check across 14 files",
                "Tool: Bash pytest -q --maxfail=1 -> 12 passed",
                "Streaming tokens: 64.2 tok/s (cached prefix 91%)",
                "Checking worktree diff: +18 -5 across 2 files",
            )
            for rm in rooms:
                for m in rm["members"]:
                    if m["state"] == "working":
                        line_idx = (tick + (zlib.crc32(m["agent"].encode()) % 17)) % len(live_lines)
                        stamp = time.strftime("%H:%M:%S")
                        m["log_tail"] = (m["log_tail"] + [f"[{stamp}] {live_lines[line_idx]}"])[-MAX_LOG_LINES:]
            totals = {
                "rooms": len(rooms),
                "archived_rooms": len(self._archived),
                "workers": sum(rm["counts"]["total"] for rm in rooms),
                "working": sum(rm["counts"]["working"] for rm in rooms),
                "waiting": sum(rm["counts"]["waiting"] for rm in rooms),
                "blocked": sum(rm["counts"]["blocked"] for rm in rooms),
                "cost_usd": round(sum(rm["cost_usd"] for rm in rooms), 4),
            }
            return {
                "mode": "demo",
                "ts_ms": int(time.time() * 1000),
                "focus_room": focus_room,
                "totals": totals,
                "attention_queue": _collect_attention_queue(rooms),
                "rooms": rooms,
                "archived_rooms": copy.deepcopy(self._archived),
                "headroom": {
                    "ok": True,
                    "accounts": [
                        {"name": "claude-max-a", "provider": "claude", "score": 0.84, "pct_5h": 28.0, "pct_7d": 41.0, "blocked": False, "status": "ready"},
                        {"name": "codex-pro", "provider": "codex", "score": 0.71, "pct_5h": 44.0, "pct_7d": 52.0, "blocked": False, "status": "ready"},
                        {"name": "agy-sigint", "provider": "agy", "score": 0.92, "pct_5h": 14.0, "pct_7d": 22.0, "blocked": False, "status": "ready"},
                        {"name": "studio-local", "provider": "omp", "score": 1.00, "pct_5h": 0.0, "pct_7d": 0.0, "blocked": False, "status": "local"},
                    ],
                },
            }

    def worker_rundown(self, room_name: str, agent_name: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            rm = next((r for r in self._rooms if r["room"] == room_name), None)
            if rm is None:
                return 404, {"ok": False, "error": f"demo room '{room_name}' not found"}
            m = next((x for x in rm["members"] if x["agent"] == agent_name), None)
            if m is None:
                return 404, {"ok": False, "error": f"demo worker '{agent_name}' not found"}
            return 200, {
                "ok": True,
                "room": {
                    "room": rm["room"],
                    "title": rm["title"],
                    "goal": rm["goal"],
                    "goal_subtitle": rm["goal_subtitle"],
                    "ultra": rm["ultra"],
                },
                "member": copy.deepcopy(m),
                "log_full": list(m["log_tail"]),
                "posts": list(m["recent_posts"]),
                "room_posts": list(rm["posts"]),
            }

    def room_rundown(self, room_name: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            rm = next((r for r in self._rooms if r["room"] == room_name), None)
            if rm is None:
                return 404, {"ok": False, "error": f"demo room '{room_name}' not found"}
            return 200, {"ok": True, "room": copy.deepcopy(rm)}

    def apply_action(self, action: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        room_name = str(payload.get("room", "")).strip()
        agent_name = str(payload.get("agent", "")).strip()
        with self._lock:
            rm = next((r for r in self._rooms if r["room"] == room_name), None)
            if rm is None:
                return 404, {"ok": False, "error": f"demo room '{room_name}' not found"}
            if action == "ultra":
                raw_enabled = payload.get("enabled")
                if raw_enabled is not None and not isinstance(raw_enabled, bool):
                    return 400, {"ok": False, "error": "enabled must be a boolean"}
                rm["ultra"] = (not rm["ultra"]) if raw_enabled is None else raw_enabled
                self._recompute(rm)
                return 200, {"ok": True, "room": room_name, "ultra": rm["ultra"]}

            if action == "spawn":
                agent_id = _valid_path_id(str(payload.get("agent", "")))
                if not agent_id or agent_id == "all":
                    return 400, {"ok": False, "error": "invalid agent id for spawn"}
                if any(m["agent"] == agent_id for m in rm["members"]):
                    return 409, {"ok": False, "error": f"worker '{agent_id}' already exists in '{room_name}'"}
                role = str(payload.get("role") or "worker").strip()
                if role not in ALLOWED_SPAWN_ROLES:
                    return 400, {"ok": False, "error": f"unsupported role {role!r}"}
                lens = str(payload.get("lens") or "").strip()
                if lens and lens not in ALLOWED_SPAWN_LENSES:
                    return 400, {"ok": False, "error": f"unknown lens {lens!r}"}
                raw_brief = payload.get("brief")
                if not isinstance(raw_brief, str) or not raw_brief.strip():
                    return 400, {"ok": False, "error": "brief is required to hire a worker"}
                brief = raw_brief.strip()[:MAX_BODY_CHARS]
                track = str(payload.get("track") or lens or role).strip()[:80]
                demo_seats = (
                    ("claude", "claude-sonnet-4-6"),
                    ("codex", "gpt-5.4"),
                    ("agy", "gemini-3-pro"),
                    ("omp", "deepseek-v4"),
                )
                harness, model = demo_seats[len(rm["members"]) % len(demo_seats)]
                stamp = time.strftime("%H:%M:%S")
                rm["members"].append({
                    "agent": agent_id,
                    "role": role,
                    "track": track,
                    "harness": harness,
                    "model": model,
                    "effort": "high",
                    "lens": lens,
                    "workspace": str(payload.get("workspace") or f"/workspace/{room_name}/{agent_id}")[:240],
                    "state": "working",
                    "present": True,
                    "doing": f"Just hired: {brief[:72]}",
                    "cost_usd": 0.0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "failure_kind": "",
                    "failure_reason": "",
                    "groups": [track] if track else [],
                    "verdict": None,
                    "appearance": _appearance_for(
                        room_name, agent_id, coordinator=False, ultra=rm["ultra"], model=model, harness=harness,
                    ),
                    "log_tail": [
                        f"[{stamp}] Spawned from office Open Seat ({harness}/{model})",
                        f"[{stamp}] Brief: {brief[:140]}",
                        f"[{stamp}] Reading workspace and getting started...",
                    ],
                    "notes": brief[:400],
                    "recent_posts": [],
                })
                rm["posts"].append({
                    "id": self._next_id(),
                    "from": "boss",
                    "to": f"@{agent_id}",
                    "cc": "",
                    "kind": "msg",
                    "topic": "hire",
                    "sha": "",
                    "status": "",
                    "body": brief,
                    "ts_ms": int(time.time() * 1000),
                })
                rm["posts"] = rm["posts"][-MAX_RUNDOWN_POSTS:]
                self._recompute(rm)
                return 200, {"ok": True, "room": room_name, "spawned": agent_id}

            member = next((m for m in rm["members"] if m["agent"] == agent_name), None)
            if member is None and action in ("nudge", "stop", "restart"):
                return 404, {"ok": False, "error": f"demo worker '{agent_name}' not found"}

            stamp = time.strftime("%H:%M:%S")
            if action == "send":
                raw_body = payload.get("body")
                if not isinstance(raw_body, str) or not raw_body.strip():
                    return 400, {"ok": False, "error": "message body is empty"}
                body = raw_body.strip()[:MAX_BODY_CHARS]
                target = str(payload.get("to") or (f"@{agent_name}" if agent_name else "all")).strip()
                post = {
                    "id": self._next_id(),
                    "from": str(payload.get("from") or "boss").strip() or "boss",
                    "to": target,
                    "cc": "",
                    "kind": "msg",
                    "topic": str(payload.get("topic") or ""),
                    "sha": "",
                    "status": "",
                    "body": body,
                    "ts_ms": int(time.time() * 1000),
                }
                rm["posts"].append(post)
                rm["posts"] = rm["posts"][-MAX_RUNDOWN_POSTS:]
                if member is not None and member["state"] != "retired":
                    member["state"] = "working"
                    member["present"] = True
                    member["doing"] = f"Acting on directive: {body[:60]}"
                    member["log_tail"].append(f"[{stamp}] [BOSS -> @{agent_name}] {body[:120]}")
                    member["log_tail"].append(f"[{stamp}] On it! Resuming work immediately.")
                self._recompute(rm)
                return 200, {"ok": True, "id": post["id"], "room": room_name}

            if action == "nudge":
                raw_reason = payload.get("body")
                reason = (
                    raw_reason.strip()
                    if isinstance(raw_reason, str) and raw_reason.strip()
                    else "Status check from the office floor — get back to work!"
                )
                post = {
                    "id": self._next_id(),
                    "from": "boss",
                    "to": f"@{agent_name}",
                    "cc": "",
                    "kind": "msg",
                    "topic": "nudge",
                    "sha": "",
                    "status": "",
                    "body": reason[:MAX_BODY_CHARS],
                    "ts_ms": int(time.time() * 1000),
                }
                rm["posts"].append(post)
                rm["posts"] = rm["posts"][-MAX_RUNDOWN_POSTS:]
                if member["state"] != "retired":
                    member["state"] = "working"
                    member["present"] = True
                    member["doing"] = "Panic-typing after boss visit"
                    member["log_tail"].append(f"[{stamp}] [NUDGE] {reason[:120]}")
                self._recompute(rm)
                return 200, {"ok": True, "id": post["id"], "room": room_name, "agent": agent_name}

            if action == "stop":
                member["state"] = "retired"
                member["present"] = False
                member["doing"] = "Retired from the office floor"
                member["log_tail"].append(f"[{stamp}] Received __SHUTDOWN__ from office floor.")
                rm["posts"].append({
                    "id": self._next_id(),
                    "from": "boss",
                    "to": agent_name,
                    "cc": "",
                    "kind": "msg",
                    "topic": "",
                    "sha": "",
                    "status": "",
                    "body": "[SHUTDOWN]",
                    "ts_ms": int(time.time() * 1000),
                })
                self._recompute(rm)
                return 200, {"ok": True, "room": room_name, "stopped": agent_name}

            if action == "restart":
                member["state"] = "working"
                member["present"] = True
                member["failure_kind"] = ""
                member["failure_reason"] = ""
                member["doing"] = "Freshly restarted — back at keyboard"
                member["log_tail"].append(f"[{stamp}] Restarted from thebees Office; resuming session.")
                self._recompute(rm)
                return 200, {"ok": True, "room": room_name, "restarted": agent_name}

            return 400, {"ok": False, "error": f"unknown action '{action}'"}


def _resolve_coordinator(r, room: str) -> str:
    try:
        for m in store.list_roster(r, room):
            if m.get("role") == "coordinator":
                return m["agent"]
    except (store.redis_errors("RedisError"), KeyError, TypeError):
        return "coordinator"
    return "coordinator"


def build_live_worker_rundown(r, raw_room: str, raw_agent: str) -> tuple[int, dict[str, Any]]:
    """Return full untruncated logs, verdict, notes, and room posts for one live worker."""
    room = _valid_path_id(raw_room)
    agent = _valid_path_id(raw_agent)
    if not room or not agent:
        return 400, {"ok": False, "error": "invalid room or agent id"}
    room = store.moved_to(r, room)
    if not _is_live_room(r, room):
        return 404, {"ok": False, "error": f"room '{room}' is not live"}

    payload = _build_room_payload(r, room)
    member = next((m for m in payload["members"] if m["agent"] == agent), None)
    if member is None:
        return 404, {"ok": False, "error": f"worker '{agent}' not found in '{room}'"}

    try:
        raw_entries = r.xrevrange(store.k_stream(room), count=MAX_RUNDOWN_POSTS)
        raw_entries.reverse()
    except store.redis_errors("RedisError"):
        raw_entries = []
    full_posts = _parse_posts(raw_entries, limit=MAX_RUNDOWN_POSTS, body_limit=0)
    member_posts = [
        p for p in reversed(full_posts)
        if p.get("from") == agent
        or agent in {tok.strip().lstrip("@") for tok in p.get("to", "").split(",") if tok.strip()}
        or "all" in {tok.strip().lstrip("@") for tok in p.get("to", "").split(",") if tok.strip()}
    ][:30]

    # Attach full untruncated latest verdict body when present
    if member.get("verdict"):
        for p in reversed(full_posts):
            if p.get("from") == agent and p.get("kind") == "verdict":
                member["verdict"] = {**member["verdict"], "body": p.get("body", "")}
                break

    log_full = _read_member_log(room, agent, max_lines=MAX_RUNDOWN_LOG_LINES, max_chars=2000)
    return 200, {
        "ok": True,
        "room": {
            "room": payload["room"],
            "title": payload["title"],
            "goal": payload["goal"],
            "goal_subtitle": payload["goal_subtitle"],
            "ultra": payload["ultra"],
        },
        "member": member,
        "log_full": log_full,
        "posts": member_posts,
        "room_posts": full_posts,
    }


def build_live_room_rundown(r, raw_room: str) -> tuple[int, dict[str, Any]]:
    """Return full room rundown with untruncated posts and member summaries."""
    room = _valid_path_id(raw_room)
    if not room:
        return 400, {"ok": False, "error": "invalid room id"}
    room = store.moved_to(r, room)
    if not _is_live_room(r, room):
        return 404, {"ok": False, "error": f"room '{room}' is not live"}

    payload = _build_room_payload(r, room)
    try:
        raw_entries = r.xrevrange(store.k_stream(room), count=MAX_RUNDOWN_POSTS)
        raw_entries.reverse()
    except store.redis_errors("RedisError"):
        raw_entries = []
    payload["posts"] = _parse_posts(raw_entries, limit=MAX_RUNDOWN_POSTS, body_limit=0)
    return 200, {"ok": True, "room": payload}


def apply_live_action(r, action: str, payload: dict[str, Any], *, redis_url: str | None = None) -> tuple[int, dict[str, Any]]:
    """Execute a validated management action against live Redis."""
    raw_room = str(payload.get("room", "")).strip()
    room = _valid_path_id(raw_room)
    if not room:
        return 400, {"ok": False, "error": f"invalid room id: {raw_room!r}"}

    room = store.moved_to(r, room)
    if payload.get("archived") or not _is_live_room(r, room):
        return 400, {"ok": False, "error": f"room '{room}' is not an active live room"}

    if action == "ultra":
        raw_enabled = payload.get("enabled")
        if raw_enabled is not None and not isinstance(raw_enabled, bool):
            return 400, {"ok": False, "error": "enabled must be a boolean"}
        enabled = (not store.is_ultra(r, room)) if raw_enabled is None else raw_enabled
        store.set_ultra(r, room, enabled)
        return 200, {"ok": True, "room": room, "ultra": enabled}

    raw_agent = str(payload.get("agent", "")).strip()
    agent = ""
    if raw_agent:
        agent = _valid_path_id(raw_agent) or ""
        if not agent:
            return 400, {"ok": False, "error": f"invalid agent id: {raw_agent!r}"}

    sender = _resolve_coordinator(r, room)

    if action in ("send", "nudge"):
        raw_body = payload.get("body")
        if raw_body is not None and not isinstance(raw_body, str):
            return 400, {"ok": False, "error": "message body must be a string"}
        body = (raw_body or "").strip()[:MAX_BODY_CHARS]
        if action == "nudge" and not body:
            body = "Quick check-in from the office floor: please share a status update or continue your task."
        if not body:
            return 400, {"ok": False, "error": "message body is empty"}
        if body == store.SHUTDOWN:
            return 400, {"ok": False, "error": "use stop action to retire a worker"}
        target = str(payload.get("to") or (agent if agent else "all")).strip()
        try:
            target = store.recipients(target)
        except Exception:  # noqa: BLE001
            return 400, {"ok": False, "error": f"invalid recipient: {target!r}"}
        fields = store.make_fields(sender, target, body, kind="msg", topic=("nudge" if action == "nudge" else ""))
        receipt = r.xadd(store.k_stream(room), fields)
        return 200, {"ok": True, "room": room, "id": receipt, "to": target}

    if action == "stop":
        if not agent or agent == "all":
            return 400, {"ok": False, "error": "specify a single worker agent to stop"}
        receipt = r.xadd(store.k_stream(room), store.make_fields(sender, agent, store.SHUTDOWN))
        from thebees import spawn

        reason = str(payload.get("reason") or "Stopped from thebees Office.").strip()[:500]
        try:
            spawn.write_stop_sentinels(room, agent, reason, r=r)
        except OSError as exc:
            return 200, {"ok": True, "room": room, "stopped": agent, "id": receipt, "warning": str(exc)}
        return 200, {"ok": True, "room": room, "stopped": agent, "id": receipt}

    if action == "spawn":
        if not agent or agent == "all":
            return 400, {"ok": False, "error": "invalid agent id for spawn"}
        role = str(payload.get("role") or "worker").strip()
        if role not in ALLOWED_SPAWN_ROLES:
            return 400, {"ok": False, "error": f"unsupported role {role!r}"}
        lens = str(payload.get("lens") or "").strip()
        if lens and lens not in ALLOWED_SPAWN_LENSES:
            return 400, {"ok": False, "error": f"unknown lens {lens!r}"}
        raw_brief = payload.get("brief")
        if not isinstance(raw_brief, str) or not raw_brief.strip():
            return 400, {"ok": False, "error": "brief is required to hire a worker"}
        brief = raw_brief.strip()[:MAX_BODY_CHARS]
        track = str(payload.get("track") or "").strip()[:80]
        if track.startswith("-"):
            return 400, {"ok": False, "error": "track cannot start with '-'"}
        workspace = str(payload.get("workspace") or "").strip()
        if workspace:
            if workspace.startswith("-") or not os.path.isdir(workspace):
                return 400, {"ok": False, "error": f"workspace directory not found: {workspace!r}"}
        cmd = [
            sys.executable, "-m", "thebees", "--room", room,
            "spawn", "--as", agent, "--role", role, "--from", sender, "--brief", "-",
        ]
        if lens:
            cmd.extend(["--lens", lens])
        if track:
            cmd.extend(["--track", track])
        if workspace:
            cmd.extend(["--workspace", workspace])
        child_env = dict(os.environ)
        if redis_url:
            child_env["THEBEES_REDIS_URL"] = redis_url
        try:
            proc = subprocess.run(
                cmd, input=brief, capture_output=True, text=True, timeout=60, check=False, env=child_env,
            )
        except subprocess.TimeoutExpired:
            return 504, {"ok": False, "error": f"spawn timed out for {agent}"}
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return 409, {"ok": False, "error": err[:400]}
        return 200, {"ok": True, "room": room, "spawned": agent, "detail": (proc.stdout or "").strip()[:300]}

    if action == "restart":
        if not agent:
            return 400, {"ok": False, "error": "specify a worker agent to restart"}
        if not r.exists(store.k_member(room, agent), store.k_presence(room, agent)):
            return 404, {"ok": False, "error": f"worker '{agent}' not found in '{room}'"}
        cmd = [
            sys.executable, "-m", "thebees", "--room", room,
            "restart", agent, "--force", "--timeout", "15", "--confirm-timeout", "60",
        ]
        child_env = dict(os.environ)
        if redis_url:
            child_env["THEBEES_REDIS_URL"] = redis_url
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=85, check=False, env=child_env)
        except subprocess.TimeoutExpired:
            return 504, {"ok": False, "error": f"restart timed out for {agent}"}
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return 409, {"ok": False, "error": err[:400]}
        return 200, {"ok": True, "room": room, "restarted": agent, "detail": (proc.stdout or "").strip()[:300]}

    return 400, {"ok": False, "error": f"unknown action '{action}'"}
