"""Run one thebees member: sleep on Redis Streams, wake a seat (claude, codex, omp, agy, cmd) when addressed.

The member must already have joined the room (`thebees spawn` joins with a capped replay); the worker never re-joins,
so a brief posted before it started is still delivered. Each wake:
  state=working (heartbeat keeps presence alive) -> run seat with new posts on stdin ->
  record tokens/cost -> auto-post output if the seat didn't post -> state=waiting.
Exit 0 on __SHUTDOWN__, coordinator `--kind done`, or stop file; exit 3 when this id is already running.
"""
import argparse
import collections
import contextlib
import datetime
import glob
import hashlib
import importlib.resources
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from thebees import config as thebees_config
from thebees import spawn as thebees_spawn
from thebees import blocks, build_cache, headroom, isolate, local, panel, rates, store, transcript, usage_live

AUTO = "auto"
ECHO = store.ECHO
SILENT_REPLY = "NO_REPLY"
# Usage these seats report as a running total for the whole session, so a resumed turn repeats the earlier ones.
SESSION_TOTALS = {"claude": ("cost",), "codex": ("in", "cached", "out"), "agy": ("in", "cached", "out")}
RESUME_FAILED = ("no conversation found", "session not found", "could not resume", "no session")
AGY_NOTE = (
    "You cannot run tools or read files in this seat: do not call any tool. Everything you can see is in "
    "this prompt, including the workspace snapshot at the end. Your whole reply is posted to the board for you."
)
AGY_PLAN_NOTE = (
    "You cannot run tools or read files in this seat: do not call any tool. Everything you can see is in "
    "this prompt. Your whole reply is posted to the board for you."
)
AGY_TRUNCATED_SUFFIX = "\n[truncated to fit agy argv limit]"
STDOUT_WORKER_PROMPT = (
    "You are `{AGENT}` in room `{ROOM}`. `{COORDINATOR}` runs thebees and wrote your brief.\n"
    "\n"
    "- {INBOX_GUIDE}\n"
    "- Reply directly in your output: your whole reply is posted to the board for you.{ROLE_GUIDE}\n"
    "- Number the items in one complete post and say what you need back.\n"
    "- If no reply is needed, output only `NO_REPLY`.\n"
    "- Stay inside your brief."
)
SNAPSHOT_LIMIT = 60_000
RELOAD = object()
RELOAD_PROBE = (
    "import sys, redis; from thebees import cli, codex_rule, session_model, worker, config; "
    "config.seat(config.load(), sys.argv[1])"
)
RELOAD_PROBE_TIMEOUT = 60
AGY_ARGV_LIMIT = 120_000  # below Linux MAX_ARG_STRLEN (128 KiB) and macOS ARG_MAX
MODEL_POLL_SECS = 1
MODEL_RECHECK_SECS = 15
EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
STOP_GRACE_SECS = 5
ACCOUNT_READ_TIMEOUT = 8
STALL_ALERT_TIMEOUT = 10
MACOS_STALL_ALERT = (
    "/usr/bin/osascript", "-e",
    'on run argv\ndisplay notification (item 1 of argv) with title "thebees stalled"\nend run',
)
CHILD_CLEANUP_TIMEOUT = 4
IDLE_EXIT = 124
COALESCE_MAX_SECS = 10.0
COALESCE_POLL_MS = 200
WAKE_MAX_POSTS = 100
WAKE_MAX_BYTES = 200 * 1024
DRAIN_PAGE_SIZE = 500
COLD_OWN_POSTS = 3
COLD_POST_CHAR_LIMIT = 4000
BRIEF_MAX_CHARS = 20_000
FAILOVER_COOLDOWN_SECS = 3600
HANDOFF_TIMEOUT = 10.0
DEFAULT_WORKER_IDLE_HOURS = thebees_config.DEFAULT_WORKER_IDLE_HOURS
CODEX_WORKSPACE_DEPLETED = "workspace_owner_credits_depleted"


class _FailoverStopped(Exception):
    """A stop sentinel or stop/done post arrived while preparing failover."""
CUT_OFF_NOTE = (
    "Your last turn on these posts was cut off when your worker was stopped. Check what you already did "
    "(commits, pushes, posts) before you repeat any of it.\n\n"
)
BASE_CANDIDATES = ("@{upstream}", "origin/HEAD", "origin/main", "origin/master", "main", "master")


ULTRA_VERIFIER_GUIDE = (
    "## ULTRA COOK Verification Bar\n"
    "This room is running in ULTRA COOK mode. Hold the diff to a higher bar: verify that every "
    "ambitious or beyond-the-ask change includes a real baseline/measurement or concrete structural cut "
    "and a permanent regression ratchet, and flag unmeasured claims, scope bloat, or gold-plating."
)


def _load_prompt(name):
    try:
        return importlib.resources.files("thebees").joinpath("prompts", name).read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError):
        return ""


def default_worker_prompt():
    return _load_prompt("worker.md")


def default_ultra_prompt():
    return _load_prompt("ultra.md")


def default_writer_rubric():
    return _load_prompt("writer_rubric.md")


def bound_brief(text, limit=BRIEF_MAX_CHARS):
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"{text[:limit]}\n... (brief truncated at {limit:,} characters; {omitted:,} more characters not shown)"


def post_bytes(msg):
    topic = f" [{msg['topic']}]" if msg.get("topic") else ""
    header = f"--- {msg['id']} from {msg['from']} to {msg['to']}{topic}\n"
    return len(header.encode("utf-8")) + len(msg["body"].encode("utf-8")) + 2


def post_header(m):
    topic = f" [{m['topic']}]" if m["topic"] else ""
    cc = f" cc {m['cc']}" if m.get("cc") else ""
    kind = f" ({m['kind']})" if m["kind"] != "msg" else ""
    verdict = f" verdict {m['status']} on {m['sha']}" if m.get("sha") else ""
    return [f"--- {m['id']} from {m['from']} to {store.primary_targets(m)}{cc}{kind}{verdict}{topic}"]


class WakeCollector:
    """Bounded collector for one wake: keeps everything under 100 posts / 200 KB, else brief + direct posts newest first."""

    def __init__(self, worker, *, max_posts=WAKE_MAX_POSTS, max_bytes=WAKE_MAX_BYTES):
        self.worker = worker
        self.max_posts = max_posts
        self.max_bytes = max_bytes
        self.under_cap = True
        self.buf = []
        self.buf_bytes = 0
        self.total_seen = 0
        self.first_id = None
        self.second_id = None
        self.direct_brief = None
        self.fallback_brief = None
        self.direct_ring = collections.deque(maxlen=max_posts)
        self.newest_stop = None
        self.newest_post = None

    def add_many(self, msgs):
        agent = self.worker.agent
        for msg in msgs:
            self.total_seen += 1
            if self.first_id is None:
                self.first_id = msg["id"]
            elif self.second_id is None:
                self.second_id = msg["id"]
            self.newest_post = msg
            if store.is_stop(msg):
                self.newest_stop = msg
            named = store.names_agent(msg["to"], agent)
            if named:
                self.direct_ring.append(msg)
            if msg.get("topic") == "brief":
                if named:
                    self.direct_brief = msg
                else:
                    self.fallback_brief = msg
            if self.under_cap:
                self.buf.append(msg)
                self.buf_bytes += post_bytes(msg)
                if len(self.buf) > self.max_posts or self.buf_bytes > self.max_bytes:
                    self.under_cap = False
                    self.buf = None

    def _fit_single(self, msg):
        if post_bytes(msg) <= self.max_bytes:
            return msg
        budget = max(256, self.max_bytes - 512)
        body = msg["body"].encode("utf-8")[:budget].decode("utf-8", errors="ignore")
        return {**msg, "body": body + "\n... (post truncated to fit wake limit)"}

    def finish(self):
        if self.under_cap:
            return list(self.buf), None
        brief = self.direct_brief or self.fallback_brief
        brief_from_drain = brief is not None
        if brief is None:
            with contextlib.suppress(Exception):
                groups = self.worker.r.smembers(store.k_groups(self.worker.room, self.worker.agent))
                brief, _ = store.member_context(
                    self.worker.r, self.worker.room, self.worker.agent, groups,
                    max_posts=0, blind=self.worker._is_blind(),
                )
        kept = []
        kept_ids = set()
        used_bytes = 0
        if brief is not None:
            bounded = {**brief, "body": bound_brief(brief["body"])}
            bounded = self._fit_single(bounded)
            kept.append(bounded)
            kept_ids.add(bounded["id"])
            used_bytes += post_bytes(bounded)
        for msg in reversed(self.direct_ring):
            if msg["id"] in kept_ids:
                continue
            if len(kept) >= self.max_posts:
                break
            size = post_bytes(msg)
            if used_bytes + size > self.max_bytes:
                if not kept or (len(kept) == 1 and brief is not None and used_bytes + 512 < self.max_bytes):
                    continue
                break
            kept.append(msg)
            kept_ids.add(msg["id"])
            used_bytes += size
        if self.newest_stop is not None and self.newest_stop["id"] not in kept_ids:
            stop_msg = self._fit_single(self.newest_stop)
            stop_size = post_bytes(stop_msg)
            while kept and (len(kept) >= self.max_posts or used_bytes + stop_size > self.max_bytes):
                dropped = kept.pop()
                kept_ids.discard(dropped["id"])
                used_bytes -= post_bytes(dropped)
            kept.append(stop_msg)
            kept_ids.add(stop_msg["id"])
            used_bytes += stop_size
        if not kept and self.newest_post is not None:
            kept.append(self._fit_single(self.newest_post))
            kept_ids.add(self.newest_post["id"])
        external_brief = 1 if (brief is not None and not brief_from_drain and brief["id"] in kept_ids) else 0
        kept_from_drain = len(kept) - external_brief
        omitted = max(0, self.total_seen - kept_from_drain)
        since_id = self.first_id if self.first_id not in kept_ids else (self.second_id or self.first_id)
        return kept, ((omitted, since_id) if omitted > 0 else None)


def _is_readonly_agy(w):
    seat = getattr(w, "seat", None) or {}
    return seat.get("kind") == "agy" and not thebees_config.writes(seat)


def _format_duration(seconds):
    seconds = float(seconds)
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    if seconds >= 3600:
        return f"{seconds / 3600:g}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)}m"
    if seconds >= 60:
        return f"{seconds / 60:g}m"
    return f"{seconds:g}s"


