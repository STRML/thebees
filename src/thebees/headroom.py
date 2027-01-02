"""Built-in headroom: how much of each seat's quota will go unused, live cached readings, and `thebees headroom tee`.

A seat's score starts from the share of its long window left unused at reset at a usual pace:
free% - daily_pct * days left, then capped by every short window's remaining headroom above `floor_pct`
minus any pace overshoot (`short_free - floor - max(0, expected_free - short_free)`). Any window with under
`floor_pct` free makes the seat "throttled", and a long window at or under the account's `reserve_pct` makes
it "reserved", which no pick can override. A seat with no data scores null. Each seat reads a meter, chosen
by `meter:` or by its kind:

  claude   the status line JSON that `thebees headroom tee` cached for the seat's config directory,
           refreshed live with `claude -p /usage` when older than refresh_minutes
  codex    the newest rate_limits in $CODEX_HOME/sessions, refreshed live with `codex app-server`
           when older than refresh_minutes
  agy      `agy usage --json` (with `-p /usage` and `-p /quota` fallbacks), cached for five minutes
  command  {command: [...]} prints one JSON number, null, "throttled" or "reserved"

Local seats (`local: true`) score by free slots instead; see thebees.local.
"""
import calendar
import concurrent.futures
import contextlib
import datetime
import glob
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.request

from thebees import config as thebees_config
from thebees import blocks, local, store, usage_live

DEFAULT_DAILY = 14.0
DEFAULT_FLOOR = 5.0
DEFAULT_REFRESH_MINUTES = 10.0
LONG_HOURS = 24.0
LIVE_READ_TIMEOUT = usage_live.LIVE_READ_TIMEOUT
AGY_CACHE_SECS = 300
AGY_TIMEOUT = 10
AGY_FAIL_SECS = 120
COMMAND_TIMEOUT = 10
COMMAND_FAIL_SECS = 120
FAILED = "failed"  # what a meter that failed scores: behind every other seat, never a number
RESERVED = "reserved"
SCHEMA = 1  # bump only when a key of the `--json` envelope is removed, renamed or changes type
WINDOW_KEYS = ("length_h", "used", "left_h", "resets_at", "rolled")
PRIVATE_KEYS = ("reason", "status", "reading_at")  # kept on a reading for the accounts, never printed under `seats`
REASON_STATES = {  # a seat's reason, None when it is ready, to its state
    None: "ok", "limit": "throttled", "floor": "throttled", "reserve": "throttled", "no_data": "unknown", "meter_failed": "failed",
}
STATES = ("ok", "throttled", "unknown", "failed")  # most to least telling, for seats that disagree about one account
COMMAND_REASONS = {None: "no_data", "throttled": "limit", RESERVED: "reserve"}
MIN_WINDOW_HOURS = 1 / 60
MAX_WINDOW_HOURS = 24 * 365 * 10
MAX_RESET_SKEW_SECS = 10 * 365 * 86400
METER_DEADLINE = 12  # all meters together, well under the 60s spawn lock
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
CODEX_TAIL_BYTES = 1_000_000
CODEX_FILES = 5
CLAUDE_WINDOWS = (("five_hour", 5.0), ("seven_day", 168.0))
AGY_POOL = "Gemini Models"
AGY_WINDOWS = {"Weekly Limit Remaining": 168.0, "Five Hour Limit Remaining": 5.0}
AGY_WINDOW_KEYS = {"weekly": 168.0, "5h": 5.0}
# Mid-window quota resets can momentarily report remaining_fraction slightly above 1.0 (e.g. 1.006 / 101%).
AGY_FRACTION_OVERSHOOT_MAX = 1.05
AGY_PCT_OVERSHOOT_MAX = 105.0
KIND_METERS = {"claude": "claude", "codex": "codex", "agy": "agy"}
HARNESSES = ("claude", "codex", "omp", "agy")
DETECT_TIMEOUT = 1
DETECT_BYTES = 1_000_000
LOCAL_SERVERS = (
    ("LM Studio", 1234),
    ("Ollama", 11434),
    ("llama.cpp", 8080),
    ("mlx-serve", 11234),
    ("oMLX", 8012),
    ("oMLX", 8000),
)
ACCOUNT_RE = re.compile(r"[^A-Za-z0-9._-]")
AGY_LOCKS = {}
LIVE_PROCS = usage_live.LIVE_PROCS
REGISTRY_LOCK = usage_live.REGISTRY_LOCK
LATE_JOIN_SECS = 3


# ---- scores ---------------------------------------------------------------------------------------

def finite(value):
    """A real number: not a bool, NaN, infinity or an integer too large for a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class Unreadable(ValueError):
    """A value a meter reported that is there and cannot be read. That is a failed meter, never a window not started."""


def reading_of(period, keys):
    """The first of `keys` that holds a value, as a float: None when none does, Unreadable when it is not a finite number."""
    for key in keys:
        value = period.get(key)
        if value is None:
            continue
        if not finite(value):
            raise Unreadable(f"{key} is {str(value)[:40]!r}, not a number")
        return float(value)
    return None


def window(period, length_h, now=None):
    """One window as a dict, or None for no data. A reset that has passed rolls forward by whole windows and reads as fresh.

    A period that is missing, or has no used percent, or a window of no sensible length is no data. A value that is there
    and cannot be read (a used percent or a reset that is not a finite number or is absurd, or a period that is not a
    table) raises Unreadable. A reset that is missing or null is a window that has not started."""
    if period is None:
        return None
    if not isinstance(period, dict):
        raise Unreadable(f"a window that is {str(period)[:40]!r}, not a table")
    if not finite(length_h) or not MIN_WINDOW_HOURS <= length_h <= MAX_WINDOW_HOURS:
        return None
    now = time.time() if now is None else now
    used = reading_of(period, ("used_percentage", "used_percent", "utilization"))
    if used is None:
        return None
    reset = reading_of(period, ("resets_at",))
    if reset is not None and abs(reset - now) > MAX_RESET_SKEW_SECS:
        raise Unreadable(f"resets_at {reset:g} is not a time near now")
    used = min(max(used, 0.0), 100.0)
    rolled = reset is not None and reset <= now
    if rolled:
        span = length_h * 3600.0
        reset += (math.floor((now - reset) / span) + 1) * span
        used = 0.0
    left_h = length_h if reset is None else (reset - now) / 3600.0
    return {"used": used, "length_h": length_h, "left_h": left_h, "resets_at": reset, "rolled": rolled}


def judge(entry, daily, floor, reserve_pct=0.0):
    """(reason, score) of a reading. The reserve is checked before the limit and the floor, so neither can hide it."""
    windows = entry["windows"]
    limited = entry.get("throttled") or entry.get("limit_reached")
    if not windows and not limited:
        return "no_data", None
    longest = max((w for w in windows if w["length_h"] >= LONG_HOURS), key=lambda w: w["length_h"], default=None)
    reserve = reserve_pct if reserve_pct > floor else 0.0
    if longest and reserve and 100.0 - longest["used"] <= reserve:
        return "reserve", RESERVED
    if limited:
        return "limit", "throttled"
    if min(100.0 - w["used"] for w in windows) < floor:
        return "floor", "throttled"
    if longest:
        left = longest["length_h"] if longest["rolled"] else longest["left_h"]
        pace = daily * ((100.0 - reserve) / 100.0)
        result = (100.0 - longest["used"] - reserve) - pace / 24.0 * left
    else:
        result = 0.0
    for w in windows:
        if w["length_h"] >= LONG_HOURS:
            continue
        short_free = 100.0 - w["used"]
        w_left = w["length_h"] if w["rolled"] else w["left_h"]
        expected_free = 100.0 * (w_left / w["length_h"])
        overshoot = max(0.0, expected_free - short_free)
        short_cap = (short_free - floor) - overshoot
        result = min(result, short_cap)
    return None, result


def score(entry, daily, floor, reserve_pct=0.0):
    """Unused-at-reset of the long window above its reserve (0.0 without one), "reserved", "throttled", or None without data."""
    return judge(entry, daily, floor, reserve_pct)[1]


def weighted(value, weight):
    """A seat's priority: positive headroom scales by the weight, negative scales worse by its inverse."""
    if not isinstance(value, (int, float)) or weight == 1:
        return value
    return value * weight if value >= 0 else value / weight


# ---- meters: each returns {"windows": [...], "age_s": n, "note": "", "limit_reached": x} -------------------------

def cache_dir():
    return os.path.join(store.account_state_root(), ".headroom")


def cache_dirs():
    return tuple(os.path.join(root, ".headroom") for root in store.account_state_roots())


def normalize_account(name):
    """The name a cache is saved and read under: path-safe, without the leading dot of `.claude-work`."""
    return ACCOUNT_RE.sub("-", str(name).lstrip(".")) or "claude"


def account_from_dir(path):
    return normalize_account(os.path.basename(path.rstrip("/")))


def claude_account(seat_cfg):
    """The account a claude meter reads: `account:`, else launcher CLAUDE_CONFIG_DIR / `claude-*` wrapper, else caller's."""
    if seat_cfg.get("account"):
        return normalize_account(seat_cfg["account"])
    launcher = seat_cfg.get("launcher") or []
    configured = usage_live.launcher_env_var(launcher, "CLAUDE_CONFIG_DIR")
    if configured is not None:
        return account_from_dir(configured)
    if usage_live.launcher_unsets(launcher, "CLAUDE_CONFIG_DIR"):
        return "claude"
    binary = os.path.basename(usage_live.launcher_binary(launcher) or "")
    if binary.startswith("claude-") and len(binary) > len("claude-") and not any(c.isspace() for c in binary) and "=" not in binary:
        return normalize_account(binary)
    return account_from_dir(os.environ.get("CLAUDE_CONFIG_DIR") or "claude")


def claude_cache_path(account):
    return os.path.join(cache_dir(), "claude", f"{account}.json")


def missing(note):
    """A meter that has no data, such as one that was never set up: it scores null."""
    return {"windows": [], "note": note}


def broken(note):
    """A meter that failed, timed out or printed junk: it scores FAILED, behind every other seat."""
    return {"windows": [], "note": note, "failed": True}


def named_window(key, period, length_h, now):
    try:
        return window(period, length_h, now)
    except Unreadable as exc:
        raise Unreadable(f"{key}: {exc}") from None


def join_notes(*notes):
    return "; ".join(n for n in notes if n)


def fill_missing_resets(limits, donor, now):
    """Each period in limits that lacks resets_at takes the donor's (the status line's epoch) while that reset is still ahead."""
    out = dict(limits or {})
    for key, period in out.items():
        source = (donor or {}).get(key)
        if not isinstance(period, dict) or not isinstance(source, dict) or period.get("resets_at") is not None:
            continue
        reset = source.get("resets_at")
        if finite(reset) and reset > now:
            out[key] = {**period, "resets_at": reset}
    return out


