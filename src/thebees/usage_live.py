"""Live, cached usage readings for Claude (`claude -p /usage`) and Codex (`codex app-server`).

Every live read runs at zero tokens with no model turn, inside a short timeout and process group that is killed on
exit or deadline. Results are shared across processes under `cache_dir` via 0600 atomic replace and a non-blocking
per-target lock so at most one process refreshes at a time while others keep using the old value.
"""
import contextlib
import datetime
import errno
import fcntl
import hashlib
import http.client
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
import zoneinfo

from thebees import config as thebees_config

LIVE_READ_TIMEOUT = 8
LIVE_FAIL_SECS = 60
MAX_LIVE_STDOUT = 256 * 1024
STDERR_CAPTURE_BYTES = 4096
CODEX_MAX_LINES = 512
ENV_OPTIONS_WITH_VALUE = ("-u", "--unset", "-C", "--chdir", "-P", "-S")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CLAUDE_USAGE_RE = re.compile(
    r"^Current (session|week \([^)]*\)):\s*(\d+(?:\.\d+)?)% used(?:[^\n]*?[·•-]\s*resets\s+(.+?)\s*\(([^)]+)\))?",
    re.M | re.I,
)
LIMIT_NAME_RE = re.compile(r"[^a-z0-9._-]+")
CLOCK_NO_MIN_RE = re.compile(r"(\d+)(AM|PM)$")

LIVE_PROCS = set()
REGISTRY_LOCK = threading.RLock()  # a signal handler may call kill_live while this thread holds it
ACTIVE_LOCKS = set()


# ---- process groups ----------------------------------------------------------------------------------

def kill_group(proc):
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


def register_live(proc, cancel=None):
    """Track `proc` in LIVE_PROCS unless `cancel` is already set, in which case kill its group at once."""
    with REGISTRY_LOCK:
        if cancel is not None and cancel.is_set():
            kill_group(proc)
            return False
        LIVE_PROCS.add(proc)
        return True


def kill_live():
    """Kill every meter command still running, so one that missed the deadline leaves no process behind."""
    with REGISTRY_LOCK:
        procs = list(LIVE_PROCS)
    for proc in procs:
        kill_group(proc)