def _initial_activity_at(now=None):
    """Restore preserved activity timestamp across an `os.execv` reload, else start at `now`."""
    current = time.time() if now is None else now
    raw = os.environ.pop("THEBEES_IDLE_SINCE", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return current
        if math.isfinite(value) and 0 < value <= current:
            return value
    return current


class Worker:
    # True while an idle `/compact` runs: a stop then is not a cut-off turn.
    compacting = False

    def __init__(self, args, cfg):
        self.cfg = cfg
        self.agent = args.agent
        self.harness = args.harness
        self.seat = thebees_config.seat(cfg, args.harness)
        self.key = session_key(self.harness, self.seat, args.model)
        self.block_keys = thebees_config.block_keys(cfg, args.harness, args.model)
        self.block_retry_at = 0
        self.recovery_pending = False
        self.last_retry_at = float("-inf")
        self.block_cleared_before = 0
        self.turn_started_at = None
        self.alert_thread = None
        self.next_stall_check = 0
        self.alert_command = cfg["alert_command"] or (MACOS_STALL_ALERT if sys.platform == "darwin" else None)
        self.alert_cancelled = threading.Event()
        self.refresh_lock = threading.Lock()
        self.refresh_working = False
        self.refresh_stop = threading.Event()
        self.refresh_cancelled = threading.Event()
        self.refresh_thread = None
        self.claude_flags = cfg["claude_flags"]
        self.rates = cfg["rates"]
        self.model = args.model
        self.effort = args.effort
        self.workspace = args.workspace
        self.url = getattr(args, "url", None) or store.default_url()
        self.room = getattr(args, "room", None) or store.default_room()
        self.r = store.connect(self.url)
        self.room = store.moved_to(self.r, self.room)
        self.state_dir = os.path.join(store.state_root(), self.room)
        self.coordinator = os.environ.get("THEBEES_COORDINATOR", "coordinator")
        self.wait_secs = max(0.05, float(os.environ.get("THEBEES_WAIT_SECS", "60")))
        self.heartbeat_secs = float(os.environ.get("THEBEES_HEARTBEAT_SECS", "30"))
        self.seat_timeout = float(os.environ.get("THEBEES_SEAT_TIMEOUT", "7200"))
        self.cold_minutes = float(cfg.get("cold_minutes", 60))
        self.cold_context_tokens = float(cfg.get("cold_context_tokens", 150_000))
        self.compact_tokens = int(cfg.get("compact_tokens", 0))
        self.idle_compact_tokens = int(cfg.get("idle_compact_tokens", 0))
        self.idle_compact_seconds = int(cfg.get("idle_compact_seconds", 0))
        self.coalesce_seconds = env_seconds("THEBEES_COALESCE_SECS", cfg.get("coalesce_seconds", 3))
        self.coalesce_max_secs = max(0.05, env_seconds("THEBEES_COALESCE_MAX_SECS", COALESCE_MAX_SECS))
        self.idle_expire_secs = env_seconds(
            "THEBEES_WORKER_IDLE_SECS",
            float(cfg.get("worker_idle_hours", DEFAULT_WORKER_IDLE_HOURS)) * 3600.0,
        )
        self.last_activity_at = _initial_activity_at()
        self.resumed_session = ""
        self.cold_rotating = False
        self.wake_omitted = None
        self.handled_carried = set()
        self.riders = []
        self.failover_tried = None
        self.loaded = on_disk()
        self.refused_reload = None
        self.reload_check_secs = float(os.environ.get("THEBEES_RELOAD_CHECK_SECS", "30"))
        self.next_reload_check = time.monotonic() + self.reload_check_secs
        os.makedirs(self.state_dir, exist_ok=True)

    # ---- files: pid lock, session id, stop sentinels -------------------------

    def path(self, name):
        return os.path.join(self.state_dir, f"{self.agent}.{name}")

    def lock(self):
        pid_file = self.path("pid")
        handoff_from = os.environ.get("THEBEES_HANDOFF_FROM", "").strip()
        try:
            other = int(open(pid_file).read().strip())
            if str(other) != handoff_from:
                os.kill(other, 0)
                sys.stderr.write(f"thebees worker: {self.agent} already running as pid {other}\n")
                sys.exit(3)
        except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
            pass
        legacy_pid = thebees_spawn.find_legacy_worker_pid(
            self.room, self.agent, store.key_prefix(), r=self.r,
        )[1]
        if legacy_pid is not None:
            sys.stderr.write(f"thebees worker: {self.agent} already running as pid {legacy_pid}\n")
            sys.exit(3)
        write_atomic(pid_file, str(os.getpid()))
        r = getattr(self, "r", None)
        if r is not None:
            with contextlib.suppress(Exception):
                r.hset(store.k_member(self.room, self.agent), "worker_pid", str(os.getpid()))

    def unlock(self):
        pid_file = self.path("pid")
        try:
            if int(open(pid_file).read().strip()) != os.getpid():
                return
        except (FileNotFoundError, ValueError, OSError):
            return
        with contextlib.suppress(FileNotFoundError):
            os.remove(pid_file)

    def signal_handoff_ready(self):
        os.environ.pop("THEBEES_HANDOFF_FROM", None)
        ready_path = os.environ.pop("THEBEES_HANDOFF_READY", "")
        if ready_path:
            write_atomic(ready_path, str(os.getpid()))

    def failover_note_path(self):
        return self.path("failover-note")

    def read_failover_note(self):
        if not hasattr(self, "state_dir"):
            return ""
        try:
            return read_text(self.failover_note_path()).strip()
        except OSError:
            return ""

    def clear_failover_note(self):
        if not hasattr(self, "state_dir"):
            return
        with contextlib.suppress(FileNotFoundError, OSError):
            os.remove(self.failover_note_path())

    def session_path(self):
        return self.path(f"{self.key}.session")

    def context_path(self):
        return self.path(f"{self.key}.context")

    def cold_path(self):
        return self.path(f"{self.key}.cold")

    def is_cold_rotating(self):
        return os.path.exists(self.cold_path())

    def mark_cold_rotating(self):
        with contextlib.suppress(OSError):
            with open(self.cold_path(), "w", encoding="utf-8"):
                pass

    def clear_cold_rotating(self):
        with contextlib.suppress(FileNotFoundError, OSError):
            os.remove(self.cold_path())

    def session(self):
        try:
            with open(self.session_path(), encoding="utf-8") as f:
                return f.read().strip()
        except FileNotFoundError:
            return ""

    def clean_agy_conversation(self, sid):
        seat = getattr(self, "seat", None) or {}
        if not sid or seat.get("kind") != "agy":
            return False
        env = base_env(self, sid)
        if usage_live.archive_agy_conversation(sid, env=env):
            return True
        cmd = list(seat.get("command") or ["agy"])
        return usage_live.clean_agy_conversation(cmd, sid, env=env)

    def cleanup_agy_session(self):
        seat = getattr(self, "seat", None) or {}
        if seat.get("kind") != "agy" or not hasattr(self, "state_dir"):
            return False
        sid = self.session()
        if not sid:
            return False
        with contextlib.suppress(FileNotFoundError, OSError):
            os.remove(self.session_path())
        return Worker.clean_agy_conversation(self, sid)

    def save_session(self, sid):
        if sid:
            prev = self.session()
            with open(self.session_path(), "w", encoding="utf-8") as f:
                f.write(sid)
            if prev and prev != sid:
                self.clean_agy_conversation(prev)

    def last_context(self):
        try:
            saved = json.loads(read_text(self.context_path()))
            peak = saved.get("peak_context")
            return str(saved["session"]), float(saved["ended_at"]), (None if peak is None else int(peak))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return "", 0.0, None

    def save_context(self, sid, peak_context):
        if sid and peak_context is not None:
            with open(self.context_path(), "w", encoding="utf-8") as f:
                json.dump({"session": sid, "ended_at": time.time(), "peak_context": int(peak_context)}, f)

    def drop_session(self):
        prev = self.session() if hasattr(self, "state_dir") else ""
        for target in (self.session_path(), self.context_path(), self.cold_path(), self.path("usage")):
            try:
                os.remove(target)
            except FileNotFoundError:
                pass
        if prev:
            self.clean_agy_conversation(prev)

    def session_totals(self):
        try:
            saved = json.loads(read_text(self.path("usage")))
            return saved["session"], {f: float(v) for f, v in saved["totals"].items()}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return "", {}

    def turn_usage(self, parsed, resumed, *, save=True):
        """`parsed` with session running totals cut down to this turn's share.

        A session resumed with no saved baseline counts as zero once: its total includes turns already recorded."""
        totals = SESSION_TOTALS.get(self.seat["kind"])
        sid = parsed["session"]
        if not totals or not sid:
            return parsed
        fields = [f for f in totals if parsed[f]]
        saved_sid, known = self.session_totals()
        if saved_sid != sid or not resumed:
            known = {}
        default = None if sid == resumed != saved_sid else 0
        if default is None and not fields:
            return parsed
        usage = dict(parsed)
        for field in fields:
            share = turn_share(parsed[field], known.get(field, default))
            usage[field] = share if field == "cost" else int(share)
        if save:
            with open(self.path("usage"), "w") as f:
                json.dump({"session": sid, "totals": {**known, **{f: parsed[f] for f in fields}}}, f)
        return usage

    def should_stop(self):
        return any(os.path.exists(os.path.join(self.state_dir, n)) for n in ("stop-all", f"stop-{self.agent}"))

    def touch_activity(self, now=None):
        self.last_activity_at = time.time() if now is None else now

    def idle_remaining(self, now=None):
        """Seconds remaining before inactivity expiry, or None when expiry is disabled (`<= 0`)."""
        limit = getattr(self, "idle_expire_secs", 0.0)
        if not limit or limit <= 0:
            return None
        since = getattr(self, "last_activity_at", None)
        if since is None:
            return limit
        elapsed = max(0.0, (time.time() if now is None else now) - since)
        return max(0.0, limit - elapsed)

    def idle_expired(self, now=None):
        rem = self.idle_remaining(now=now)
        return rem is not None and rem <= 0.0

    def retire_idle(self):
        label = _format_duration(self.idle_expire_secs)
        print(f"thebees worker: {self.agent}: idle for {label}, retiring", file=sys.stderr, flush=True)
        self.cleanup_agy_session()
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.flush_compactions()
            self.set_state("retired", doing=f"idle timeout ({label})")
            self.r.delete(store.k_presence(self.room, self.agent))
        return 0

    # ---- store ---------------------------------------------------------------

    def set_state(self, state, doing=None):
        self.follow_move()
        clear = store.FAILURE_FIELDS if state in ("waiting", "retired") else ()
        actual = store.set_member_state(self.r, self.room, self.agent, state, doing, clear_fields=clear)
        if actual != self.room:
            self.follow_move()

    def queue_state(self, pipe, state, doing):
        now = store.now_iso()
        fields = {"state": state, "state_at": now}
        if doing is not None:
            fields["doing"] = doing
        pipe.hset(store.k_member(self.room, self.agent), mapping=fields)
        pipe.set(store.k_presence(self.room, self.agent), now, ex=store.PRESENCE_TTL)

    def read_deliverable(self, cursor=None, block_ms=None, count=100):
        """Read one stream page from `cursor`, dropping non-stop echo posts."""
        msgs, last_seen, examined = store.read_cursor_batch(
            self.r, self.room, self.agent, block_ms=block_ms, count=count, cursor=cursor,
            skip_carried=getattr(self, "handled_carried", ()),
        )
        msgs = [m for m in msgs if m["kind"] != ECHO or store.is_stop(m)]
        return msgs, last_seen, examined

    def drain_to_head(self, delivered, cursor, collector=None):
        """Drain entries up to the stream head, capping one wake at WAKE_MAX_POSTS and WAKE_MAX_BYTES."""
        collector = collector or WakeCollector(self)
        collector.add_many(delivered)
        head = store.id_key(self.stream_head())
        while cursor and store.id_key(cursor) < head:
            more, last_seen, _ = self.read_deliverable(cursor=cursor, block_ms=None, count=DRAIN_PAGE_SIZE)
            if not last_seen:
                break
            collector.add_many(more)
            cursor = last_seen
        kept, self.wake_omitted = collector.finish()
        return kept, cursor

    def coalesce_immediate(self, delivered):
        return (
            self.should_stop()
            or any(self.ends_thebees(m) for m in delivered)
            or local.get_mode(self.r, self.room) == "only"
        )

    def coalesce(self, delivered, cursor, collector=None):
        """After the first delivery, wait for `coalesce_seconds` of quiet (capped at `coalesce_max_secs` total)."""
        quiet = getattr(self, "coalesce_seconds", 0.0)
        if quiet <= 0 or self.coalesce_immediate(delivered):
            return delivered, cursor
        first = time.monotonic()
        max_deadline = first + getattr(self, "coalesce_max_secs", COALESCE_MAX_SECS)
        quiet_deadline = min(first + quiet, max_deadline)
        while True:
            remaining = min(quiet_deadline, max_deadline) - time.monotonic()
            if remaining <= 0:
                return delivered, cursor
            chunk_ms = min(COALESCE_POLL_MS, max(1, int(remaining * 1000)))
            more, last_seen, _ = self.read_deliverable(cursor=cursor, block_ms=chunk_ms)
            if last_seen:
                cursor = last_seen
            if more:
                if collector is None:
                    collector = WakeCollector(self)
                    collector.add_many(delivered)
                delivered, cursor = self.drain_to_head(more, cursor, collector=collector)
                if self.coalesce_immediate(delivered):
                    return delivered, cursor
                if self.any_wakes(more):
                    quiet_deadline = min(time.monotonic() + quiet, max_deadline)
            elif self.coalesce_immediate(delivered):
                return delivered, cursor

    def wait(self):
        """Return (posts for this member, cursor to commit once handled).

        Unrelated posts advance the cursor immediately; posts for this member are committed only after the wake
        completes, so a worker killed mid-wake receives them again on respawn. Posts that do not wake it (cc, fyi,
        ack) are held: the cursor stays before them and they ride along with the next post that does. Once a post
        wakes it, drain to the stream head (capped at 100 posts / 200 KB) and coalesce rapid follow-up mail.
        """
        wait_limit = self.wait_secs
        rem_idle = self.idle_remaining()
        if rem_idle is not None:
            if rem_idle <= 0:
                return [], None
            wait_limit = min(wait_limit, rem_idle)
        deadline = time.monotonic() + wait_limit
        scan = self.r.get(store.k_cursor(self.room, self.agent)) or "0-0"
        held = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self.follow_move():
                return [], None
            store.touch_presence(self.r, self.room, self.agent)
            chunk_ms = min(store.BLOCK_CHUNK_MS, max(1, int(math.ceil(remaining * 1000))))
            delivered, last_seen, _ = self.read_deliverable(cursor=scan, block_ms=chunk_ms)
            if not last_seen:
                continue
            scan = last_seen
            held += delivered
            if self.any_wakes(delivered):
                collector = WakeCollector(self)
                delivered, last_seen = self.drain_to_head(held, last_seen, collector=collector)
                return self.coalesce(delivered, last_seen, collector=collector)
            if not held:
                self.commit(last_seen)
        return [], None

    def follow_move(self):
        """Switch to the room this one was rolled into, migrating state_dir/lock while keeping id, session and cursor."""
        target = store.moved_to(self.r, self.room)
        if target == self.room:
            return False
        print(f"thebees worker: {self.agent}: room {self.room} was rolled into {target}; following it", file=sys.stderr)
        if hasattr(self, "state_dir"):
            self._migrate_state_dir(target)
        self.room = target
        return True

    def _own_state_names(self):
        key = getattr(self, "key", "")
        names = [f"{self.agent}.{suffix}" for suffix in ("log", "usage", "cut-off", "failover-note", "lens")]
        if key:
            names += [f"{self.agent}.{key}.{suffix}" for suffix in ("session", "context", "cold", "omp", "claude", "codex")]
        return names

    def _migrate_state_dir(self, target):
        old_dir = self.state_dir
        new_dir = os.path.join(store.state_root(), target)
        os.makedirs(new_dir, exist_ok=True)
        new_pid = os.path.join(new_dir, f"{self.agent}.pid")
        try:
            other = int(open(new_pid).read().strip())
            if other != os.getpid():
                os.kill(other, 0)
                sys.stderr.write(f"thebees worker: {self.agent} already running in {target} as pid {other}\n")
                sys.exit(3)
        except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
            pass
        pid_name = f"{self.agent}.pid"
        if os.path.isdir(old_dir):
            for name in self._own_state_names():
                src = os.path.join(old_dir, name)
                dst = os.path.join(new_dir, name)
                if os.path.exists(src) and not os.path.exists(dst):
                    with contextlib.suppress(OSError):
                        shutil.move(src, dst)
            old_stop = os.path.join(old_dir, f"stop-{self.agent}")
            new_stop = os.path.join(new_dir, f"stop-{self.agent}")
            if os.path.exists(old_stop) and not os.path.exists(new_stop):
                with contextlib.suppress(OSError):
                    shutil.move(old_stop, new_stop)
            old_stop_all = os.path.join(old_dir, "stop-all")
            new_stop_all = os.path.join(new_dir, "stop-all")
            if os.path.exists(old_stop_all) and not os.path.exists(new_stop_all):
                with contextlib.suppress(OSError):
                    shutil.copy2(old_stop_all, new_stop_all)
        write_atomic(new_pid, str(os.getpid()))
        old_pid = os.path.join(old_dir, pid_name)
        try:
            if int(open(old_pid).read().strip()) == os.getpid():
                with contextlib.suppress(FileNotFoundError):
                    os.remove(old_pid)
        except (FileNotFoundError, ValueError, OSError):
            pass
        self.state_dir = new_dir

    def groups(self):
        return self.r.smembers(store.k_groups(self.room, self.agent))

    def any_wakes(self, msgs):
        if not msgs:
            return False
        groups = self.groups()
        return any(store.wakes(m, self.agent, groups) for m in msgs)

    def commit(self, cursor, *, room=None):
        if room is not None and room != self.room:
            return
        target = room or self.room
        if not store.commit_cursor(self.r, target, self.agent, cursor):
            self.follow_move()

    def post(self, to, body, kind="msg", topic="", *, cc="", sha="", status="", auto_generated=False):
        self.follow_move()
        merged_to, held_cc = store.split_cc(to, cc)
        actual, _ = store.append_post(
            self.r,
            self.room,
            store.make_fields(
                self.agent, merged_to, body, kind=kind, topic=topic, cc=held_cc, sha=sha, status=status,
                auto=auto_generated,
            ),
        )
        if actual != self.room:
            self.follow_move()

    def record_usage(self, usage, *, count_turn=True, counted=None):
        """Add one record to the member's totals. `counted`, when given, replaces the set of journaled compaction
        calls already counted, in the same transaction, so the totals and the set never disagree."""
        self.follow_move()
        key = store.k_member(self.room, self.agent)
        pipe = self.r.pipeline()
        if counted is not None:
            pipe.hset(key, store.OMP_COMPACTIONS_COUNTED, json.dumps(sorted(counted)))
        pipe.hincrby(key, "tokens_in", usage["in"])
        pipe.hincrby(key, "tokens_cached", usage["cached"])
        pipe.hincrby(key, "tokens_out", usage["out"])
        if count_turn:
            pipe.hincrby(key, "turns", 1)
        cost = usage["cost"]
        estimated = usage.get("cost_estimated", False)
        unknown_tokens = int(usage.get("cost_unknown_tokens") or 0)
        if cost is None and not usage.get("priced"):
            cost = self.estimated_cost(usage) or None
            estimated = bool(cost)
            if cost is None and not (getattr(self, "seat", None) or {}).get("local"):
                unknown_tokens += int(usage.get("in") or 0) + int(usage.get("out") or 0)
        if estimated:
            pipe.hset(key, "cost_estimated", "1")
        if cost is not None:
            pipe.hincrbyfloat(key, "cost_usd", cost)
        if unknown_tokens > 0:
            pipe.hincrby(key, "cost_unknown_tokens", unknown_tokens)
        pipe.execute()

    def estimated_cost(self, usage, model=None):
        """List price of a turn whose seat reports tokens but no cost, or None for a local or unknown model."""
        if self.seat.get("local"):
            return None
        model = model or self.r.hget(store.k_member(self.room, self.agent), "model") or self.model
        rate = rates.lookup(model, self.rates)
        return rate and rates.cost(rate, usage["in"], usage["cached"], usage["out"])

    # ---- one wake ------------------------------------------------------------

    def heartbeat(self, done):
        while not done.wait(self.heartbeat_secs):
            with contextlib.suppress(*store.redis_errors("RedisError")):
                target = store.moved_to(self.r, self.room) if self.r is not None else self.room
                store.touch_presence(self.r, target, self.agent)

    def catch_up_note(self, reason):
        if self._is_blind():
            return f"{reason}\n\n"
        return f"{reason} Run `thebees tail --room {self.room} -n 20` to catch up.\n\n"

    def has_earlier_turns(self):
        return int(self.r.hget(store.k_member(self.room, self.agent), "turns") or 0) > 0

    def cold_rotation_reason(self, sid, *, retry=None, cut_off=False, now=None):
        """Reason to start a fresh session instead of resuming `sid`, or None to keep it."""
        in_progress = self.is_cold_rotating() if hasattr(self, "state_dir") else False
        if not sid or ((retry or cut_off) and not in_progress) or thebees_config.is_local(getattr(self, "seat", {})):
            return None
        cold_minutes = getattr(self, "cold_minutes", 0.0)
        cold_tokens = getattr(self, "cold_context_tokens", 0.0)
        if cold_minutes <= 0 or cold_tokens <= 0:
            return None
        saved_sid, ended_at, peak = self.last_context()
        if saved_sid != sid or peak is None or peak <= cold_tokens:
            return None
        idle_s = (time.time() if now is None else now) - ended_at
        if idle_s <= cold_minutes * 60.0:
            return None
        return (
            f"Starting a fresh session after {idle_s / 60.0:.0f}m idle with {peak:,} tokens of context "
            "(your workspace files on disk are untouched)."
        )

    def notes_command(self):
        body = "--body-file .tmp/notes.md" if getattr(self, "seat", {}).get("kind") == "codex" else "-"
        return f"thebees notes --room {self.room} --as {self.agent} {body}"

    def memory_note(self, old_sid=""):
        """What a fresh session gets back from the last one: the member's notes and where to look for the rest."""
        notes, saved_at = "", 0.0
        with contextlib.suppress(Exception):
            notes, saved_at = store.load_notes(self.r, self.room, self.agent)
        if notes:
            age = max(0.0, time.time() - saved_at) / 60.0
            parts = [f"Your notes, saved {age:.0f}m ago with `thebees notes`:\n{notes}"]
        else:
            parts = ["You had no notes saved with `thebees notes`."]
        if self._is_blind():
            parts.append(f"Keep your notes current with `{self.notes_command()}`.")
        else:
            parts.append(
                f"Find anything said in this room with `thebees search --room {self.room} --agent {self.agent} <term>` "
                "(drop --agent to search every post) and read a reply chain with "
                f"`thebees thread --room {self.room} <id>`. Keep your notes current with `{self.notes_command()}`."
            )
        transcript = ""
        with contextlib.suppress(Exception):
            transcript = old_transcript(self, old_sid)
        if transcript:
            parts.append(f"Your previous conversation is saved at {transcript}; search it for what you never posted.")
        return "\n\n".join(parts)

    def idle_compact_due(self, sid, *, now=None):
        """True when an omp session was left idle (no turn running) for `idle_compact_seconds` above `idle_compact_tokens`."""
        seat = getattr(self, "seat", {})
        seconds = getattr(self, "idle_compact_seconds", 0)
        tokens = getattr(self, "idle_compact_tokens", 0)
        if not sid or seat.get("kind") != "omp" or thebees_config.is_local(seat) or seconds <= 0 or tokens <= 0:
            return False
        saved_sid, ended_at, peak = self.last_context()
        if saved_sid != sid or peak is None or peak < tokens:
            return False
        return (time.time() if now is None else now) - ended_at >= seconds

    def compact_idle_session(self, sid):
        """Compact the idle session before the next turn resumes it; the idle clock restarts either way."""
        _, _, peak = self.last_context()
        self.compacting = True
        try:
            result = self.invoke("/compact", sid)
        finally:
            self.compacting = False
        if result.returncode:
            print(f"thebees worker: {self.agent}: idle compaction failed (exit {result.returncode}): "
                  f"{result.stderr[-300:]}", file=sys.stderr)
        try:
            self.save_context(sid, peak)
        except OSError as exc:
            print(f"thebees worker: {self.agent}: could not save idle compaction context: {exc}",
                  file=sys.stderr)

    def uncounted_compactions(self):
        """Compaction calls omp journaled for this seat that no record has counted yet (by `file:id`), and the
        counted set the record should write (None: leave it as it is).

        omp prints no usage for a compaction (an idle `/compact` or its own threshold one): it journals each
        model call as a `model_usage` entry in the session file. The journal is the record; the member hash keeps
        which entries were counted, so a failed write or a stop leaves them for the next record, and a room roll
        carries the set with the totals. A member with no set yet (new, rejoined, or older than this field) takes
        the journal as it stands as its baseline: totals that never held those calls must not absorb them now."""
        if self.seat.get("kind") != "omp":
            return {}, None
        try:
            calls = omp_compaction_calls(self.path(f"{self.key}.omp"))
        except OSError as exc:
            print(f"thebees worker: {self.agent}: cannot read omp compaction usage: {exc}", file=sys.stderr)
            return {}, None
        try:
            self.follow_move()
            raw = self.r.hget(store.k_member(self.room, self.agent), store.OMP_COMPACTIONS_COUNTED)
        except store.redis_errors("RedisError") as exc:  # the turn's own usage still records; the calls wait in the journal
            print(f"thebees worker: {self.agent}: cannot read counted compactions: {exc}", file=sys.stderr)
            return {}, None
        if raw is None:
            return {}, set(calls)
        try:
            counted = set(json.loads(raw))
        except (ValueError, TypeError) as exc:  # counting against a lost set would count twice
            print(f"thebees worker: {self.agent}: cannot read counted compactions: {exc}", file=sys.stderr)
            return {}, None
        uncounted = {key: call for key, call in calls.items() if key not in counted}
        return uncounted, (counted | set(uncounted) if uncounted else None)

    def baseline_compactions(self):
        """Record pre-existing omp journal entries at worker start when no counted set exists yet.

        Uses `hsetnx` so restarts keep their existing set, rejoins/upgrades never replay old compactions,
        and a compaction during a brand-new member's very first turn is counted rather than baselined."""
        if (getattr(self, "seat", None) or {}).get("kind") != "omp":
            return
        try:
            calls = omp_compaction_calls(self.path(f"{self.key}.omp"))
        except OSError as exc:
            print(f"thebees worker: {self.agent}: cannot read omp compaction usage: {exc}", file=sys.stderr)
            return
        try:
            self.follow_move()
            self.r.hsetnx(
                store.k_member(self.room, self.agent),
                store.OMP_COMPACTIONS_COUNTED,
                json.dumps(sorted(calls)),
            )
        except store.redis_errors("RedisError") as exc:
            print(f"thebees worker: {self.agent}: cannot initialize counted compactions: {exc}", file=sys.stderr)

    def flush_compactions(self):
        """Count any uncounted omp compaction calls before retiring; failures must not block exit."""
        if (getattr(self, "seat", None) or {}).get("kind") != "omp":
            return
        try:
            self.record_compactions()
        except Exception as exc:  # noqa: BLE001
            print(f"thebees worker: {self.agent}: could not record compaction usage on retire: {exc}", file=sys.stderr)

    def record_compactions(self):
        """Count journaled compaction calls now, outside a turn: a stop during `/compact` may retire the worker."""
        compactions, counted = self.uncounted_compactions()
        if counted is not None:
            usage = self.priced_total(list(compactions.values())) if compactions else NO_USAGE
            self.record_usage(usage, count_turn=False, counted=counted)

    def priced_total(self, parts):
        """One usage record for several model calls, each priced by its own model before they are summed.

        A part whose cost stays unknown (an unlisted non-local model) adds tokens and no cost, and records
        those tokens in `cost_unknown_tokens` so the board marks the cost as partial rather than merely
        approximate; `priced=True` keeps record_usage from pricing them as the worker's model."""
        costs, estimated = [], any(part.get("cost_estimated") for part in parts)
        unknown_tokens = sum(int(part.get("cost_unknown_tokens") or 0) for part in parts)
        is_local = bool((getattr(self, "seat", None) or {}).get("local"))
        for part in parts:
            cost = part["cost"]
            if cost is None:
                cost = self.estimated_cost(part, part.get("model"))
                estimated = True  # priced from a list, or not at all: either way the total is approximate
            if cost is not None:
                costs.append(cost)
            elif not is_local:
                unknown_tokens += int(part.get("in") or 0) + int(part.get("out") or 0)
        return {
            **parts[0], "in": sum(p["in"] for p in parts), "cached": sum(p["cached"] for p in parts),
            "out": sum(p["out"] for p in parts), "cost": sum(costs) if costs else None,
            "cost_estimated": estimated, "cost_unknown_tokens": unknown_tokens, "priced": True,
        }

    def notes_nudge(self):
        """A line asking a large session to save notes, since it starts over after `cold_minutes` idle."""
        cold_minutes = getattr(self, "cold_minutes", 0.0)
        cold_tokens = getattr(self, "cold_context_tokens", 0.0)
        if cold_minutes <= 0 or cold_tokens <= 0 or thebees_config.is_local(getattr(self, "seat", {})):
            return ""
        _, _, peak = self.last_context()
        if peak is None or peak <= cold_tokens:
            return ""
        return (
            f"Your conversation holds {peak:,} tokens, so after {cold_minutes:.0f}m idle it starts over. "
            f"Before this turn ends, save your decisions, state and next steps with `{self.notes_command()}`.\n\n"
        )

    def cold_context_prefix(self, reason, incoming_ids=(), old_sid=""):
        blind = self._is_blind()
        parts = [self.catch_up_note(reason).rstrip()]
        brief, own = None, []
        with contextlib.suppress(Exception):
            groups = self.r.smembers(store.k_groups(self.room, self.agent))
            brief, own = store.member_context(
                self.r, self.room, self.agent, groups, max_posts=COLD_OWN_POSTS, blind=blind,
            )
        if brief:
            if brief["id"] not in incoming_ids:
                parts.append(f"Your newest brief ({brief['id']} from {brief['from']}):\n{bound_brief(brief['body'])}")
        else:
            coord = getattr(self, "coordinator", "coordinator")
            hint = "" if blind else f"check `thebees history --room {self.room}` or "
            parts.append(
                f"No brief was found in the last {store.MEMBER_CONTEXT_SCAN_CAP:,} posts of room {self.room}; "
                f"{hint}ask @{coord} if you need it."
            )
        if own:
            lines = ["Your recent posts (oldest first):"]
            for post in own:
                topic = f" [{post['topic']}]" if post["topic"] else ""
                body = post["body"]
                if len(body) > COLD_POST_CHAR_LIMIT:
                    body = body[:COLD_POST_CHAR_LIMIT] + "\n... (truncated)"
                lines.append(f"--- {post['id']} to {post['to']}{topic}\n{body}")
            parts.append("\n\n".join(lines))
        parts.append(self.memory_note(old_sid))
        return "\n\n".join(parts) + "\n\n"

    def run_seat(self, prompt, *, retry=None, cut_off=False, incoming_ids=()):
        sid = self.session()
        self.cold_rotating = False
        if reason := self.cold_rotation_reason(sid, retry=retry, cut_off=cut_off):
            # Keep the old session, context, and usage intact until a fresh turn succeeds and yields its session.
            self.mark_cold_rotating()
            self.cold_rotating = True
            prompt = self.cold_context_prefix(reason, incoming_ids=incoming_ids, old_sid=sid) + prompt
            sid = ""
        elif not sid and (failover_reason := self.read_failover_note()):
            prompt = self.cold_context_prefix(failover_reason, incoming_ids=incoming_ids) + prompt
        elif not sid and not _is_readonly_agy(self) and self.has_earlier_turns():
            prompt = self.catch_up_note("Your earlier session is not available.") + self.memory_note() + "\n\n" + prompt
        elif sid:
            if not (retry or cut_off) and self.idle_compact_due(sid):
                self.compact_idle_session(sid)
            prompt = self.notes_nudge() + prompt
        self.resumed_session = sid
        result = self.invoke(prompt, sid)
        if (
            result.returncode
            and result.returncode != IDLE_EXIT
            and sid
            and not self.fatal(result)
            and resume_failed(result.stderr)
        ):
            self.drop_session()
            self.resumed_session = ""
            result = self.invoke(self.catch_up_note("Previous session unavailable.") + prompt, "")
        return result

    def invoke(self, prompt, sid):
        argv, stdin, env = SEATS[self.seat["kind"]](self, prompt, sid)
        try:
            with tempfile.TemporaryDirectory(prefix="thebees-seat-") as folder:
                return self.run_watched(argv, stdin, env, folder)
        except OSError as exc:
            return failed(argv, 127, f"could not start the seat: {type(exc).__name__}: {exc}")

    def run_watched(self, argv, stdin, env, folder):
        """Run the seat with its streams in files, so a big prompt or a grandchild holding a pipe cannot hang us.

        The model the seat reports reaches the board while it works. The seat is killed after THEBEES_SEAT_TIMEOUT
        seconds without output, and whatever it printed until then is kept."""
        paths = {name: os.path.join(folder, name) for name in ("stdin", "stdout", "stderr")}
        with open(paths["stdin"], "w") as f:
            f.write(stdin or "")
        done = threading.Event()
        seat_kind = (getattr(self, "seat", None) or {}).get("kind") or "cmd"
        seat_label = getattr(self, "harness", None) or seat_kind
        model_label = getattr(self, "model", None) or "-"
        tailer = transcript.TranscriptTailer(paths["stdout"], paths["stderr"], seat_kind)
        with contextlib.suppress(Exception):
            tailer.emit(f"── turn start: {seat_label} {model_label} ──")
        started = time.monotonic()
        watcher = threading.Thread(target=self.watch_model, args=(paths["stdout"], done, tailer), daemon=True)
        with open(paths["stdin"]) as sin, open(paths["stdout"], "w") as sout, open(paths["stderr"], "w") as serr:
            proc = None
            idle = False
            killed = False
            try:
                with exit_signals_held():
                    proc = subprocess.Popen(
                        argv, stdin=sin, stdout=sout, stderr=serr, env=env, cwd=self.workspace, start_new_session=True
                    )
                    if self.turn_started_at is None:
                        self.turn_started_at = time.time()
                watcher.start()
                idle = self.wait_until_idle(proc, [paths["stdout"], paths["stderr"]])
            except (SystemExit, KeyboardInterrupt):
                if proc:
                    stop(proc)
                with contextlib.suppress(Exception):  # nothing may replace the exit
                    self.keep_cut_off_turn(read_text(paths["stdout"]))
                raise
            finally:
                if proc:
                    killed = kill(proc)
                done.set()
                if watcher.is_alive():
                    watcher.join()
                with contextlib.suppress(Exception):
                    tailer.drain(final=True)
                    elapsed = time.monotonic() - started
                    exit_code = IDLE_EXIT if (idle and killed) else (proc.returncode if proc else -1)
                    tailer.emit(f"── turn end: exit={exit_code} ({elapsed:.1f}s) ──")
        stdout, stderr = read_text(paths["stdout"]), read_text(paths["stderr"])
        self.record_model(paths["stdout"])
        if idle and killed:
            return subprocess.CompletedProcess(argv, IDLE_EXIT, stdout, self.idle_message() + stderr[-500:])
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)

    def keep_cut_off_turn(self, stdout):
        """Save what a stopped turn printed, so the respawned worker resumes it and knows the turn may be half done."""
        if self.compacting:  # an idle /compact is not a turn: no cut-off note, only its spend
            try:
                self.record_compactions()
            except Exception as exc:  # nothing may replace the stop; the calls stay in the journal for the next record
                print(f"thebees worker: {self.agent}: could not record compaction usage on stop: {exc}", file=sys.stderr)
            return
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.follow_move()
        with open(self.path("cut-off"), "w"):
            pass
        if getattr(self, "cold_rotating", False):
            self.record_turn(stdout, "", save=False)
            return
        self.record_turn(stdout, self.session())

    def probe_agy_context(self, sid):
        """Query live session context fill for an agy writing seat via `agy acp` `/usage` (no model call).

        Fail-open: returns None if the binary predates `agy acp /usage`, times out, or errors.
        """
        seat = getattr(self, "seat", {})
        if not sid or seat.get("kind") != "agy" or not thebees_config.writes(seat):
            return None
        if getattr(self, "cold_context_tokens", 0.0) <= 0 or thebees_config.is_local(seat):
            return None
        cmd = list(seat.get("command") or ["agy"])
        try:
            isolate.refuse_terminator(cmd, "the seat's command")
        except ValueError:
            return None
        info, _ = usage_live.ask_agy_acp_usage(
            cmd, session_id=sid, cwd=getattr(self, "workspace", None), timeout=5.0, env=base_env(self, sid),
        )
        if not isinstance(info, dict):
            return None
        ctx = info.get("context_tokens")
        return ctx if isinstance(ctx, int) and ctx > 0 else None

    def record_turn(self, stdout, resumed, *, save=True, count_turn=True):
        parsed = parse_output(stdout)
        rotating = getattr(self, "cold_rotating", False)
        sid = parsed["session"] or self.created_session()
        readonly_agy = _is_readonly_agy(self)
        commit_session = save and (not rotating or bool(sid))
        if commit_session:
            if not readonly_agy:
                self.save_session(sid)
            if count_turn and parsed["peak_context"] is None and (sid or resumed) and hasattr(self, "probe_agy_context"):
                probed = self.probe_agy_context(sid or resumed)
                if probed is not None:
                    parsed["peak_context"] = probed
            if count_turn and parsed["peak_context"] is not None:
                self.save_context(sid or resumed, parsed["peak_context"])
            elif rotating and sid:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(self.context_path())
            elif count_turn and (sid or resumed) and hasattr(self, "last_context"):
                saved_sid, _, prev_peak = self.last_context()
                if saved_sid == (sid or resumed) and prev_peak is not None:
                    with contextlib.suppress(OSError):
                        self.save_context(saved_sid, prev_peak)
            if rotating and sid:
                self.clear_cold_rotating()
                self.cold_rotating = False
            elif not rotating and hasattr(self, "state_dir"):
                self.clear_cold_rotating()
            if sid:
                self.clear_failover_note()
        usage = self.turn_usage(parsed, resumed, save=commit_session)
        compactions, counted = self.uncounted_compactions()
        if compactions:
            usage = self.priced_total([usage, *compactions.values()])
        self.record_usage(usage, count_turn=count_turn, counted=counted)
        if readonly_agy and sid:
            Worker.clean_agy_conversation(self, sid)
        return parsed

    def created_session(self):
        if self.seat["kind"] == "omp":
            folder = self.path(f"{self.key}.omp")
            if next(glob.iglob(os.path.join(folder, "**", "*.jsonl"), recursive=True), None):
                return folder
        return ""

    def take_cut_off_note(self):
        try:
            os.remove(self.path("cut-off"))
        except FileNotFoundError:
            return ""
        return CUT_OFF_NOTE

    def idle_message(self):
        return f"seat printed nothing for {self.seat_timeout:.0f}s (THEBEES_SEAT_TIMEOUT)\n"

    def wait_until_idle(self, proc, outputs):
        """Wait for the seat to exit. True when it wrote nothing to `outputs` for the whole limit."""
        limit = self.seat_timeout
        poll = min(5, limit / 4) if limit > 0 else 5
        seen, last_output = output_size(outputs), time.monotonic()
        while True:
            try:
                proc.wait(timeout=poll)
                return False
            except subprocess.TimeoutExpired:
                pass
            size, now = output_size(outputs), time.monotonic()
            if size != seen:
                seen, last_output = size, now
            elif limit > 0 and now - last_output >= limit:
                return proc.poll() is None

    def watch_model(self, out_path, done, tailer=None):
        model_every = MODEL_POLL_SECS
        next_model_check = 0.0
        while not done.wait(MODEL_POLL_SECS):
            if tailer is not None:
                with contextlib.suppress(Exception):
                    tailer.drain()
            now = time.monotonic()
            if now >= next_model_check:
                if self.record_model(out_path):
                    model_every = MODEL_RECHECK_SECS
                next_model_check = now + model_every

    def codex_home(self):
        return isolate.codex_home(self) if isolated(self.seat) and self.seat["kind"] == "codex" else thebees_config.codex_home()

    def record_model(self, out_path):
        """Label the card. A failure here must not cost the turn its result."""
        try:
            model = observed_model(out_path, self.codex_home())
            if model:
                if self.seat.get("kind") == "omp" and "/" not in model and self.model and "/" in self.model:
                    prefix, _, _ = self.model.partition("/")
                    model = f"{prefix}/{model}"
                target = store.moved_to(self.r, self.room)
                self.r.hset(store.k_member(target, self.agent), "model", model)
            return model
        except (*store.redis_errors("RedisError"), OSError, AttributeError, TypeError):
            return ""

    def wake(self, msgs, retry=None, blocked_reason=None):
        self.turn_started_at = None
        stop = threading.Event()
        try:
            self.set_state("working", doing="")
            origin_room = self.room
            if retry is None and not (blocked_reason and self.block_retry_at):
                self.r.hdel(store.k_member(self.room, self.agent), *store.FAILURE_FIELDS)
            head = self.stream_head()
            resumed = self.session()
            threading.Thread(target=self.heartbeat, args=(stop,), daemon=True).start()
            self.start_quota_refresh()
            cut_off_note = self.take_cut_off_note()
            prompt = cut_off_note + self.render(msgs)
            result = self.run_seat(
                prompt, retry=retry, cut_off=bool(cut_off_note), incoming_ids={m["id"] for m in msgs},
            )
            resumed = self.resumed_session
        except store.redis_errors("RedisError") as exc:
            if retry is None or self.turn_started_at is not None:
                raise
            with contextlib.suppress(*store.redis_errors("RedisError")):
                self.report_wake_error(exc, keep_block=True)
            return False
        finally:
            stop.set()
            self.pause_quota_refresh()
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.follow_move()
        if fatal := self.fatal(result):
            self.remember_fatal(fatal, retry)
            try:
                self.record_turn(result.stdout, resumed, save=bool(resumed), count_turn=False)
            except (OSError, ValueError, *store.redis_errors("RedisError")) as exc:
                print(f"thebees worker: cannot record blocked turn: {exc}", file=sys.stderr)
            return False
        if self.turn_started_at is not None:
            self.clear_blocks(self.turn_started_at, recovered=result.returncode == 0)
        save_turn = not (getattr(self, "cold_rotating", False) and result.returncode != 0)
        parsed = self.record_turn(result.stdout, resumed, save=save_turn)
        moved = self.room != origin_room
        auto_reply = not result.returncode and (
            self.replies_on_stdout()
            or not self.posted_since("0-0" if moved else head, skip_carried=moved)
        )
        if (retry or blocked_reason) and self.turn_started_at is not None and not self.current_blocks():
            self.unblocked()
        if result.returncode:
            self.report_crash(result)
            return True
        self.clear_failover_note()
        if auto_reply:
            raw = "" if parsed["session"] else result.stdout
            body = (parsed["text"] or raw or "").strip()
            if body == store.SHUTDOWN:
                body = f"`{body}`"
            if not is_silent_reply(body):
                groups = self.groups() if any(m.get("cc") for m in msgs) else ()
                waking = [m for m in msgs if store.wakes(m, self.agent, groups)]
                waking_msgs = waking or msgs
                reply_kind = auto_kind(waking_msgs)
                role = self._member_role()
                verdict = (
                    parse_verdict_line(body)
                    if reply_kind == AUTO and thebees_config.is_readonly_role(getattr(self, "cfg", None), role)
                    else None
                )
                if verdict is not None and verdict[0] == "HELD":
                    self.post(self.coordinator, body, kind="question", auto_generated=True)
                elif verdict is not None:
                    status, target = verdict
                    waking_senders = list(dict.fromkeys(m["from"] for m in waking_msgs if m.get("from")))
                    if status == "PASS":
                        to = self.coordinator
                        cc = ",".join(s for s in waking_senders if s != self.coordinator)
                    else:
                        non_verifiers = []
                        peer_verifiers = []
                        for sender in waking_senders:
                            sender_role = self.r.hget(store.k_member(self.room, sender), "role")
                            if thebees_config.is_readonly_role(getattr(self, "cfg", None), sender_role):
                                peer_verifiers.append(sender)
                            else:
                                non_verifiers.append(sender)
                        if non_verifiers:
                            to = ",".join(non_verifiers)
                            cc = ",".join([self.coordinator, *peer_verifiers])
                        else:
                            to = self.coordinator
                            cc = ",".join(peer_verifiers)
                    self.post(to, body, kind=store.VERDICT, cc=cc, sha=target, status=status, auto_generated=True)
                else:
                    self.post(senders(waking_msgs), body or "(no output)", kind=reply_kind, auto_generated=True)
        self.set_state("waiting")
        return True

    def fatal(self, result):
        if self.block_keys:
            return blocks.classify(self.seat["kind"], result.returncode, result.stdout, result.stderr)
        return None

    def remember_fatal(self, fatal, retry):
        auth, billing, plan = self.block_keys
        key = {"auth": auth, "billing": billing, "plan": plan}[fatal.code]
        previous = dict(retry or ()).get(key)
        default, cap = self.block_timing(fatal.code)
        mark = previous.after_failure(fatal, cap=cap) if previous else blocks.Mark.new(fatal, default=default, cap=cap)
        try:
            mark = blocks.record(
                key, mark, replace_before=self.block_cleared_before, retry_fatal=fatal if retry else None, cap=cap,
            )
            saved = True
        except OSError:
            self.defer_block(mark)
            saved = False
        found = dict(self.current_blocks())
        found[key] = mark
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.announce_block(tuple((key, found[key]) for key in self.block_keys if key in found), saved=saved)
        with contextlib.suppress(OSError):
            with open(self.path("cut-off"), "w"):
                pass

    def block_timing(self, code):
        if code == "billing" and self.seat["kind"] == "codex":
            return blocks.CODEX_BILLING_DELAY, blocks.CODEX_BILLING_MAX_DELAY
        return blocks.INITIAL_DELAY, blocks.MAX_DELAY

    def defer_block(self, mark):
        self.block_retry_at = time.monotonic() + mark.delay

    def current_blocks(self):
        return blocks.active(self.block_keys, newer_than=self.block_cleared_before)

    def clear_blocks(self, started_at, *, recovered):
        for key in self.block_keys:
            mark = blocks.read(key)
            if mark and mark.created_at < started_at:
                try:
                    recovered_at = started_at if recovered and mark.code == "billing" and self.seat["kind"] == "codex" else None
                    blocks.remove(key, expected=mark, recovered_at=recovered_at)
                except OSError:
                    self.block_cleared_before = max(self.block_cleared_before, started_at)

    def stream_head(self):
        last = self.r.xrevrange(store.k_stream(self.room), count=1)
        return last[0][0] if last else "0-0"

    def posted_since(self, head, *, skip_carried=False):
        entries = self.r.xrange(store.k_stream(self.room), f"({head}", "+")
        return any(
            fields.get("from") == self.agent and not (skip_carried and fields.get("carried_from"))
            for _, fields in entries
        )

    def replies_on_stdout(self):
        return (self.seat["kind"] == "agy" and not thebees_config.writes(self.seat)) or os.environ.get("THEBEES_SEAT_REPLY") == "stdout"

    def report_crash(self, result):
        self.follow_move()
        structured = blocks.structured_errors(self.seat["kind"], result.stdout)
        details = structured[-1] if structured else ""
        tail = (result.stderr or (result.stdout if not structured else "") or "").strip()[-800:]
        report = "\n".join(dict.fromkeys(filter(None, (details, tail))))
        body = f"{self.agent}: seat `{self.harness}` exited {result.returncode}.\n{report}"
        fields = store.make_fields(self.agent, self.coordinator, body, kind="system", topic=store.SEAT_CRASH_TOPIC)
        actual = store.record_failure(
            self.r, self.room, self.agent, "crash", body, fields,
            state="waiting", doing=f"crashed (exit {result.returncode})",
        )
        if actual != self.room:
            self.follow_move()

    def render(self, msgs):
        omitted = getattr(self, "wake_omitted", None)
        heading = (
            f"New posts for you on the thebees board (room {self.room}), brief then direct posts newest first:"
            if omitted else f"New posts for you on the thebees board (room {self.room}), oldest first:"
        )
        msgs = store.supersede_verdicts(msgs)
        groups = self.groups() if any(m.get("cc") for m in msgs) else ()
        waking = [m for m in msgs if store.wakes(m, self.agent, groups)]
        riding = [m for m in msgs if not store.wakes(m, self.agent, groups)]
        lines = [heading, ""]
        for m in waking:
            lines += [*post_header(m), m["body"], ""]
        if riding:
            if getattr(self, "seat", {}).get("kind") == "agy":
                waking_bytes = sum(len(line.encode("utf-8")) + 1 for line in lines)
                riding_budget = max(0, (AGY_ARGV_LIMIT // 2) - waking_bytes)
                kept_riding = []
                used = 0
                for m in reversed(riding):
                    entry = [*post_header(m), m["body"], ""]
                    entry_bytes = sum(len(line.encode("utf-8")) + 1 for line in entry)
                    if used + entry_bytes > riding_budget:
                        break
                    kept_riding.append(entry)
                    used += entry_bytes
                kept_riding.reverse()
                omitted_riding = len(riding) - len(kept_riding)
                if kept_riding or omitted_riding:
                    lines += ["Also for you, no reply needed (cc, fyi and ack posts held since your last wake):", ""]
                    if omitted_riding:
                        lines += [f"({omitted_riding} older held post(s) omitted to fit agy prompt budget)", ""]
                    for entry in kept_riding:
                        lines += entry
            else:
                lines += ["Also for you, no reply needed (cc, fyi and ack posts held since your last wake):", ""]
                for m in riding:
                    lines += [*post_header(m), m["body"], ""]
        if omitted:
            count, since_id = omitted
            since = store.iso_from_ms(store.ms_of(since_id))
            tail_hint = "" if self._is_blind() else f"`thebees tail --room {self.room} -n 50` or "
            lines += [
                f"({count:,} posts since {since} were left out; "
                f"run {tail_hint}`thebees inbox --room {self.room} --as {self.agent}` to read them.)",
                "",
            ]
        if not self.replies_on_stdout():
            lines.append(f"Reply on the board: {self.reply_command()}")
        return "\n".join(lines)

    def _member_role(self):
        r = getattr(self, "r", None)
        if r is not None:
            return r.hget(store.k_member(self.room, self.agent), "role")
        return getattr(self, "role", None)

    def _lens_prompt(self):
        state_dir = getattr(self, "state_dir", None)
        if not state_dir:
            return ""
        lens_path = os.path.join(state_dir, f"{self.agent}.lens")
        try:
            return read_text(lens_path).strip()
        except OSError:
            return ""

    def role_guide(self):
        role = self._member_role()
        if not thebees_config.is_readonly_role(getattr(self, "cfg", None), role):
            return ""
        if self.replies_on_stdout():
            return (
                "\n- You are a verifier: put your full critique in your final reply and end with exact final line "
                "`VERDICT: PASS <sha-or-plan-id>` or `VERDICT: CHANGES_NEEDED <sha-or-plan-id>`. "
                "If no action is needed, output only `NO_REPLY`. "
                f"{VERIFIER_TEST_RULE} name the suite and the error and end with `VERDICT: HELD <sha-or-plan-id>`, which "
                "asks the coordinator to run it. Give your verdict once you have that output."
            )
        return (
            "\n- You are a verifier: post verdicts only (plus targeted `--kind question` or `@<peer-lens>` "
            "cross-examination when needed), one per commit or plan you checked, with "
            f"`thebees send --room {self.room} --from {self.agent} --kind verdict --sha <full-commit-sha-or-plan-id> "
            "--status PASS|CHANGES_NEEDED --to <who acts on it> --cc <who only tracks it>`. "
            "On CHANGES_NEEDED that is --to the branch owner; on PASS, --to whoever merges. "
            "A later verdict from you on the same SHA replaces the earlier one. "
            "Do not post bare acknowledgments or progress notes; output NO_REPLY instead. "
            f"{VERIFIER_TEST_RULE} send `--kind question` to the coordinator with the suite and the error, and hold your "
            "verdict until you have that suite's output on that commit. "
            "If `thebees send` fails due to sandbox restrictions, put your full critique in your final reply and end "
            "with exact final line `VERDICT: PASS <sha-or-plan-id>` or `VERDICT: CHANGES_NEEDED <sha-or-plan-id>`, "
            "or `VERDICT: HELD <sha-or-plan-id>` when a suite was blocked."
        )

    def reply_command(self):
        body = '"text"' if self.seat["kind"] == "codex" else "-"
        return f"thebees send --room {self.room} --from {self.agent} --to <who> {body}"

    def _is_ultra(self):
        r = getattr(self, "r", None)
        if r is None:
            return False
        return r.hget(store.k_member(self.room, self.agent), "ultra") == "1" or store.is_ultra(r, self.room)

    def _is_blind(self):
        r = getattr(self, "r", None)
        if r is None:
            return False
        return r.hget(store.k_member(self.room, self.agent), "blind") == "1"

    def _inbox_guide(self, *, stdout_only=False, blind=False):
        if blind:
            intro = "Blind review mode: only posts directly addressed to you (and room stop/done signals) are delivered."
            outro = (
                "Judge strictly from the diff, repo code, and declared invariants, treating commit messages and "
                "author claims as untrusted."
            )
            if stdout_only:
                return f"{intro} {outro}"
            return (
                f"{intro} Do not run `thebees tail`, `history`, `search`, `thread`, `watch`, or `logs` to inspect "
                f"room chatter or author pitches; read unread posts addressed to you with "
                f"`thebees poll --room {self.room} --as {self.agent}`. {outro}"
            )
        base = (
            "Posts to you, your groups, or `all` wake you, except cc and fyi posts, which arrive with your next wake. "
            "The first wake includes the newest 20 group or `all` posts."
        )
        if stdout_only:
            return base
        return (
            f"{base}\n  Get more context with `thebees tail --room {self.room} -n 20`. "
            f"Read unread posts with `thebees poll --room {self.room} --as {self.agent}`."
        )

    def system_prompt(self):
        blind = self._is_blind()
        if self.replies_on_stdout():
            rendered = (
                STDOUT_WORKER_PROMPT.replace("{AGENT}", self.agent)
                .replace("{ROOM}", self.room)
                .replace("{COORDINATOR}", self.coordinator)
                .replace("{INBOX_GUIDE}", self._inbox_guide(stdout_only=True, blind=blind))
                .replace("{ROLE_GUIDE}", self.role_guide())
            )
        else:
            text = default_worker_prompt()
            if not text:
                return ""
            rendered = (
                text.replace("{AGENT}", self.agent)
                .replace("{ROOM}", self.room)
                .replace("{COORDINATOR}", self.coordinator)
                .replace("{INBOX_GUIDE}", self._inbox_guide(stdout_only=False, blind=blind))
                .replace("{REPLY}", self.reply_command())
                .replace("{NOTES}", self.notes_command())
                .replace("{SEARCH_GUIDE}", "" if blind else f" Find earlier posts with `thebees search --room {self.room} <term>`.")
                .replace("{ROLE_GUIDE}", self.role_guide())
                .replace("{BODY_GUIDE}", (
                    "Write long posts in the workspace's .tmp/ folder. Use `--body-file .tmp/post.txt`. "
                    "Quote short bodies. Avoid heredocs, pipes, &&, and $(...)."
                    if self.seat["kind"] == "codex" else "Pass the body on stdin."
                ))
            )
        role = self._member_role()
        is_readonly = thebees_config.is_readonly_role(getattr(self, "cfg", None), role)
        if not is_readonly:
            rubric = default_writer_rubric().strip()
            if rubric:
                rendered = f"{rendered}\n\n{rubric}"
        if self._is_ultra():
            if is_readonly:
                rendered = f"{rendered}\n\n{ULTRA_VERIFIER_GUIDE}"
            else:
                ultra_text = default_ultra_prompt().strip()
                if ultra_text:
                    ultra_text = ultra_text.replace("{COORDINATOR}", self.coordinator)
                    rendered = f"{rendered}\n\n{ultra_text}"
        lens = self._lens_prompt()
        if lens:
            rendered = f"{rendered}\n\n{lens}"
        return rendered

    def can_refresh_quota(self):
        if thebees_config.is_local(self.seat):
            return False
        if self.cfg.get("picker") or self.cfg.get("headroom") is None:
            return False
        return headroom.refresh_minutes(self.cfg) > 0

    def start_quota_refresh(self):
        if not self.can_refresh_quota():
            return
        with self.refresh_lock:
            if self.refresh_cancelled.is_set():
                return
            self.refresh_working = True
            self.refresh_stop.clear()
            if self.refresh_thread is None or not self.refresh_thread.is_alive():
                self.refresh_thread = threading.Thread(target=self.refresh_quota_loop, daemon=True)
                self.refresh_thread.start()

    def pause_quota_refresh(self):
        with self.refresh_lock:
            self.refresh_working = False
            self.refresh_stop.set()

    def stop_quota_refresh(self):
        with self.refresh_lock:
            self.refresh_working = False
            self.refresh_cancelled.set()
            self.refresh_stop.set()
            thread = self.refresh_thread
        usage_live.kill_live()
        if thread and thread.is_alive():
            thread.join(timeout=CHILD_CLEANUP_TIMEOUT + 1)

    def refresh_quota_loop(self):
        minutes = headroom.refresh_minutes(self.cfg)
        cadence = minutes * 60.0
        while not self.refresh_cancelled.is_set():
            with self.refresh_lock:
                if not self.refresh_working:
                    return
            self.refresh_quota_once(minutes)
            if self.refresh_cancelled.is_set():
                return
            self.refresh_stop.wait(cadence)
            with self.refresh_lock:
                if not self.refresh_working or self.refresh_cancelled.is_set():
                    return

    def refresh_quota_once(self, minutes):
        try:
            if local.get_mode(self.r, self.room) == "only":
                return
            headroom.refresh_clouds(self.cfg, if_older=minutes, cancel=self.refresh_cancelled)
        except Exception:  # noqa: BLE001  background quota refresh never breaks a turn
            pass

    # ---- main loop -----------------------------------------------------------

    def record_spawn_flags(self):
        """Ensure runtime spawn flags are persisted in the member hash for `thebees restart`."""
        key = store.k_member(self.room, self.agent)
        with contextlib.suppress(*store.redis_errors("RedisError")):
            if not self.r.exists(key):
                return
            fields = {"harness": self.harness}
            if self.model:
                fields["model"] = self.model
            if self.effort:
                fields["effort"] = self.effort
            if self.workspace:
                fields["workspace"] = self.workspace
            self.r.hset(key, mapping=fields)

    def run(self):
        self.lock()
        self._cache_locks = {}
        wt_lock = None
        try:
            ws = getattr(self, "workspace", "")
            sroot = store.state_root()
            wt_lock = build_cache.lock_panel_worktree(ws, sroot)
            if wt_lock is None and build_cache._panel_wt_root_for(ws, sroot) is not None:
                sys.stderr.write(
                    f"thebees worker: warning: could not acquire local worktree pin for {ws}\n"
                )
            cfg = getattr(self, "cfg", None)
            _, writable = build_cache.env_for_workspace(
                cfg, ws, base_env={},
                seat_kind=(getattr(self, "seat", None) or {}).get("kind"), touch=False,
            )
            self._ensure_cache_locks(writable, cfg)
            self.record_spawn_flags()
            self.baseline_compactions()
            if exit_code := self.refuse_if_not_local():
                return exit_code
            self.signal_handoff_ready()
            return self.loop()
        finally:
            self.stop_quota_refresh()
            self.alert_cancelled.set()
            if self.alert_thread:
                self.alert_thread.join(timeout=CHILD_CLEANUP_TIMEOUT + 1)
            build_cache.release_cache_locks([fd for fds in self._cache_locks.values() for fd in fds])
            self._cache_locks.clear()
            if wt_lock is not None:
                build_cache.release_cache_locks([wt_lock])
            self.unlock()

    def _ensure_cache_locks(self, writable_dirs, cfg):
        """Acquire `LOCK_SH` BEFORE stamping `.last_used`; returns the subset of dirs successfully locked and stamped."""
        if not writable_dirs:
            return []
        locks = getattr(self, "_cache_locks", None)
        if locks is None:
            return []
        root = build_cache.cache_root(cfg)
        locked = []
        for d in writable_dirs:
            if d in locks:
                if build_cache._touch_stamp(d, root=root):
                    locked.append(d)
                continue
            fds = build_cache.acquire_cache_locks([d], root=root)
            if not fds:
                continue
            if build_cache._touch_stamp(d, root=root):
                locks[d] = fds
                locked.append(d)
            else:
                build_cache.release_cache_locks(fds)
        return locked

    def refuse_if_not_local(self):
        """In a local-only room a worker whose seat or model is not local retires at once, with a post saying why."""
        if local.get_mode(self.r, self.room) != "only":
            return None
        problem = local.only_violation(self.cfg, self.room, self.harness, self.model)
        if not problem:
            return None
        self.post(self.coordinator, f"{self.agent}: did not start. {problem}", kind="system")
        self.cleanup_agy_session()
        self.set_state("retired", doing="refused: the room is local-only")
        return local.EXIT_REFUSED

    def stop_reason(self):
        for name in (f"stop-{self.agent}", "stop-all"):
            path = os.path.join(self.state_dir, name)
            try:
                text = open(path).read().strip()
            except OSError:
                continue
            return (text.splitlines() or ["stopped"])[0][:200]
        return "stopped"

    def reload_due(self):
        """True between turns when thebees's code or config changed on disk and the new version loads."""
        now = time.monotonic()
        if now < self.next_reload_check:
            return False
        self.next_reload_check = now + self.reload_check_secs
        current = on_disk()
        if current in (self.loaded, self.refused_reload):
            return False
        ok, detail = loads_cleanly(self.harness)
        if ok:
            return True
        self.refused_reload = current
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.post(self.coordinator, f"{self.agent}: thebees changed on disk but does not load, so I keep running the "
                                        f"version I started with: {detail}", kind="system")
        return False

    def loop(self):
        waiting_blocked = False
        while not self.should_stop():
            if self.idle_expired():
                return self.retire_idle()
            if self.reload_due():
                return RELOAD
            marks = self.current_blocks()
            if marks or time.monotonic() < self.block_retry_at:
                waiting_blocked = True
                try:
                    if stopped := self.blocked_stop():
                        return self.retire(stopped)
                    if marks and self.should_attempt_failover(marks):
                        if self.attempt_failover(marks):
                            return 0
                        if self.should_stop():
                            break
                        if stopped := self.blocked_stop():
                            return self.retire(stopped)
                    if exit_code := self.refuse_if_not_local():
                        return exit_code
                    stopped, pending = self.wait_blocked(marks)
                    if not stopped:
                        self.check_stall()
                    if pending and not self.should_stop():
                        self.retry_blocked(marks, *pending)
                except store.redis_errors("RedisError"):
                    stopped = None
                if stopped:
                    return self.retire(stopped)
                sleep_for = min(1, self.wait_secs)
                rem_idle = self.idle_remaining()
                if rem_idle is not None:
                    sleep_for = min(sleep_for, rem_idle)
                if sleep_for > 0:
                    time.sleep(sleep_for)
                continue
            try:
                blocked_reason = self.ready_state()
                if blocked_reason and (exit_code := self.refuse_if_not_local()):
                    return exit_code
            except store.redis_errors("RedisError"):
                if not waiting_blocked:
                    raise
                time.sleep(min(1, self.wait_secs))
                continue
            waiting_blocked = False
            self.failover_tried = None
            self.check_stall()
            if finished := self.wait_ready(blocked_reason):
                return self.retire(finished)
        with contextlib.suppress(*store.redis_errors("RedisError")):
            if waiting_blocked or self.r.hget(store.k_member(self.room, self.agent), "state") == "blocked":
                self.blocked_stop()
        self.cleanup_agy_session()
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.flush_compactions()
            self.set_state("retired", doing=self.stop_reason())
        return 0

    def is_auto_seat(self):
        return self.r.hget(store.k_member(self.room, self.agent), "auto_seat") == "1"

    def failover_cooldown_active(self, now=None):
        raw = self.r.hget(store.k_member(self.room, self.agent), "failover_at")
        if not raw:
            return False
        try:
            last = float(raw)
        except ValueError:
            return False
        return ((time.time() if now is None else now) - last) < FAILOVER_COOLDOWN_SECS

    def should_attempt_failover(self, marks, now=None):
        if not self.cfg.get("failover") or not marks:
            return False
        if self.failover_tried == tuple(marks):
            return False
        if not any(not mark.overdue() for _, mark in marks):
            return False
        if not self.is_auto_seat() or self.failover_cooldown_active(now):
            return False
        return True

    def failover_reason(self, marks):
        parts = list(dict.fromkeys(
            store.terminal_line(f"{mark.code}: {mark.reason}".strip() if mark.reason else mark.code)
            for _, mark in marks if not mark.overdue()
        ))
        if parts:
            return "; ".join(parts)
        first = marks[0][1]
        return store.terminal_line(first.reason or first.code)

    def report_failover_error(self, exc):
        detail = store.terminal_line(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
        with contextlib.suppress(*store.redis_errors("RedisError")):
            self.post(self.coordinator, f"{self.agent}: failover from {self.harness} failed: {detail}", kind="system")

    def wait_handoff_ready(self, proc, ready_path):
        timeout = max(0.2, float(os.environ.get("THEBEES_HANDOFF_TIMEOUT", str(HANDOFF_TIMEOUT))))
        deadline = time.monotonic() + timeout
        expected = str(proc.pid)
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                raise RuntimeError(f"replacement worker exited {rc} before starting")
            try:
                if read_text(ready_path).strip() == expected and proc.poll() is None:
                    return
            except OSError:
                pass
            time.sleep(0.05)
        raise TimeoutError(f"replacement worker did not start within {timeout:g}s")

    def pending_stop(self):
        """Return a pending stop/done post without advancing the saved cursor."""
        msgs, _ = self.blocked_mail(lambda msg: store.is_stop(msg) and self.ends_thebees(msg))
        return msgs[-1] if msgs else None

    def attempt_failover(self, marks):
        """Move a blocked role-spawned worker to another seat via the spawn path, with rollback on failure."""
        self.failover_tried = tuple(marks)
        member_key = store.k_member(self.room, self.agent)
        member = self.r.hgetall(member_key)
        if member.get("auto_seat") != "1" or not member.get("role"):
            return False
        groups = sorted(self.r.smembers(store.k_groups(self.room, self.agent)))
        cursor = self.r.get(store.k_cursor(self.room, self.agent)) or "0-0"
        brief, _ = store.member_context(
            self.r, self.room, self.agent, groups, max_posts=0, blind=member.get("blind") == "1",
        )
        need_brief = brief is not None and store.id_key(brief["id"]) <= store.id_key(cursor)
        spawn_args = argparse.Namespace(
            agent=self.agent,
            room=self.room,
            url=self.url,
            harness=None,
            model=None,
            effort=None,
            role=member["role"],
            track=member.get("track") or "",
            group=groups,
            workspace=member.get("workspace") or self.workspace,
            brief=None,
            frm=self.coordinator,
            base=os.environ.get("THEBEES_BASE") or "",
            room_given=True,
            lens=None,
            lens_label=member.get("lens") or "",
            lens_needs_tools=member.get("lens_needs_tools") == "1",
            no_snapshot=member.get("no_snapshot") == "1",
            blind=member.get("blind") == "1",
            ultra=member.get("ultra") == "1",
        )
        try:
            seat, old_member = thebees_spawn.failover_pick_and_join(
                self.cfg, spawn_args, self.r, datetime.datetime.now(), self.harness,
            )
        except thebees_spawn.LockBusy as exc:
            self.failover_tried = None
            self.report_failover_error(exc)
            return False
        except (thebees_spawn.NeedScores, SystemExit, local.Refused, *store.redis_errors("RedisError"), OSError) as exc:
            self.report_failover_error(exc)
            return False
        if not seat:
            return False

        reason = self.failover_reason(marks)
        usage_path = self.path("usage")
        usage_backup = None
        if os.path.exists(usage_path):
            with contextlib.suppress(OSError):
                usage_backup = open(usage_path, "rb").read()
        cut_off_path = self.path("cut-off")
        had_cut_off = os.path.exists(cut_off_path)
        ready_path = self.path(f"handoff.{os.getpid()}.ready")
        old_agy_sid = self.session() if self.seat.get("kind") == "agy" else ""
        sent_brief_id = None
        proc = None
        try:
            new_seat_cfg = thebees_config.seat(self.cfg, seat["harness"])
            new_key = session_key(seat["harness"], new_seat_cfg, seat["model"])
            for target in (
                self.path(f"{new_key}.session"),
                self.path(f"{new_key}.context"),
                self.path(f"{new_key}.cold"),
                usage_path,
                cut_off_path,
                ready_path,
            ):
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(target)
            if new_seat_cfg["kind"] == "omp":
                shutil.rmtree(self.path(f"{new_key}.omp"), ignore_errors=True)
            note = (
                f"You moved from seat {self.harness} to {seat['harness']} ({reason}). "
                "Your workspace files on disk are untouched."
            )
            write_atomic(self.failover_note_path(), note)
            if need_brief:
                sender = brief["from"] or self.coordinator
                sent_brief_id = self.r.xadd(
                    store.k_stream(self.room),
                    store.make_fields(sender, "@" + self.agent, brief["body"], topic="brief"),
                )
            if self.should_stop() or self.pending_stop():
                raise _FailoverStopped
            proc, _log = thebees_spawn.launch_worker(
                spawn_args,
                seat,
                extra_env={"THEBEES_HANDOFF_FROM": str(os.getpid()), "THEBEES_HANDOFF_READY": ready_path},
            )
            self.wait_handoff_ready(proc, ready_path)
            with contextlib.suppress(FileNotFoundError, OSError):
                os.remove(ready_path)
            with contextlib.suppress(*store.redis_errors("RedisError")):
                self.post(
                    self.coordinator,
                    f"{self.agent} moved from {self.harness} to {seat['harness']}: {reason}",
                    kind="system",
                )
            if old_agy_sid:
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(self.session_path())
                self.clean_agy_conversation(old_agy_sid)
            return True
        except Exception as exc:
            if proc is not None:
                stop(proc)
                with contextlib.suppress(OSError):
                    write_atomic(self.path("pid"), str(os.getpid()))
            for target in (ready_path, self.failover_note_path()):
                with contextlib.suppress(FileNotFoundError, OSError):
                    os.remove(target)
            if usage_backup is not None:
                with contextlib.suppress(OSError):
                    with open(usage_path, "wb") as f:
                        f.write(usage_backup)
            if had_cut_off:
                with contextlib.suppress(OSError):
                    with open(cut_off_path, "w"):
                        pass
            if sent_brief_id:
                with contextlib.suppress(*store.redis_errors("RedisError")):
                    self.r.xdel(store.k_stream(self.room), sent_brief_id)
            with contextlib.suppress(*store.redis_errors("RedisError")):
                pipe = self.r.pipeline()
                pipe.delete(member_key)
                if old_member:
                    pipe.hset(member_key, mapping=old_member)
                pipe.execute()
            if not isinstance(exc, _FailoverStopped):
                self.report_failover_error(exc)
            return False

    def check_stall(self):
        now = time.monotonic()
        if not self.alert_command or now < self.next_stall_check or (self.alert_thread and self.alert_thread.is_alive()):
            return
        self.next_stall_check = now + self.wait_secs
        try:
            episode = store.stalled_room(self.r, self.room, self.cfg["stall_minutes"])
            if not episode or not store.claim_stall_alert(self.r, self.room, episode[0]):
                return
        except store.redis_errors("RedisError"):
            return
        latest, reasons = episode
        lines = [f"thebees room {self.room} stalled after a worker failure at {store.iso_from_ms(store.ms_of(latest))}."]
        for agent, reason in sorted(reasons.items()):
            lines.append(f"{agent}: {store.terminal_text(reason).strip()[:400]}")
        self.alert_thread = threading.Thread(target=self.send_stall_alert, args=("\n".join(lines),))
        self.alert_thread.start()

    def send_stall_alert(self, message):
        command = self.alert_command
        env = dict(os.environ, THEBEES_ALERT_TEXT=message, SWARM_ALERT_TEXT=message)
        argv = (*command, message) if command is MACOS_STALL_ALERT else command
        try:
            with isolated_process(
                argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ) as proc:
                if not self.wait_for_alert(proc, message):
                    return
                if not proc.returncode:
                    return
                detail = f"exited {proc.returncode}"
        except FileNotFoundError:
            detail = f"missing command {command[0]}"
        except subprocess.TimeoutExpired:
            detail = f"timeout after {STALL_ALERT_TIMEOUT} seconds"
        except Exception as exc:
            detail = str(exc)
        body = f"{self.agent}: stall alert command failed ({detail})."
        fields = store.make_fields(self.agent, self.coordinator, body, kind="system", topic=store.STALL_ALERT_TOPIC)
        with contextlib.suppress(*store.redis_errors("RedisError")):
            store.append_post(self.r, self.room, fields)

    def wait_for_alert(self, proc, message):
        deadline = time.monotonic() + STALL_ALERT_TIMEOUT
        payload = message.encode()
        while not self.alert_cancelled.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, STALL_ALERT_TIMEOUT)
            try:
                proc.communicate(payload, timeout=min(remaining, 0.1))
                return True
            except subprocess.TimeoutExpired:
                payload = None
        return False

    def ready_state(self):
        state = self.r.hget(store.k_member(self.room, self.agent), "state")
        if state == "blocked":
            self.recovery_pending = bool(self.block_keys)
            if not self.block_retry_at:
                self.set_state("waiting", doing="")
        elif state != "waiting":
            self.set_state("waiting")
        return self.recovery_pending

    def wait_ready(self, blocked_reason):
        msgs, cursor = self.wait()
        origin_room = self.room
        if stopped := next((m for m in reversed(msgs) if self.ends_thebees(m)), None):
            self.commit(cursor, room=origin_room)
            return stopped
        if msgs and not self.current_blocks() and self.wake_safely(msgs, blocked_reason=blocked_reason):
            if self.room != origin_room:
                self.handled_carried.update(m["id"] for m in msgs)
            self.commit(cursor, room=origin_room)
        if not msgs and blocked_reason and self.block_retry_at:
            self.set_state("waiting", doing="")
            self.block_retry_at = 0
        return None

    def unblocked(self):
        self.follow_move()
        fields = store.make_fields(
            self.agent, self.coordinator, f"{self.agent}: {self.harness} unblocked.",
            kind="system", topic=store.SEAT_RECOVERY_TOPIC,
        )
        actual, _ = store.append_post(self.r, self.room, fields)
        if actual != self.room:
            self.follow_move()
        self.set_state("waiting", doing="")
        self.recovery_pending = False
        self.block_retry_at = 0

    def retire(self, finished):
        self.flush_compactions()
        first_line = (finished["body"].strip().splitlines() or [""])[0][:200]
        Worker.cleanup_agy_session(self)
        self.set_state("retired", doing=first_line)
        return 0

    def blocked_mail(self, matches):
        """Page through the current inbox without advancing the saved cursor."""
        cursor = self.r.get(store.k_cursor(self.room, self.agent)) or "0-0"
        head = store.id_key(self.stream_head())
        while store.id_key(cursor) < head:
            msgs, seen = store.read_from_cursor(self.r, self.room, self.agent, cursor=cursor)
            msgs = [msg for msg in msgs if matches(msg)]
            if msgs or not seen:
                return msgs, seen
            cursor = seen
        return [], None

    def blocked_stop(self):
        origin_room = self.room
        controls, cursor = self.blocked_mail(lambda msg: store.is_stop(msg) and self.ends_thebees(msg))
        if controls:
            self.commit(cursor, room=origin_room)
            return controls[-1]
        return None

    def retry_due(self, marks):
        if not marks:
            return False
        now = time.time()
        shortest_delay = min(mark.delay for _, mark in marks)
        due = max(self.block_retry_at, self.last_retry_at + shortest_delay)
        return time.monotonic() >= due and all(now >= mark.next_probe_at for _, mark in marks)

    def wait_blocked(self, marks):
        if self.follow_move():
            return None, None
        if marks and time.monotonic() >= self.block_retry_at:
            self.announce_block(marks)
        store.touch_presence(self.r, self.room, self.agent)
        if stopped := self.blocked_stop():
            return stopped, None
        if self.retry_due(marks):
            origin_room = self.room
            msgs, cursor = self.blocked_mail(lambda msg: msg["kind"] != ECHO or store.is_stop(msg))
            if stopped := next((m for m in reversed(msgs) if store.is_stop(m) and self.ends_thebees(m)), None):
                self.commit(cursor, room=origin_room)
                return stopped, None
            if msgs:
                return None, (msgs, cursor)
        return None, None

    def announce_block(self, marks, *, saved=True):
        self.follow_move()
        member = store.k_member(self.room, self.agent)
        reason = "\n".join(dict.fromkeys(mark.reason for _, mark in marks))
        state, doing, failure_id = self.r.hmget(member, "state", "doing", "failure_id")
        if (state, doing) == ("blocked", reason) and failure_id:
            return
        descriptions = "; ".join(f"{mark.code}, {key.description}" for key, mark in marks)
        retry = store.iso_from_ms(int(max(mark.next_probe_at for _, mark in marks) * 1000))
        body = f"{self.agent}: {self.harness} blocked ({descriptions}). {reason}"
        if not saved:
            body += " The block mark was not saved."
        body += f" Next retry at {retry}. To retry manually, run thebees unblock {self.harness}."
        fields = store.make_fields(self.agent, self.coordinator, body, kind="blocked")
        actual = store.record_failure(
            self.r, self.room, self.agent, "blocked", reason, fields,
            state="blocked", doing=reason,
        )
        if actual != self.room:
            self.follow_move()

    def retry_blocked(self, marks, msgs, cursor):
        with contextlib.ExitStack() as stack:
            for key, mark in marks:
                try:
                    acquired = stack.enter_context(blocks.locked(key, "retry", blocking=False))
                except OSError:
                    self.defer_block(mark)
                    return
                if not acquired:
                    return
            if self.current_blocks() != marks or not self.retry_due(marks):
                return
            if self.seat["kind"] == "codex":
                billing = next(((key, mark) for key, mark in marks if mark.code == "billing"), None)
                if billing and self.account_defers_retry(*billing):
                    return
            if self.should_stop():
                return
            if local.get_mode(self.r, self.room) == "only" and local.only_violation(
                self.cfg, self.room, self.harness, self.model
            ):
                return
            self.last_retry_at = time.monotonic()
            origin_room = self.room
            if self.wake_safely(msgs, retry=marks):
                if self.room != origin_room:
                    self.handled_carried.update(m["id"] for m in msgs)
                self.commit(cursor, room=origin_room)

    def account_defers_retry(self, key, mark):
        try:
            launch, env = codex_launch(self, "")
            env = {name: value for name, value in env.items() if not name.startswith(("THEBEES_", "SWARM_"))}
            with isolated_process(
                [*launch, "app-server"], cwd=tempfile.gettempdir(), env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ) as proc:
                status = read_codex_usage(proc)
        except Exception:
            return False
        if status is None:
            return False
        reached, allowed = status
        if allowed is True and reached is None:
            with contextlib.suppress(OSError):
                blocks.remove(key, expected=mark, recovered_at=time.time())
            return False
        fatal = blocks.Fatal("billing", mark.reason) if reached == CODEX_WORKSPACE_DEPLETED else None
        _, cap = self.block_timing(mark.code)
        try:
            blocks.renew(key, mark, mark.after_failure(fatal, cap=cap))
        except OSError:
            self.defer_block(mark)
        return True

    def ends_thebees(self, msg):
        return store.ends_thebees(msg, self.r.hget(store.k_member(self.room, msg["from"]), "role"))

    def workspace_head(self):
        """The commit checked out in the workspace: "" when it cannot be read, None with no workspace to read."""
        if not self.workspace:
            return None
        try:
            res = panel.hardened_git(self.workspace, ["rev-parse", "HEAD"])
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return res.stdout.decode("utf-8", "replace").strip().lower() if res.returncode == 0 else ""

    def _is_panel_authority(self, msg):
        sender = msg.get("from") or ""
        if sender and sender == getattr(self, "coordinator", None):
            return True
        r = getattr(self, "r", None)
        if r is not None and sender:
            return r.hget(store.k_member(self.room, sender), "role") == "coordinator"
        return False

    def drop_stale_reviews(self, msgs):
        if not any(store.panel_review_sha(m) is not None for m in msgs):
            return msgs
        groups = self.groups() if getattr(self, "r", None) is not None else ()
        fresh = filter_stale_panel_reviews(
            msgs,
            self.workspace_head(),
            is_authoritative=lambda m: (
                store.addressed_to(m.get("to", ""), self.agent, groups)
                and store.wakes(m, self.agent, groups)
                and self._is_panel_authority(m)
            ),
        )
        if len(fresh) != len(msgs):
            print(
                f"thebees worker: {self.agent}: skipped {len(msgs) - len(fresh)} panel review post(s) for a commit "
                "that is no longer under review",
                file=sys.stderr,
            )
        return fresh

    def wake_safely(self, msgs, retry=None, blocked_reason=None):
        """Wake the seat on `msgs`; True when they are handled and the cursor may move past them.

        Review posts for a superseded commit are dropped first. When nothing that wakes is left, the seat is not
        run, and the posts that only ride along wait in memory for the next wake."""
        riders = getattr(self, "riders", [])
        try:
            fresh = self.drop_stale_reviews(msgs)
            if len(fresh) != len(msgs) and not self.any_wakes(fresh):
                self.riders = riders + fresh
                return True
            handled = self.wake(riders + fresh, retry, blocked_reason)
        except Exception as exc:
            self.report_wake_error(exc, keep_block=bool(retry) and self.turn_started_at is None)
            handled = True
        if handled:
            self.riders = []
            if not retry or self.turn_started_at is not None:
                self.touch_activity()
        return handled

    def report_wake_error(self, exc, *, keep_block=False):
        reason = f"thebees worker error: {type(exc).__name__}: {exc}"
        if keep_block:
            self.post(self.coordinator, f"{self.agent}: {reason}", kind="system")
        else:
            self.report_crash(failed([], 1, reason))


@contextlib.contextmanager
def isolated_process(argv, **options):
    proc = subprocess.Popen(argv, start_new_session=True, **options)
    try:
        yield proc
    finally:
        signal_group(proc, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=CHILD_CLEANUP_TIMEOUT)
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


def codex_account_messages(stream):
    deadline = time.monotonic() + ACCOUNT_READ_TIMEOUT
    buf = b""
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([stream], [], [], min(0.1, remaining))[0]:
            continue
        chunk = os.read(stream.fileno(), 16384)
        if not chunk:
            break
        *lines, buf = (buf + chunk).split(b"\n")
        if len(buf) > 1_048_576:
            break
        yield from json_lines(line.decode(errors="replace") for line in lines)


def read_codex_usage(proc):
    replies = codex_account_messages(proc.stdout)

    def send(*requests):
        proc.stdin.write("".join(json.dumps(request) + "\n" for request in requests).encode())
        proc.stdin.flush()

    send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "thebees", "version": "1"}}})
    initialized = next((reply for reply in replies if reply.get("id") == 1), {})
    if "result" not in initialized or "error" in initialized:
        return None
    send({"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"})
    reply = next((reply for reply in replies if reply.get("id") == 2), {})
    result = blocks.object_or_empty(reply.get("result"))
    limits = blocks.object_or_empty(result.get("rateLimits"))
    reached = limits.get("rateLimitReachedType")
    allowed = result.get("ordinaryUsageAllowed")
    if "error" in reply or "rateLimitReachedType" not in limits:
        return None
    if reached == CODEX_WORKSPACE_DEPLETED:
        return reached, allowed
    if type(allowed) is bool and (reached is None or isinstance(reached, str)):
        return reached, allowed
    return None