def claude_extra_limits(best_limits, live_limits, now):
    """Named model limits (such as Fable's weekly limit) from the live read, overlaid by any in the winning read."""
    merged = {**(live_limits or {}), **(best_limits or {})}
    standard = {key for key, _ in CLAUDE_WINDOWS}
    out = {}
    for key, period in merged.items():
        if key in standard or not isinstance(period, dict):
            continue
        minutes = period.get("window_minutes")
        hours = (minutes if finite(minutes) and minutes > 0 else 168.0 * 60) / 60.0
        w = named_window(key, period, hours, now)
        if w:
            out[key.lower()] = w
    return out


def needed_limits_for(cfg, seat_name, account):
    """Named model limits (e.g. `fable`) referenced by any model served by this Claude account."""
    if not cfg:
        return set()
    seats_for_acct = {
        n for n, s in (cfg.get("seats") or {}).items()
        if not thebees_config.is_local(s) and meter_of(s)[0] == "claude" and claude_account(s) == account
    }
    if seat_name:
        seats_for_acct.add(seat_name)
    return {
        m["limit"].lower()
        for m in (cfg.get("models") or [])
        if isinstance(m, dict) and m.get("limit") and any(s in seats_for_acct for s in (m.get("seats") or ()))
    }


def read_claude(
    seat_cfg, now, *, seat_name=None, cfg=None, refresh_s=None, allow_live=None, deadline=None, force=False, started_at=None,
    cancel=None,
):
    account = claude_account(seat_cfg)
    session_limits, session_age, session_ts, session_corrupt, session_empty = None, float("inf"), None, None, False
    session_empty_age, session_empty_ts = float("inf"), None
    for cdir in cache_dirs():
        path = os.path.join(cdir, "claude", f"{account}.json")
        try:
            with open(path, encoding="utf-8") as f:
                st_mtime = os.fstat(f.fileno()).st_mtime
                data = json.load(f)
            age = max(0.0, now - st_mtime)
            if not isinstance(data, dict):
                raise AttributeError("not a table")
            raw_limits = data.get("rate_limits")
            if raw_limits is not None and not isinstance(raw_limits, dict):
                if session_corrupt is None:
                    session_corrupt = broken(f"status line cache {path} has rate_limits that are not a table")
            elif raw_limits:
                if session_limits is None or st_mtime > session_ts:
                    session_limits, session_age, session_ts = raw_limits, age, st_mtime
            else:
                session_empty = True
                if session_empty_ts is None or st_mtime > session_empty_ts:
                    session_empty_age, session_empty_ts = age, st_mtime
        except OSError:
            pass
        except (ValueError, AttributeError):
            if session_corrupt is None:
                session_corrupt = broken(f"unreadable status line cache {path}")

    live_limits, live_age, live_ts = None, float("inf"), None
    for cdir in cache_dirs():
        live_path = usage_live.claude_live_paths(cdir, account)[0]
        cand_limits, cand_age, cand_ts = usage_live.read_claude_live_cache_ts(live_path, now)
        if cand_limits and cand_ts is not None and (live_limits is None or cand_ts > live_ts):
            live_limits, live_age, live_ts = cand_limits, cand_age, cand_ts

    if live_limits and (not session_limits or live_ts >= session_ts):
        best_limits, best_age, best_ts, best_source = live_limits, live_age, live_ts, "live"
    elif session_limits:
        best_limits, best_age, best_ts, best_source = session_limits, session_age, session_ts, "session"
    else:
        best_limits, best_age, best_ts, best_source = None, float("inf"), None, None

    cadence = refresh_seconds(cfg) if refresh_s is None else refresh_s
    can_live = (cadence > 0) if allow_live is None else allow_live
    needed = needed_limits_for(cfg, seat_name, account)
    stale_needed = (
        bool(needed)
        and any(lim not in (session_limits or {}) for lim in needed)
        and (live_age > cadence or cadence == 0)
    )
    need_live = (
        not thebees_config.is_local(seat_cfg)
        and (force or (can_live and (best_age > cadence or cadence == 0 or stale_needed)))
    )
    refresh_note, refresh_status = "", ("fresh" if best_limits else "skipped")
    if need_live:
        new_limits, refresh_note, refresh_status = usage_live.refresh_claude(
            cache_dir(), seat_cfg, cfg, account, claude_account, now,
            timeout=LIVE_READ_TIMEOUT, deadline=deadline, refresh_s=cadence, force=force, started_at=started_at, cancel=cancel,
        )
        if new_limits:
            live_path = usage_live.claude_live_paths(cache_dir(), account)[0]
            disk_limits, _, disk_ts = usage_live.read_claude_live_cache_ts(live_path, now)
            if disk_limits is not None and disk_ts is not None and refresh_status in ("refreshed", "fresh"):
                live_limits = disk_limits
                best_limits, best_age, best_ts, best_source = disk_limits, 0.0, disk_ts, "live"
            else:
                live_limits = new_limits
                best_limits, best_age, best_ts, best_source = new_limits, 0.0, time.time(), "live"
    elif not thebees_config.is_local(seat_cfg):
        _, failed_path, lock_path = usage_live.claude_live_paths(cache_dir(), account)
        if usage_live.is_refresh_locked(lock_path):
            refresh_status = "busy"
        elif can_live:
            reading_ts = best_ts if best_ts is not None else 0.0
            recent = usage_live.read_failure(failed_path, now) if mtime(failed_path) > reading_ts else None
            if recent is not None:
                refresh_note, refresh_status = f"live refresh failed recently: {recent}", "failed"

    if best_limits is None:
        if session_corrupt:
            return {**session_corrupt, "refresh_status": refresh_status}
        if session_empty:
            return {
                "windows": [], "age_s": session_empty_age, "reading_at": session_empty_ts, "source": "session",
                "note": join_notes("no rate_limits in the status line cache", refresh_note),
                "refresh_status": refresh_status,
            }
        note = f"no status line cache at {path}; wrap your status line with `thebees headroom tee`"
        return {**missing(join_notes(note, refresh_note)), "refresh_status": refresh_status}

    best_limits = fill_missing_resets(best_limits, session_limits, now)
    live_limits = fill_missing_resets(live_limits, session_limits, now)
    windows = [w for key, hours in CLAUDE_WINDOWS if (w := named_window(key, best_limits.get(key), hours, now))]
    extra = claude_extra_limits(best_limits, live_limits, now)
    base_note = "" if windows else "no rate_limits in the status line cache"
    return {
        "windows": windows,
        "limits": extra,
        "age_s": best_age,
        "reading_at": best_ts,
        "source": best_source,
        "note": join_notes(base_note, refresh_note),
        "refresh_status": refresh_status,
    }