def run_bounded(argv, timeout, cancel=None, **options):
    """Run a command with no stdin and kill its whole process group on timeout, cancel or exit, so a child that keeps the
    output pipes open or forks a sleeper cannot outlive it. Raises subprocess.TimeoutExpired or OSError."""
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", start_new_session=True, **options,
    )
    register_live(proc, cancel)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=2)
        raise
    finally:
        kill_group(proc)
        with REGISTRY_LOCK:
            LIVE_PROCS.discard(proc)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _run_bounded_pipes(
    argv,
    timeout,
    *,
    max_bytes=MAX_LIVE_STDOUT,
    capture_stderr=False,
    cancel=None,
    abort_substrings=(),
    **options,
):
    """Run a command with no stdin under one selector loop and monotonic deadline.

    Returns (returncode, stdout_text, stderr_text, overflow, aborted). Raises subprocess.TimeoutExpired or OSError.
    """
    if cancel is not None and cancel.is_set():
        return -signal.SIGKILL, "", "", False, False
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
        bufsize=0,
        start_new_session=True,
        **options,
    )
    if not register_live(proc, cancel):
        with contextlib.suppress(OSError):
            proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                proc.stderr.close()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2)
        return -signal.SIGKILL, "", "", False, False

    deadline = time.monotonic() + max(0.0, float(timeout))
    needles = tuple(s.lower().encode("utf-8") for s in abort_substrings if s)
    carry_len = max((len(n) - 1 for n in needles), default=0)
    out_chunks = []
    err_chunks = []
    out_rem = max_bytes
    err_kept = 0
    err_scanned = 0
    carries = {"out": b"", "err": b""}
    timed_out = False
    overflow = False
    aborted = False
    sel = selectors.DefaultSelector()

    def scan_abort(tag, data):
        if not needles or not data:
            return False
        hay = (carries[tag] + data).lower()
        if any(needle in hay for needle in needles):
            carries[tag] = b""
            return True
        carries[tag] = hay[-carry_len:] if carry_len > 0 else b""
        return False

    try:
        os.set_blocking(proc.stdout.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ, "out")
        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)
            sel.register(proc.stderr, selectors.EVENT_READ, "err")

        while sel.get_map():
            if cancel is not None and cancel.is_set():
                kill_group(proc)
                break
            exited = proc.poll() is not None
            rem = deadline - time.monotonic()
            if rem <= 0:
                if not exited:
                    timed_out = True
                kill_group(proc)
                break
            events = sel.select(timeout=0.0 if exited else min(0.05, rem))
            if not events:
                if exited:
                    break
                continue
            stop = False
            for key, _ in events:
                tag = key.data
                read_size = min(8192, out_rem + 1) if tag == "out" else 8192
                try:
                    chunk = os.read(key.fd, read_size)
                except BlockingIOError:
                    continue
                except OSError:
                    sel.unregister(key.fileobj)
                    continue
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if tag == "out":
                    if scan_abort("out", chunk):
                        aborted = True
                        kill_group(proc)
                        stop = True
                        break
                    if len(chunk) > out_rem:
                        out_chunks.append(chunk[:out_rem])
                        overflow = True
                        kill_group(proc)
                        stop = True
                        break
                    out_chunks.append(chunk)
                    out_rem -= len(chunk)
                else:
                    if err_kept < STDERR_CAPTURE_BYTES:
                        take = min(len(chunk), STDERR_CAPTURE_BYTES - err_kept)
                        err_chunks.append(chunk[:take])
                        err_kept += take
                    if err_scanned < max_bytes:
                        scan_slice = chunk[: max_bytes - err_scanned]
                        err_scanned += len(chunk)
                        if scan_abort("err", scan_slice):
                            aborted = True
                            kill_group(proc)
                            stop = True
                            break
            if stop:
                break

        while proc.poll() is None and not (timed_out or aborted or overflow or (cancel is not None and cancel.is_set())):
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                kill_group(proc)
                break
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=min(0.05, rem))
    finally:
        sel.close()
        kill_group(proc)
        with contextlib.suppress(OSError):
            proc.stdout.close()
        if proc.stderr is not None:
            with contextlib.suppress(OSError):
                proc.stderr.close()
        if proc.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=2)
        with REGISTRY_LOCK:
            LIVE_PROCS.discard(proc)

    if timed_out and not aborted and not overflow and not (cancel is not None and cancel.is_set()):
        raise subprocess.TimeoutExpired(argv, timeout)
    stdout_text = b"".join(out_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(err_chunks).decode("utf-8", errors="replace")
    return proc.returncode, stdout_text, stderr_text, overflow, aborted


def run_bounded_stdout(argv, timeout, max_bytes=MAX_LIVE_STDOUT, cancel=None, **options):
    """Run a command with no stdin, capping stdout at `max_bytes` and killing its process group past the cap or timeout.

    Returns (returncode, stdout_text, overflow). Raises subprocess.TimeoutExpired or OSError."""
    rc, stdout_text, _stderr, overflow, _aborted = _run_bounded_pipes(
        argv, timeout, max_bytes=max_bytes, capture_stderr=False, cancel=cancel, **options,
    )
    return rc, stdout_text, overflow


def no_browser_env(temp_dir, base_env=None, *, extra=None):
    """Build a probe environment whose PATH leads with no-op `open`/`xdg-open` stubs so signed-out CLIs cannot pop a browser."""
    env = dict(os.environ if base_env is None else base_env)
    holder = tempfile.mkdtemp(prefix="nb-", dir=temp_dir)
    bin_dir = os.path.join(holder, "no-browser")
    os.mkdir(bin_dir, 0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for name in ("open", "xdg-open"):
        stub = os.path.join(bin_dir, name)
        fd = os.open(stub, flags, 0o700)
        try:
            os.write(fd, b"#!/bin/sh\nexit 0\n")
        finally:
            os.close(fd)
    path = env.get("PATH") or ""
    env["PATH"] = f"{bin_dir}{os.pathsep}{path}" if path else bin_dir
    env["BROWSER"] = os.path.join(bin_dir, "open")
    if extra:
        env.update(extra)
    return env


def agy_probe_env(temp_dir, base_env=None):
    """Probe environment for `agy`: blocks browser popups and disables background CLI auto-updates."""
    return no_browser_env(temp_dir, base_env, extra={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"})


def run_bounded_streams(
    argv,
    timeout,
    *,
    max_bytes=MAX_LIVE_STDOUT,
    cancel=None,
    abort_substrings=(),
    cwd=None,
    env=None,
):
    """Run a command with no stdin, draining stdout and stderr with byte caps, deadline, and early abort substrings.

    Returns (returncode, stdout_text, stderr_text, overflow, aborted). Raises subprocess.TimeoutExpired or OSError.
    """
    return _run_bounded_pipes(
        argv,
        timeout,
        max_bytes=max_bytes,
        capture_stderr=True,
        cancel=cancel,
        abort_substrings=abort_substrings,
        cwd=cwd,
        env=env,
    )


# ---- cache, locks and cooldowns ----------------------------------------------------------------------

def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def atomic_write_text(path, text):
    """Write `text` atomically to `path` with mode 0600 inside a 0700 parent directory."""
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=parent, prefix=os.path.basename(path) + ".")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(temp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def atomic_write_json(path, data):
    atomic_write_text(path, json.dumps(data))


@contextlib.contextmanager
def try_refresh_lock(lock_path):
    """Non-blocking cross-process (and in-process) lock for one refresh target.

    Yields (acquired, error_note): (True, None) when acquired, (False, None) when busy,
    or (False, reason) when the lock file cannot be created."""
    key = os.path.abspath(lock_path)
    with REGISTRY_LOCK:
        if key in ACTIVE_LOCKS:
            acquired_mem = False
        else:
            ACTIVE_LOCKS.add(key)
            acquired_mem = True
    if not acquired_mem:
        yield False, None
        return
    fd = None
    locked = False
    try:
        os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise
            locked = False
        yield locked, None
    except OSError as exc:
        yield False, f"cannot write cache under {os.path.dirname(lock_path)}: {exc.strerror or exc}"
    finally:
        if fd is not None:
            if locked:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
        with REGISTRY_LOCK:
            ACTIVE_LOCKS.discard(key)


def is_refresh_locked(lock_path):
    """True when another thread or process currently holds `lock_path`, without creating it."""
    key = os.path.abspath(lock_path)
    with REGISTRY_LOCK:
        if key in ACTIVE_LOCKS:
            return True
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError as exc:
        return exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def read_failure(path, now, fail_secs=LIVE_FAIL_SECS):
    """The recorded failure reason when the cooldown still holds, else None."""
    age = now - mtime(path)
    if age < 0 or age >= fail_secs:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            reason = f.read(200).strip()
    except OSError:
        return None
    return reason or "live refresh failed recently"


def record_failure(path, reason):
    with contextlib.suppress(OSError):
        atomic_write_text(path, str(reason).strip()[:200])


def clear_failure(path):
    with contextlib.suppress(OSError):
        os.remove(path)


# ---- launcher helpers --------------------------------------------------------------------------------

_ENV_S_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v", "_": " "}


def _split_env_s(operand, environ=None):
    """Split an `env -S` operand following BSD/GNU `env -S` quoting, escape, and `${VAR}` rules."""
    env = os.environ if environ is None else environ
    tokens = []
    buf = []
    in_token = False
    quote = None
    k = 0
    n = len(operand)
    while k < n:
        ch = operand[k]
        if quote == "'":
            if ch == "'":
                quote = None
                k += 1
            elif ch == "\\" and k + 1 < n and operand[k + 1] in ("'", "\\"):
                buf.append(operand[k + 1])
                k += 2
            else:
                buf.append(ch)
                k += 1
        elif quote == '"':
            if ch == '"':
                quote = None
                k += 1
            elif ch == "\\" and k + 1 < n:
                nxt = operand[k + 1]
                if nxt == "c":
                    break
                buf.append(_ENV_S_ESCAPES.get(nxt, nxt))
                k += 2
            elif ch == "$" and k + 1 < n and operand[k + 1] == "{":
                end = operand.find("}", k + 2)
                if end != -1:
                    buf.append(env.get(operand[k + 2:end], ""))
                    k = end + 1
                else:
                    buf.append(ch)
                    k += 1
            else:
                buf.append(ch)
                k += 1
        else:
            if ch in " \t\n\r":
                if in_token:
                    tokens.append("".join(buf))
                    buf = []
                    in_token = False
                k += 1
            elif ch == "#" and not in_token:
                break
            elif ch in ("'", '"'):
                quote = ch
                in_token = True
                k += 1
            elif ch == "\\" and k + 1 < n:
                nxt = operand[k + 1]
                if nxt == "c":
                    break
                if nxt == "_":
                    if in_token:
                        tokens.append("".join(buf))
                        buf = []
                        in_token = False
                else:
                    in_token = True
                    buf.append(_ENV_S_ESCAPES.get(nxt, nxt))
                k += 2
            elif ch == "$" and k + 1 < n and operand[k + 1] == "{":
                end = operand.find("}", k + 2)
                if end != -1:
                    val = env.get(operand[k + 2:end], "")
                    if val:
                        in_token = True
                        buf.append(val)
                    k = end + 1
                else:
                    in_token = True
                    buf.append(ch)
                    k += 1
            else:
                in_token = True
                buf.append(ch)
                k += 1
    if in_token:
        tokens.append("".join(buf))
    return tokens


def _parse_env_launcher(launcher):
    """Parse an `env ...` launcher into (cleared_all, unset_vars, assigned_vars, binary).

    Matches POSIX / BSD `env` semantics: options precede `NAME=VALUE` words, `--` ends options,
    attached `-uNAME` / `--unset=NAME` / `-iuNAME` are handled alongside `-u NAME` / `--unset NAME`,
    and `-S` / `--split-string` expands its operand with BSD/GNU `env -S` rules (`${VAR}`, `\\_`, quotes).
    """
    cleared = False
    unsets = set()
    assigned = {}
    tokens = list(launcher[1:])
    i = 0
    splits = 0

    def splice_split(operand):
        nonlocal splits
        if splits >= 8:
            return
        splits += 1
        tokens[i:i] = _split_env_s(operand)

    while i < len(tokens):
        word = tokens[i]
        if word == "--":
            i += 1
            break
        if word in ("-", "-i", "--ignore-environment"):
            cleared = True
            unsets.clear()
            i += 1
            continue
        if word in ("-u", "--unset") and i + 1 < len(tokens):
            unsets.add(tokens[i + 1])
            i += 2
            continue
        if word.startswith("--unset="):
            unsets.add(word[8:])
            i += 1
            continue
        if word in ("-S", "--split-string") and i + 1 < len(tokens):
            operand = tokens[i + 1]
            i += 2
            splice_split(operand)
            continue
        if word.startswith("--split-string="):
            operand = word[15:]
            i += 1
            splice_split(operand)
            continue
        if word in ENV_OPTIONS_WITH_VALUE:
            i += 2
            continue
        if word.startswith("--"):
            i += 1
            continue
        if word.startswith("-") and len(word) > 1:
            j = 1
            while j < len(word):
                ch = word[j]
                if ch == "i":
                    cleared = True
                    unsets.clear()
                    j += 1
                elif ch == "u":
                    if j + 1 < len(word):
                        unsets.add(word[j + 1:])
                    elif i + 1 < len(tokens):
                        i += 1
                        unsets.add(tokens[i])
                    break
                elif ch == "S":
                    if j + 1 < len(word):
                        operand = word[j + 1:]
                    elif i + 1 < len(tokens):
                        i += 1
                        operand = tokens[i]
                    else:
                        operand = ""
                    i += 1
                    splice_split(operand)
                    break
                elif ch in ("C", "P"):
                    if j + 1 >= len(word) and i + 1 < len(tokens):
                        i += 1
                    break
                else:
                    j += 1
            else:
                i += 1
                continue
            if ch != "S":
                i += 1
            continue
        break
    while i < len(tokens) and "=" in tokens[i]:
        k, _, v = tokens[i].partition("=")
        assigned[k] = v
        i += 1
    binary = tokens[i] if i < len(tokens) else None
    extra_args = len(tokens) - i - 1 if binary is not None else 0
    return cleared, unsets, assigned, binary, extra_args


def is_plain_env_wrapper(launcher):
    """True when `launcher` is `env <binary>` (no flags, unsets, assignments, or extra args)."""
    if not launcher or os.path.basename(launcher[0]) != "env":
        return False
    cleared, unsets, assigned, binary, extra_args = _parse_env_launcher(launcher)
    return bool(binary) and not cleared and not unsets and not assigned and extra_args == 0


def launcher_binary(launcher):
    """The program a launcher runs: its first word, after `env`, its options and any VAR=value words."""
    if not launcher:
        return None
    if os.path.basename(launcher[0]) == "env":
        return _parse_env_launcher(launcher)[3]
    return launcher[0]


def launcher_env_effect(launcher, var):
    """Effective ('set', value), ('unset', None), or ('inherit', None) for `var` under POSIX/BSD `env` semantics."""
    if not launcher:
        return "inherit", None
    if os.path.basename(launcher[0]) == "env":
        cleared, unsets, assigned, _, _ = _parse_env_launcher(launcher)
        if var in assigned:
            return "set", assigned[var]
        if cleared or var in unsets:
            return "unset", None
        return "inherit", None
    prefix = f"{var}="
    state, value = "inherit", None
    for part in launcher:
        if part.startswith(prefix):
            state, value = "set", part.partition("=")[2]
    return state, value


def launcher_env_var(launcher, var):
    """The final effective value of `VAR=...` passed through a launcher (e.g. `env VAR=val cmd`), or None."""
    state, value = launcher_env_effect(launcher, var)
    return value if state == "set" else None


def launcher_unsets(launcher, var):
    """True when a launcher's final effective action on `var` is to unset it (e.g. `env -u VAR` or `env -i`)."""
    return launcher_env_effect(launcher, var)[0] == "unset"


def user_home():
    return os.environ.get("THEBEES_HOME") or os.path.expanduser("~")


# ---- timestamps --------------------------------------------------------------------------------------

def parse_iso_epoch(stamp):
    """UTC epoch seconds for an ISO-8601 timestamp string, or None when empty or unreadable."""
    if not stamp or not isinstance(stamp, str):
        return None
    text = stamp.strip()
    if not text:
        return None
    try:
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def reset_epoch(text, zone, now=None):
    """`Dec 5 at 12:59am` or `2:40pm` in a time zone, as the next such moment in epoch seconds, or None."""
    if not text or not zone:
        return None
    try:
        tz = zoneinfo.ZoneInfo(zone.strip())
    except (ValueError, KeyError, zoneinfo.ZoneInfoNotFoundError):
        return None
    ref = datetime.datetime.fromtimestamp(time.time() if now is None else now, tz=tz)
    clock = " ".join(text.strip().upper().split())
    if ":" not in clock:
        clock = CLOCK_NO_MIN_RE.sub(r"\1:00\2", clock)
    try:
        if " AT " in clock:
            at = None
            for year in (ref.year, ref.year + 1):
                try:
                    at = datetime.datetime.strptime(f"{year} {clock}", "%Y %b %d AT %I:%M%p").replace(tzinfo=tz)
                    break
                except ValueError:
                    continue
            if at is None:
                return None
            if at < ref - datetime.timedelta(days=180):
                with contextlib.suppress(ValueError):
                    at = at.replace(year=at.year + 1)
            elif at > ref + datetime.timedelta(days=180):
                with contextlib.suppress(ValueError):
                    at = at.replace(year=at.year - 1)
            return at.timestamp()
        parsed = datetime.datetime.strptime(clock, "%I:%M%p")
        at = datetime.datetime(ref.year, ref.month, ref.day, parsed.hour, parsed.minute, tzinfo=tz)
        if at <= ref - datetime.timedelta(minutes=5):
            at += datetime.timedelta(days=1)
        return at.timestamp()
    except ValueError:
        return None


# ---- Claude live usage -------------------------------------------------------------------------------

def parse_claude_usage(text, now=None):
    """The limits `claude -p /usage` prints, in status-line shape plus named weekly limits (e.g. `fable`)."""
    clean = ANSI_RE.sub("", text or "")
    out = {}
    for label, used, reset, zone in CLAUDE_USAGE_RE.findall(clean):
        lower = label.strip().lower()
        if lower == "session":
            key = "five_hour"
        elif lower == "week (all models)":
            key = "seven_day"
        elif lower.startswith("week (") and lower.endswith(")"):
            key = LIMIT_NAME_RE.sub("-", lower[6:-1].strip()).strip("-")
        else:
            continue
        if key:
            out[key] = {"used_percentage": float(used), "resets_at": reset_epoch(reset, zone, now)}
    return out


def claude_live_paths(cache_root, account):
    folder = os.path.join(cache_root, "claude")
    return (
        os.path.join(folder, f"{account}.live.json"),
        os.path.join(folder, f"{account}.live.failed"),
        os.path.join(folder, f"{account}.live.lock"),
    )


def read_claude_live_cache_ts(path, now):
    """(limits dict, age_s, file_mtime) from one opened fd so mtime and payload match the same file version."""
    try:
        with open(path, encoding="utf-8") as f:
            st_mtime = os.fstat(f.fileno()).st_mtime
            data = json.load(f)
    except (OSError, ValueError):
        return None, float("inf"), None
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(limits, dict) or not limits:
        return None, float("inf"), None
    return limits, max(0.0, now - st_mtime), st_mtime


def read_claude_live_cache(path, now):
    """(limits dict, age_s) from a saved live Claude reading, or (None, inf)."""
    limits, age, _ = read_claude_live_cache_ts(path, now)
    return limits, age


def claude_live_cmd(seat_cfg, cfg, account, account_of):
    """(argv, env) to run `claude -p /usage` for this seat and account. Never called for local seats."""
    base, env = claude_login(seat_cfg, cfg, account, account_of)
    return [*base, "-p", "/usage", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence"], env


def claude_login(seat_cfg, cfg, account, account_of):
    """(launcher, env) that runs Claude on this account: the seat's own, else those of a Claude seat on the account."""
    if seat_cfg["kind"] == "claude":
        base = list(seat_cfg.get("launcher") or ["claude"])
        env = None
        if (
            seat_cfg.get("account")
            and launcher_env_var(base, "CLAUDE_CONFIG_DIR") is None
            and not launcher_unsets(base, "CLAUDE_CONFIG_DIR")
            and os.path.basename(launcher_binary(base) or "") == "claude"
        ):
            env = dict(os.environ)
            if account == "claude":
                env.pop("CLAUDE_CONFIG_DIR", None)
            else:
                env["CLAUDE_CONFIG_DIR"] = os.path.join(user_home(), f".{account}")
        return base, env
    for other in ((cfg or {}).get("seats") or {}).values():
        if other.get("kind") == "claude" and not thebees_config.is_local(other) and account_of(other) == account:
            return claude_login(other, cfg, account, account_of)
    env = dict(os.environ)
    home = user_home()
    if account == "claude":
        env.pop("CLAUDE_CONFIG_DIR", None)
        return ["claude"], env
    cfg_dir = os.path.join(home, f".{account}")
    if os.path.isdir(cfg_dir):
        env["CLAUDE_CONFIG_DIR"] = cfg_dir
        return ["claude"], env
    if shutil.which(account):
        return [account], None
    env["CLAUDE_CONFIG_DIR"] = cfg_dir
    return ["claude"], env


def safe_exe(word):
    """Display name for an executable in error notes; redacts inline secrets, flags, or control chars."""
    text = str(word)
    if "=" in text or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text) or re.search(r"\s-", text):
        return "<redacted>"
    return text


def ask_claude(argv, timeout, env=None, now=None, cancel=None):
    """Run `claude -p /usage` (zero tokens, no model turn). Returns (limits, error_reason)."""
    if cancel is not None and cancel.is_set():
        return {}, "cancelled"
    if timeout <= 0:
        return {}, "meter deadline exceeded"
    try:
        with tempfile.TemporaryDirectory() as folder:
            probe_env = no_browser_env(
                folder,
                env,
                extra={
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "DISABLE_AUTOUPDATER": "1",
                    "DISABLE_TELEMETRY": "1",
                },
            )
            returncode, stdout, overflow = run_bounded_stdout(
                argv, timeout, max_bytes=MAX_LIVE_STDOUT, cancel=cancel, cwd=folder, env=probe_env,
            )
    except subprocess.TimeoutExpired:
        return {}, f"live read timed out after {timeout:g}s"
    except OSError as exc:
        return {}, f"cannot run {safe_exe(argv[0])}: {exc.strerror or exc}"
    if cancel is not None and cancel.is_set():
        return {}, "cancelled"
    if overflow:
        return {}, f"live read output exceeded {MAX_LIVE_STDOUT // 1024} KB"
    if returncode:
        return {}, f"{safe_exe(argv[0])} exited {returncode}"
    limits = parse_claude_usage(stdout, now)
    if not limits:
        return {}, "no usage limits reported"
    return limits, ""


def refresh_claude(
    cache_root, seat_cfg, cfg, account, account_of, now,
    *, timeout=LIVE_READ_TIMEOUT, deadline=None, refresh_s=600.0, force=False, started_at=None, cancel=None,
):
    """Refresh Claude live cache under a non-blocking cross-process lock.

    Returns (limits_or_None, note, status) where status is one of: 'refreshed', 'fresh', 'busy', 'failed', 'cancelled'.
    """
    if thebees_config.is_local(seat_cfg):
        return None, "", "skipped"
    if cancel is not None and cancel.is_set():
        return None, "", "cancelled"
    live_path, failed_path, lock_path = claude_live_paths(cache_root, account)
    if not force:
        recent = read_failure(failed_path, now)
        if recent is not None:
            return None, f"live refresh failed recently: {recent}", "failed"
    with try_refresh_lock(lock_path) as (acquired, lock_err):
        if lock_err:
            return None, lock_err, "failed"
        if not acquired:
            return None, "", "busy"
        if cancel is not None and cancel.is_set():
            return None, "", "cancelled"
        check_now = time.time()
        cached, cached_age = read_claude_live_cache(live_path, check_now)
        if cached:
            if force and started_at is not None and mtime(live_path) >= started_at:
                return cached, "", "refreshed"
            if not force and cached_age <= refresh_s:
                return cached, "", "fresh"
        if force and started_at is not None and mtime(failed_path) >= started_at:
            recent = read_failure(failed_path, check_now) or "live refresh failed"
            return None, f"live refresh failed: {recent}", "failed"
        if not force:
            recent = read_failure(failed_path, check_now)
            if recent is not None:
                return None, f"live refresh failed recently: {recent}", "failed"
        limit = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        argv, env = claude_live_cmd(seat_cfg, cfg, account, account_of)
        limits, err = ask_claude(argv, limit, env=env, now=check_now, cancel=cancel)
        if cancel is not None and cancel.is_set():
            return None, "", "cancelled"
        if not limits:
            record_failure(failed_path, err)
            return None, f"live refresh failed: {err}", "failed"
        try:
            atomic_write_json(live_path, {"rate_limits": limits})
        except OSError as exc:
            return limits, f"cannot write cache {live_path}: {exc.strerror or exc}", "failed"
        clear_failure(failed_path)
        return limits, "", "refreshed"


# ---- Codex live usage --------------------------------------------------------------------------------

def codex_home_for(seat_cfg):
    launcher = seat_cfg.get("launcher") or []
    state, configured = launcher_env_effect(launcher, "CODEX_HOME")
    if state == "unset":
        raw = os.path.expanduser("~/.codex")
    elif state == "set":
        raw = os.path.expanduser(configured) if configured else os.path.expanduser("~/.codex")
    else:
        raw = thebees_config.codex_home()
    return os.path.realpath(raw)


def codex_live_cmd(seat_cfg, cfg):
    if seat_cfg["kind"] == "codex":
        base = list(seat_cfg.get("launcher") or ["codex"])
        return [*base, "app-server"]
    for other in ((cfg or {}).get("seats") or {}).values():
        if other.get("kind") == "codex" and not thebees_config.is_local(other):
            base = list(other.get("launcher") or ["codex"])
            return [*base, "app-server"]
    return ["codex", "app-server"]


def codex_live_paths(cache_root, codex_home, argv):
    folder = os.path.join(cache_root, "codex")
    key = hashlib.sha1("\0".join([codex_home, *argv]).encode()).hexdigest()[:16]
    return (
        os.path.join(folder, f"{key}.live.json"),
        os.path.join(folder, f"{key}.live.failed"),
        os.path.join(folder, f"{key}.live.lock"),
    )


def snake_window(period):
    if not isinstance(period, dict):
        return None
    return {
        "used_percent": period.get("usedPercent"),
        "window_minutes": period.get("windowDurationMins"),
        "resets_at": period.get("resetsAt"),
    }


def parse_codex_result(result):
    """Convert `account/rateLimits/read` camelCase result into rollout rate_limits shape, or None."""
    if not isinstance(result, dict):
        return None
    live = result.get("rateLimits")
    if not isinstance(live, dict):
        return None
    out = {
        "primary": snake_window(live.get("primary")),
        "secondary": snake_window(live.get("secondary")),
        "plan_type": live.get("planType"),
        "rate_limit_reached_type": live.get("rateLimitReachedType"),
    }
    ordinary = result.get("ordinaryUsageAllowed")
    if ordinary is None:
        ordinary = live.get("ordinaryUsageAllowed")
    if ordinary is not None:
        out["ordinary_usage_allowed"] = bool(ordinary)
    return out


def read_codex_live_cache(path):
    """(epoch_ts, limits) from a saved live Codex reading, or None."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        stamp, limits = data.get("timestamp"), data.get("rate_limits")
    elif isinstance(data, list) and len(data) == 2:
        stamp, limits = data
    else:
        return None
    if not isinstance(limits, dict):
        return None
    ts = parse_iso_epoch(stamp) or mtime(path)
    return ts, limits


def ask_codex(argv, timeout, env=None, cancel=None):
    """Ask `codex app-server` for account rateLimits over stdio (no model turn). Returns (limits_or_None, error)."""
    if cancel is not None and cancel.is_set():
        return None, "cancelled"
    if timeout <= 0:
        return None, "meter deadline exceeded"
    requests = (
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "thebees", "version": "1"}}},
        {"method": "initialized"},
        {"id": 2, "method": "account/rateLimits/read"},
    )
    payload = "".join(json.dumps(req) + "\n" for req in requests).encode("utf-8")
    timed_out = threading.Event()
    overflow = False
    reply = None
    try:
        with tempfile.TemporaryDirectory() as folder:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=folder, env=env, start_new_session=True,
            )
            if not register_live(proc, cancel):
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                with contextlib.suppress(OSError):
                    proc.stdout.close()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=2)
                return None, "cancelled"

            def on_timeout():
                timed_out.set()
                kill_group(proc)

            timer = threading.Timer(timeout, on_timeout)
            timer.start()
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
                remaining = MAX_LIVE_STDOUT
                for _ in range(CODEX_MAX_LINES):
                    raw = proc.stdout.readline(remaining + 1)
                    if not raw:
                        break
                    if len(raw) > remaining:
                        overflow = True
                        kill_group(proc)
                        break
                    remaining -= len(raw)
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("id") == 2:
                        reply = obj
                        break
            except OSError:
                pass
            finally:
                timer.cancel()
                kill_group(proc)
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                with contextlib.suppress(OSError):
                    proc.stdout.close()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=2)
                with REGISTRY_LOCK:
                    LIVE_PROCS.discard(proc)
    except OSError as exc:
        return None, f"cannot run {safe_exe(argv[0])}: {exc.strerror or exc}"
    if cancel is not None and cancel.is_set():
        return None, "cancelled"
    if timed_out.is_set():
        return None, f"live read timed out after {timeout:g}s"
    if overflow:
        return None, f"live read output exceeded {MAX_LIVE_STDOUT // 1024} KB"
    if reply is None:
        return None, f"{safe_exe(argv[0])} gave no rateLimits reply"
    parsed = parse_codex_result(reply.get("result"))
    if parsed is None:
        return None, "no rateLimits in codex app-server reply"
    return parsed, ""


def refresh_codex(
    cache_root, seat_cfg, cfg, now, validator,
    *, timeout=LIVE_READ_TIMEOUT, deadline=None, refresh_s=600.0, force=False, started_at=None, cancel=None,
):
    """Refresh Codex live cache under a non-blocking cross-process lock.

    Returns ((ts, limits)_or_None, note, status) where status is 'refreshed', 'fresh', 'busy', 'failed', or 'cancelled'.
    """
    if thebees_config.is_local(seat_cfg):
        return None, "", "skipped"
    if cancel is not None and cancel.is_set():
        return None, "", "cancelled"
    home = codex_home_for(seat_cfg)
    argv = codex_live_cmd(seat_cfg, cfg)
    live_path, failed_path, lock_path = codex_live_paths(cache_root, home, argv)
    if not force:
        recent = read_failure(failed_path, now)
        if recent is not None:
            return None, f"live refresh failed recently: {recent}", "failed"
    with try_refresh_lock(lock_path) as (acquired, lock_err):
        if lock_err:
            return None, lock_err, "failed"
        if not acquired:
            return None, "", "busy"
        if cancel is not None and cancel.is_set():
            return None, "", "cancelled"
        check_now = time.time()
        cached = read_codex_live_cache(live_path)
        if cached is not None:
            cached_ts, _ = cached
            if force and started_at is not None and mtime(live_path) >= started_at:
                return cached, "", "refreshed"
            if not force and max(0.0, check_now - cached_ts) <= refresh_s:
                return cached, "", "fresh"
        if force and started_at is not None and mtime(failed_path) >= started_at:
            recent = read_failure(failed_path, check_now) or "live refresh failed"
            return None, f"live refresh failed: {recent}", "failed"
        if not force:
            recent = read_failure(failed_path, check_now)
            if recent is not None:
                return None, f"live refresh failed recently: {recent}", "failed"
        limit = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        limits, err = ask_codex(argv, limit, cancel=cancel)
        if cancel is not None and cancel.is_set():
            return None, "", "cancelled"
        if limits is None:
            record_failure(failed_path, err)
            return None, f"live refresh failed: {err}", "failed"
        try:
            validator(limits, check_now)
        except Exception as exc:  # noqa: BLE001
            err = f"unreadable live reading: {exc}"
            record_failure(failed_path, err)
            return None, f"live refresh failed: {err}", "failed"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(check_now))
        try:
            atomic_write_json(live_path, {"timestamp": stamp, "rate_limits": limits})
        except OSError as exc:
            return (check_now, limits), f"cannot write cache {live_path}: {exc.strerror or exc}", "failed"
        clear_failure(failed_path)
        return (check_now, limits), "", "refreshed"


# ---- agy ACP `/usage` (zero-model-call session context, cumulative tokens, and quota) ----------------

_AGY_CONTEXT_RE = re.compile(r"^\s*-\s*Context:\s*([0-9,]+)\s*/\s*([0-9,]+)\s*tokens\b", re.MULTILINE)
_AGY_TOTAL_RE = re.compile(
    r"^\s*-\s*Total tokens:\s*([0-9,]+)(?:\s*\(([^)]*)\))?",
    re.MULTILINE,
)
_AGY_TOKEN_PART_RE = re.compile(r"(input|cached read|output):\s*([0-9,]+)|incl\.\s*([0-9,]+)\s+thinking")
AGY_ACP_MAX_LINES = 500


def parse_agy_acp_usage_text(text):
    """Parse `agy acp` `/usage` markdown response into session context & cumulative token counts."""
    if not isinstance(text, str) or not text.strip():
        return {}
    out = {}
    if m := _AGY_CONTEXT_RE.search(text):
        out["context_tokens"] = int(m.group(1).replace(",", ""))
        out["context_size"] = int(m.group(2).replace(",", ""))
    if m := _AGY_TOTAL_RE.search(text):
        out["total_tokens"] = int(m.group(1).replace(",", ""))
        detail = m.group(2) or ""
        for pm in _AGY_TOKEN_PART_RE.finditer(detail):
            if pm.group(1) == "input":
                out["input_tokens"] = int(pm.group(2).replace(",", ""))
            elif pm.group(1) == "cached read":
                out["cached_tokens"] = int(pm.group(2).replace(",", ""))
            elif pm.group(1) == "output":
                out["output_tokens"] = int(pm.group(2).replace(",", ""))
            elif pm.group(3):
                out["thinking_tokens"] = int(pm.group(3).replace(",", ""))
    return out


AGY_CLEAN_TIMEOUT = 10.0
AGY_ARCHIVE_TIMEOUT = 5.0


def _agy_keep_conversations(env=None):
    if env is not None and "THEBEES_KEEP_AGY_CONVERSATIONS" in env:
        raw = env.get("THEBEES_KEEP_AGY_CONVERSATIONS") or ""
    else:
        raw = os.environ.get("THEBEES_KEEP_AGY_CONVERSATIONS", "")
    return str(raw).strip().lower() in ("1", "true", "yes")


_AGY_SESSION_ID_RE = re.compile(r"\A[A-Za-z0-9._-]{1,256}\Z")


def _valid_agy_session_id(session_id):
    if not isinstance(session_id, str):
        return ""
    sid = session_id.strip()
    if not sid or sid.startswith("-") or not _AGY_SESSION_ID_RE.fullmatch(sid):
        return ""
    return sid


def _parse_loopback_address(raw):
    """Parse `host:port` (or `http://host:port`) and permit only loopback hosts."""
    if not isinstance(raw, str):
        return None
    addr = raw.strip()
    if not addr or any(ch.isspace() or ch == "\x00" for ch in addr):
        return None
    try:
        parsed = urllib.parse.urlsplit(addr if "://" in addr else f"http://{addr}")
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    host = parsed.hostname
    if not host or not port or not thebees_config._is_loopback_host(host):
        return None
    return host, port


def archive_agy_conversation(session_id, *, timeout=AGY_ARCHIVE_TIMEOUT, env=None):
    """Best-effort archive an `agy` conversation via Antigravity's local `ConversationService`.

    Hides the conversation from Antigravity's UI/history lists while keeping its transcript on disk for
    local session search (matching Claude and Codex workers). Requires `ANTIGRAVITY_LS_ADDRESS`
    (loopback-only) and `ANTIGRAVITY_CSRF_TOKEN` in `env` (or `os.environ`). Honors
    `THEBEES_KEEP_AGY_CONVERSATIONS=1`. Fail-soft; never raises."""
    if _agy_keep_conversations(env):
        return False
    sid = _valid_agy_session_id(session_id)
    if not sid:
        return False
    source = env if env is not None else os.environ
    endpoint = _parse_loopback_address(source.get("ANTIGRAVITY_LS_ADDRESS"))
    raw_csrf = source.get("ANTIGRAVITY_CSRF_TOKEN")
    csrf = raw_csrf.strip() if isinstance(raw_csrf, str) else ""
    if endpoint is None or not csrf or any(ch in csrf for ch in ("\r", "\n", "\x00")):
        return False
    host, port = endpoint
    payload = json.dumps({"conversationId": sid, "annotations": {"archived": True, "tags": ["thebees"]}}).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=max(0.5, float(timeout)))
    try:
        conn.request(
            "POST",
            "/product.v1.ConversationService/UpdateConversation",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
        )
        resp = conn.getresponse()
        resp.read(4096)
        return resp.status == 200
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        with contextlib.suppress(OSError):
            conn.close()


def clean_agy_conversation(command, session_id, *, timeout=AGY_CLEAN_TIMEOUT, cancel=None, env=None):
    """Best-effort delete a throwaway `agy` conversation so swarm/probe runs do not clutter history.

    Honors `THEBEES_KEEP_AGY_CONVERSATIONS=1` as a debug opt-out. Fail-soft on older `agy` binaries
    or timeouts; never raises."""
    if _agy_keep_conversations(env):
        return False
    if not command:
        return False
    sid = _valid_agy_session_id(session_id)
    if not sid:
        return False
    cmd = list(command)
    if "--" in cmd:
        return False
    argv = [*cmd, "conversations", "clean", "--yes", sid]
    clean_env = dict(os.environ if env is None else env)
    clean_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    try:
        rc, _out, overflow = run_bounded_stdout(
            argv, max(0.5, float(timeout)), cancel=cancel, env=clean_env,
        )
        return rc == 0 and not overflow
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def ask_agy_acp_usage(command, *, session_id=None, cwd=None, timeout=LIVE_READ_TIMEOUT, cancel=None, env=None):
    """Query `agy acp --stdio` with `/usage` (no model call). Returns `(info_dict, error_reason)`."""
    if cancel is not None and cancel.is_set():
        return None, "cancelled"
    if timeout <= 0:
        return None, "meter deadline exceeded"
    argv = [*command, "acp", "--stdio"]
    timed_out = threading.Event()
    overflow = False
    usage_update = None
    chunks = []
    prompt_reply = None
    rpc_error = None
    resolved_sid = session_id or ""
    try:
        with tempfile.TemporaryDirectory() as folder:
            work_cwd = cwd or folder
            probe_env = agy_probe_env(folder, env)
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=work_cwd, env=probe_env, start_new_session=True,
            )
            if not register_live(proc, cancel):
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                with contextlib.suppress(OSError):
                    proc.stdout.close()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=2)
                return None, "cancelled"

            def on_timeout():
                timed_out.set()
                kill_group(proc)

            def send_rpc(msg):
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                proc.stdin.flush()

            timer = threading.Timer(timeout, on_timeout)
            timer.start()
            try:
                send_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
                remaining = MAX_LIVE_STDOUT
                for _ in range(AGY_ACP_MAX_LINES):
                    raw = proc.stdout.readline(remaining + 1)
                    if not raw:
                        break
                    if len(raw) > remaining:
                        overflow = True
                        kill_group(proc)
                        break
                    remaining -= len(raw)
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rid = obj.get("id")
                    if rid == 1:
                        if "error" in obj:
                            rpc_error = str((obj["error"] or {}).get("message") or obj["error"])
                            break
                        if session_id:
                            send_rpc({
                                "jsonrpc": "2.0", "id": 2, "method": "session/resume",
                                "params": {"sessionId": session_id, "cwd": work_cwd, "mcpServers": []},
                            })
                        else:
                            send_rpc({
                                "jsonrpc": "2.0", "id": 2, "method": "session/new",
                                "params": {"cwd": work_cwd, "mcpServers": []},
                            })
                    elif rid == 2:
                        if "error" in obj:
                            rpc_error = str((obj["error"] or {}).get("message") or obj["error"])
                            break
                        res = obj.get("result") or {}
                        resolved_sid = res.get("sessionId") or resolved_sid
                        if not resolved_sid:
                            rpc_error = "agy acp returned no sessionId"
                            break
                        send_rpc({
                            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                            "params": {"sessionId": resolved_sid, "prompt": [{"type": "text", "text": "/usage"}]},
                        })
                    elif obj.get("method") == "session/update":
                        upd = (obj.get("params") or {}).get("update") or {}
                        kind = upd.get("sessionUpdate")
                        if kind == "usage_update":
                            usage_update = upd
                        elif kind == "agent_message_chunk":
                            content = upd.get("content") or {}
                            if content.get("type") == "text" and isinstance(content.get("text"), str):
                                chunks.append(content["text"])
                    elif rid == 3:
                        if "error" in obj:
                            rpc_error = str((obj["error"] or {}).get("message") or obj["error"])
                        else:
                            prompt_reply = obj
                        break
            except OSError:
                pass
            finally:
                timer.cancel()
                kill_group(proc)
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                with contextlib.suppress(OSError):
                    proc.stdout.close()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=2)
                with REGISTRY_LOCK:
                    LIVE_PROCS.discard(proc)
                if not session_id and resolved_sid:
                    clean_agy_conversation(command, resolved_sid, env=probe_env)
    except OSError as exc:
        return None, f"cannot run {safe_exe(argv[0])}: {exc.strerror or exc}"
    if cancel is not None and cancel.is_set():
        return None, "cancelled"
    if timed_out.is_set():
        return None, f"live read timed out after {timeout:g}s"
    if overflow:
        return None, f"live read output exceeded {MAX_LIVE_STDOUT // 1024} KB"
    if rpc_error:
        return None, f"agy acp error: {rpc_error}"
    if prompt_reply is None:
        return None, f"{safe_exe(argv[0])} acp gave no /usage reply"
    text = "".join(chunks)
    info = parse_agy_acp_usage_text(text)
    if isinstance(usage_update, dict):
        used = usage_update.get("used")
        size = usage_update.get("size")
        if isinstance(used, int) and not isinstance(used, bool) and used >= 0:
            info.setdefault("context_tokens", used)
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            info.setdefault("context_size", size)
    info["session_id"] = resolved_sid
    info["text"] = text
    return info, ""