VERIFIER_TEST_RULE = (
    "Do not PASS while a test suite that your brief requires, or that covers the changed code, failed or was blocked "
    "when you ran it. If the diff broke it, that is CHANGES_NEEDED. If it fails the same way on the merge base and your "
    "environment is not the cause, name it and judge the diff on the rest. If the environment blocked it (a sandbox, a "
    "missing dependency),"
)


_VERDICT_RE = re.compile(r"^VERDICT:\s+(PASS|CHANGES_NEEDED|HELD)\s+([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])$")


def _non_fenced_lines(text):
    out = []
    fence_char = None
    fence_len = 0
    for line in (text or "").splitlines():
        stripped = line.lstrip()
        if fence_char is None:
            m = re.match(r"^(`{3,}|~{3,})", stripped)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                continue
            out.append(line)
        else:
            m = re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped)
            if m:
                fence_char = None
                fence_len = 0
    return out


def parse_verdict_line(body):
    """Return (status, target) if the final non-empty non-fenced line is a strict VERDICT line, else None."""
    lines = [ln.strip() for ln in _non_fenced_lines(body) if ln.strip()]
    if not lines:
        return None
    last = lines[-1]
    while len(last) >= 2 and (
        (last.startswith("**") and last.endswith("**"))
        or (last.startswith("`") and last.endswith("`"))
    ):
        if last.startswith("**") and last.endswith("**"):
            last = last[2:-2].strip()
        elif last.startswith("`") and last.endswith("`"):
            last = last[1:-1].strip()
    m = _VERDICT_RE.match(last)
    return (m.group(1), m.group(2)) if m else None