def find(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for item in obj:
            found = find(item, key)
            if found is not None:
                return found
    return None


def tail_lines(path):
    """The lines of a file's last CODEX_TAIL_BYTES, never the whole file."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - CODEX_TAIL_BYTES))
        lines = f.read().splitlines()
    return lines[1:] if size > CODEX_TAIL_BYTES else lines


def codex_readings(path):
    """(timestamp, rate_limits) for every reading in the last CODEX_TAIL_BYTES of one rollout."""
    out = []
    for raw in tail_lines(path):
        if b'"rate_limits"' not in raw:
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        limits = find(event, "rate_limits")
        if isinstance(limits, dict):
            out.append((str(event.get("timestamp") or "") if isinstance(event, dict) else "", limits))
    return out


mtime = usage_live.mtime
run_bounded = usage_live.run_bounded
kill_group = usage_live.kill_group
kill_live = usage_live.kill_live


def codex_windows(limits, now):
    named = {}
    for key, default_minutes in (("primary", 300), ("secondary", 10080)):
        period = limits.get(key)
        minutes = period.get("window_minutes") if isinstance(period, dict) else None
        named[key] = named_window(key, period, (minutes if finite(minutes) and minutes > 0 else default_minutes) / 60.0, now)
    return {key: w for key, w in named.items() if w}


def readable_windows(limits, now):
    try:
        return codex_windows(limits, now)
    except Unreadable:
        return {}


def limit_is_current(reached, own):
    """Whether a reached limit still holds, judged only by `own`, the usable windows of the reading that reports it.

    A named limit stands until its own window has rolled, and with no usable window of its own it stands until a newer
    reading clears it. Any other limit stands until every window of its reading has rolled, or while it has none."""
    if not reached:
        return False
    if reached in ("primary", "secondary"):
        return reached not in own or not own[reached]["rolled"]
    return not (own and all(w["rolled"] for w in own.values()))


def read_codex(
    seat_cfg, now, *, cfg=None, refresh_s=None, allow_live=None, deadline=None, force=False, started_at=None,
    recovered_at=0, cancel=None,
):
    """The newest reading by its own timestamp across the newest rollouts and any saved live read, not by file time: a
    resumed older rollout must not hide a newer one. A reading older than refresh_minutes is refreshed live via
    `codex app-server`. An out-of-credits or ordinaryUsageAllowed=false reading throttles the seat whatever older
    windows say, and a later reading without it recovers."""
    home = usage_live.codex_home_for(seat_cfg)
    argv = usage_live.codex_live_cmd(seat_cfg, cfg)
    live_path = usage_live.codex_live_paths(cache_dir(), home, argv)[0]
    pattern = os.path.join(home, "sessions", "*", "*", "*", "*.jsonl")
    readings = []
    order = 0
    for path in sorted(glob.glob(pattern), key=mtime, reverse=True)[:CODEX_FILES]:
        file_mtime = mtime(path)
        try:
            for stamp, limits in codex_readings(path):
                ts = usage_live.parse_iso_epoch(stamp)
                readings.append((file_mtime if ts is None else ts, stamp, file_mtime, order, limits, "session"))
                order += 1
        except OSError:
            continue
    for cdir in cache_dirs():
        live_path = usage_live.codex_live_paths(cdir, home, argv)[0]
        cached = usage_live.read_codex_live_cache(live_path)
        if cached is not None:
            live_ts, live_limits = cached
            readings.append((live_ts, "", live_ts, order, live_limits, "live"))
            order += 1
    readings.sort(key=lambda reading: (reading[0], reading[1], reading[2], reading[3]))

    best_age = max(0.0, now - readings[-1][0]) if readings else float("inf")
    cadence = refresh_seconds(cfg) if refresh_s is None else refresh_s
    can_live = (cadence > 0) if allow_live is None else allow_live
    need_live = (
        not thebees_config.is_local(seat_cfg)
        and (force or (can_live and (best_age > cadence or cadence == 0)))
    )
    refresh_note, refresh_status = "", ("fresh" if readings else "skipped")
    if need_live:
        fresh, refresh_note, refresh_status = usage_live.refresh_codex(
            cache_dir(), seat_cfg, cfg, now, codex_windows,
            timeout=LIVE_READ_TIMEOUT, deadline=deadline, refresh_s=cadence, force=force, started_at=started_at, cancel=cancel,
        )
        if fresh is not None:
            live_ts, live_limits = fresh
            readings.append((live_ts, "", live_ts, order, live_limits, "live"))
            readings.sort(key=lambda reading: (reading[0], reading[1], reading[2], reading[3]))
    elif not thebees_config.is_local(seat_cfg):
        _, failed_path, lock_path = usage_live.codex_live_paths(cache_dir(), home, argv)
        if usage_live.is_refresh_locked(lock_path):
            refresh_status = "busy"
        elif can_live:
            reading_ts = readings[-1][0] if readings else 0.0
            recent = usage_live.read_failure(failed_path, now) if mtime(failed_path) > reading_ts else None
            if recent is not None:
                refresh_note, refresh_status = f"live refresh failed recently: {recent}", "failed"

    if not readings:
        note = f"no rate_limits in recent Codex sessions under {home}"
        return {**missing(join_notes(note, refresh_note)), "refresh_status": refresh_status}

    latest_ts, _, _, _, latest, latest_source = readings[-1]
    reached = str(latest.get("rate_limit_reached_type") or "")
    ordinary_blocked = latest.get("ordinary_usage_allowed") is False
    try:
        own, unreadable = codex_windows(latest, now), None
    except Unreadable as exc:
        own, unreadable = {}, exc
    bars = own or next((w for w in (readable_windows(limits, now) for _, _, _, _, limits, _ in reversed(readings[:-1])) if w), {})
    entry = {
        "windows": list(bars.values()),
        "age_s": max(0.0, now - latest_ts),
        "reading_at": latest_ts,
        "source": latest_source,
        "note": "",
        "refresh_status": refresh_status,
    }
    if "credits_depleted" in reached:
        if recovered_at > latest_ts:
            return {**entry, "windows": [], "note": join_notes(
                "credit access recovered; waiting for an updated Codex reading", refresh_note,
            )}
        return {**entry, "note": join_notes("out of credits", refresh_note), "throttled": True}
    if ordinary_blocked:
        reason = f"ordinary usage not allowed ({reached})" if reached else "ordinary usage not allowed"
        return {**entry, "note": join_notes(reason, refresh_note), "throttled": True}
    if unreadable:
        raise unreadable
    if limit_is_current(reached, own):
        entry["limit_reached"] = reached
        entry["note"] = join_notes(f"rate limit reached ({reached})", refresh_note)
    else:
        entry["note"] = refresh_note
    if latest_source == "live" and latest.get("ordinary_usage_allowed") is True and not own:
        earlier = (reading[4] for reading in readings[:-1])
        if any("credits_depleted" in str(limits.get("rate_limit_reached_type") or "") for limits in earlier):
            entry["windows"] = []
    if not entry["windows"] and not entry.get("limit_reached"):
        note = f"no usable windows in the newest Codex rate_limits under {home}"
        return {**entry, "note": join_notes(note, refresh_note)}
    return entry


def agy_epoch(text):
    """The reset time, or None for a window that has not started (agy prints 1970 or nothing). A time that cannot be read is Unreadable."""
    if not text.strip():
        return None
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")) or None
    except ValueError:
        raise Unreadable(f"reset {text[:40]!r} is not a time like 2026-12-04T00:00:00Z") from None


def agy_lock(command):
    with REGISTRY_LOCK:
        return AGY_LOCKS.setdefault(tuple(command), threading.Lock())


def agy_cache_paths(command):
    """(quota cache, failure marker) for one agy command, so seats that run different agys never share a reading."""
    key = hashlib.sha1("\0".join(command).encode()).hexdigest()[:16]
    return os.path.join(cache_dir(), f"agy-quota-{key}.tsv"), os.path.join(cache_dir(), f"agy-failed-{key}")


def _read_cached_text_ts(path, now):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            st_mtime = os.fstat(f.fileno()).st_mtime
            text = f.read()
        return text, max(0.0, now - st_mtime), st_mtime
    except OSError:
        return "", float("inf"), None


def read_cached_text(path, now):
    text, age, _ = _read_cached_text_ts(path, now)
    return text, age


def _read_best_cached_text_ts(cache, now):
    """(text, age, file_mtime) of the freshest copy across the primary and legacy state dirs."""
    best_text, best_age, best_ts = _read_cached_text_ts(cache, now)
    name = os.path.basename(cache)
    for cdir in cache_dirs()[1:]:
        cand_text, cand_age, cand_ts = _read_cached_text_ts(os.path.join(cdir, name), now)
        if cand_text and (not best_text or (cand_ts is not None and (best_ts is None or cand_ts > best_ts))):
            best_text, best_age, best_ts = cand_text, cand_age, cand_ts
    return best_text, best_age, best_ts


def read_best_cached_text(cache, now):
    """(text, age) of the freshest copy across the primary and legacy state dirs."""
    text, age, _ = _read_best_cached_text_ts(cache, now)
    return text, age


AGY_AUTH_ABORT_STRINGS = ("authentication required", "invalid_grant")
AGY_GUARD_FLAG_RE = re.compile(r"(?:^|[\s:])-{1,2}(?:disable-slash-commands|settings|print-timeout|output-format)\b")


def _parse_agy_json(stdout):
    """Parse an `agy` JSON object envelope from `stdout`, or return None."""
    stripped = stdout.lstrip()
    if not stripped.startswith("{"):
        return None
    try:
        obj = json.loads(stripped)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _agy_json_conversation_id(obj):
    """Return the non-empty `conversation_id` from a parsed `agy` JSON envelope, or ''."""
    cid = obj.get("conversation_id") if obj is not None else None
    return cid.strip() if isinstance(cid, str) else ""


def _agy_took_model_turn(obj):
    """True when a parsed `agy` JSON envelope reports `num_turns != 0` (meaning a prompt hit the model)."""
    if obj is None:
        return False
    nt = obj.get("num_turns")
    return nt is not None and (isinstance(nt, bool) or nt != 0)


def _agy_is_auth_error(obj, stdout, stderr=""):
    """True when `agy` reported a missing/invalid login so retries and fallback probes should stop immediately."""
    if obj is not None and str(obj.get("status") or "").upper() == "ERROR":
        if "authenticat" in str(obj.get("error") or "").lower():
            return True
    combined = f"{stdout}\n{stderr}".lower()
    return any(tok in combined for tok in AGY_AUTH_ABORT_STRINGS)


def _agy_envelope_payload(obj):
    """Extract `(groups, response_text)` from a valid `agy` JSON envelope, or `(None, None)` if rejected.

    Single fail-closed gate shared by live admission and cached parsing: rejects non-SUCCESS status,
    model turns (`num_turns != 0`), and non-`usage`/`quota` command names.
    """
    if obj is None:
        return None, None
    status = obj.get("status")
    if status is not None and str(status).upper() != "SUCCESS":
        return None, None
    if _agy_took_model_turn(obj):
        return None, None
    cmd = obj.get("command")
    if isinstance(cmd, dict):
        name = cmd.get("name")
        if name is not None and name not in ("usage", "quota"):
            return None, None
        data = cmd.get("data")
        groups = data.get("groups") if isinstance(data, dict) else None
        if isinstance(groups, list):
            return groups, None
    resp = obj.get("response")
    if isinstance(resp, str) and "Remaining" in resp:
        return None, resp
    return None, None


def _is_valid_agy_quota_output(stdout, obj):
    """True when `stdout` is either valid `agy` quota JSON or legacy TSV quota text."""
    if stdout.lstrip().startswith("{"):
        groups, resp = _agy_envelope_payload(obj)
        return groups is not None or resp is not None
    return "Remaining" in stdout


def parse_agy_quota(text, pool, now):
    """Parse agy quota windows for `pool` from either `/usage --output-format json` or legacy TSV."""
    if text.lstrip().startswith("{"):
        obj = _parse_agy_json(text)
        if obj is not None:
            groups, resp = _agy_envelope_payload(obj)
            if groups is not None:
                windows = []
                for group in groups:
                    if not isinstance(group, dict) or group.get("name") != pool:
                        continue
                    buckets = group.get("buckets")
                    if not isinstance(buckets, list):
                        continue
                    for bucket in buckets:
                        if not isinstance(bucket, dict):
                            continue
                        if bucket.get("disabled"):
                            continue
                        length_h = AGY_WINDOW_KEYS.get(bucket.get("window")) or AGY_WINDOWS.get(bucket.get("name"))
                        if length_h is None:
                            continue
                        rf = bucket.get("remaining_fraction")
                        if rf is None:
                            continue
                        if not finite(rf) or rf < 0.0 or rf > AGY_FRACTION_OVERSHOOT_MAX:
                            label = bucket.get("name") or bucket.get("window") or "bucket"
                            raise Unreadable(f"{label} remaining_fraction is {rf!r}, not a fraction in [0, 1]")
                        rf = min(float(rf), 1.0)
                        reset_raw = bucket.get("reset_time")
                        resets_at = agy_epoch(reset_raw) if isinstance(reset_raw, str) else None
                        if reset_raw is not None and not isinstance(reset_raw, str):
                            raise Unreadable(f"reset_time is {reset_raw!r}, not a string")
                        windows.append(window({"used_percent": (1.0 - rf) * 100.0, "resets_at": resets_at}, length_h, now))
                return [w for w in windows if w]
            if resp is None:
                return []
            text = resp
    windows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or parts[0] != pool or parts[1] not in AGY_WINDOWS:
            continue
        raw_pct = parts[2].rstrip("%")
        if not re.fullmatch(r"\d+(?:\.\d+)?", raw_pct):
            raise Unreadable(f"{parts[1]} is {parts[2][:20]!r}, not a percent")
        pct = float(raw_pct)
        if not finite(pct) or pct > AGY_PCT_OVERSHOOT_MAX:
            raise Unreadable(f"{parts[1]} is {parts[2][:20]!r}, not a percent")
        pct = min(pct, 100.0)
        windows.append(window({"used_percent": 100.0 - pct, "resets_at": agy_epoch(parts[3])}, AGY_WINDOWS[parts[1]], now))
    return [w for w in windows if w]


def _agy_quota_reading(command, now, *, max_age=AGY_CACHE_SECS, allow_live=True, force=False, started_at=None, cancel=None):
    """(agy's quota table, age in seconds, note, status, reading_ts) from cache while fresh, else asked for again.

    One thread asks at a time for each command, so several seats that run one agy start one `agy` between them, and a
    failure is remembered for AGY_FAIL_SECS so a hung agy does not make every seat and every run wait."""
    cache, failed = agy_cache_paths(command)
    lock_path = f"{cache}.lock"
    with agy_lock(command):
        old_text, old_age, old_ts = _read_best_cached_text_ts(cache, now)
        if cancel is not None and cancel.is_set():
            return old_text, old_age, "", "cancelled", old_ts
        if force and started_at is not None and old_text and mtime(cache) >= started_at:
            return old_text, 0.0, "", "refreshed", (mtime(cache) or old_ts)
        if force and started_at is not None and mtime(failed) >= started_at:
            if old_text:
                return old_text, old_age, "live refresh failed; keeping cached reading", "failed", old_ts
            return "", 0, "", "failed", None
        if not force and usage_live.is_refresh_locked(lock_path):
            return old_text, old_age, "", "busy", old_ts
        if not force and not allow_live:
            return (old_text, old_age, "", "fresh", old_ts) if old_text else ("", 0, "live refresh disabled", "skipped", None)
        cache_mtime = max(mtime(cache), old_ts or 0.0)
        if not force and mtime(failed) > cache_mtime and now - mtime(failed) < AGY_FAIL_SECS:
            if old_text:
                return old_text, old_age, f"live refresh failed recently; remembered for {AGY_FAIL_SECS}s", "failed", old_ts
            return "", 0, "", "failed", None
        if not force and old_text and old_age < max_age:
            return old_text, old_age, "", "fresh", old_ts
        if not force and now - mtime(failed) < AGY_FAIL_SECS:
            if old_text:
                return old_text, old_age, f"live refresh failed recently; remembered for {AGY_FAIL_SECS}s", "failed", old_ts
            return "", 0, "", "failed", None

        def _should_fallback_to_quota(attempt_idx, rc, obj, out, err=""):
            low = f"{out}\n{err}".lower()
            if attempt_idx == 1:
                # Never fall through from guarded `-p /usage` to unguarded `-p /quota` when the CLI
                # returned a rejected JSON envelope (e.g. non-usage command or ERROR) or rejected one
                # of our anti-model-turn guard flags (Go `flag` prints single-dash names and a Usage block).
                if obj is not None:
                    return False
                if AGY_GUARD_FLAG_RE.search(low):
                    return False
                return rc == 0 or "unknown command" in low or "/usage" in low
            if rc == 0:
                return obj is None or obj.get("status") is None
            return any(tok in low for tok in ("unknown command", "unexpected argument", "unknown flag", "usage", "output-format", "flag provided"))

        def fetch(fallback_text, fallback_age, fallback_ts):
            if cancel is not None and cancel.is_set():
                return fallback_text, fallback_age, "", "cancelled", fallback_ts
            stdout = ""
            valid = False
            deadline = time.monotonic() + AGY_TIMEOUT
            attempts = (
                ("usage", "--json"),
                (
                    "-p",
                    "/usage",
                    "--output-format",
                    "json",
                    "--print-timeout",
                    f"{AGY_TIMEOUT}s",
                    "--settings",
                    '{"disableSlashCommands":false}',
                    "--disable-slash-commands=false",
                ),
                ("-p", "/quota"),
            )
            for idx, args in enumerate(attempts):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    if cancel is not None and cancel.is_set():
                        return fallback_text, fallback_age, "", "cancelled", fallback_ts
                    remember_failure(failed)
                    if fallback_text:
                        return fallback_text, fallback_age, "live refresh failed; keeping cached reading", "failed", fallback_ts
                    return "", 0, "", "failed", None
                try:
                    with tempfile.TemporaryDirectory() as folder:
                        probe_env = usage_live.agy_probe_env(folder)
                        returncode, stdout, stderr_text, overflow, aborted = usage_live.run_bounded_streams(
                            [*command, *args],
                            rem,
                            max_bytes=usage_live.MAX_LIVE_STDOUT,
                            cancel=cancel,
                            abort_substrings=AGY_AUTH_ABORT_STRINGS,
                            cwd=folder,
                            env=probe_env,
                        )
                        obj = _parse_agy_json(stdout)
                        is_auth = aborted or _agy_is_auth_error(obj, stdout, stderr_text)
                        if args[0] == "-p" and not is_auth:
                            cid = _agy_json_conversation_id(obj)
                            rem_clean = deadline - time.monotonic()
                            if cid and rem_clean > 0.25 and not (cancel is not None and cancel.is_set()):
                                usage_live.clean_agy_conversation(
                                    command,
                                    cid,
                                    timeout=min(2.0, rem_clean),
                                    cancel=cancel,
                                    env=probe_env,
                                )
                except (OSError, subprocess.TimeoutExpired):
                    if cancel is not None and cancel.is_set():
                        return fallback_text, fallback_age, "", "cancelled", fallback_ts
                    remember_failure(failed)
                    if fallback_text:
                        return fallback_text, fallback_age, "live refresh failed; keeping cached reading", "failed", fallback_ts
                    return "", 0, "", "failed", None
                if cancel is not None and cancel.is_set():
                    return fallback_text, fallback_age, "", "cancelled", fallback_ts
                if is_auth:
                    remember_failure(failed)
                    msg = "agy authentication required; keeping cached reading" if fallback_text else "agy authentication required"
                    return (fallback_text, fallback_age, msg, "failed", fallback_ts) if fallback_text else ("", 0, msg, "failed", None)
                if overflow:
                    remember_failure(failed)
                    msg = f"live read output exceeded {usage_live.MAX_LIVE_STDOUT // 1024} KB"
                    return (fallback_text, fallback_age, msg, "failed", fallback_ts) if fallback_text else ("", 0, msg, "failed", None)
                if _agy_took_model_turn(obj):
                    remember_failure(failed)
                    msg = "agy /usage ran a model turn; keeping cached reading" if fallback_text else "agy /usage ran a model turn"
                    return (fallback_text, fallback_age, msg, "failed", fallback_ts) if fallback_text else ("", 0, msg, "failed", None)
                if returncode == 0 and _is_valid_agy_quota_output(stdout, obj):
                    valid = True
                    break
                if idx < len(attempts) - 1 and not _should_fallback_to_quota(idx, returncode, obj, stdout, stderr_text):
                    break
            if not valid:
                remember_failure(failed)
                if fallback_text:
                    return fallback_text, fallback_age, "live refresh failed; keeping cached reading", "failed", fallback_ts
                return "", 0, "", "failed", None
            try:
                usage_live.atomic_write_text(cache, stdout)
            except OSError as exc:
                return stdout, 0.0, f"cannot write cache {cache}: {exc.strerror or exc}", "failed", time.time()
            usage_live.clear_failure(failed)
            written_text, _, written_ts = _read_cached_text_ts(cache, now)
            if written_text and written_ts is not None:
                return written_text, 0.0, "", "refreshed", written_ts
            return stdout, 0.0, "", "refreshed", time.time()

        with usage_live.try_refresh_lock(lock_path) as (acquired, lock_err):
            if lock_err:
                return old_text, old_age, lock_err, "failed", old_ts
            if not acquired:
                return old_text, old_age, "", "busy", old_ts
            if cancel is not None and cancel.is_set():
                return old_text, old_age, "", "cancelled", old_ts
            check_now = time.time()
            recheck_text, recheck_age, recheck_ts = _read_best_cached_text_ts(cache, check_now)
            if recheck_text:
                if force and started_at is not None and mtime(cache) >= started_at:
                    return recheck_text, 0.0, "", "refreshed", (mtime(cache) or recheck_ts)
                if not force and recheck_age < max_age:
                    return recheck_text, recheck_age, "", "fresh", recheck_ts
            if force and started_at is not None and mtime(failed) >= started_at:
                if recheck_text:
                    return recheck_text, recheck_age, "live refresh failed; keeping cached reading", "failed", recheck_ts
                return "", 0, "", "failed", None
            if not force and check_now - mtime(failed) < AGY_FAIL_SECS:
                if recheck_text:
                    return recheck_text, recheck_age, f"live refresh failed recently; remembered for {AGY_FAIL_SECS}s", "failed", recheck_ts
                return "", 0, "", "failed", None
            return fetch(recheck_text, recheck_age, recheck_ts)


def agy_quota_text(command, now, *, max_age=AGY_CACHE_SECS, allow_live=True, force=False, started_at=None, cancel=None):
    return _agy_quota_reading(command, now, max_age=max_age, allow_live=allow_live, force=force, started_at=started_at, cancel=cancel)[:4]


def remember_failure(path):
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        usage_live.atomic_write_text(path, "")
    return ""


def has_invalid_agy_command(seat_cfg):
    command = seat_cfg.get("command")
    return command is not None and not (isinstance(command, list) and command and all(isinstance(w, str) for w in command))


def agy_command(seat_cfg):
    command = seat_cfg.get("command")
    if has_invalid_agy_command(seat_cfg):
        return None
    return list(command) if command else ["agy"]


def read_agy(seat_cfg, pool, now, *, cfg=None, refresh_s=None, allow_live=None, force=False, started_at=None, cancel=None):
    command = agy_command(seat_cfg)
    if command is None:
        return {**broken("seat command must be a non-empty list of strings"), "refresh_status": "failed"}
    cfg_refresh = refresh_seconds(cfg) if refresh_s is None else refresh_s
    can_live = (cfg_refresh > 0) if allow_live is None else allow_live
    max_age = cfg_refresh if (refresh_s is not None and can_live) else (min(AGY_CACHE_SECS, cfg_refresh) if cfg_refresh > 0 else 0)
    text, age, refresh_note, status, reading_ts = _agy_quota_reading(
        command, now, max_age=max_age, allow_live=can_live, force=force, started_at=started_at, cancel=cancel,
    )
    windows = parse_agy_quota(text, pool, now)
    if windows:
        return {"windows": windows, "age_s": age, "reading_at": reading_ts, "source": "live", "note": refresh_note, "refresh_status": status}
    if status in ("busy", "cancelled"):
        return {**missing("live refresh already in progress" if status == "busy" else "live refresh cancelled"), "refresh_status": status}
    if not force and not can_live:
        return {**missing("live refresh disabled; no cached agy quota"), "refresh_status": status}
    note = f"`agy -p /usage` gave no {pool} windows"
    if refresh_note:
        note = join_notes(note, refresh_note)
    elif now - mtime(agy_cache_paths(command)[1]) < AGY_FAIL_SECS:
        note += f"; a failed agy is remembered for {AGY_FAIL_SECS}s before it is asked again"
    return {**broken(note), "refresh_status": status}


def meter_marker(command):
    return os.path.join(cache_dir(), "meter-failed-" + hashlib.sha1("\0".join(command).encode()).hexdigest()[:16])


def run_command(command, cancel=None):
    """(score, note) from a meter command's last output line: a JSON number, null, "throttled" or "reserved". A note means it failed."""
    junk = "not a number, null, \"throttled\" or \"reserved\""
    label = usage_live.safe_exe(command[0])
    try:
        out = run_bounded(list(command), COMMAND_TIMEOUT, cancel=cancel)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"meter {label} did not run: {type(exc).__name__}"
    lines = out.stdout.strip().splitlines()
    if out.returncode or not lines:
        return None, f"meter {label} exited {out.returncode}" + ("" if lines else " with no output")
    try:
        value = json.loads(lines[-1])
    except ValueError:
        return None, f"meter {label} printed {lines[-1][:40]!r}, {junk}"
    if value is None or value in ("throttled", RESERVED):
        return value, ""
    if finite(value):
        return float(value), ""
    return None, f"meter {label} printed {lines[-1][:40]!r}, {junk}"


def read_command(command, now, cancel=None):
    """(score, note, failed). A command that failed is not run again for COMMAND_FAIL_SECS. A cancelled one did not fail."""
    marker = meter_marker(command)
    if now - mtime(marker) < COMMAND_FAIL_SECS:
        return None, f"meter {usage_live.safe_exe(command[0])} failed recently; it is remembered for {COMMAND_FAIL_SECS}s before it is run again", True
    value, note = run_command(command, cancel)
    if cancel is not None and cancel.is_set():
        return None, "", False
    if note:
        remember_failure(marker)
    return value, note, bool(note)


# ---- readings ---------------------------------------------------------------------------------------

def meter_of(seat_cfg):
    """(meter name, argument) for a seat: its `meter:` key, else the meter of its kind, else none."""
    meter = seat_cfg.get("meter") or KIND_METERS.get(seat_cfg["kind"])
    if isinstance(meter, dict):
        (name, argument), = meter.items()
        return name, argument
    return meter, None


def settings(cfg):
    section = (cfg or {}).get("headroom") or {}
    return section.get("daily_pct", DEFAULT_DAILY), section.get("floor_pct", DEFAULT_FLOOR)


def refresh_minutes(cfg):
    section = (cfg or {}).get("headroom") or {}
    return float(section.get("refresh_minutes", DEFAULT_REFRESH_MINUTES))


def refresh_seconds(cfg):
    return refresh_minutes(cfg) * 60.0


def agy_account_id(cfg, name, pool_name):
    """Canonical agy account id within `pool_name`: links seats sharing a config `pool` or identical `agy_command`.

    Every non-default namespace is a 12-hex SHA-1 digest (`cmd-`, `pool-`, or `invalid-`), so neither credentials nor
    arbitrary pool punctuation can ever collide or disagree with the app's strict ID grammar."""
    if has_invalid_agy_command(cfg["seats"][name]):
        digest = hashlib.sha1(f"invalid\0{name}".encode()).hexdigest()[:12]
        return f"invalid-{digest}:{pool_name}"
    ordered = [
        (other, thebees_config.pool(cfg, other), tuple(agy_command(seat)))
        for other, seat in cfg["seats"].items()
        if not thebees_config.is_local(seat) and not has_invalid_agy_command(seat)
        and meter_of(seat)[0] == "agy" and (meter_of(seat)[1] or AGY_POOL) == pool_name
    ]
    by_seat = {seat: (pool_id, cmd) for seat, pool_id, cmd in ordered}
    comp, queue = {name}, [name]
    while queue:
        cur = queue.pop()
        cur_pool, cur_cmd = by_seat[cur]
        for other, other_pool, other_cmd in ordered:
            if other not in comp and (other_pool == cur_pool or other_cmd == cur_cmd):
                comp.add(other)
                queue.append(other)
    members = [(seat, pool_id, cmd) for seat, pool_id, cmd in ordered if seat in comp]
    cmds = {cmd for _, _, cmd in members}
    if len(cmds) == 1:
        command = members[0][2]
        launcher = "default" if command == ("agy",) else "cmd-" + hashlib.sha1("\0".join(command).encode()).hexdigest()[:12]
        return f"{launcher}:{pool_name}"
    pool_counts = {}
    for _, pool_id, _ in members:
        pool_counts[pool_id] = pool_counts.get(pool_id, 0) + 1
    shared_pool = next((pool_id for _, pool_id, _ in members if pool_counts[pool_id] > 1), members[0][1])
    digest = hashlib.sha1(f"pool\0{shared_pool}".encode()).hexdigest()[:12]
    return f"pool-{digest}:{pool_name}"


def meter_key(cfg, name):
    """The account a seat's meter reads, as `<meter>:<id>`: the same for every seat that shares it, None without a meter."""
    seat_cfg = cfg["seats"][name]
    if thebees_config.is_local(seat_cfg):
        return None
    meter, argument = meter_of(seat_cfg)
    if meter is None:
        return None
    account = {
        "claude": lambda: claude_account(seat_cfg),
        "codex": lambda: tilde(usage_live.codex_home_for(seat_cfg)),
        "agy": lambda: agy_account_id(cfg, name, argument or AGY_POOL),
    }.get(meter, lambda: name)()
    return f"{meter}:{account}"


def tilde(path):
    """`path` with the home directory written as `~`."""
    home = os.path.expanduser("~")
    for prefix in dict.fromkeys((home, os.path.realpath(home))):
        if path == prefix or path.startswith(prefix + os.sep):
            return "~" + path[len(prefix):]
    return path


def reserve_of(cfg, name):
    """The percent of the long window a seat must leave: the largest `reserve_pct` of any seat on its account."""
    key = meter_key(cfg, name)
    if key is None:
        return 0.0
    return max(float(other.get("reserve_pct") or 0.0) for seat, other in cfg["seats"].items() if meter_key(cfg, seat) == key)


def limit_reserves_of(cfg, name):
    """{limit_lower: pct} for named sub-limits on `name`'s account: the largest `limit_reserve_pct` across seats on it."""
    key = meter_key(cfg, name)
    if key is None:
        return {}
    out = {}
    for seat, other in cfg["seats"].items():
        if meter_key(cfg, seat) != key:
            continue
        for lim, pct in (other.get("limit_reserve_pct") or {}).items():
            if pct is None:
                continue
            low = lim.lower()
            out[low] = max(out.get(low, 0.0), float(pct))
    return out


def window_row(w):
    return {key: w[key] for key in WINDOW_KEYS}


def summarize(entry, meter, value, note="", failed=False, limits=None, status="skipped", reason=None):
    windows = entry.get("windows", [])
    return {
        "meter": meter,
        "score": FAILED if failed else value,
        "failed": failed,
        "rolled": any(w["rolled"] for w in windows),
        "age_s": entry.get("age_s"),
        "reading_at": entry.get("reading_at"),
        "source": None if failed else entry.get("source"),
        "note": note or entry.get("note", ""),
        "windows": [window_row(w) for w in windows],
        "limits": limits or {},
        "status": status,
        "reason": reason,
    }


def failed_reading(meter, note):
    return summarize({}, meter, None, note, failed=True, status="failed", reason="meter_failed")


def finish(meter, entry, reason, value, limits=None):
    """The reading for a computed score. A score that is not a finite number is a failed meter."""
    if isinstance(value, (int, float)) and not finite(value):
        return failed_reading(meter, "meter score is not a finite number")
    return summarize(entry, meter, value, limits=limits, status=entry.get("refresh_status", "skipped"), reason=reason)


def scored_limits(entry, daily, floor, weight, reserves=None):
    out = {}
    reserves = reserves or {}
    for name, w in (entry.get("limits") or {}).items():
        reserve = reserves.get(name.lower(), 0.0)
        val = weighted(score({"windows": [w]}, daily, floor, reserve_pct=reserve), weight)
        if isinstance(val, (int, float)) and not finite(val):
            val = FAILED
        out[name] = {**window_row(w), "score": val}
    return out


def read_cloud(
    cfg, name, now,
    *, refresh_s=None, allow_live=None, deadline=None, force=False, started_at=None, commands=True, cancel=None,
):
    seat_cfg = cfg["seats"][name]
    meter, argument = meter_of(seat_cfg)
    daily, floor = settings(cfg)
    weight = seat_cfg.get("weight", 1)
    if not refresh_seconds(cfg):
        allow_live, force = False, False
    if meter == "command":
        if not commands:
            return summarize({}, meter, None, "command meter is not cached", reason="no_data")
        value, note, failed = read_command(argument, now, cancel)
        if failed:
            return failed_reading(meter, note)
        return finish(meter, {"source": "live", "refresh_status": "refreshed"}, COMMAND_REASONS.get(value), weighted(value, weight))
    entry = {
        "claude": lambda: read_claude(
            seat_cfg, now, seat_name=name, cfg=cfg, refresh_s=refresh_s, allow_live=allow_live,
            deadline=deadline, force=force, started_at=started_at, cancel=cancel,
        ),
        "codex": lambda: read_codex(
            seat_cfg, now, cfg=cfg, refresh_s=refresh_s, allow_live=allow_live,
            deadline=deadline, force=force, started_at=started_at,
            recovered_at=blocks.codex_recovered_at(blocks.Key("pool", thebees_config.pool(cfg, name))),
            cancel=cancel,
        ),
        "agy": lambda: read_agy(
            seat_cfg, argument or AGY_POOL, now, cfg=cfg, refresh_s=refresh_s, allow_live=allow_live,
            force=force, started_at=started_at, cancel=cancel,
        ),
    }.get(meter, lambda: missing("no meter configured"))()
    if entry.get("failed"):
        return failed_reading(meter, entry["note"])
    limits = scored_limits(entry, daily, floor, weight, limit_reserves_of(cfg, name))
    reason, value = judge(entry, daily, floor, reserve_of(cfg, name))
    return finish(meter, entry, reason, weighted(value, weight), limits=limits)


def read_local(row):
    out = {**summarize({}, "local", row["score"], row["reason"]),
           "capacity": row["capacity"], "used": row["used"], "free": row["free"]}
    if row.get("cluster") is not None:
        out["cluster"] = row["cluster"]
    return out


def read_safely(cfg, name, now, **opts):
    """One seat's reading. Whatever its meter does, the other seats are unaffected."""
    try:
        return read_cloud(cfg, name, now, **opts)
    except Unreadable as exc:
        return failed_reading(meter_of(cfg["seats"][name])[0], f"unreadable value in the reading: {exc}"[:160])
    except Exception as exc:  # noqa: BLE001
        return failed_reading(meter_of(cfg["seats"][name])[0], f"meter failed: {type(exc).__name__}: {exc}"[:120])


def join_all(threads, deadline):
    for thread in threads:
        if thread.is_alive():
            thread.join(max(0.0, deadline - time.monotonic()))


@contextlib.contextmanager
def meters_stop_on_signal(cancel, threads):
    """Kill the meters `threads` run when a signal stops this process: each leads its own session, so no signal reaches it.

    The handler that was in place then decides what happens, and by default the process exits 128 + signal."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {
        sig: handler
        for sig in FORWARDED_SIGNALS
        if (handler := signal.getsignal(sig)) != signal.SIG_IGN or sig == signal.SIGTERM
    }

    def stop(signum, frame):
        cancel.set()
        kill_live()
        if callable(previous[signum]):
            return previous[signum](signum, frame)
        raise SystemExit(128 + signum)

    for sig in previous:
        signal.signal(sig, stop)
    try:
        yield
    finally:
        if cancel.is_set():
            join_all(threads, time.monotonic() + LATE_JOIN_SECS)
        for sig, handler in previous.items():
            if signal.getsignal(sig) is stop:
                signal.signal(sig, handler or signal.SIG_DFL)


def read_clouds(cfg, now, seats=None, cancel=None, **opts):
    """{seat: reading} for the cloud seats (only `seats`, when given), read together under one deadline.

    A meter that is late is a failed meter."""
    cancel = threading.Event() if cancel is None else cancel
    if cancel.is_set():
        return {}
    names = [name for name, seat_cfg in cfg["seats"].items()
             if not thebees_config.is_local(seat_cfg) and (seats is None or name in seats)]
    results = {}
    deadline = time.monotonic() + METER_DEADLINE
    call_opts = {**opts, "deadline": deadline, "cancel": cancel}

    def read(name):
        results[name] = read_safely(cfg, name, now, **call_opts)

    threads = [threading.Thread(target=read, args=(name,), daemon=True) for name in names]
    with meters_stop_on_signal(cancel, threads):
        for thread in threads:
            thread.start()
        join_all(threads, deadline)
        behind = [name for name, thread in zip(names, threads) if thread.is_alive()]
        if behind:
            kill_live()
            for thread in threads:
                thread.join(LATE_JOIN_SECS)
    late = f"meter did not answer within {METER_DEADLINE}s"
    return {
        name: failed_reading(meter_of(cfg["seats"][name])[0], late) if name in behind else results[name]
        for name in names
    }


def refresh_target_key(cfg, name):
    """Deduplication key for seats sharing one live cache, so `refresh` fetches each account once."""
    seat_cfg = cfg["seats"][name]
    meter, _ = meter_of(seat_cfg)
    if meter == "codex":
        return (meter_key(cfg, name), tuple(usage_live.codex_live_cmd(seat_cfg, cfg)))
    if meter == "agy":
        cmd = agy_command(seat_cfg)
        return ("agy", tuple(cmd)) if cmd else ("agy-invalid", name)
    return (meter_key(cfg, name) or name,)


def refresh_clouds(cfg, if_older=None, *, now=None, commands=False, cancel=None):
    """Refresh every cloud seat's live cache (skipping those fresher than `if_older` minutes when given).

    Command meters have no cache to refresh, so they run only with `commands`."""
    if cancel is not None and cancel.is_set():
        return {}
    now = time.time() if now is None else now
    names = [name for name, seat_cfg in cfg["seats"].items() if not thebees_config.is_local(seat_cfg)]
    primary_for_key, shared = {}, {}
    for name in names:
        key = refresh_target_key(cfg, name)
        if primary_for_key.setdefault(key, name) != name:
            shared[name] = primary_for_key[key]
    opts = {"refresh_s": 0.0 if if_older is None else float(if_older) * 60.0, "started_at": now, "commands": commands, "cancel": cancel}
    rows = read_clouds(cfg, now, seats=set(primary_for_key.values()), allow_live=True, force=if_older is None, **opts)
    if cancel is not None and cancel.is_set():
        return rows
    if shared:
        shared_rows = read_clouds(cfg, now, seats=set(shared), allow_live=False, **opts)
        for name, primary in shared.items():
            rows[name] = follow(rows[primary], shared_rows[name])
    return {name: rows[name] for name in names}


def follow(lead, row):
    """The cached reading of a seat whose live read `lead` did for it, with that read's status and failure."""
    note = row["note"]
    if lead["status"] == "failed" and lead["note"] not in note:
        note = join_notes(note, lead["note"])
    if lead["failed"] and not row["windows"]:
        row = failed_reading(row["meter"], note)
    return {**row, "note": note, "status": lead["status"]}


def read_shared(cfg, now, seats=None):
    """{seat: reading} for the cloud seats (only `seats`, when given), each refreshed when stale. A seat that lost the
    refresh lock to another seat of this run is read again from the cache that seat wrote, so seats on one account agree."""
    rows = read_clouds(cfg, now, seats)
    settled = {refresh_target_key(cfg, name) for name, row in rows.items() if row["status"] != "busy"}
    beaten = {name for name, row in rows.items() if row["status"] == "busy" and refresh_target_key(cfg, name) in settled}
    return {**rows, **read_clouds(cfg, now, seats=beaten, allow_live=False)} if beaten else rows


def propagate_reserved(cfg, rows):
    """`rows` with every seat (and named sub-limit) reserved on an account where one is. Seats with separate caches
    can disagree, and the reading that says the reserve is reached wins."""
    reserved = {meter_key(cfg, name) for name, row in rows.items() if row["score"] == RESERVED}
    reserved_limits = {
        (meter_key(cfg, name), lim)
        for name, row in rows.items()
        for lim, w in (row.get("limits") or {}).items()
        if w.get("score") == RESERVED
    }

    def held(name, row):
        key = meter_key(cfg, name)
        out = row
        if out["score"] != RESERVED and key in reserved:
            note = join_notes(out["note"], "another seat on this account is at its reserve")
            out = {**out, "score": RESERVED, "reason": "reserve", "note": note}
        limits = out.get("limits") or {}
        if any((key, lim) in reserved_limits and w.get("score") != RESERVED for lim, w in limits.items()):
            out = {
                **out,
                "limits": {
                    lim: ({**w, "score": RESERVED} if (key, lim) in reserved_limits else w)
                    for lim, w in limits.items()
                },
            }
        return out

    return {name: held(name, row) for name, row in rows.items()}


def with_reserve_siblings(cfg, seats):
    """`seats` and every seat on an account of theirs that keeps a reserve, since any of those can find it reached."""
    _, floor = settings(cfg)
    keys = {
        meter_key(cfg, name)
        for name in cfg["seats"]
        if name in seats and (reserve_of(cfg, name) > floor or any(v > floor for v in limit_reserves_of(cfg, name).values()))
    }
    return {name for name in cfg["seats"] if name in seats or meter_key(cfg, name) in keys}


def readings(cfg, r=None, *, now=None, cloud_only=False, refresh=False):
    """{seat: reading} for every seat, all at one `now`. Local seats need `r` to count their pool's workers, and are left
    out with `cloud_only`. `refresh` reads every cloud seat live first, however fresh its cache is."""
    now = time.time() if now is None else now
    rows = {row["seat"]: row for row in local.status(r, cfg)} if r is not None and not cloud_only else {}
    clouds = refresh_clouds(cfg, now=now, commands=True) if refresh else read_shared(cfg, now)
    clouds = propagate_reserved(cfg, clouds)
    out = {}
    for name, seat_cfg in cfg["seats"].items():
        if name in clouds:
            out[name] = {"kind": seat_cfg["kind"], **clouds[name]}
        elif name in rows:
            out[name] = {"kind": seat_cfg["kind"], **read_local(rows[name])}
        elif not cloud_only:
            out[name] = {"kind": seat_cfg["kind"], **summarize({}, "local", None, "Redis is not reachable, so free slots are unknown")}
    return out


# ---- the envelope ------------------------------------------------------------------------------------------

def number(value):
    return float(value) if finite(value) else None


def login_command(binary, variable, home):
    """`binary` on the login kept in `home`. The default one unsets `variable`, which the user's terminal may export."""
    home = tilde(os.path.normpath(os.path.expanduser(home)))
    if home == f"~/.{binary}":
        return f"env -u {variable} {binary}"
    if home == "~":
        return f"{variable}=~ {binary}"
    quoted = "~/" + shlex.quote(home[2:]) if home.startswith("~/") else shlex.quote(home)
    return f"{variable}={quoted} {binary}"


def _is_safe_wrapper_word(word):
    """True when a single executable word contains no control chars, embedded flags, or basename KEY=VAL secrets."""
    if not word or word.startswith("-"):
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in word):
        return False
    if "=" in os.path.basename(word):
        return False
    if re.search(r"\s-", word):
        return False
    return True


def claude_command(cfg, seat_cfg):
    account = claude_account(seat_cfg)
    launcher, env = usage_live.claude_login(seat_cfg, cfg, account, claude_account)
    binary_word = usage_live.launcher_binary(launcher) or ""
    binary = os.path.basename(binary_word)
    plain_wrapper = len(launcher) == 1 or usage_live.is_plain_env_wrapper(launcher)
    if plain_wrapper and binary.startswith("claude-") and _is_safe_wrapper_word(binary_word):
        return shlex.quote(binary_word)
    home = usage_live.launcher_env_var(launcher, "CLAUDE_CONFIG_DIR")
    if home is None and binary != "claude":
        if not _is_safe_wrapper_word(binary_word):
            return None
        if seat_cfg.get("account") and normalize_account(binary) != account:
            return None
        home = f"~/.{account}"
    elif home is None and not usage_live.launcher_unsets(launcher, "CLAUDE_CONFIG_DIR"):
        home = (os.environ if env is None else env).get("CLAUDE_CONFIG_DIR")
    return login_command("claude", "CLAUDE_CONFIG_DIR", home or "~/.claude")


def codex_command(_cfg, seat_cfg):
    return login_command("codex", "CODEX_HOME", usage_live.codex_home_for(seat_cfg))


def agy_login_command(_cfg, seat_cfg):
    command = agy_command(seat_cfg)
    if not command:
        return None
    return shlex.quote(command[0]) if len(command) == 1 and "=" not in command[0] and _is_safe_wrapper_word(command[0]) else None


LOGIN_COMMANDS = {"claude": claude_command, "codex": codex_command, "agy": agy_login_command}


def interactive_command(cfg, name):
    """The shell command that opens a seat's account by hand, or None when there is none to show.

    It is displayed and copied, so it never repeats a launcher's own flags or variables: those may hold a credential."""
    seat_cfg = cfg["seats"][name]
    if thebees_config.is_local(seat_cfg):
        return None
    describe = LOGIN_COMMANDS.get(meter_of(seat_cfg)[0])
    return describe(cfg, seat_cfg) if describe else None


def seat_score(cfg, name, row, blocked):
    _, floor = settings(cfg)
    reserve = 0.0 if meter_of(cfg["seats"][name])[0] == "command" else reserve_of(cfg, name)
    return {
        "seat": name,
        "score": number(row["score"]),
        "state": REASON_STATES[row["reason"]],
        "reason": row["reason"],
        "weight": cfg["seats"][name].get("weight", 1),
        "reserve_pct": reserve if reserve > floor else None,
        "blocked": blocked,
        "age_s": row["age_s"],
        "reading_at": row.get("reading_at"),
        "busy": row["status"] == "busy",
        "refresh_failed": row["status"] == "failed",
    }


def longest_used(windows):
    return max(windows, key=lambda w: w["length_h"])["used"] if windows else 0.0


def shown_seat(scored, rows):
    """The seat whose reading stands for the account: the fullest reserved seat if any is at reserve, else the
    highest-scoring usable (ok and unblocked) seat, else the highest-scoring blocked ok seat, else best non-ok."""
    reserved = [s for s in scored if s["reason"] == "reserve"]
    if reserved:
        return max(reserved, key=lambda s: longest_used(rows[s["seat"]]["windows"]))
    usable = [s for s in scored if s["state"] == "ok" and not s["blocked"]]
    if usable:
        return max(usable, key=lambda s: s["score"])
    ok_seats = [s for s in scored if s["state"] == "ok"]
    if ok_seats:
        return max(ok_seats, key=lambda s: s["score"])
    return min(scored, key=lambda s: (STATES.index(s["state"]), s["blocked"]))


def account_note(shown, names, rows):
    """The shown seat's note, and why the live read of any other seat failed when its own did not."""
    note = rows[shown]["note"]
    if rows[shown]["status"] == "failed":
        return note
    return join_notes(note, *(f"{name}: {rows[name]['note']}" for name in names if rows[name]["status"] == "failed"))


def account_age(shown_row, names, rows, busy, refresh_failed):
    """Age of the account reading. When any sibling is busy or failed a refresh, report the oldest affected sibling's
    age (or None if uncached) so another sibling's fresh cache cannot mask a stale affected cache."""
    if not (busy or refresh_failed):
        return shown_row["age_s"]
    affected = [rows[name] for name in names if rows[name]["status"] in ("busy", "failed")]
    if not affected:
        return shown_row["age_s"]
    if any(r["age_s"] is None for r in affected):
        return None
    return max(r["age_s"] for r in affected)


def account_reading_at(shown_row, names, rows, busy, refresh_failed):
    """Unclipped reading epoch of the account (oldest affected sibling when busy/failed, else shown seat)."""
    if not (busy or refresh_failed):
        return shown_row.get("reading_at")
    affected = [rows[name] for name in names if rows[name]["status"] in ("busy", "failed")]
    if not affected:
        return shown_row.get("reading_at")
    if any(r.get("reading_at") is None for r in affected):
        return None
    return min(r["reading_at"] for r in affected)


def account_row(cfg, key, names, rows, blocked):
    """One account for display, from the readings of its seats."""
    scored = [seat_score(cfg, name, rows[name], name in blocked) for name in names]
    shown = shown_seat(scored, rows)
    row, lead = rows[shown["seat"]], names[0]
    busy = any(rows[name]["status"] == "busy" for name in names)
    refresh_failed = any(rows[name]["status"] == "failed" for name in names)
    if shown["state"] == "ok":
        acct_blocked = shown["blocked"]
    else:
        acct_blocked = all(s["blocked"] for s in scored)
    return {
        "id": key,
        "name": lead,
        "subtitle": ", ".join(names) if len(names) > 1 else "",
        "vendor": thebees_config.vendor(cfg, lead),
        "kind": cfg["seats"][lead]["kind"],
        "meter": row["meter"],
        "seats": names,
        "seat_scores": scored,
        "windows": row["windows"],
        "limits": {name: {**limit, "score": number(limit["score"])} for name, limit in row["limits"].items()},
        "state": shown["state"],
        "reason": shown["reason"],
        "score": shown["score"] if shown["state"] == "ok" else None,
        "reserve_pct": shown["reserve_pct"],
        "blocked": acct_blocked,
        "busy": busy,
        "refresh_failed": refresh_failed,
        "rolled": row["rolled"],
        "age_s": account_age(row, names, rows, busy, refresh_failed),
        "reading_at": account_reading_at(row, names, rows, busy, refresh_failed),
        "source": row["source"],
        "note": account_note(shown["seat"], names, rows),
        "command": interactive_command(cfg, lead),
    }


def account_rows(cfg, rows, blocked):
    """Every metered cloud account, vendors together in the order they first appear, then in config order."""
    seats = {}
    for name in rows:
        key = meter_key(cfg, name)
        if key is not None:
            seats.setdefault(key, []).append(name)
    accounts = [account_row(cfg, key, names, rows, blocked) for key, names in seats.items()]
    vendors = list(dict.fromkeys(account["vendor"] for account in accounts))
    return sorted(accounts, key=lambda account: vendors.index(account["vendor"]))


def top_account(accounts):
    ready = [account for account in accounts if account["state"] == "ok" and not account["blocked"]]
    return max(ready, key=lambda account: account["score"], default=None)


def least_used(accounts):
    """The account with the most of its longest window free, else the first one."""
    metered = [account for account in accounts if account["windows"]]
    return min(metered, key=lambda account: longest_used(account["windows"]), default=accounts[0])


def vendor_rows(accounts):
    groups = {}
    for account in accounts:
        groups.setdefault(account["vendor"], []).append(account)
    return [{"vendor": vendor, "account_id": (top_account(group) or least_used(group))["id"]} for vendor, group in groups.items()]


def _model_blocked(cfg, name, model, active):
    try:
        return bool(thebees_config.applicable_marks(cfg, name, model, active))
    except SystemExit:
        return True


def seat_is_blocked(cfg, name, found):
    """True when active (non-overdue) marks leave no model on `name` usable by `config.choose`."""
    active = [(key, mark) for key, mark in found if not mark.overdue()]
    if not active:
        return False
    if any(key.scope != "plan" for key, _ in active):
        return True
    served = [entry for entry in cfg.get("models") or () if name in (entry.get("seats") or ())]
    if not served:
        return False
    return all(_model_blocked(cfg, name, entry["model"], active) for entry in served)


def envelope(cfg, rows, now, *, config_path=None):
    """What `thebees headroom --json` prints: `accounts` for the Headroom app to draw, `seats` for scripts."""
    marks = thebees_config.blocks_for(cfg)
    show_blocks(marks, rows)
    blocked = {name for name, found in marks.items() if seat_is_blocked(cfg, name, found)}
    accounts = account_rows(cfg, rows, blocked)
    daily, floor = settings(cfg)
    resolved_config = os.path.realpath(config_path) if config_path else os.path.realpath(thebees_config.config_path())
    return {
        "schema": SCHEMA,
        "now": now,
        "config_path": resolved_config,
        "configured": os.path.exists(resolved_config),
        "daily_pct": daily,
        "floor_pct": floor,
        "refresh_minutes": refresh_minutes(cfg),
        "best": (top_account(accounts) or {}).get("id"),
        "vendors": vendor_rows(accounts),
        "accounts": accounts,
        "seats": {name: {**without(row, *PRIVATE_KEYS), "account_id": meter_key(cfg, name)} for name, row in rows.items()},
    }


def without(row, *keys):
    return {key: value for key, value in row.items() if key not in keys}


def seats_in_band(cfg, role, *, model_override=None, needs_tools=False, prefer=None):
    """The seats a pick for the role can choose from: cloud seats that serve a model in its band (or explicitly preferred)
    and may take its work, or None when the role has no usable band (read every seat)."""
    band = cfg["roles"].get(role)
    if not band or not all(isinstance(band.get(key), (int, float)) for key in ("min", "max")):
        return None
    effective_prefer = None if model_override else prefer
    return {seat for model in cfg["models"]
            if (band["min"] <= model["index"] <= band["max"]
                or thebees_config.prefer_matches_explicit_model(cfg, effective_prefer, model["model"]))
            and (model_override or thebees_config.role_allowed(model, role))
            for seat in model["seats"] if thebees_config.eligible(cfg, band, seat, needs_tools=needs_tools)}


def flatten_scores(seats):
    out = {}
    for name, reading in seats.items():
        out[name] = reading["score"]
        for limit_name, info in (reading.get("limits") or {}).items():
            out[f"{name}:{limit_name}"] = info["score"]
    return out


def scores(cfg, seats=None):
    """{seat: score} (plus seat:limit for named model limits) for the cloud seats, in the format a `picker` prints."""
    wanted = None if seats is None else with_reserve_siblings(cfg, seats)
    rows = propagate_reserved(cfg, read_shared(cfg, time.time(), seats=wanted))
    return flatten_scores({name: row for name, row in rows.items() if seats is None or name in seats})


# ---- tee ---------------------------------------------------------------------------------------------

def save_status_line(account, raw):
    """Keep the `rate_limits` of a status line JSON, and nothing else of it, readable by the owner only.

    Anything without rate_limits, or a failed write, changes nothing."""
    try:
        limits = (json.loads(raw) or {}).get("rate_limits")
        if not isinstance(limits, dict):
            return
        path = claude_cache_path(account)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        temp = f"{path}.{os.getpid()}"
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"rate_limits": limits}, f)
        os.replace(temp, path)
    except Exception:  # noqa: BLE001  nothing about saving may stop the wrapped command
        pass


