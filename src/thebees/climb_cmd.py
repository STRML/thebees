"""CLI entry and host controller for `thebees climb` (no Redis required)."""

from __future__ import annotations

import argparse
import collections
import contextlib
import dataclasses
import errno
import importlib.resources
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from thebees import climb, headroom, panel, run_cmd, spawn, staging, store, worker
from thebees import config as thebees_config

_WORKER_TOKEN_RE = re.compile(r"\{(?:GOAL|DIRECTION|UNIT|LANE|STRETCH|STANCE|KEEP)\}")
_ANTI_ANCHORING_STANCE = (
    "## Anti-anchoring stance\n\n"
    "Treat the incumbent implementation as a likely local optimum, not a blueprint to polish. "
    "Do not defer to its existing decomposition, data layout, or framing just because it already passes the gate. "
    "Explicitly challenge the incumbent's core mechanism and try a structurally different approach—keep only what "
    "the hard gate forces you to preserve."
)
_IGNORED_IPC_DIRS = frozenset({climb.OUTBOX_DIR_NAME, climb.INBOX_DIR_NAME})
_STOP_SENTINEL = "stop"
_HISTORY_FILE = "history.jsonl"
_PLAN_FILE = "plan.json"
_STATE_FILE = "state.json"
_POLL_BACKOFF_S = (0.1, 0.2, 0.5, 1.0, 2.0)
_MAX_LINE_READ_BYTES = 1 << 20
_MAX_META_BYTES = 4 * 1024 * 1024
_MAX_RECENT_STEPS = 12
_MAX_EVAL_SUMMARIES = 8
_NON_COORDINATOR_BLOCK_KINDS = frozenset({"auth", "billing", "plan"})
_SUBDIR_NAMES = ("best", "cache", "backend_state", "eval_runs", "logs", "staging", "referee_ws")
_SYMLINK_ERRNOS = (errno.ELOOP, errno.ENOTDIR)
_CLIMB_ENV_PREFIX = "THEBEES_CLIMB_"
_STUDIO_ENV_PREFIX = "CLIMB_STUDIO_"


def _load_prompt(name: str) -> str:
    return importlib.resources.files("thebees").joinpath("prompts", name).read_text(encoding="utf-8")


def _worker_stance(tier: str, stalls: int) -> str:
    if tier == "bold" or stalls > 0:
        return _ANTI_ANCHORING_STANCE
    return ""


def _render_worker_prompt(
    plan: climb.Plan,
    lane: str,
    stretch_line: str = "",
    *,
    tier: str = "",
    stalls: int = 0,
) -> str:
    template = _load_prompt("climb_worker.md")
    stance = _worker_stance(tier, stalls)
    replacements = {
        "{GOAL}": plan.goal,
        "{DIRECTION}": plan.direction,
        "{UNIT}": plan.unit or "score",
        "{LANE}": lane,
        "{STRETCH}": stretch_line,
        "{STANCE}": stance,
        "{KEEP}": "\n".join(plan.keep),
    }
    if not stretch_line:
        template = template.replace("{STRETCH}\n", "", 1)
    if not stance:
        template = template.replace("{STANCE}\n\n", "", 1)
    # Single-pass replacement avoids str.format brace hazards and cascading edits from goal text.
    return _WORKER_TOKEN_RE.sub(lambda m: replacements[m.group(0)], template)


def _dropped_host_env_keys() -> tuple[str, ...]:
    keys = {k for k in os.environ if k.startswith((_CLIMB_ENV_PREFIX, _STUDIO_ENV_PREFIX))}
    keys.update({"THEBEES_CLIMB_WS", "SSH_AUTH_SOCK"})
    return tuple(sorted(keys))