def filter_stale_panel_reviews(msgs, workspace_head, *, is_authoritative=None):
    """`msgs` without the panel review posts whose commit is no longer the one under review.

    A review post names its commit in its topic (`panel-review:<sha>`). Only authoritative posts (by default
    every `panel-review:` post when no predicate is given, or waking coordinator posts when called by `Worker`)
    participate in supersession. Every other post is kept as it is.
    """
    reviews = [
        (m, sha) for m in msgs
        if (sha := store.panel_review_sha(m)) is not None
        and (is_authoritative is None or is_authoritative(m))
    ]
    if not reviews:
        return msgs
    newest = max(reviews, key=lambda review: store.id_key(review[0]["id"]))[1]

    def current(sha):
        if sha != newest:
            return False
        return workspace_head is None or (len(sha) >= 7 and workspace_head.startswith(sha.lower()))

    stale = {m["id"] for m, sha in reviews if not current(sha)}
    return [m for m in msgs if m["id"] not in stale]


def auto_kind(msgs):
    """When a seat posts nothing itself, the worker posts its final text with kind 'auto'.
    If every message in the wake was already auto/echo, the reply is 'echo' so two non-posting seats stop."""
    return ECHO if all(m["kind"] in (AUTO, ECHO) or m.get("auto") == "1" for m in msgs) else AUTO