def run_child(command, raw):
    """Run the wrapped status line command with `raw` on its stdin and hand it any stop signal this process gets.

    A signal that arrives before the command exists is kept and delivered as soon as it does."""
    child, early = None, []

    def forward(signum, _frame):
        if child:
            child.send_signal(signum)
        else:
            early.append(signum)

    previous = {sig: signal.signal(sig, forward) for sig in FORWARDED_SIGNALS}
    try:
        try:
            child = subprocess.Popen(command, stdin=subprocess.PIPE)
        except OSError as exc:
            sys.stderr.write(f"thebees headroom tee: cannot run {command[0]}: {exc.strerror}\n")
            return 127
        while early:
            child.send_signal(early.pop(0))
        child.communicate(raw)
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_tee(args):
    if not args.tail:
        sys.stderr.write("thebees headroom tee: give your status line command after `--`, as in `thebees headroom tee -- sh -c 'cship'`\n")
        return 2
    raw = sys.stdin.buffer.read()
    with contextlib.suppress(Exception):
        save_status_line(normalize_account(args.account) if args.account else claude_account({}), raw)
    return run_child(args.tail, raw)


# ---- detect --------------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def server_models(port):
    """Model ids from an OpenAI-style /v1/models on 127.0.0.1, or None when nothing sensible answers.

    A redirect is not followed: this only looks at what listens on the local port."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(f"http://127.0.0.1:{port}/v1/models", timeout=DETECT_TIMEOUT) as response:
            body = json.loads(response.read(DETECT_BYTES))
    except (OSError, http.client.HTTPException, ValueError):
        return None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return None
    return [item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str)]


def detect_servers(servers):
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(servers))) as executor:
        found = list(executor.map(lambda server: server_models(server[1]), servers))
    return [{"name": name, "port": port, "up": models is not None, "models": models or []}
            for (name, port), models in zip(servers, found)]


def claude_config_dirs(home):
    try:
        names = os.listdir(home)
    except OSError:
        return []
    return sorted(n for n in names if (n == ".claude" or n.startswith(".claude-")) and os.path.isdir(os.path.join(home, n)))


def detect(home=None, servers=LOCAL_SERVERS):
    """What this machine offers, read only: harnesses on PATH, Claude config dir names, Codex files, local servers."""
    home = home or os.environ.get("THEBEES_HOME") or os.path.expanduser("~")
    codex_home = thebees_config.codex_home()
    return {
        "harnesses": {name: shutil.which(name) is not None for name in HARNESSES},
        "claude_config_dirs": claude_config_dirs(home),
        "codex": {"home": os.path.isdir(codex_home), "catalog": os.path.isfile(os.path.join(codex_home, "models_cache.json"))},
        "local_servers": detect_servers(list(servers)),
    }


def print_detect(report):
    print("harnesses: " + ", ".join(f"{name} {'yes' if found else 'no'}" for name, found in report["harnesses"].items()))
    print("claude config dirs: " + (", ".join(report["claude_config_dirs"]) or "none"))
    codex = report["codex"]
    print(f"codex: home {'yes' if codex['home'] else 'no'}, model catalog {'yes' if codex['catalog'] else 'no'}")
    up = [server for server in report["local_servers"] if server["up"]]
    for server in up:
        print(f"local server: {server['name']} on port {server['port']}: {', '.join(server['models']) or 'no models listed'}")
    if not up:
        print("local servers: none answered on 127.0.0.1")


# ---- the command -----------------------------------------------------------------------------------------

def ago(seconds):
    if seconds is None:
        return "-"
    seconds = int(seconds)
    return f"{seconds // 60}m" if seconds < 7200 else f"{seconds // 3600}h"


def until(hours):
    minutes = int(hours * 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h" if minutes < 48 * 60 else f"{minutes // 1440}d"


def format_window(w, prefix=""):
    label = f"{w['length_h']:g}h" if w["length_h"] < 24 else f"{round(w['length_h'] / 24)}d"
    lead = f"{prefix} {label}" if prefix else label
    return f"{lead} {w['used']:.0f}% used, resets {until(w['left_h'])}" + (" (rolled)" if w["rolled"] else "")


def describe_windows(reading):
    parts = [format_window(w) for w in reading["windows"]]
    for name, w in sorted((reading.get("limits") or {}).items()):
        text = format_window(w, name.capitalize())
        if w.get("score") == RESERVED:
            text += " (reserved)"
        parts.append(text)
    return "; ".join(parts)


def score_text(value):
    if value is None:
        return "-"
    return value if isinstance(value, str) else f"{value:.0f}"


def print_rows(rows):
    """Aligned columns on a terminal; tab-separated when piped, so scripts can split on tabs."""
    rows = [[store.terminal_line(cell) for cell in row] for row in rows]
    if not rows:
        return
    if not sys.stdout.isatty():
        for row in rows:
            print("\t".join(row))
        return
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    for row in rows:
        print("  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[-1]]))


def print_table(seats):
    rows = [("SEAT", "KIND", "METER", "SCORE", "AGE", "SOURCE", "WINDOWS", "NOTE")]
    for name, reading in seats.items():
        detail = describe_windows(reading) or (f"{reading['used']}/{reading['capacity']} slots used" if "capacity" in reading else "")
        cluster = reading.get("cluster")
        if cluster:
            live = f"inflight {cluster['inflight']}, queued {cluster['queued']}"
            detail = f"{detail}; {live}" if detail else live
        rows.append((
            name, reading["kind"], reading["meter"] or "-", score_text(reading["score"]),
            ago(reading["age_s"]), reading.get("source") or "-", detail or "-", reading["note"] or "-",
        ))
    print_rows(rows)


def show_blocks(marks, rows):
    for name, found in marks.items():
        if name in rows:
            active = [mark.reason for _, mark in found if not mark.overdue()]
            if active:
                reasons = "; ".join(dict.fromkeys(active))
                rows[name]["note"] = join_notes(f"blocked: {reasons}", rows[name]["note"])


def run_refresh(args):
    if_older = getattr(args, "if_older", None)
    if if_older is not None and (not finite(if_older) or if_older < 0):
        sys.stderr.write(f"thebees headroom refresh: --if-older must be a finite number >= 0, got {if_older!r}\n")
        return 2
    cfg_path = os.path.realpath(thebees_config.config_path())
    cfg = thebees_config.load(cfg_path)
    rows = propagate_reserved(cfg, refresh_clouds(cfg, if_older=if_older))
    show_blocks(thebees_config.blocks_for(cfg), rows)
    if args.json:
        print(json.dumps({name: without(row, "reason", "reading_at") for name, row in rows.items()}))
        return 0
    print_rows([
        (name, row["status"], score_text(row["score"]), ago(row["age_s"]), row.get("source") or "-", row["note"] or "-")
        for name, row in rows.items()
    ])
    return 0


def pick(cfg, role, r=None, *, room=None, track=None, needs_tools=False, lens=None):
    """The seat a spawn would choose for `role` now, from the same scores, and from `room`'s load, mode and track when given."""
    from thebees import spawn
    now = datetime.datetime.now()
    prefer = thebees_config.prefer_for(cfg, role, lens)
    avoid = thebees_config.avoid_for(cfg, role, lens)
    if room is not None and r is not None:
        mode = local.get_mode(r, room)
        pick_args = types.SimpleNamespace(
            harness=None, model=None, effort=None, role=role, room=room,
            agent=None, track=track, lens_needs_tools=needs_tools, lens_label=lens or "",
        )
        if mode == "only":
            return local.pick_only(cfg, pick_args, local.status(r, cfg), needs_tools=needs_tools)
        return spawn.pick_auto(
            cfg, pick_args, r, now, mode,
            spawn.headroom(cfg, role, needs_tools=needs_tools, prefer=prefer),
        )
    offered, below, prefer_only_seats = local.offer_scores(cfg, role, now, prefer, r)
    return thebees_config.choose(
        cfg, role, spawn.headroom(cfg, role, needs_tools=needs_tools, prefer=prefer),
        None, offered, below, needs_tools=needs_tools, prefer=prefer, prefer_only_seats=prefer_only_seats,
        avoid=avoid,
    )