def _ensure_dir_nofollow(parent_path: str, name: str, mode: int = 0o700) -> str:
    parent_fd = os.open(parent_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        try:
            os.fchmod(child_fd, mode)
        finally:
            os.close(child_fd)
    finally:
        os.close(parent_fd)
    return os.path.join(parent_path, name)


def _open_climb_dir_nofollow(climb_id: str) -> str:
    cdir = climb.climb_dir(climb_id)
    parent = os.path.dirname(cdir)
    if not os.path.isdir(parent) or os.path.islink(parent):
        raise FileNotFoundError(f"climb {climb_id!r} not found")
    fd = os.open(cdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    os.close(fd)
    return cdir


def _atomic_write_json(dir_path: str, name: str, payload: Mapping[str, Any]) -> None:
    encoded = (json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    dir_fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp_name = f".{name}.{secrets.token_hex(6)}.tmp"
        staging.write_exclusive_nofollow(dir_fd, tmp_name, encoded, 0o600)
        try:
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)


def _read_json_nofollow(dir_path: str, name: str, *, max_bytes: int = _MAX_META_BYTES) -> dict[str, Any]:
    dir_fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        raw = staging.read_regular_nofollow(dir_fd, name, max_bytes=max_bytes)
    finally:
        os.close(dir_fd)
    data = climb._parse_strict_json(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{name} must be a JSON object")
    return data


def _append_history(cdir: str, entry: Mapping[str, Any]) -> None:
    line = (json.dumps(dict(entry), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    dir_fd = os.open(cdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        staging.append_nofollow(dir_fd, _HISTORY_FILE, line, mode=0o600)
    finally:
        os.close(dir_fd)


def _count_history_lines(cdir: str) -> int:
    dir_fd = os.open(cdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            raw = staging.read_regular_nofollow(dir_fd, _HISTORY_FILE, max_bytes=64 * 1024 * 1024)
        except FileNotFoundError:
            return 0
    finally:
        os.close(dir_fd)
    return sum(1 for line in raw.splitlines() if line.strip())


def _save_state(cdir: str, state: climb.ClimbState, meta: Mapping[str, Any]) -> None:
    state_dict = dataclasses.asdict(state)
    comp = state_dict.get("incumbent_complexity")
    if isinstance(comp, float) and math.isinf(comp):
        state_dict["incumbent_complexity"] = None
    _atomic_write_json(cdir, _STATE_FILE, {"state": state_dict, "meta": dict(meta)})


def _load_plan(cdir: str) -> climb.Plan:
    return climb.Plan.from_dict(_read_json_nofollow(cdir, _PLAN_FILE))


def _load_state(cdir: str) -> tuple[climb.ClimbState, dict[str, Any]]:
    data = _read_json_nofollow(cdir, _STATE_FILE)
    raw_state = data.get("state")
    raw_meta = data.get("meta")
    if not isinstance(raw_state, dict) or not isinstance(raw_meta, dict):
        raise ValueError("invalid state.json format")
    fields = {f.name for f in dataclasses.fields(climb.ClimbState)}
    kwargs = {k: v for k, v in raw_state.items() if k in fields}
    if kwargs.get("incumbent_complexity") is None:
        kwargs["incumbent_complexity"] = math.inf
    return climb.ClimbState(**kwargs), dict(raw_meta)


def _stage_keep_files(src_dir: str, dst_dir: str, keep: Sequence[str]) -> None:
    src_fd = os.open(src_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        dst_fd = os.open(dst_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for raw_rel in keep:
                rel = staging.validate_keep_path(raw_rel)
                staging.stage_regular_file_at(
                    src_fd, rel, dst_fd, max_bytes=climb.MAX_HASH_FILE_BYTES, replace=True,
                )
        finally:
            os.close(dst_fd)
    finally:
        os.close(src_fd)


def _swap_best_dir(cdir: str, snap_dir: str, keep: Sequence[str]) -> None:
    nonce = secrets.token_hex(6)
    new_best = os.path.join(cdir, f".best-new-{nonce}")
    old_best = os.path.join(cdir, f".best-old-{nonce}")
    os.mkdir(new_best, 0o700)
    try:
        _stage_keep_files(snap_dir, new_best, keep)
        best_dir = os.path.join(cdir, "best")
        had_best = os.path.lexists(best_dir)
        if had_best:
            os.replace(best_dir, old_best)
        try:
            os.replace(new_best, best_dir)
        except BaseException:
            if had_best and os.path.lexists(old_best):
                os.replace(old_best, best_dir)
            raise
    except BaseException:
        if os.path.isdir(new_best) and not os.path.islink(new_best):
            shutil.rmtree(new_best, ignore_errors=True)
        raise
    if os.path.isdir(old_best) and not os.path.islink(old_best):
        shutil.rmtree(old_best, ignore_errors=True)


def _remove_tree_safe(path: str, allowed_parent: str) -> None:
    parent_real = os.path.realpath(allowed_parent)
    abs_path = os.path.abspath(path)
    if os.path.realpath(os.path.dirname(abs_path)) != parent_real:
        return
    if os.path.islink(abs_path):
        with contextlib.suppress(OSError):
            os.unlink(abs_path)
        return
    if os.path.isdir(abs_path):
        shutil.rmtree(abs_path, ignore_errors=True)


def _parse_porcelain_z(raw: bytes) -> list[str]:
    entries = raw.split(b"\x00")
    changed: list[str] = []
    idx = 0
    while idx < len(entries):
        rec = entries[idx]
        idx += 1
        if not rec:
            continue
        if len(rec) < 4 or rec[2:3] != b" ":
            raise ValueError(f"unexpected git status entry: {rec!r}")
        xy = rec[:2].decode("ascii", errors="replace")
        path = rec[3:].decode("utf-8", errors="surrogateescape")
        changed.append(path)
        if "R" in xy or "C" in xy:
            if idx < len(entries) and entries[idx]:
                changed.append(entries[idx].decode("utf-8", errors="surrogateescape"))
            idx += 1
    return changed


def _is_ignored_ipc_path(norm_path: str) -> bool:
    top = norm_path.split("/", 1)[0]
    return top in _IGNORED_IPC_DIRS


def _normalize_rel_path(raw: str) -> str:
    if "\\" in raw:
        raise ValueError(f"backslash in path is forbidden: {raw!r}")
    parts = [p for p in raw.split("/") if p and p != "."]
    return "/".join(parts)


def _read_expected_worktree_gitdir(workspace: str) -> str:
    raw = staging.read_path_nofollow(os.path.join(workspace, ".git"), max_bytes=4096)
    text = raw.decode("utf-8", errors="strict").strip()
    if not text.startswith("gitdir: "):
        raise ValueError("worktree .git file missing gitdir pointer")
    target = text[len("gitdir: "):].strip()
    if not target or "\x00" in target or "\n" in target:
        raise ValueError("invalid worktree gitdir pointer")
    return os.path.abspath(target)


def _clean_git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_CONFIG", "GIT_ATTR"))
    }
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_ATTR_NOSYSTEM"] = "1"
    return env


def _verify_worktree_gitdir(
    workspace: str,
    expected_gitdir: str,
    *,
    expected_base_sha: str | None = None,
) -> None:
    actual = _read_expected_worktree_gitdir(workspace)
    if actual != os.path.abspath(expected_gitdir):
        raise ValueError("worktree .git pointer was modified")
    git_env = _clean_git_env()
    git_opts = ("--git-dir", expected_gitdir, "--work-tree", workspace, "-c", "core.attributesFile=/dev/null")
    cfg_res = panel.hardened_git(
        workspace,
        ["config", "--includes", "--name-only", "--get-regexp", r"^filter\."],
        timeout=10,
        git_options=git_opts,
        env=git_env,
    )
    if cfg_res.returncode == 0 and cfg_res.stdout.strip():
        raise ValueError("worktree git config contains forbidden filter.* entry")
    if cfg_res.returncode not in (0, 1):
        detail = store.terminal_line(cfg_res.stderr.decode("utf-8", errors="replace").strip())[:200]
        raise ValueError(f"git config filter check failed (rc={cfg_res.returncode}): {detail}")
    if expected_base_sha is not None:
        head_res = panel.hardened_git(
            workspace,
            ["rev-parse", "--verify", "HEAD"],
            timeout=10,
            git_options=git_opts,
            env=git_env,
        )
        if head_res.returncode != 0:
            raise ValueError("failed to verify worktree HEAD")
        actual_head = head_res.stdout.decode("utf-8", errors="replace").strip()
        if actual_head != expected_base_sha:
            raise ValueError(f"worktree HEAD moved from {expected_base_sha} to {actual_head}")


def check_git_keep_only(
    workspace: str,
    keep: Sequence[str],
    *,
    expected_gitdir: str | None = None,
    expected_base_sha: str | None = None,
) -> tuple[list[str], list[str]]:
    """Return `(changed_paths, violations)` from hardened git status (ignoring dropbox IPC dirs)."""
    git_env = _clean_git_env()
    git_opts: tuple[str, ...] = ("-c", "core.attributesFile=/dev/null")
    if expected_gitdir is not None:
        _verify_worktree_gitdir(workspace, expected_gitdir, expected_base_sha=expected_base_sha)
        git_opts = (
            "--git-dir", expected_gitdir,
            "--work-tree", workspace,
            "-c", "core.attributesFile=/dev/null",
        )
    res = panel.hardened_git(
        workspace,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        timeout=15,
        git_options=git_opts,
        env=git_env,
    )
    if res.returncode != 0:
        detail = store.terminal_line(res.stderr.decode("utf-8", errors="replace").strip())[:240]
        raise ValueError(f"git status failed: {detail}")
    raw_paths = _parse_porcelain_z(res.stdout)
    changed: list[str] = []
    backslash_violations: list[str] = []
    for raw in raw_paths:
        if "\\" in raw:
            backslash_violations.append(raw)
            continue
        norm = _normalize_rel_path(raw)
        if not norm or _is_ignored_ipc_path(norm):
            continue
        changed.append(norm)
    changed = sorted(set(changed))
    allowed = {staging.validate_keep_path(p) for p in keep}
    violations = sorted(set([p for p in changed if p not in allowed] + backslash_violations))
    return changed, violations


def check_spec_keep_only(workspace: str, keep: Sequence[str]) -> list[str]:
    allowed = {staging.validate_keep_path(p) for p in keep}
    violations: list[str] = []
    ws_abs = os.path.abspath(workspace)
    for ipc_dir in _IGNORED_IPC_DIRS:
        ipc_path = os.path.join(ws_abs, ipc_dir)
        if os.path.islink(ipc_path):
            violations.append(ipc_dir)
    for root, dirs, files in os.walk(ws_abs, followlinks=False):
        rel_root = os.path.relpath(root, ws_abs)
        if rel_root == ".":
            dirs[:] = [d for d in dirs if d not in _IGNORED_IPC_DIRS]
            for d in list(dirs):
                full_d = os.path.join(root, d)
                if os.path.islink(full_d):
                    violations.append(d)
                    dirs.remove(d)
        else:
            for d in list(dirs):
                full_d = os.path.join(root, d)
                if os.path.islink(full_d):
                    raw_d = os.path.join(rel_root, d)
                    violations.append(raw_d if "\\" in raw_d else _normalize_rel_path(raw_d))
                    dirs.remove(d)
        for name in files:
            raw_f = name if rel_root == "." else os.path.join(rel_root, name)
            if "\\" in raw_f:
                violations.append(raw_f)
                continue
            rel = name if rel_root == "." else _normalize_rel_path(raw_f)
            if rel not in allowed:
                violations.append(rel)
    return sorted(set(violations))


def _serialize_outcome(outcome: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in outcome.items():
        if key == "result" and isinstance(val, climb.EvalResult):
            out["result"] = climb._serialize_eval_result(val)
        elif key == "result" and val is None:
            out["result"] = None
        else:
            out[key] = val
    return out


def _backend_for(plan: climb.Plan) -> climb.EvalBackend:
    return climb.SubprocessBackend() if plan.backend_cmd else climb.LocalBackend()


def _parse_argv_option(tokens: Sequence[str] | None, json_str: str | None, label: str) -> list[str] | None:
    if tokens and json_str is not None:
        raise ValueError(f"specify either --{label} or --{label}-json, not both")
    if json_str is not None:
        parsed = climb._parse_strict_json(json_str.encode("utf-8"))
        return climb._validate_argv(parsed, f"{label}_argv")
    if tokens:
        return climb._validate_argv(list(tokens), f"{label}_argv")
    return None


def _pick_claude_seat(cfg: Mapping[str, Any], scores_map: Mapping[str, Any], blocked_seats: set[str]) -> str | None:
    seats = cfg.get("seats") or {}
    ranked: list[tuple[tuple[int, float], str]] = []
    for name, seat in seats.items():
        if not isinstance(seat, Mapping) or seat.get("kind") != "claude":
            continue
        if name in blocked_seats:
            continue
        rank = thebees_config.seat_rank(cfg, scores_map, name)
        if rank is None or rank is thebees_config.RESERVED:
            continue
        ranked.append((rank, name))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def _filter_worker_cfg(cfg: Mapping[str, Any], *, no_local: bool) -> dict[str, Any]:
    out = dict(cfg)
    if not no_local:
        return out
    seats = cfg.get("seats") or {}
    filtered_seats = {
        name: seat
        for name, seat in seats.items()
        if not (isinstance(seat, Mapping) and thebees_config.is_local(seat))
    }
    out["seats"] = filtered_seats
    local_cfg = out.get("local")
    if isinstance(local_cfg, Mapping):
        out["local"] = {**local_cfg, "roles": [], "bonus": 0}
    else:
        out["local"] = {"roles": [], "bonus": 0}
    return out


def _pick_worker_seat(cfg: Mapping[str, Any], scores_map: Mapping[str, Any], blocked_seats: set[str]) -> str | None:
    if not blocked_seats:
        return None
    seats = cfg.get("seats") or {}
    role_cfg = (cfg.get("roles") or {}).get("worker") or {}
    band = list(role_cfg.get("band") or seats.keys())
    ranked: list[tuple[tuple[int, float], str]] = []
    for name in band:
        if name in blocked_seats or not isinstance(seats.get(name), Mapping):
            continue
        rank = thebees_config.seat_rank(cfg, scores_map, name)
        if rank is None or rank is thebees_config.RESERVED:
            continue
        ranked.append((rank, name))
    if not ranked:
        return None
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[0][1]


def _parse_stretch_json(text: str, direction: str) -> tuple[float, str] | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        data = climb._parse_strict_json(raw.encode("utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data.keys()) != {"target", "direction"}:
        return None
    target = data["target"]
    target_dir = data["direction"]
    expected = "below" if direction == "minimize" else "above"
    if not climb._is_real_finite_number(target) or target_dir != expected:
        return None
    return float(target), target_dir


def _parse_referee_json(text: str) -> tuple[int, str, str] | None:
    raw = text.strip()
    if not raw:
        return None
    try:
        data = climb._parse_strict_json(raw.encode("utf-8"))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    score = data.get("plateau_score")
    decision = data.get("decision")
    reason = data.get("reason", "")
    if not climb._is_real_int(score) or not (0 <= score <= 100):
        return None
    if decision not in ("KEEP", "RESET"):
        return None
    if not isinstance(reason, str):
        return None
    return score, decision, store.terminal_line(reason)[:240]


def _safe_headroom_scores(cfg: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return dict(headroom.scores(cfg))
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        sys.stderr.write(f"thebees climb: headroom.scores failed: {store.terminal_line(exc)}\n")
        return {}


@dataclasses.dataclass
class _LegRuntime:
    leg_id: str
    slot_idx: int
    generation: int
    wave: int
    lane: str
    tier: str
    leg_ws: str
    log_path: str
    gitdir: str | None = None
    base_sha: str | None = None
    log_offset: int = 0
    log_buf: bytes = b""
    peak_context: int = 0
    last_referee_context: int = 0
    stall_steps: int = 0
    submissions: int = 0
    last_referee_submissions: int = 0
    queue_wait_s: float = 0.0
    referee_time_s: float = 0.0
    wait_started_at: float | None = None
    last_referee_active_s: float = 0.0
    active_wait_ticket_id: str | None = None
    pending_tickets: dict[str, tuple[str, float, bool]] = dataclasses.field(default_factory=dict)
    completed_outcomes: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    recent_steps: collections.deque[str] = dataclasses.field(default_factory=lambda: collections.deque(maxlen=_MAX_RECENT_STEPS))
    eval_summaries: collections.deque[str] = dataclasses.field(default_factory=lambda: collections.deque(maxlen=_MAX_EVAL_SUMMARIES))
    promoted_any: bool = False
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)


class ClimbController:
    """Runs 1..K isolated hillclimb legs against a single FIFO EvalQueue."""

    def __init__(
        self,
        climb_id: str,
        *,
        workers: int = 1,
        harness: str | None = None,
        no_local: bool = False,
        cfg: Mapping[str, Any] | None = None,
    ):
        if not climb._is_real_int(workers) or workers < 1:
            raise ValueError(f"workers must be an integer >= 1: {workers!r}")
        self.climb_id = climb.validate_climb_id(climb_id)
        self.workers = workers
        self.cdir = _open_climb_dir_nofollow(self.climb_id)
        self.plan = _load_plan(self.cdir)
        self.state, self.meta = _load_state(self.cdir)
        self.cfg = dict(thebees_config.load() if cfg is None else cfg)
        seats = self.cfg.get("seats") or {}
        if harness is not None:
            if not harness or harness not in seats or not isinstance(seats.get(harness), Mapping):
                raise ValueError(f"unknown seat for --harness: {harness!r}")
            if no_local and thebees_config.is_local(seats[harness]):
                raise ValueError(f"--harness {harness!r} is a local seat and conflicts with --no-local")
        self.worker_harness = harness or None
        self.no_local = bool(no_local)
        self.worker_cfg = _filter_worker_cfg(self.cfg, no_local=self.no_local)
        if self.no_local and not self.worker_cfg.get("seats"):
            raise ValueError("--no-local left no non-local seats configured")
        self.source_workspace = str(self.meta.get("source_workspace") or "")
        self.backend_fp = str(self.meta.get("backend_fp") or "")
        self._plan_hash = self.plan.plan_hash()
        self.stop_path = os.path.join(self.cdir, _STOP_SENTINEL)
        self.referee_ws = _ensure_dir_nofollow(self.cdir, "referee_ws", 0o700)
        self.cache = climb.EvalCache(os.path.join(self.cdir, "cache", "evals.jsonl"))
        self.backend = _backend_for(self.plan)
        self._state_lock = threading.Lock()
        self._dropbox_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._halt_reason = ""
        self._interrupted = False
        self._signal_num: int | None = None
        self._blocked_seats: set[str] = set()
        self._legs_launched = self.state.legs_completed
        self._trajectory: list[float] = []
        if self.state.incumbent_score is not None:
            self._trajectory.append(self.state.incumbent_score)
        self._active_legs: dict[str, _LegRuntime] = {}
        self._ticket_meta: dict[str, tuple[_LegRuntime, str, bool]] = {}
        self.queue = climb.EvalQueue(
            self.plan,
            self.state,
            self.backend,
            cache=self.cache,
            work_dir=os.path.join(self.cdir, "eval_runs"),
            backend_state_dir=os.path.join(self.cdir, "backend_state"),
            on_ticket_outcome=self._on_ticket_outcome,
        )
        self._dropbox = climb.DropboxServer(
            self._handle_dropbox_request,
            max_reqs_per_minute=240,
        )
        self._referee_prompt = _load_prompt("climb_referee.md")
        self._stretch_prompt = _load_prompt("climb_stretch.md")
        self._dropped_host_env = _dropped_host_env_keys()

    def _halt(self, reason: str) -> None:
        with self._state_lock:
            if not self._halt_reason:
                self._halt_reason = reason
            self.meta["last_stop_reason"] = self._halt_reason
        self._stop_event.set()

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        self._interrupted = True
        self._signal_num = signum

    def _snapshot_and_save(self) -> climb.ClimbState:
        snap = self.queue.snapshot_state()
        with self._state_lock:
            snap.legs_completed = self.state.legs_completed
            snap.consecutive_stalls = self.state.consecutive_stalls
            snap.started_at = self.state.started_at
            snap.slot_lanes = dict(self.state.slot_lanes)
            _save_state(self.cdir, snap, self.meta)
        return snap

    def _check_budget_and_claude(self) -> tuple[bool, str, str | None]:
        if self._stop_event.is_set():
            return False, self._halt_reason or "stopped", None
        if os.path.lexists(self.stop_path):
            return False, "stop_file", None
        snap = self.queue.snapshot_state()
        with self._state_lock:
            snap.legs_completed = self.state.legs_completed
            snap.started_at = self.state.started_at
        ok, reason = climb.check_headroom_budget(self.plan, snap)
        if not ok:
            return False, reason, None
        scores_map = _safe_headroom_scores(self.cfg)
        with self._state_lock:
            blocked = set(self._blocked_seats)
        claude_seat = _pick_claude_seat(self.cfg, scores_map, blocked)
        if claude_seat is None:
            return False, "claude_unavailable_for_zero_tools", None
        return True, "ok", claude_seat

    def _stage_leg_workspace(self, leg_id: str) -> tuple[str, str | None, str | None]:
        staging_root = _ensure_dir_nofollow(self.cdir, "staging", 0o700)
        leg_ws = os.path.join(staging_root, leg_id)
        gitdir: str | None = None
        base_sha: str | None = None
        if self.plan.mode == "git":
            if not self.source_workspace or not os.path.isdir(self.source_workspace):
                raise RuntimeError("source_workspace missing for git mode")
            res = panel.hardened_git(
                self.source_workspace,
                ["worktree", "add", "--detach", leg_ws, self.plan.base_ref],
                timeout=60,
                env=_clean_git_env(),
            )
            if res.returncode != 0:
                detail = store.terminal_line(res.stderr.decode("utf-8", errors="replace").strip())[:240]
                raise RuntimeError(f"git worktree add failed: {detail}")
        else:
            os.mkdir(leg_ws, 0o700)
        try:
            if self.plan.mode == "git":
                gitdir = _read_expected_worktree_gitdir(leg_ws)
                head_res = panel.hardened_git(
                    leg_ws,
                    ["rev-parse", "--verify", "HEAD"],
                    timeout=10,
                    git_options=("--git-dir", gitdir, "--work-tree", leg_ws, "-c", "core.attributesFile=/dev/null"),
                    env=_clean_git_env(),
                )
                if head_res.returncode != 0:
                    raise RuntimeError("failed to resolve worktree HEAD SHA")
                base_sha = head_res.stdout.decode("utf-8", errors="replace").strip()
            best_dir = os.path.join(self.cdir, "best")
            _stage_keep_files(best_dir, leg_ws, self.plan.keep)
            _ensure_dir_nofollow(leg_ws, climb.OUTBOX_DIR_NAME, 0o700)
            _ensure_dir_nofollow(leg_ws, climb.INBOX_DIR_NAME, 0o700)
        except BaseException:
            self._cleanup_leg_workspace(leg_ws)
            raise
        return leg_ws, gitdir, base_sha

    def _cleanup_leg_workspace(self, leg_ws: str) -> None:
        staging_root = os.path.join(self.cdir, "staging")
        if self.plan.mode == "git" and self.source_workspace and os.path.isdir(self.source_workspace):
            if os.path.isdir(leg_ws) and not os.path.islink(leg_ws):
                git_env = _clean_git_env()
                panel.hardened_git(
                    self.source_workspace,
                    ["worktree", "remove", "--force", leg_ws],
                    timeout=30,
                    env=git_env,
                )
                panel.hardened_git(self.source_workspace, ["worktree", "prune"], timeout=15, env=git_env)
        _remove_tree_safe(leg_ws, staging_root)

    def _handle_dropbox_request(self, leg_id: str, _req_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        leg = self._active_legs.get(leg_id)
        if leg is None:
            return {"status": "error", "error": "inactive leg"}
        op = payload.get("op", "submit")
        if op == "status":
            tid = payload.get("ticket_id")
            if not isinstance(tid, str) or not climb.CLIMB_ID_RE.fullmatch(tid):
                return {"status": "error", "error": "invalid ticket_id"}
            with leg.lock:
                if tid in leg.completed_outcomes:
                    return leg.completed_outcomes[tid]
                if tid in leg.pending_tickets:
                    return {"status": "pending", "ticket_id": tid}
            return {"status": "unknown_ticket", "ticket_id": tid}
        if op != "submit":
            return {"status": "error", "error": f"unknown op: {store.terminal_line(op)[:64]}"}

        want_wait = bool(payload.get("wait", False))
        try:
            if self.plan.mode == "git":
                if leg.gitdir is None:
                    raise ValueError("missing expected worktree gitdir")
                _, violations = check_git_keep_only(
                    leg.leg_ws, self.plan.keep, expected_gitdir=leg.gitdir, expected_base_sha=leg.base_sha,
                )
            else:
                violations = check_spec_keep_only(leg.leg_ws, self.plan.keep)
        except (OSError, ValueError) as exc:
            return {"status": "invalid_candidate", "gate_failures": ["status_error"], "detail": store.terminal_line(exc)[:240]}
        if violations:
            return {
                "status": "invalid_candidate",
                "gate_failures": ["edit_outside_keep"],
                "detail": f"edits outside --keep: {', '.join(violations[:10])}",
            }

        snap_root = _ensure_dir_nofollow(self.cdir, "eval_runs", 0o700)
        snap_dir = os.path.join(snap_root, f"cand-{secrets.token_hex(6)}")
        os.mkdir(snap_dir, 0o700)
        try:
            _stage_keep_files(leg.leg_ws, snap_dir, self.plan.keep)
            cand_sha = climb.hash_candidate_files(snap_dir, self.plan.keep)
        except (OSError, ValueError) as exc:
            _remove_tree_safe(snap_dir, snap_root)
            return {"status": "invalid_candidate", "gate_failures": ["stage_error"], "detail": store.terminal_line(exc)[:240]}

        ck = climb.cache_key(self._plan_hash, self.plan.base_ref, self.backend_fp, cand_sha)
        ticket_id = f"s-{secrets.token_hex(8)}"
        backend_state_key = f"c-{ck[:20]}"
        ticket = climb.EvalTicket(
            ticket_id=ticket_id,
            leg_id=leg_id,
            generation=leg.generation,
            candidate_dir=snap_dir,
            candidate_sha256=cand_sha,
            cache_key=ck,
            backend_state_key=backend_state_key,
        )
        with self._state_lock:
            self._ticket_meta[ticket_id] = (leg, snap_dir, want_wait)
        with leg.lock:
            prev_active_wait = leg.active_wait_ticket_id
            prev_wait_started = leg.wait_started_at
            leg.pending_tickets[ticket_id] = (snap_dir, time.monotonic(), want_wait)
            if want_wait:
                leg.active_wait_ticket_id = ticket_id
                if leg.wait_started_at is None:
                    leg.wait_started_at = time.monotonic()
        reply = self.queue.enqueue(ticket)
        status = reply.get("status")
        if status != "queued":
            with self._state_lock:
                self._ticket_meta.pop(ticket_id, None)
            with leg.lock:
                leg.pending_tickets.pop(ticket_id, None)
                if want_wait and leg.active_wait_ticket_id == ticket_id:
                    if prev_active_wait is None or prev_active_wait in leg.pending_tickets:
                        leg.active_wait_ticket_id = prev_active_wait
                        leg.wait_started_at = prev_wait_started
                    else:
                        leg.active_wait_ticket_id = None
                        leg.wait_started_at = None
            _remove_tree_safe(snap_dir, snap_root)
            if status == "ticket_busy":
                return {
                    "status": "queue_full",
                    "reason": "identical candidate already in flight",
                    "retry_after_s": reply.get("retry_after_s", self.queue.retry_after_s),
                }
            return reply

        with leg.lock:
            leg.submissions += 1
        return {"status": "queued", "ticket_id": ticket_id, "position": reply.get("position", 1)}

    def _clear_leg_wait(self, leg: _LegRuntime, tid: str, want_wait: bool) -> None:
        leg.pending_tickets.pop(tid, None)
        if want_wait and leg.active_wait_ticket_id == tid:
            if leg.wait_started_at is not None:
                leg.queue_wait_s += max(0.0, time.monotonic() - leg.wait_started_at)
                leg.wait_started_at = None
            leg.active_wait_ticket_id = None

    def _on_ticket_outcome(self, ticket: climb.EvalTicket, outcome: dict[str, Any]) -> None:
        tid = ticket.ticket_id
        with self._state_lock:
            meta_entry = self._ticket_meta.pop(tid, None)
        if meta_entry is None:
            return
        leg, snap_dir, want_wait = meta_entry
        snap_root = os.path.join(self.cdir, "eval_runs")
        serialized = _serialize_outcome(outcome)
        promoted = bool(outcome.get("promoted"))
        outcome_failed = False
        try:
            with self._state_lock:
                if promoted and ticket.candidate_sha256 == self.queue.state.incumbent_sha256:
                    _swap_best_dir(self.cdir, snap_dir, self.plan.keep)
                    score = outcome.get("confirmed_score")
                    if score is None and isinstance(outcome.get("result"), climb.EvalResult):
                        score = outcome["result"].score
                    if score is not None:
                        self._trajectory.append(float(score))
                _append_history(
                    self.cdir,
                    {
                        "ts": time.time(),
                        "event": "eval",
                        "leg_id": leg.leg_id,
                        "slot": leg.slot_idx,
                        "wave": leg.wave,
                        "lane": leg.lane,
                        "tier": leg.tier,
                        **serialized,
                    },
                )
        except Exception as exc:
            outcome_failed = True
            self._halt(f"outcome_failed: {store.terminal_line(exc)[:160]}")
            raise
        finally:
            _remove_tree_safe(snap_dir, snap_root)
            with leg.lock:
                self._clear_leg_wait(leg, tid, want_wait)
                if outcome_failed:
                    leg.completed_outcomes[tid] = {"status": "infra_error", "ticket_id": tid, "reason": "outcome_failed"}
                else:
                    leg.completed_outcomes[tid] = serialized
        self._snapshot_and_save()

        res_obj = outcome.get("result")
        res_score = res_obj.score if isinstance(res_obj, climb.EvalResult) else None
        summary = climb.redact_for_referee(
            f"status={outcome.get('status')} score={res_score} cache={outcome.get('cache_hit', False)} "
            f"promoted={promoted} reason={outcome.get('reason', '')}"
        )
        with leg.lock:
            leg.eval_summaries.append(summary)
            if promoted:
                leg.promoted_any = True
        if outcome.get("status") == "circuit_open" or outcome.get("circuit_open"):
            self._halt("circuit_open")

    def _drain_finished_tickets(self, leg: _LegRuntime, *, wait_s: float = 0.0) -> None:
        with leg.lock:
            pending_items = list(leg.pending_tickets.items())
        for tid, (_snap_dir, _started, want_wait) in pending_items:
            outcome = self.queue.wait(tid, timeout_s=wait_s)
            if outcome.get("status") == "pending":
                continue
            with self._state_lock:
                still_tracked = tid in self._ticket_meta
            if still_tracked:
                self._on_ticket_outcome(
                    climb.EvalTicket(
                        ticket_id=tid,
                        leg_id=leg.leg_id,
                        generation=leg.generation,
                        candidate_dir="",
                        candidate_sha256="",
                        cache_key="",
                    ),
                    outcome,
                )
            else:
                with leg.lock:
                    self._clear_leg_wait(leg, tid, want_wait)
            if outcome.get("status") == "circuit_open" or outcome.get("circuit_open"):
                self._halt("circuit_open")

    def _tail_leg_log(self, leg: _LegRuntime) -> None:
        if not leg.log_path or not os.path.exists(leg.log_path):
            return
        try:
            fd = os.open(leg.log_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return
            os.lseek(fd, leg.log_offset, os.SEEK_SET)
            chunk = os.read(fd, _MAX_LINE_READ_BYTES)
            leg.log_offset += len(chunk)
        except OSError:
            return
        finally:
            os.close(fd)
        if not chunk:
            return
        data = leg.log_buf + chunk
        if b"\n" not in data:
            leg.log_buf = data[-_MAX_LINE_READ_BYTES:]
            return
        head, tail = data.rsplit(b"\n", 1)
        leg.log_buf = tail[-_MAX_LINE_READ_BYTES:]
        for raw_line in head.splitlines():
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text.startswith("{"):
                continue
            try:
                obj = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue
            ctx = worker.call_context_of(obj)
            if ctx is not None and ctx > leg.peak_context:
                leg.peak_context = ctx
            msg_type = obj.get("type")
            if msg_type:
                leg.recent_steps.append(climb.redact_for_referee(str(msg_type), max_chars=80))

    def _invoke_zero_tools(self, prompt: str, system_prompt: str, *, claude_seat: str | None = None) -> tuple[str | None, bool]:
        """Call a zero-tools Claude seat; returns `(text, exhausted)`."""
        seat = claude_seat
        if seat is None:
            scores_map = _safe_headroom_scores(self.cfg)
            with self._state_lock:
                blocked = set(self._blocked_seats)
            seat = _pick_claude_seat(self.cfg, scores_map, blocked)
            if seat is None:
                self._halt("claude_unavailable_for_zero_tools")
                return None, True
        res = run_cmd.invoke_oneshot(
            prompt,
            "verifier",
            self.referee_ws,
            system_prompt=system_prompt,
            harness=seat,
            zero_tools=True,
            record_blocks=False,
            env_drop=self._dropped_host_env,
            timeout_s=60.0,
            cfg=self.cfg,
        )
        if res.block_kind in _NON_COORDINATOR_BLOCK_KINDS:
            with self._state_lock:
                self._blocked_seats.add(seat)
            scores_after = _safe_headroom_scores(self.cfg)
            with self._state_lock:
                blocked_after = set(self._blocked_seats)
            if _pick_claude_seat(self.cfg, scores_after, blocked_after) is None:
                self._halt("claude_unavailable_for_zero_tools")
                return None, True
            return None, False
        text = (res.parsed.get("text") or res.stdout or "").strip()
        return text, False

    def _generate_stretch_line(self, lane: str, tier: str, claude_seat: str) -> str:
        with self._state_lock:
            traj = list(self._trajectory[-20:])
        prompt = climb.redact_for_referee(
            json.dumps(
                {
                    "task": self.plan.goal,
                    "direction": self.plan.direction,
                    "unit": self.plan.unit,
                    "lane": lane,
                    "tier": tier,
                    "trajectory": traj,
                },
                separators=(",", ":"),
            ),
            max_chars=2000,
        )
        text, _exhausted = self._invoke_zero_tools(prompt, self._stretch_prompt, claude_seat=claude_seat)
        if not text:
            return ""
        parsed = _parse_stretch_json(text, self.plan.direction)
        if parsed is None:
            return ""
        target, t_dir = parsed
        unit_suffix = f" {self.plan.unit}" if self.plan.unit else ""
        return f"Stretch target: {t_dir} {target:g}{unit_suffix}"

    def _run_referee(self, leg: _LegRuntime) -> bool | str:
        digest = json.dumps(
            {
                "lane": climb.redact_for_referee(leg.lane, max_chars=48),
                "submissions": leg.submissions,
                "recent_steps": list(leg.recent_steps),
                "evaluations": list(leg.eval_summaries),
            },
            separators=(",", ":"),
        )
        text, exhausted = self._invoke_zero_tools(
            climb.redact_for_referee(digest, max_chars=3000),
            self._referee_prompt,
        )
        if exhausted:
            return True
        if not text:
            return False
        verdict = _parse_referee_json(text)
        if verdict is None:
            return False
        plateau_score, decision, reason = verdict
        should_reset = decision == "RESET" and plateau_score >= self.plan.plateau_threshold
        with self._state_lock:
            _append_history(
                self.cdir,
                {
                    "ts": time.time(),
                    "event": "referee",
                    "leg_id": leg.leg_id,
                    "plateau_score": plateau_score,
                    "decision": decision,
                    "reset": should_reset,
                    "reason": reason,
                },
            )
        if should_reset:
            return True
        if leg.stall_steps < self.plan.max_stall_headroom_steps:
            leg.stall_steps += 1
        return run_cmd.POLL_KEEP

    def _on_poll_leg(self, leg: _LegRuntime, _log_path: str, _bytes_written: int, elapsed_s: float) -> bool | str:
        if self._stop_event.is_set() or os.path.lexists(self.stop_path):
            return True
        if self.queue.snapshot_state().circuit_open:
            self._halt("circuit_open")
            return True
        try:
            self._tail_leg_log(leg)
            self._drain_finished_tickets(leg, wait_s=0.0)
            with self._dropbox_lock:
                self._dropbox.poll_once(leg.leg_id, leg.leg_ws)
        except (OSError, ValueError) as exc:
            self._halt(f"poll_failed: {store.terminal_line(exc)[:160]}")
            return True
        with leg.lock:
            active_wait = leg.active_wait_ticket_id is not None
            current_wait_s = (time.monotonic() - leg.wait_started_at) if leg.wait_started_at is not None else 0.0
            active_s = max(0.0, elapsed_s - leg.queue_wait_s - current_wait_s - leg.referee_time_s)
            ctx_threshold = self.plan.context_delta_tokens + leg.stall_steps * self.plan.stall_headroom_step
            ctx_hit = leg.peak_context > 0 and (leg.peak_context - leg.last_referee_context) >= ctx_threshold
            sub_hit = (leg.submissions - leg.last_referee_submissions) >= self.plan.leg_max_submissions
            quiet_hit = (active_s - leg.last_referee_active_s) >= self.plan.leg_quiet_timeout_secs
            if active_wait or not (ctx_hit or sub_hit or quiet_hit):
                return False
            leg.last_referee_context = leg.peak_context
            leg.last_referee_submissions = leg.submissions
            leg.last_referee_active_s = active_s
        ref_started = time.monotonic()
        try:
            verdict = self._run_referee(leg)
        except Exception as exc:
            self._halt(f"referee_failed: {store.terminal_line(exc)[:160]}")
            return True
        finally:
            with leg.lock:
                leg.referee_time_s += max(0.0, time.monotonic() - ref_started)
        if verdict is True:
            return True
        return run_cmd.POLL_KEEP if quiet_hit else False

    def _build_cache_env(self, slot_idx: int) -> tuple[bool, str | None, dict[str, str]]:
        if self.plan.build_cache == "per-slot":
            cache_root = _ensure_dir_nofollow(self.cdir, "slot_cache", 0o700)
            slot_dir = _ensure_dir_nofollow(cache_root, f"slot-{slot_idx}", 0o700)
            return False, slot_dir, {"CARGO_TARGET_DIR": slot_dir}
        return True, None, {"THEBEES_NO_BUILD_CACHE": "1"}

    def _run_slot(self, slot_idx: int) -> None:
        generation = 0
        while not self._stop_event.is_set():
            try:
                ok, reason, claude_seat = self._check_budget_and_claude()
                if not ok:
                    self._halt(reason)
                    return
                assert claude_seat is not None
                with self._state_lock:
                    if self._legs_launched >= self.plan.max_legs:
                        return
                    leg_num = self._legs_launched
                    self._legs_launched += 1
                    wave = leg_num // self.workers
                    stalls = self.state.consecutive_stalls
                    has_incumbent = self.state.incumbent_score is not None
                generation += 1
                lane, tier = climb.assign_lane_and_tier(slot_idx, self.workers, wave, stalls, self.plan.lanes)
                leg_id = f"leg-{leg_num:03d}-s{slot_idx}-{secrets.token_hex(3)}"
                with self._state_lock:
                    self.state.slot_lanes[str(slot_idx)] = lane

                stretch_line = ""
                if has_incumbent:
                    stretch_line = self._generate_stretch_line(lane, tier, claude_seat)
                    if self._stop_event.is_set():
                        return

                leg_ws, gitdir, base_sha = self._stage_leg_workspace(leg_id)

                log_dir = _ensure_dir_nofollow(self.cdir, "logs", 0o700)
                leg = _LegRuntime(
                    leg_id=leg_id,
                    slot_idx=slot_idx,
                    generation=generation,
                    wave=wave,
                    lane=lane,
                    tier=tier,
                    leg_ws=leg_ws,
                    log_path=os.path.join(log_dir, f"{leg_id}.jsonl"),
                    gitdir=gitdir,
                    base_sha=base_sha,
                )
                self._active_legs[leg_id] = leg
                prompt = _render_worker_prompt(
                    self.plan,
                    lane,
                    stretch_line,
                    tier=tier,
                    stalls=stalls,
                )
                no_cache, cargo_dir, cache_env = self._build_cache_env(slot_idx)
                env_extra = {"THEBEES_CLIMB_WS": leg_ws, **cache_env}
                with self._state_lock:
                    blocked = set(self._blocked_seats)
                worker_harness: str | None = self.worker_harness
                if worker_harness is not None:
                    if worker_harness in blocked:
                        self._active_legs.pop(leg_id, None)
                        self._cleanup_leg_workspace(leg_ws)
                        self._halt("all_worker_seats_blocked")
                        return
                elif blocked:
                    worker_harness = _pick_worker_seat(self.worker_cfg, _safe_headroom_scores(self.worker_cfg), blocked)
                    if worker_harness is None:
                        self._active_legs.pop(leg_id, None)
                        self._cleanup_leg_workspace(leg_ws)
                        self._halt("all_worker_seats_blocked")
                        return
                leg_halted_on_block = False
                try:
                    res = run_cmd.invoke_oneshot(
                        prompt,
                        "worker",
                        leg_ws,
                        harness=worker_harness,
                        no_build_cache=no_cache,
                        cargo_target_dir=cargo_dir,
                        record_blocks=False,
                        env_drop=self._dropped_host_env,
                        env_extra=env_extra,
                        timeout_s=self.plan.leg_quiet_timeout_secs,
                        hard_timeout_s=self.plan.leg_hard_timeout_secs,
                        stream_log_path=leg.log_path,
                        on_poll=lambda lp, bw, el, _leg=leg: self._on_poll_leg(_leg, lp, bw, el),
                        extend_timeout_fn=lambda _leg=leg: _leg.active_wait_ticket_id is not None,
                        cfg=self.worker_cfg,
                    )
                    if res.block_kind in _NON_COORDINATOR_BLOCK_KINDS:
                        with self._state_lock:
                            self._blocked_seats.add(res.seat_name)
                            _append_history(
                                self.cdir,
                                {
                                    "ts": time.time(),
                                    "event": "slot_blocked",
                                    "leg_id": leg_id,
                                    "slot": slot_idx,
                                    "seat": res.seat_name,
                                    "block_kind": res.block_kind,
                                },
                            )
                        leg_halted_on_block = True
                finally:
                    self.queue.cancel_leg_unstarted(leg_id, generation)
                    drain_wait = 5.0 if self._interrupted else min(self.plan.eval_timeout_secs + 5.0, 60.0)
                    self._drain_finished_tickets(leg, wait_s=drain_wait)
                    self._active_legs.pop(leg_id, None)
                    self._cleanup_leg_workspace(leg_ws)
                    with self._state_lock:
                        self.state.legs_completed += 1
                        if leg.promoted_any:
                            self.state.consecutive_stalls = 0
                        else:
                            self.state.consecutive_stalls += 1
                    self._snapshot_and_save()
                if leg_halted_on_block:
                    return
            except Exception as exc:
                self._halt(f"slot_failed: {store.terminal_line(exc)[:160]}")
                return

    def _run_heldout_once(self) -> dict[str, Any] | None:
        if not self.plan.heldout_argv:
            return None
        best_dir = os.path.join(self.cdir, "best")
        if not os.path.isdir(best_dir):
            return None
        eval_res = _evaluate_best_dir(self.cdir, self.plan, heldout=True, backend_fp=self.backend_fp)
        with self._state_lock:
            self.meta["heldout_result"] = eval_res
            _append_history(self.cdir, {"ts": time.time(), "event": "heldout", **eval_res})
        self._snapshot_and_save()
        return eval_res

    def run(self) -> dict[str, Any]:
        with staging.flock_dir_bounded(self.cdir, timeout_s=0.0):
            if os.path.lexists(self.stop_path):
                self._halt("stop_file")
                with contextlib.suppress(OSError):
                    os.unlink(self.stop_path)
                self._snapshot_and_save()
                return self._summary()
            with self._state_lock:
                if self.state.started_at is None:
                    self.state.started_at = time.time()
            self._snapshot_and_save()
            prev_handlers: dict[int, Any] = {}
            is_main = threading.current_thread() is threading.main_thread()
            if is_main:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    prev_handlers[sig] = signal.signal(sig, self._handle_signal)
            self.queue.start()
            try:
                threads = [
                    threading.Thread(target=self._run_slot, args=(idx,), name=f"climb-slot-{idx}")
                    for idx in range(self.workers)
                ]
                for t in threads:
                    t.start()
                signaled = False
                while any(t.is_alive() for t in threads):
                    if self._interrupted and not signaled:
                        signaled = True
                        self._halt(f"signal_{self._signal_num or signal.SIGTERM}")
                        self.queue.cancel_active()
                    for t in threads:
                        t.join(timeout=0.05)
            finally:
                idle_ok = True
                if not self._interrupted:
                    idle_bound = self.plan.eval_timeout_secs * (1 + self.plan.confirm_runs)
                    idle_ok = self.queue.drain_idle(timeout_s=idle_bound)
                if not idle_ok or self._interrupted:
                    self.queue.cancel_active()
                self.queue.stop(timeout_s=10.0)
                if is_main:
                    for sig, handler in prev_handlers.items():
                        signal.signal(sig, handler)
                with contextlib.suppress(OSError):
                    os.unlink(self.stop_path)
            if not self._interrupted and self.queue.is_idle():
                self._run_heldout_once()
            self._snapshot_and_save()
            return self._summary()

    def _summary(self) -> dict[str, Any]:
        snap = self.queue.snapshot_state()
        with self._state_lock:
            return {
                "climb_id": self.climb_id,
                "stop_reason": self._halt_reason or self.meta.get("last_stop_reason") or "completed",
                "legs_completed": self.state.legs_completed,
                "gpu_evals_used": snap.gpu_evals_used,
                "incumbent_score": snap.incumbent_score,
                "peak_raw_score": snap.peak_raw_score,
                "incumbent_leg": snap.incumbent_leg,
                "circuit_open": snap.circuit_open,
                "heldout_result": self.meta.get("heldout_result"),
            }


def _evaluate_best_dir(cdir: str, plan: climb.Plan, *, heldout: bool, backend_fp: str) -> dict[str, Any]:
    if heldout and not plan.heldout_argv:
        raise ValueError("plan has no heldout_argv configured")
    best_dir = os.path.join(cdir, "best")
    staging_root = _ensure_dir_nofollow(cdir, "staging", 0o700)
    eval_ws = os.path.join(staging_root, f"eval-{secrets.token_hex(6)}")
    os.mkdir(eval_ws, 0o700)
    run_root = _ensure_dir_nofollow(cdir, "eval_runs", 0o700)
    run_dir = os.path.join(run_root, f"manual-{secrets.token_hex(6)}")
    os.mkdir(run_dir, 0o700)
    bstate_dir = _ensure_dir_nofollow(cdir, "backend_state", 0o700)
    try:
        _stage_keep_files(best_dir, eval_ws, plan.keep)
        cand_sha = climb.hash_candidate_files(eval_ws, plan.keep)
        ck = climb.cache_key(plan.plan_hash(), plan.base_ref, backend_fp, cand_sha)
        ticket = climb.EvalTicket(
            ticket_id=f"e-{ck[:20]}",
            leg_id="heldout" if heldout else "eval",
            generation=0,
            candidate_dir=eval_ws,
            candidate_sha256=cand_sha,
            cache_key=ck,
            backend_state_key=f"e-{ck[:20]}",
        )
        run_plan = dataclasses.replace(plan, eval_argv=list(plan.heldout_argv)) if heldout else plan
        backend: climb.EvalBackend = climb.LocalBackend() if heldout else _backend_for(plan)
        bstate_path = os.path.join(bstate_dir, f"{ticket.ticket_id}-r0.json")
        result = backend.run(
            ticket,
            run_plan,
            os.path.join(run_dir, "result.json"),
            os.path.join(run_dir, "cancel"),
            bstate_path,
        )
        return {
            "heldout": heldout,
            "ticket_id": ticket.ticket_id,
            "candidate_sha256": cand_sha,
            "result": climb._serialize_eval_result(result),
        }
    finally:
        _remove_tree_safe(eval_ws, staging_root)
        _remove_tree_safe(run_dir, run_root)


def _cmd_init(args: argparse.Namespace) -> int:
    if (refused := spawn.refuse_if_worker("climb init")) is not None:
        return refused
    try:
        cid = climb.validate_climb_id(args.id)
        eval_argv = _parse_argv_option(args.eval, args.eval_json, "eval")
        if not eval_argv:
            raise ValueError("require --eval (repeatable) or --eval-json")
        backend_cmd = _parse_argv_option(args.backend_cmd, args.backend_cmd_json, "backend-cmd")
        fingerprint_cmd = _parse_argv_option(args.fingerprint_cmd, args.fingerprint_cmd_json, "fingerprint-cmd")
        heldout_argv = _parse_argv_option(args.heldout, args.heldout_json, "heldout")
        ws = os.path.abspath(args.workspace)
        if os.path.islink(ws) or not os.path.isdir(ws):
            raise ValueError(f"workspace is not a real directory: {ws!r}")
        mode = args.mode or ("git" if os.path.lexists(os.path.join(ws, ".git")) else "spec")
        if args.base_ref:
            base_ref = args.base_ref
        elif mode == "git":
            res = panel.hardened_git(ws, ["rev-parse", "--verify", "HEAD"], timeout=15)
            if res.returncode != 0:
                raise ValueError("could not resolve HEAD; pass --base-ref explicitly")
            base_ref = res.stdout.decode("utf-8", errors="replace").strip()
        else:
            base_ref = "spec"
        direction = "minimize" if args.min else "maximize"
        plan = climb.Plan(
            climb_id=cid,
            goal=args.goal,
            mode=mode,
            base_ref=base_ref,
            keep=list(args.keep),
            eval_argv=eval_argv,
            direction=direction,
            backend_cmd=backend_cmd,
            fingerprint_cmd=fingerprint_cmd,
            heldout_argv=heldout_argv,
            unit=args.unit,
            jitter_floor=args.jitter_floor,
            confirm_runs=args.confirm_runs,
            confirm_agg=args.confirm_agg,
            lanes=list(args.lane or []),
            max_legs=args.max_legs,
            max_gpu_evals=args.max_gpu_evals,
            max_wall_minutes=args.max_wall_minutes,
            max_evals_per_hour=args.max_evals_per_hour,
            max_queued=args.max_queued,
            infra_error_limit=args.infra_error_limit,
            eval_timeout_secs=args.eval_timeout,
            leg_max_submissions=args.leg_max_submissions,
            leg_quiet_timeout_secs=args.leg_quiet_timeout,
            leg_hard_timeout_secs=args.leg_hard_timeout,
            context_delta_tokens=args.context_delta_tokens,
            plateau_threshold=args.plateau_threshold,
            build_cache=args.build_cache,
        ).validate()
        if plan.max_gpu_evals < plan.confirm_runs:
            raise ValueError(
                f"max_gpu_evals ({plan.max_gpu_evals}) must be >= confirm_runs ({plan.confirm_runs})"
            )
        climbs_root = os.path.join(store.state_root(), climb.CLIMBS_ROOT_NAME)
        os.makedirs(store.state_root(), mode=0o700, exist_ok=True)
        _ensure_dir_nofollow(store.state_root(), climb.CLIMBS_ROOT_NAME, 0o700)
        cdir = climb.climb_dir(cid)
        if os.path.islink(cdir):
            raise ValueError(f"climb dir is a symlink: {cdir!r}")
        _ensure_dir_nofollow(climbs_root, cid, 0o700)
        with staging.flock_dir_bounded(cdir, timeout_s=10.0):
            if os.path.exists(os.path.join(cdir, _PLAN_FILE)):
                raise ValueError(f"climb {cid!r} already exists")
            for sub in _SUBDIR_NAMES:
                _ensure_dir_nofollow(cdir, sub, 0o700)

            best_dir = os.path.join(cdir, "best")
            _stage_keep_files(ws, best_dir, plan.keep)
            cand_sha = climb.hash_candidate_files(best_dir, plan.keep)
            backend_fp = climb.compute_backend_fingerprint(plan, ws)
            _atomic_write_json(cdir, _PLAN_FILE, plan.to_dict())

            state = climb.ClimbState(incumbent_sha256=cand_sha)
            cache = climb.EvalCache(os.path.join(cdir, "cache", "evals.jsonl"))
            queue = climb.EvalQueue(
                plan,
                state,
                _backend_for(plan),
                cache=cache,
                work_dir=os.path.join(cdir, "eval_runs"),
                backend_state_dir=os.path.join(cdir, "backend_state"),
            )
            ck = climb.cache_key(plan.plan_hash(), plan.base_ref, backend_fp, cand_sha)
            ticket = climb.EvalTicket(
                ticket_id=f"c-{ck[:20]}",
                leg_id="baseline",
                generation=0,
                candidate_dir=best_dir,
                candidate_sha256=cand_sha,
                cache_key=ck,
                backend_state_key=f"c-{ck[:20]}",
            )
            queue.enqueue(ticket)
            outcome = queue.run_one() or {"status": "infra_error", "reason": "no baseline outcome"}
            meta = {
                "source_workspace": ws,
                "backend_fp": backend_fp,
                "baseline_status": outcome.get("status"),
                "baseline_score": outcome.get("confirmed_score"),
                "heldout_result": None,
                "last_stop_reason": "",
            }
            _save_state(cdir, state, meta)
            _append_history(cdir, {"ts": time.time(), "event": "baseline", **_serialize_outcome(outcome)})
        output = {
            "climb_id": cid,
            "climb_dir": cdir,
            "mode": plan.mode,
            "base_ref": plan.base_ref,
            "incumbent_score": state.incumbent_score,
            "baseline_status": outcome.get("status"),
            "gpu_evals_used": state.gpu_evals_used,
        }
        print(json.dumps(output))
        return 0 if (outcome.get("status") == "ok" and state.incumbent_score is not None) else 1
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        sys.stderr.write(f"thebees climb init: {store.terminal_line(exc)}\n")
        return 2


def _cmd_run(args: argparse.Namespace) -> int:
    if (refused := spawn.refuse_if_worker("climb run")) is not None:
        return refused
    try:
        controller = ClimbController(
            args.id,
            workers=args.workers,
            harness=args.harness,
            no_local=bool(args.no_local),
        )
        summary = controller.run()
    except TimeoutError as exc:
        sys.stderr.write(f"thebees climb run: already running ({store.terminal_line(exc)})\n")
        return 3
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"thebees climb run: {store.terminal_line(exc)}\n")
        return 2
    if args.json:
        print(json.dumps(summary))
    else:
        print(
            f"climb={store.terminal_line(summary['climb_id'])} "
            f"stop={store.terminal_line(summary['stop_reason'])} "
            f"legs={summary['legs_completed']} evals={summary['gpu_evals_used']} "
            f"best={summary['incumbent_score']} peak={summary['peak_raw_score']}"
        )
    return 0


def _cmd_submit(args: argparse.Namespace) -> int:
    try:
        timeout = float(args.timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError(f"--timeout must be a finite number > 0, got {args.timeout!r}")
        leg_ws = climb.resolve_climb_workspace(args.path)
        reply = climb.submit_via_dropbox(
            {"op": "submit", "wait": bool(args.wait)},
            leg_ws=leg_ws,
            wait=True,
            timeout_s=timeout,
        )
        if args.wait and reply.get("status") == "queued" and isinstance(reply.get("ticket_id"), str):
            tid = reply["ticket_id"]
            deadline = time.monotonic() + timeout
            step = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reply = {"status": "timeout", "ticket_id": tid}
                    break
                delay = _POLL_BACKOFF_S[min(step, len(_POLL_BACKOFF_S) - 1)]
                step += 1
                time.sleep(min(delay, remaining))
                poll_reply = climb.submit_via_dropbox(
                    {"op": "status", "ticket_id": tid},
                    leg_ws=leg_ws,
                    wait=True,
                    timeout_s=max(0.5, deadline - time.monotonic()),
                )
                if poll_reply.get("status") != "pending":
                    reply = poll_reply
                    break
    except (OSError, ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"thebees climb submit: {store.terminal_line(exc)}\n")
        return 2
    print(json.dumps(reply))
    gates = reply.get("gate_failures") or []
    if isinstance(gates, list) and "edit_outside_keep" in gates:
        return 2
    if reply.get("status") in ("timeout", "error"):
        return 1
    return 0


def _cmd_eval(args: argparse.Namespace) -> int:
    if (refused := spawn.refuse_if_worker("climb eval")) is not None:
        return refused
    try:
        cdir = _open_climb_dir_nofollow(args.id)
        plan = _load_plan(cdir)
        _state, meta = _load_state(cdir)
        out = _evaluate_best_dir(cdir, plan, heldout=bool(args.heldout), backend_fp=str(meta.get("backend_fp") or ""))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write(f"thebees climb eval: {store.terminal_line(exc)}\n")
        return 2
    res = out["result"]
    if args.json:
        print(json.dumps(out))
    else:
        print(
            f"climb={store.terminal_line(args.id)} heldout={bool(args.heldout)} "
            f"status={store.terminal_line(res['status'])} score={res.get('score')} pass={res.get('passed', res.get('pass'))}"
        )
    return 0 if res["status"] == "ok" else 1


def _probe_active_nonblocking(cdir: str) -> bool:
    import fcntl
    try:
        dir_fd = os.open(cdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(dir_fd, fcntl.LOCK_UN)
            return False
        except OSError as exc:
            return exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK)
    finally:
        os.close(dir_fd)


def _status_payload(cdir: str, climb_id: str) -> dict[str, Any]:
    plan = _load_plan(cdir)
    state, meta = _load_state(cdir)
    active = _probe_active_nonblocking(cdir)
    return {
        "climb_id": climb_id,
        "goal": store.terminal_line(plan.goal),
        "mode": plan.mode,
        "direction": plan.direction,
        "unit": store.terminal_line(plan.unit),
        "active": active,
        "stop_requested": os.path.lexists(os.path.join(cdir, _STOP_SENTINEL)),
        "legs_completed": state.legs_completed,
        "max_legs": plan.max_legs,
        "gpu_evals_used": state.gpu_evals_used,
        "max_gpu_evals": plan.max_gpu_evals,
        "incumbent_score": state.incumbent_score,
        "peak_raw_score": state.peak_raw_score,
        "incumbent_leg": store.terminal_line(state.incumbent_leg),
        "circuit_open": state.circuit_open,
        "circuit_reason": store.terminal_line(state.circuit_reason),
        "last_stop_reason": store.terminal_line(meta.get("last_stop_reason") or ""),
        "history_events": _count_history_lines(cdir),
        "heldout_result": meta.get("heldout_result"),
    }


def _cmd_status(args: argparse.Namespace) -> int:
    if (refused := spawn.refuse_if_worker("climb status")) is not None:
        return refused
    try:
        cdir = _open_climb_dir_nofollow(args.id)
        while True:
            payload = _status_payload(cdir, climb.validate_climb_id(args.id))
            if args.json:
                print(json.dumps(payload), flush=True)
            else:
                state_word = "running" if payload["active"] else ("stopping" if payload["stop_requested"] else "idle")
                print(
                    f"{store.terminal_line(payload['climb_id'])} [{state_word}] "
                    f"legs={payload['legs_completed']}/{payload['max_legs']} "
                    f"evals={payload['gpu_evals_used']}/{payload['max_gpu_evals']} "
                    f"best={payload['incumbent_score']} peak={payload['peak_raw_score']} "
                    f"events={payload['history_events']}"
                )
                if payload["circuit_open"]:
                    print(f"  circuit_open: {payload['circuit_reason']}")
                elif payload["last_stop_reason"]:
                    print(f"  stop_reason: {payload['last_stop_reason']}")
            if not args.watch or not payload["active"]:
                return 0
            time.sleep(max(0.1, float(args.interval)))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"thebees climb status: {store.terminal_line(exc)}\n")
        return 2


def _cmd_stop(args: argparse.Namespace) -> int:
    if (refused := spawn.refuse_if_worker("climb stop")) is not None:
        return refused
    try:
        cid = climb.validate_climb_id(args.id)
        cdir = _open_climb_dir_nofollow(cid)
        dir_fd = os.open(cdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                staging.write_exclusive_nofollow(dir_fd, _STOP_SENTINEL, b"stop\n", 0o600)
            except FileExistsError:
                pass
        finally:
            os.close(dir_fd)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"thebees climb stop: {store.terminal_line(exc)}\n")
        return 2
    print(json.dumps({"climb_id": cid, "stop_requested": True}))
    return 0


def _gc_one_climb(cdir: str, cid: str, *, dry_run: bool) -> dict[str, Any]:
    removed: list[str] = []
    try:
        with staging.flock_dir_bounded(cdir, timeout_s=0.0):
            try:
                _state, meta = _load_state(cdir)
                source_ws = str(meta.get("source_workspace") or "")
            except (OSError, ValueError):
                source_ws = ""
            for sub in ("staging", "eval_runs"):
                sub_dir = os.path.join(cdir, sub)
                if os.path.islink(sub_dir) or not os.path.isdir(sub_dir):
                    continue
                for name in sorted(os.listdir(sub_dir)):
                    entry = os.path.join(sub_dir, name)
                    if dry_run:
                        removed.append(f"{sub}/{name}")
                        continue
                    if os.path.islink(entry):
                        with contextlib.suppress(OSError):
                            os.unlink(entry)
                        removed.append(f"{sub}/{name}")
                        continue
                    if sub == "staging" and source_ws and os.path.isdir(source_ws) and os.path.lexists(os.path.join(entry, ".git")):
                        git_env = _clean_git_env()
                        panel.hardened_git(source_ws, ["worktree", "remove", "--force", entry], timeout=30, env=git_env)
                        panel.hardened_git(source_ws, ["worktree", "prune"], timeout=15, env=git_env)
                    _remove_tree_safe(entry, sub_dir)
                    removed.append(f"{sub}/{name}")
    except TimeoutError:
        return {"climb_id": cid, "status": "skipped_active", "removed": []}
    return {"climb_id": cid, "status": "cleaned", "removed": removed}


def _cmd_gc(args: argparse.Namespace) -> int:
    if (refused := spawn.refuse_if_worker("climb gc")) is not None:
        return refused
    climbs_root = os.path.join(store.state_root(), climb.CLIMBS_ROOT_NAME)
    if args.id is not None:
        try:
            cid = climb.validate_climb_id(args.id)
            cdir = _open_climb_dir_nofollow(cid)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"thebees climb gc: {store.terminal_line(exc)}\n")
            return 2
        targets = [(cid, cdir)]
    elif os.path.islink(climbs_root) or not os.path.isdir(climbs_root):
        targets = []
    else:
        targets = []
        for name in sorted(os.listdir(climbs_root)):
            try:
                cid = climb.validate_climb_id(name)
            except ValueError:
                continue
            full = os.path.join(climbs_root, cid)
            if os.path.islink(full) or not os.path.isdir(full):
                continue
            targets.append((cid, full))
    report = [_gc_one_climb(cdir, cid, dry_run=bool(args.dry_run)) for cid, cdir in targets]
    if args.json:
        print(json.dumps({"dry_run": bool(args.dry_run), "climbs": report}))
    else:
        for row in report:
            print(f"{store.terminal_line(row['climb_id'])}: {row['status']} ({len(row['removed'])} removed)")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="thebees climb", allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)

    p_init = sub.add_parser("init", help="initialize a hillclimb plan and run baseline eval")
    p_init.add_argument("--id", required=True)
    p_init.add_argument("--goal", required=True)
    p_init.add_argument("--keep", action="append", required=True)
    p_init.add_argument("--eval", action="append")
    p_init.add_argument("--eval-json")
    dir_group = p_init.add_mutually_exclusive_group(required=True)
    dir_group.add_argument("--min", action="store_true")
    dir_group.add_argument("--max", action="store_true")
    p_init.add_argument("--mode", choices=sorted(climb.VALID_MODES))
    p_init.add_argument("--base-ref")
    p_init.add_argument("--backend-cmd", action="append")
    p_init.add_argument("--backend-cmd-json")
    p_init.add_argument("--fingerprint-cmd", action="append")
    p_init.add_argument("--fingerprint-cmd-json")
    p_init.add_argument("--heldout", action="append")
    p_init.add_argument("--heldout-json")
    p_init.add_argument("--unit", default="")
    p_init.add_argument("--jitter-floor", type=float, default=0.0)
    p_init.add_argument("--confirm-runs", type=int, default=1)
    p_init.add_argument("--confirm-agg", choices=sorted(climb.VALID_CONFIRM_AGGS), default="median")
    p_init.add_argument("--lane", action="append")
    p_init.add_argument("--max-legs", type=int, default=10)
    p_init.add_argument("--max-gpu-evals", type=int, default=20)
    p_init.add_argument("--max-wall-minutes", type=float, default=120.0)
    p_init.add_argument("--max-evals-per-hour", type=int, default=30)
    p_init.add_argument("--max-queued", type=int, default=2)
    p_init.add_argument("--infra-error-limit", type=int, default=3)
    p_init.add_argument("--eval-timeout", type=float, default=600.0)
    p_init.add_argument("--leg-max-submissions", type=int, default=20)
    p_init.add_argument("--leg-quiet-timeout", type=float, default=720.0)
    p_init.add_argument("--leg-hard-timeout", type=float, default=3600.0)
    p_init.add_argument("--context-delta-tokens", type=int, default=10_000)
    p_init.add_argument("--plateau-threshold", type=int, default=80)
    p_init.add_argument("--build-cache", choices=sorted(climb.VALID_BUILD_CACHES), default="disabled")
    p_init.add_argument("--workspace", default=".")

    p_run = sub.add_parser("run", help="run hillclimb legs against the FIFO eval queue")
    p_run.add_argument("--id", required=True)
    p_run.add_argument("--workers", type=int, default=1)
    p_run.add_argument("--harness", default=None, help="pin worker legs to one configured seat (referee/stretch stay on Claude)")
    p_run.add_argument("--no-local", action="store_true", help="exclude local: true seats from worker routing")
    p_run.add_argument("--json", action="store_true")

    p_submit = sub.add_parser("submit", help="submit current leg candidate via atomic dropbox")
    p_submit.add_argument("path", nargs="?")
    p_submit.add_argument("--wait", action="store_true")
    p_submit.add_argument("--timeout", type=float, default=600.0)

    p_eval = sub.add_parser("eval", help="evaluate incumbent best/ (or heldout)")
    p_eval.add_argument("--id", required=True)
    p_eval.add_argument("--heldout", action="store_true")
    p_eval.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", help="show climb status")
    p_status.add_argument("--id", required=True)
    p_status.add_argument("--json", action="store_true")
    p_status.add_argument("--watch", action="store_true")
    p_status.add_argument("--interval", type=float, default=2.0)

    p_stop = sub.add_parser("stop", help="touch stop sentinel for a running climb")
    p_stop.add_argument("--id", required=True)

    p_gc = sub.add_parser("gc", help="remove orphaned staging/eval directories from inactive climbs")
    p_gc.add_argument("--id")
    p_gc.add_argument("--dry-run", action="store_true")
    p_gc.add_argument("--json", action="store_true")

    return parser


_HANDLERS = {
    "init": _cmd_init,
    "run": _cmd_run,
    "submit": _cmd_submit,
    "eval": _cmd_eval,
    "status": _cmd_status,
    "stop": _cmd_stop,
    "gc": _cmd_gc,
}


def dispatch(argv: Sequence[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2
    try:
        return _HANDLERS[args.action](args)
    except OSError as exc:
        if exc.errno in _SYMLINK_ERRNOS:
            sys.stderr.write(f"thebees climb: refused symlink path: {store.terminal_line(exc)}\n")
            return 2
        raise