def is_silent_reply(text):
    """True when a seat explicitly opted out of replying on the board."""
    return (text or "").strip() == SILENT_REPLY


# ---- seats: (worker, prompt, session_id) -> (argv, stdin, env) ---------------

def _base_env_with_cache(w, sid):
    extra_dirs = [os.path.dirname(sys.executable)]
    if os.environ.get("THEBEES_BIN"):
        extra_dirs.insert(0, os.path.dirname(os.path.abspath(os.environ["THEBEES_BIN"])))
    raw_path = os.pathsep.join([*extra_dirs, os.environ.get("PATH", "")])
    # Strip terminal-multiplexer shims and coordinator-only env vars so headless seats don't inherit them.
    path = os.pathsep.join(p for p in raw_path.split(os.pathsep) if p and "/cmux-cli-shims" not in p)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CMUX_", "QUEENS_"))}
    if isolated(w.seat):
        env = isolate.clean_env(env, w.seat["kind"])
    redis_url = getattr(w, "url", store.default_url())
    env.update(
        THEBEES_AGENT=w.agent,
        THEBEES_SESSION=sid,
        THEBEES_ROOM=w.room,
        THEBEES_REDIS_URL=redis_url,
        SWARM_AGENT=w.agent,
        SWARM_SESSION=sid,
        SWARM_ROOM=w.room,
        SWARM_REDIS_URL=redis_url,
        PATH=path,
        CLAUDECODE="",
        CLAUDE_CODE_ENTRYPOINT="",
    )
    if getattr(w, "no_build_cache", False):
        env["THEBEES_NO_BUILD_CACHE"] = "1"
        return env, []
    if getattr(w, "cargo_target_dir", None):
        env["CARGO_TARGET_DIR"] = w.cargo_target_dir
        return env, [w.cargo_target_dir]
    ensure_locks = getattr(w, "_ensure_cache_locks", None)
    cfg = getattr(w, "cfg", None)
    cache_env, writable_dirs = build_cache.env_for_workspace(
        cfg,
        getattr(w, "workspace", ""),
        env,
        seat_kind=(getattr(w, "seat", None) or {}).get("kind"),
        touch=not callable(ensure_locks),
    )
    if callable(ensure_locks) and writable_dirs:
        locked_dirs = set(ensure_locks(writable_dirs, cfg))
        unlocked_dirs = set(writable_dirs) - locked_dirs
        if unlocked_dirs:
            cache_env = {k: v for k, v in cache_env.items() if v not in unlocked_dirs}
            writable_dirs = [d for d in writable_dirs if d in locked_dirs]
    if cache_env:
        env.update(cache_env)
    return env, writable_dirs