def connect_if_local(args, cfg):
    if not local.seat_names(cfg):
        return None
    try:
        return store.connect(args.url)
    except Exception:  # noqa: BLE001
        return None


def run(args):
    mode = args.action or ("--pick" if args.pick else None)
    if mode and (getattr(args, "cloud_only", False) or getattr(args, "refresh", False)):
        sys.stderr.write(f"thebees headroom: --cloud-only and --refresh only shape the report, so they cannot be used with {mode}\n")
        return 2
    if args.action == "tee":
        return run_tee(args)
    if args.action == "detect":
        report = detect()
        print(json.dumps(report)) if args.json else print_detect(report)
        return 0
    if args.action == "refresh":
        return run_refresh(args)
    cfg_path = os.path.realpath(thebees_config.config_path())
    cfg = thebees_config.load(cfg_path)
    if args.pick:
        role = args.pick
        needs_tools = False
        lens_spec = getattr(args, "lens", None)
        lens_label = None
        if lens_spec:
            from thebees import lenses
            try:
                resolved_lens = lenses.resolve_lens(lens_spec)
            except lenses.LensError as exc:
                sys.stderr.write(f"thebees headroom: {exc}\n")
                return 2
            if not thebees_config.is_readonly_role(cfg, role):
                sys.stderr.write(
                    f"thebees headroom: --lens cannot be used with writing role {role!r}; "
                    "use a read-only role such as 'verifier' or 'verifier-lite'\n"
                )
                return 2
            if resolved_lens.min_role == "verifier" and role == "verifier-lite":
                if not thebees_config.is_readonly_role(cfg, "verifier"):
                    sys.stderr.write(
                        f"thebees headroom: lens {resolved_lens.label!r} promotes 'verifier-lite' to 'verifier', "
                        "but role 'verifier' is configured as a writing role (set writes: false)\n"
                    )
                    return 2
                role = "verifier"
                sys.stderr.write(
                    f"thebees headroom: lens {resolved_lens.label!r} requires role 'verifier'; "
                    "promoted from 'verifier-lite'\n"
                )
            needs_tools = resolved_lens.needs_tools
            lens_label = resolved_lens.label

        explicit_room = bool(getattr(args, "room_given", False) or getattr(args, "track", None))
        env_room = os.environ.get("THEBEES_ROOM") or None
        room = (getattr(args, "room", None) or env_room or store.env_room()) if explicit_room else env_room
        if explicit_room:
            try:
                r = store.connect(args.url)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"thebees headroom: cannot reach Redis at {args.url}: {exc}\n")
                return 3
        elif room:
            try:
                r = store.connect(args.url)
            except Exception:  # noqa: BLE001
                r = None
        else:
            r = connect_if_local(args, cfg)

        if r is not None and room:
            room = store.moved_to(r, room)
            if store.is_ultra(r, room):
                from thebees import spawn as thebees_spawn
                role = thebees_spawn.promote_ultra_role(cfg, role)
        elif r is None:
            room = None

        try:
            chosen = pick(
                cfg, role, r,
                room=room,
                track=getattr(args, "track", None),
                needs_tools=needs_tools,
                lens=lens_label,
            )
        except local.Refused as exc:
            sys.stderr.write(f"thebees headroom: {exc}\n")
            return local.EXIT_REFUSED
        print(json.dumps(chosen))
        return 0
    r = None if args.cloud_only else connect_if_local(args, cfg)
    now = time.time()
    rows = readings(cfg, r, now=now, cloud_only=args.cloud_only, refresh=args.refresh)
    if args.scores:
        print(json.dumps(flatten_scores(rows)))
        return 0
    report = envelope(cfg, rows, now, config_path=cfg_path)
    if args.json:
        print(json.dumps(report))
        return 0
    print_table(report["seats"])
    print(f"(pace {report['daily_pct']:g}%/day, floor {report['floor_pct']:g}%; the score is the share of the long window unused at reset)")
    return 0