def base_env(w, sid):
    return _base_env_with_cache(w, sid)[0]


def isolated(seat):
    return thebees_config.is_local(seat) and seat["kind"] in thebees_config.HARNESS_KINDS


def session_key(harness, seat, model):
    """What a session belongs to: its seat, and for a local seat its model too. Session files and the omp session
    directory carry it in their names, so a conversation made on another seat is never looked at, let alone resumed."""
    key = re.sub(r"[^A-Za-z0-9._-]", "_", harness)
    if thebees_config.is_local(seat):
        key += "-" + hashlib.sha1((model or "").encode()).hexdigest()[:10]
    return key


def claude_config_dirs(w):
    """Where a Claude seat may keep its sessions: its launcher's CLAUDE_CONFIG_DIR, its isolated home, then ours."""
    for word in getattr(w, "seat", {}).get("launcher") or ():
        if word.startswith("CLAUDE_CONFIG_DIR="):
            yield word.split("=", 1)[1]
    if isolated(getattr(w, "seat", {})):
        yield isolate.claude_home(w)
    yield os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def old_transcript(w, sid):
    """The saved conversation of session `sid` on this seat, or "" when it cannot be found."""
    seat = getattr(w, "seat", {})
    if not sid:
        return ""
    kind = seat.get("kind")
    if kind == "claude":
        for base in claude_config_dirs(w):
            pattern = os.path.join(glob.escape(os.path.expanduser(base)), "projects", "*", glob.escape(sid) + ".jsonl")
            if hits := glob.glob(pattern):
                return hits[0]
    if kind == "omp" and os.path.isdir(directory := w.path(f"{w.key}.omp")):
        return directory
    return ""


def launcher(w, default):
    """The seat's command prefix: its `launcher`, such as [env, ANTHROPIC_BASE_URL=..., claude], else the bare binary."""
    words = list(w.seat.get("launcher") or [default])
    isolate.refuse_terminator(words, "the seat's launcher")
    return words


_CLAUDE_LOCKDOWN_TOOLS = ("Edit", "Write", "Bash(gh:*)")


def _lockdown_claude_flags(flags):
    """Strip write/gh tools from --allowedTools and ensure --disallowedTools blocks them."""
    blocked = set(_CLAUDE_LOCKDOWN_TOOLS)
    out = []
    existing_disallowed = set()
    i = 0
    while i < len(flags):
        arg = flags[i]
        if arg.startswith("--allowedTools="):
            kept = [t for t in arg.split("=", 1)[1].split(",") if t and t not in blocked]
            if kept:
                out.append(f"--allowedTools={','.join(kept)}")
            i += 1
            continue
        if arg == "--allowedTools":
            j = i + 1
            kept_args = []
            while j < len(flags) and not flags[j].startswith("-"):
                kept_parts = [t for t in flags[j].split(",") if t and t not in blocked]
                if kept_parts:
                    kept_args.append(",".join(kept_parts))
                j += 1
            if kept_args:
                out.append(arg)
                out.extend(kept_args)
            i = j
            continue
        if arg.startswith("--disallowedTools="):
            existing_disallowed.update(t for t in arg.split("=", 1)[1].split(",") if t)
            out.append(arg)
            i += 1
            continue
        if arg == "--disallowedTools":
            out.append(arg)
            j = i + 1
            while j < len(flags) and not flags[j].startswith("-"):
                existing_disallowed.update(t for t in flags[j].split(",") if t)
                out.append(flags[j])
                j += 1
            i = j
            continue
        out.append(arg)
        i += 1
    missing = [t for t in _CLAUDE_LOCKDOWN_TOOLS if t not in existing_disallowed]
    if missing:
        out.extend(["--disallowedTools", *missing])
    return out


def claude_seat(w, prompt, sid):
    flags = list(shlex.split(os.environ["THEBEES_CLAUDE_FLAGS"]) if "THEBEES_CLAUDE_FLAGS" in os.environ else w.claude_flags)
    isolate.refuse_terminator(flags, "THEBEES_CLAUDE_FLAGS" if "THEBEES_CLAUDE_FLAGS" in os.environ else "claude_flags")
    flags = thebees_config.migrate_legacy_claude_flags(flags)
    r = getattr(w, "r", None)
    role = r.hget(store.k_member(w.room, w.agent), "role") if r is not None else getattr(w, "role", None)
    if thebees_config.is_readonly_role(getattr(w, "cfg", None), role):
        flags = _lockdown_claude_flags(flags)
    if sid:
        session = ["--resume", sid]
        session_id = sid
    else:
        session_id = str(uuid.uuid4())
        session = ["--session-id", session_id, "--append-system-prompt", w.system_prompt()]
    model = ["--model", w.model] if w.model else []
    effort = ["--effort", w.effort] if w.effort else []
    launch = launcher(w, "claude")
    compact_tokens = 0 if thebees_config.is_local(w.seat) else int(getattr(w, "compact_tokens", 0) or 0)
    has_autocompact = any(a == "--autocompact" or a.startswith("--autocompact=") for a in (*launch, *flags))
    compact = ["--autocompact", str(compact_tokens)] if compact_tokens >= 100_000 and not has_autocompact else []
    env = base_env(w, sid)
    tail = []
    if isolated(w.seat):
        endpoint = w.seat["endpoint"]
        flags, user = isolate.split_settings(flags)
        header_kw = dict(room=w.room, agent=w.agent, session_id=session_id)
        tail = ["--settings", json.dumps(isolate.merge_settings(user, isolate.claude_settings_env(endpoint, **header_kw)))]
        env.update(isolate.claude_process_env(endpoint, **header_kw), CLAUDE_CONFIG_DIR=isolate.claude_home(w))
        isolate.exempt_from_proxy(env, isolate.endpoint_host(endpoint))
    argv = [*launch, "-p", "--output-format", "stream-json", "--verbose", *flags, *compact, *session, *model, *effort, *tail]
    return argv, prompt, env


def _codex_launch_with_cache(w, sid):
    env, writable_dirs = _base_env_with_cache(w, sid)
    head = launcher(w, "codex")
    if isolated(w.seat):
        env["CODEX_HOME"] = isolate.prepare_codex_home(w)
        head += isolate.codex_flags(w.seat["endpoint"])
        isolate.exempt_from_proxy(env, isolate.endpoint_host(w.seat["endpoint"]))
    return head, env, writable_dirs


def codex_launch(w, sid):
    head, env, _ = _codex_launch_with_cache(w, sid)
    return head, env


def codex_seat(w, prompt, sid):
    head, env, writable_dirs = _codex_launch_with_cache(w, sid)
    model = ["-m", w.model] if w.model else []
    effort = ["-c", f"model_reasoning_effort={w.effort}"] if w.effort else []
    compact_tokens = 0 if thebees_config.is_local(w.seat) else int(getattr(w, "compact_tokens", 0) or 0)
    has_compact = any("model_auto_compact_token_limit=" in a for a in head)
    compact = ["-c", f"model_auto_compact_token_limit={compact_tokens}"] if compact_tokens > 0 and not has_compact else []
    if sid:
        # `codex exec resume` takes no -s and does not inherit the first turn's sandbox; without this a resumed
        # turn runs read-only and the worker cannot edit its worktree.
        sandbox = ["-c", 'sandbox_mode="workspace-write"']
        if writable_dirs:
            sandbox += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(writable_dirs, ensure_ascii=False)}"]
        return [*head, "exec", "resume", "--json", "--skip-git-repo-check", *sandbox, *model, *effort, *compact, sid, "-"], prompt, env
    add_dirs = [arg for d in writable_dirs for arg in ("--add-dir", d)]
    argv = [*head, "exec", "--json", "-s", "workspace-write", "--skip-git-repo-check", *add_dirs, *model, *effort, *compact, "-"]
    return argv, w.system_prompt() + "\n\n" + prompt, env


def write_omp_compact_config(path, threshold_tokens=0):
    # omp's own idle compaction is left off: a headless `omp -p` turn only stays alive while it works or waits on
    # its background jobs, so its idle timer would fire mid-turn. thebees compacts after a real idle instead.
    lines = ["compaction:", "  enabled: true", "  idleEnabled: false"]
    if threshold_tokens > 0:
        lines.append(f"  thresholdTokens: {int(threshold_tokens)}")
        lines.append("  modelThresholdsEnabled: false")
    content = "\n".join(lines) + "\n"
    try:
        if read_text(path) == content:
            return path
    except OSError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_atomic(path, content)
    return path


def omp_seat(w, prompt, sid):
    is_local = thebees_config.is_local(w.seat)
    if is_local:
        problem = isolate.omp_model_problem(w.model)
        if problem:
            raise SystemExit(f"a local omp seat's model {w.model!r} {problem}")
    session_dir = w.path(f"{w.key}.omp")
    effort = ["--thinking", w.effort] if w.effort else []
    profile = ["--profile", w.seat["profile"]] if is_local else []
    compact_tokens = 0 if is_local else int(getattr(w, "compact_tokens", 0) or 0)
    idle_seconds = 0 if is_local else int(getattr(w, "idle_compact_seconds", 0) or 0)
    compact = (
        ["--config", write_omp_compact_config(w.path(f"{w.key}.omp.config.yml"), compact_tokens)]
        if (compact_tokens > 0 or idle_seconds > 0)
        else []
    )
    model = ["--model", w.model] if w.model else []
    head = [*launcher(w, "omp"), *profile, *compact, "-p", "--mode", "json", "--session-dir", session_dir, *model, *effort]
    if sid:
        return [*head, "-c", prompt], None, base_env(w, sid)
    argv = [*head, w.system_prompt() + "\n\n" + prompt]
    return argv, None, base_env(w, sid)

def _utf8_truncate_bytes(text, max_bytes, suffix=""):
    """Truncate `text` (after NUL replacement) so `text + suffix` is at most `max_bytes` UTF-8 bytes."""
    clean = (text or "").replace("\x00", "?")
    if len(clean.encode("utf-8")) <= max_bytes:
        return clean
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    if budget == 0:
        return suffix_bytes[:max_bytes].decode("utf-8", "ignore")
    cut = clean.encode("utf-8")[:budget].decode("utf-8", "ignore")
    return cut + suffix


def agy_prompt(text):
    argument = f"--print={text}".replace(chr(0), "?")
    size = len(argument.encode("utf-8"))
    if size > AGY_ARGV_LIMIT:
        raise ValueError(f"agy prompt is too large for one command-line argument ({size} bytes; limit {AGY_ARGV_LIMIT} bytes)")
    return argument


def agy_seat(w, prompt, sid):
    cmd = list(w.seat.get("command") or ["agy"])
    isolate.refuse_terminator(cmd, "the seat's command")
    model = ["--model", w.model] if w.model else []
    max_text_bytes = AGY_ARGV_LIMIT - len("--print=")
    if thebees_config.writes(w.seat):
        resume = ["--resume", sid] if sid else []
        prefix = "" if sid else w.system_prompt() + "\n\n"
        text = prefix + prompt
        if len(text.replace("\x00", "?").encode("utf-8")) > max_text_bytes:
            prefix_bytes = len(prefix.replace("\x00", "?").encode("utf-8"))
            prompt_budget = max_text_bytes - prefix_bytes
            if prompt_budget > len(AGY_TRUNCATED_SUFFIX.encode("utf-8")):
                text = prefix + _utf8_truncate_bytes(prompt, prompt_budget, AGY_TRUNCATED_SUFFIX)
            else:
                text = _utf8_truncate_bytes(text, max_text_bytes, AGY_TRUNCATED_SUFFIX)
        argv = [
            *cmd,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
            *resume,
            *model,
            agy_prompt(text),
        ]
        return argv, None, base_env(w, sid)
    r = getattr(w, "r", None)
    no_snapshot = bool(getattr(w, "no_snapshot", False) or (r and r.hget(store.k_member(w.room, w.agent), "no_snapshot") == "1"))
    note = AGY_PLAN_NOTE if no_snapshot else AGY_NOTE
    sys_prompt = w.system_prompt()
    base_parts = [sys_prompt, note, prompt]
    base_text = "\n\n".join(base_parts)
    snapshot = "" if no_snapshot else workspace_snapshot(w.workspace, base_ref=getattr(w, "base", None))
    if snapshot:
        base_bytes = len(base_text.replace("\x00", "?").encode("utf-8"))
        snap_budget = max_text_bytes - base_bytes - 2
        if snap_budget <= 0:
            snapshot = ""
        elif len(snapshot.replace("\x00", "?").encode("utf-8")) > snap_budget:
            snapshot = _utf8_truncate_bytes(
                snapshot, snap_budget, "\n===== snapshot truncated to fit agy argv limit =====\n",
            )
    text = "\n\n".join([*base_parts, snapshot]) if snapshot else base_text
    if len(text.replace("\x00", "?").encode("utf-8")) > max_text_bytes:
        head = "\n\n".join([sys_prompt, note]) + "\n\n"
        head_bytes = len(head.replace("\x00", "?").encode("utf-8"))
        prompt_budget = max_text_bytes - head_bytes
        if prompt_budget > len(AGY_TRUNCATED_SUFFIX.encode("utf-8")):
            text = head + _utf8_truncate_bytes(prompt, prompt_budget, AGY_TRUNCATED_SUFFIX)
        else:
            text = _utf8_truncate_bytes(text, max_text_bytes, AGY_TRUNCATED_SUFFIX)
    argv = [
        *cmd,
        "--sandbox",
        "--mode",
        "plan",
        "--disable-slash-commands",
        "--output-format",
        "json",
        *model,
        agy_prompt(text),
    ]
    return argv, None, base_env(w, sid)


def cmd_seat(w, prompt, sid):
    cmd = w.seat.get("command") or shlex.split(os.environ["THEBEES_SEAT_CMD"])
    return list(cmd), prompt, base_env(w, sid)


SEATS = {
    "claude": claude_seat,
    "codex": codex_seat,
    "omp": omp_seat,
    "agy": agy_seat,
    "cmd": cmd_seat,
}


# ---- read-only workspace snapshot (for tool-less seats like agy) -------------

def git(workspace, *args):
    try:
        res = subprocess.run(["git", "-C", workspace, *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def snapshot_base(workspace, base_ref=None):
    """Commit the member's work starts from: `base_ref`, THEBEES_BASE, else merge-base with the first ref that resolves."""
    head = (git(workspace, "rev-parse", "HEAD") or "").strip()
    for ref in filter(None, (base_ref, os.environ.get("THEBEES_BASE"), *BASE_CANDIDATES)):
        base = (git(workspace, "merge-base", "HEAD", ref) or "").strip()
        if base and base != head:
            return base
    return None


def committed_work(workspace, base_ref=None):
    base = snapshot_base(workspace, base_ref=base_ref)
    if base:
        return f"----- commits since {base[:12]} -----\n" + (git(workspace, "log", "-p", "--reverse", f"{base}..HEAD") or "")
    shown = git(workspace, "show", "HEAD")
    return f"----- last commit -----\n{shown}" if shown else ""


def workspace_snapshot(workspace, base_ref=None):
    """Committed work since base, uncommitted diff, and untracked files, capped at SNAPSHOT_LIMIT bytes."""
    if not workspace or not os.path.isdir(workspace):
        return ""
    parts = [f"===== workspace {workspace} =====", committed_work(workspace, base_ref=base_ref)]
    diff = git(workspace, "diff", "HEAD")
    if diff:
        parts.append("----- uncommitted (git diff HEAD) -----\n" + diff)
    listed = git(workspace, "ls-files", "--others", "--exclude-standard")
    for name in (listed.split() if listed is not None else sorted(os.listdir(workspace))):
        parts.append(file_block(workspace, name))
    return truncate("\n".join(p for p in parts if p))


def truncate(text):
    data = text.encode("utf-8", "replace")
    if len(data) <= SNAPSHOT_LIMIT:
        return text
    cut = len(data) - SNAPSHOT_LIMIT
    return data[:SNAPSHOT_LIMIT].decode("utf-8", "ignore") + f"\n===== snapshot truncated: {cut} more bytes not shown =====\n"


def file_block(workspace, name):
    path = os.path.join(workspace, name)
    try:
        with open(path, errors="replace") as f:
            return f"----- {name} -----\n{f.read()}"
    except (IsADirectoryError, FileNotFoundError, PermissionError):
        return ""


# ---- JSON output & token usage parsing ---------------------------------------

def json_objects(text):
    return json_lines((text or "").split("\n"))


NO_USAGE = {"in": 0, "cached": 0, "out": 0, "cost": None, "priced": True}


def omp_compaction_calls(folder):
    """The compaction `model_usage` entries omp journaled in the session files under `folder`, by `file:id`.

    A session's journal sits at the top of its session dir; subdirectories hold advisor journals. Listing the
    dir raises on any error but a missing dir, so an unreadable dir never reads as an empty journal."""
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return {}
    calls = {}
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(folder, name), errors="replace") as lines:
            for obj in json_lines(line for line in lines if '"model_usage"' in line):
                purpose = str(obj.get("purpose") or "")
                if obj.get("type") != "model_usage" or not purpose.startswith("compaction:"):
                    continue
                if isinstance(obj.get("usage"), dict):
                    fresh, cached, out, cost = omp_usage(obj["usage"])
                    calls[f"{name}:{obj.get('id')}"] = {
                        "in": fresh, "cached": cached, "out": out, "cost": cost, "model": obj.get("model"),
                    }
    return calls


def json_lines(lines):
    for line in lines:
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except (ValueError, RecursionError):
                continue


def usage_tokens(usage):
    """(fresh in, cache reads, out). Claude and agy separate cache reads; Codex counts them inside input."""
    embedded_cached = usage.get("cached_input_tokens") or 0
    fresh = (usage.get("input_tokens") or 0) - embedded_cached + (usage.get("cache_creation_input_tokens") or 0)
    cached = (usage.get("cache_read_input_tokens") or 0) + (usage.get("cache_read_tokens") or 0) + embedded_cached
    return fresh, cached, usage.get("output_tokens") or 0


def output_size(paths):
    return sum(os.path.getsize(p) for p in paths)


def signal_group(proc, sig):
    # macOS answers PermissionError when the seat exited a moment ago.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def kill(proc):
    """Kill a running seat and everything it started. True when it had to be killed."""
    if proc.poll() is None:
        signal_group(proc, signal.SIGKILL)
        proc.wait()
        return True
    return False


def stop(proc):
    """Ask a running seat to exit, then kill whatever it leaves behind."""
    if proc.poll() is not None:
        return
    signal_group(proc, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=STOP_GRACE_SECS)
    signal_group(proc, signal.SIGKILL)
    proc.wait()


@contextlib.contextmanager
def exit_signals_held():
    """Deliver a stop signal only once the block is done, so a seat that is starting has an owner to kill it."""
    held = []
    usual = {}
    for sig in (*EXIT_SIGNALS, signal.SIGINT):
        if signal.getsignal(sig) not in (signal.SIG_IGN, signal.SIG_DFL):
            usual[sig] = signal.signal(sig, lambda signum, _frame: held.append(signum))
    try:
        yield
    finally:
        for sig, handler in usual.items():
            signal.signal(sig, handler)
        if held:
            signal.raise_signal(held[0])


def exit_on_signal(signum, _frame):
    """Unwind instead of dying on the spot, so the seat is killed and the pid lock is released."""
    for sig in EXIT_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    sys.exit(128 + signum)


def write_atomic(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def read_text(path):
    with open(path, errors="replace") as f:
        return f.read()


def observed_model(out_path, codex_home):
    """The model a seat reports running: Claude's init event, omp's assistant messages, or Codex's session file."""
    model = ""
    with open(out_path, errors="replace") as lines:
        for obj in json_lines(lines):
            model = reported_model(obj, codex_home) or model
    return model


def reported_model(obj, codex_home):
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init":
        return obj.get("model")
    if kind == "thread.started":
        return codex_session_model(obj.get("thread_id"), codex_home)
    message = obj.get("message") or {}
    if kind in ("message_start", "turn_end") and message.get("role") == "assistant":
        model = message.get("model")
        provider = message.get("provider")
        if model and provider and "/" not in model:
            return f"{provider}/{model}"
        return model
    return None


def codex_session_model(thread_id, home=None):
    """Codex's --json stream names no model; its session file records one per turn."""
    if not thread_id:
        return None
    pattern = os.path.join(glob.escape(home or thebees_config.codex_home()), "sessions", "*", "*", "*", f"rollout-*-{glob.escape(thread_id)}.jsonl")
    model = None
    for path in glob.glob(pattern):
        model = last_turn_model(path) or model
    return model


def last_turn_model(path):
    """Read line by line: the file holds the whole session, and a busy worker reads it every few seconds."""
    model = None
    with open(path, errors="replace") as lines:
        for obj in json_lines(line for line in lines if '"turn_context"' in line):
            if obj.get("type") == "turn_context":
                model = (obj.get("payload") or {}).get("model") or model
    return model


def omp_turn(obj):
    message = obj.get("message") or {}
    return message if obj.get("type") == "turn_end" and message.get("role") == "assistant" else None


def final_text(obj):
    if obj.get("type") == "result" and isinstance(obj.get("result"), str):
        return obj["result"]
    if isinstance(obj.get("response"), str) and obj.get("conversation_id"):
        return obj["response"]
    item = obj.get("item") or {}
    if obj.get("type") == "item.completed" and item.get("type") == "agent_message":
        return item.get("text") or ""
    turn = omp_turn(obj)
    if turn:
        return "".join(part.get("text", "") for part in turn.get("content") or [] if part.get("type") == "text")
    return ""


def usage_of(obj):
    if isinstance(obj.get("usage"), dict):
        cost = obj.get("total_cost_usd")
        return (*usage_tokens(obj["usage"]), None if cost is None else float(cost))
    usage = (omp_turn(obj) or {}).get("usage")
    return omp_usage(usage) if isinstance(usage, dict) else None


def omp_usage(usage):
    """(fresh, cached, out, cost) of one omp usage record; a zero cost beside tokens means the cost is unknown."""
    fresh = (usage.get("input") or 0) + (usage.get("cacheWrite") or 0)
    cached = usage.get("cacheRead") or 0
    out_tok = usage.get("output") or 0
    cost = (usage.get("cost") or {}).get("total")
    if cost == 0 and (fresh or cached or out_tok):
        cost = None
    return fresh, cached, out_tok, None if cost is None else float(cost)


def call_context_of(obj):
    """Input context tokens of one model call, or None when the event is a sum or carries no per-call usage."""
    if obj.get("type") == "assistant" and not obj.get("parent_tool_use_id"):
        usage = (obj.get("message") or {}).get("usage")
        if isinstance(usage, dict):
            fresh, cached, _ = usage_tokens(usage)
            total = fresh + cached
            return total if total > 0 else None
    usage = (omp_turn(obj) or {}).get("usage")
    if isinstance(usage, dict):
        total = (usage.get("input") or 0) + (usage.get("cacheWrite") or 0) + (usage.get("cacheRead") or 0)
        return total if total > 0 else None
    return None


def parse_output(text):
    out = {"session": "", "in": 0, "cached": 0, "out": 0, "cost": None, "text": "", "peak_context": None}
    for obj in json_objects(text):
        out["session"] = obj.get("session_id") or obj.get("thread_id") or obj.get("conversation_id") or out["session"]
        out["text"] = final_text(obj) or out["text"]
        context = call_context_of(obj)
        if context is not None:
            out["peak_context"] = max(out["peak_context"] or 0, context)
        usage = usage_of(obj)
        if usage:
            running = obj.get("type") == "turn.completed"
            for field, value in zip(("in", "cached", "out"), usage):
                out[field] = value if running else out[field] + value
            if usage[3] is not None:
                out["cost"] = usage[3] if "total_cost_usd" in obj else (out["cost"] or 0) + usage[3]
    return out


def turn_share(total, before):
    """This turn's part of a running total. A total below the baseline means the seat started counting again."""
    if before is None:
        return 0
    return total - before if total >= before else total

def env_seconds(name, default):
    """A duration from the environment; a value that is not a finite, non-negative number falls back to `default`."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return value if math.isfinite(value) and value >= 0 else float(default)


def failed(argv, code, message):
    return subprocess.CompletedProcess(argv, code, stdout="", stderr=message)


def resume_failed(stderr):
    text = (stderr or "").lower()
    return any(s in text for s in RESUME_FAILED)


def senders(msgs):
    return ",".join(dict.fromkeys(m["from"] for m in msgs))


def _reload_argv(orig_argv, room):
    argv = list(orig_argv)
    for i, arg in enumerate(argv):
        if arg == "--room" and i + 1 < len(argv):
            argv[i + 1] = room
            return argv
        if arg.startswith("--room="):
            argv[i] = f"--room={room}"
            return argv
    return argv


def run_worker(args):
    for sig in EXIT_SIGNALS:
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup
            signal.signal(sig, exit_on_signal)
    cfg = thebees_config.load()
    thebees_config.seat(cfg, args.harness)
    w = Worker(args, cfg)
    code = w.run()
    if code is not RELOAD:
        return code
    print(f"thebees worker: {args.agent}: thebees changed on disk, reloading", flush=True)
    os.environ["THEBEES_IDLE_SINCE"] = repr(w.last_activity_at)
    if "THEBEES_ROOM" in os.environ:
        os.environ["THEBEES_ROOM"] = w.room
    argv = _reload_argv(sys.orig_argv, w.room)
    try:
        os.execv(sys.executable, argv)
    except OSError as exc:
        print(f"thebees worker: {args.agent}: could not restart ({exc}); carrying on in this process", flush=True)
        args.room = w.room
        return run_worker(args)


def code_files():
    """thebees's own source and prompts, as (path, mtime, size): what a running worker has loaded."""
    root = os.path.dirname(os.path.abspath(__file__))
    found = []
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for name in names:
            if name.endswith((".py", ".md")):
                with contextlib.suppress(OSError):
                    info = os.stat(os.path.join(folder, name))
                    found.append((os.path.join(folder, name), info.st_mtime_ns, info.st_size))
    return tuple(sorted(found))


def on_disk():
    path = thebees_config.config_path()
    try:
        info = os.stat(path)
        config = (path, info.st_mtime_ns, info.st_size)
    except OSError:
        config = (path, None, None)
    return code_files(), config


def loads_cleanly(harness):
    """(True, "") when a fresh interpreter can import thebees and load the config, with this seat, as they are on disk."""
    try:
        check = subprocess.run(
            [sys.executable, "-c", RELOAD_PROBE, harness], capture_output=True, text=True, timeout=RELOAD_PROBE_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    lines = (check.stderr or check.stdout).strip().splitlines()
    return check.returncode == 0, lines[-1] if lines else f"exit {check.returncode}"
