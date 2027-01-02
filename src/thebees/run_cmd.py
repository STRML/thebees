"""`thebees run`: one-shot, headroom-routed invocation across any configured seat (no Redis required).

Reuses thebees's seat picker (`headroom.pick`), lens resolver (`lenses.resolve_lens`), seat
command builders (`worker.SEATS`), output parser (`worker.parse_output`), quota-block recorder
(`blocks.classify` / `blocks.record`), and fail-closed PR review-gate marker (`review_gate`).
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import json
import math
import os
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence

from thebees import blocks, headroom, isolate, lenses, local, review_gate, spawn, staging, store, usage_live, worker
from thebees import config as thebees_config

READONLY_KINDS = ("claude", "codex", "agy")
DEFAULT_MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_TIMEOUT_S = 86_400.0
_MAX_STDERR_BYTES = 4 * 1024 * 1024
_POLL_INTERVAL_S = 0.25
_STRIPPED_CHILD_ENV = (
    "THEBEES_REDIS_URL",
    "SWARM_REDIS_URL",
    "THEBEES_ROOM",
    "SWARM_ROOM",
    "THEBEES_URL",
    "THEBEES_BASE",
)
_STRIPPED_CHILD_ENV_PREFIXES = ("THEBEES_CLIMB_", "CLIMB_STUDIO_")
_ZERO_TOOLS_DISALLOWED = "Bash,Read,Edit,Write,WebFetch,WebSearch,NotebookEdit,Task,Agent"
_ZERO_TOOLS_STRIP_BOOL = frozenset({
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--chrome",
    "--ide",
    "--worktree",
    "--enable-auto-mode",
})
_ZERO_TOOLS_STRIP_VALS = frozenset({
    "--tools",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--setting-sources",
    "--settings",
    "--plugin-dir",
    "--agent",
    "--agents",
    "--mcp-config",
    "--add-dir",
    "--permission-mode",
    "--system-prompt",
    "--system-prompt-file",
    "--append-system-prompt",
    "--append-system-prompt-file",
    "--resume",
    "-r",
})
_ZERO_TOOLS_STRIP_EQ = tuple(f"{name}=" for name in (_ZERO_TOOLS_STRIP_BOOL | _ZERO_TOOLS_STRIP_VALS))
POLL_KEEP = "keep"


@dataclass
class OneShotResult:
    """Result from `invoke_oneshot`; `seat_name` is the config seat key and `harness` is its kind."""

    exit_code: int
    stdout: str
    stderr: str
    parsed: dict
    seat_name: str
    harness: str
    model: str
    duration_s: float
    timed_out: bool
    stopped_by_poll: bool
    block_kind: str | None


def _read_prompt(args) -> str:
    if args.prompt_file:
        if args.prompt_file == "-":
            return sys.stdin.read().strip()
        with open(args.prompt_file, encoding="utf-8") as handle:
            return handle.read().strip()
    if args.prompt is not None:
        if args.prompt == "-":
            return sys.stdin.read().strip()
        return args.prompt.strip()
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    return ""


def _read_system_prompt(args, lens_obj) -> str:
    parts = []
    if lens_obj is not None:
        parts.append(lens_obj.body.strip())
    if args.system_prompt_file:
        with open(args.system_prompt_file, encoding="utf-8") as handle:
            text = handle.read().strip()
            if text:
                parts.append(text)
    if args.system_prompt:
        text = args.system_prompt.strip()
        if text:
            parts.append(text)
    return "\n\n".join(parts)


class _OneShotStub:
    """Minimal duck-typed worker object for `worker.SEATS[kind]`."""

    def __init__(
        self,
        *,
        cfg,
        seat_name,
        seat,
        model,
        effort,
        workspace,
        role,
        system_text,
        state_dir,
        no_snapshot=False,
        no_build_cache=False,
        cargo_target_dir=None,
        base=None,
    ):
        self.cfg = cfg
        self.harness = seat_name
        self.seat = seat
        self.model = model or ""
        self.effort = effort or ""
        self.workspace = workspace
        self.role = role
        self.room = "oneshot"
        self.agent = "run"
        self.key = "oneshot"
        self.r = None
        self.state_dir = state_dir
        self.claude_flags = cfg.get("claude_flags") or []
        self.compact_tokens = 0
        self.idle_compact_seconds = 0
        self._system_text = system_text
        self.no_snapshot = no_snapshot
        self.no_build_cache = no_build_cache
        self.cargo_target_dir = cargo_target_dir
        self.base = base

    def system_prompt(self) -> str:
        return self._system_text

    def path(self, name: str) -> str:
        return os.path.join(self.state_dir, name)


def _strip_zero_tools_claude_flags(flags: Sequence[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(flags):
        arg = flags[i]
        if arg in _ZERO_TOOLS_STRIP_BOOL or arg.startswith(_ZERO_TOOLS_STRIP_EQ):
            i += 1
            continue
        if arg in _ZERO_TOOLS_STRIP_VALS:
            j = i + 1
            while j < len(flags) and not flags[j].startswith("-"):
                j += 1
            i = j
            continue
        out.append(arg)
        i += 1
    return out


def _check_zero_tools_launcher(launch: Sequence[str], seat_name: str) -> None:
    """Reject flags inside `seat['launcher']` beyond bare `env -i/-u KEY=VAL` wrappers."""
    i = 0
    if i < len(launch) and os.path.basename(launch[i]) == "env":
        i += 1
        while i < len(launch):
            tok = launch[i]
            if tok == "-u" and i + 1 < len(launch):
                i += 2
                continue
            if tok == "-i" or ("=" in tok and not tok.startswith("-")):
                i += 1
                continue
            if tok.startswith("-"):
                raise ValueError(f"zero_tools=True forbids env flag on seat {seat_name!r}: {tok!r}")
            break
    if i >= len(launch):
        raise ValueError(f"zero_tools=True launcher has no command on seat {seat_name!r}")
    if launch[i].startswith("-"):
        raise ValueError(f"zero_tools=True forbids launcher flag command on seat {seat_name!r}: {launch[i]!r}")
    for tok in launch[i + 1:]:
        if tok.startswith("-"):
            raise ValueError(f"zero_tools=True forbids launcher flags on seat {seat_name!r}: {tok!r}")


def _build_command(
    stub: _OneShotStub,
    prompt: str,
    readonly: bool,
    *,
    zero_tools: bool = False,
):
    kind = stub.seat["kind"]
    if zero_tools:
        stub.no_snapshot = True
        if kind != "claude":
            raise ValueError(f"zero_tools=True requires a claude seat, got {stub.harness!r} (kind={kind!r})")
    if readonly and kind not in READONLY_KINDS:
        raise ValueError(f"seat {stub.harness!r} (kind={kind!r}) has no enforceable read-only mode")

    if kind == "codex":
        head, env, writable_dirs = worker._codex_launch_with_cache(stub, "")
        model = ["-m", stub.model] if stub.model else []
        effort = ["-c", f"model_reasoning_effort={stub.effort}"] if stub.effort else []
        sandbox = ["-s", "read-only"] if readonly else ["-s", "workspace-write"]
        add_dirs = [] if readonly else [arg for d in writable_dirs for arg in ("--add-dir", d)]
        argv = [*head, "exec", "--json", *sandbox, "--skip-git-repo-check", *add_dirs, *model, *effort, "-"]
        sys_prefix = (stub.system_prompt() + "\n\n") if stub.system_prompt() else ""
        return argv, sys_prefix + prompt, env

    if kind == "claude":
        from_env = (not zero_tools) and ("THEBEES_CLAUDE_FLAGS" in os.environ)
        flags = list(shlex.split(os.environ["THEBEES_CLAUDE_FLAGS"]) if from_env else stub.claude_flags)
        isolate.refuse_terminator(flags, "THEBEES_CLAUDE_FLAGS" if from_env else "claude_flags")
        flags = thebees_config.migrate_legacy_claude_flags(flags)
        launch = worker.launcher(stub, "claude")
        if zero_tools:
            _check_zero_tools_launcher(launch, stub.harness)
            flags = _strip_zero_tools_claude_flags(flags)
            flags.extend([
                "--tools", "",
                "--setting-sources", "",
                "--strict-mcp-config",
                "--disallowedTools", _ZERO_TOOLS_DISALLOWED,
            ])
        elif readonly:
            flags = worker._lockdown_claude_flags(flags)
        sys_prompt = stub.system_prompt()
        sys_args = ["--append-system-prompt", sys_prompt] if sys_prompt else []
        model = ["--model", stub.model] if stub.model else []
        effort = ["--effort", stub.effort] if stub.effort else []
        env = worker.base_env(stub, "")
        argv = [*launch, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence", *flags, *sys_args, *model, *effort]
        return argv, prompt, env

    if kind == "agy":
        seat = dict(stub.seat)
        if readonly:
            seat["writes"] = False
        stub.seat = seat
        return worker.agy_seat(stub, prompt, "")

    if kind == "omp":
        argv, stdin, env = worker.omp_seat(stub, prompt, "")
        if not stub.system_prompt() and argv and argv[-1].startswith("\n\n"):
            argv = [*argv[:-1], argv[-1][2:]]
        return argv, stdin, env

    if kind == "cmd":
        return worker.cmd_seat(stub, prompt, "")

    raise ValueError(f"unsupported seat kind {kind!r}")


def _child_env(
    env: dict,
    *,
    env_drop: Sequence[str] = (),
    env_extra: dict[str, str] | None = None,
    strip_ssh_auth: bool = False,
) -> dict:
    # Keep THEBEES_AGENT/SWARM_AGENT set so one-shot children cannot invoke coordinator-only verbs
    # (spawn, stop, done, panel, gc, run) or stamp merge-gate markers; strip room/URL/base/climb bindings.
    out = dict(env)
    for key in list(out):
        if key.startswith(_STRIPPED_CHILD_ENV_PREFIXES):
            out.pop(key, None)
    if strip_ssh_auth:
        out.pop("SSH_AUTH_SOCK", None)
    for key in env_drop:
        out.pop(key, None)
    if env_extra:
        out.update(env_extra)
    for key in _STRIPPED_CHILD_ENV:
        out.pop(key, None)
    out["THEBEES_AGENT"] = "run"
    out["SWARM_AGENT"] = "run"
    return out


def _cfg_for_kinds(cfg: dict, allowed_kinds: Sequence[str]) -> dict:
    """Return a shallow copy of `cfg` restricted to seats whose kind is in `allowed_kinds`."""
    seats = cfg.get("seats") or {}
    allowed = {
        name: spec for name, spec in seats.items()
        if isinstance(spec, dict) and spec.get("kind") in allowed_kinds
    }
    if len(allowed) == len(seats):
        return cfg
    out = dict(cfg)
    out["seats"] = allowed
    if isinstance(cfg.get("models"), list):
        out["models"] = [
            {**entry, "seats": [s for s in entry.get("seats", ()) if s in allowed]}
            if isinstance(entry, dict) else entry
            for entry in cfg["models"]
        ]
    return out


def _resolve_seat(
    cfg,
    *,
    role: str,
    harness: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    cloud_only: bool = False,
    needs_tools: bool = False,
    lens_label: str | None = None,
    room: str | None = None,
    room_given: bool = False,
    track: str | None = None,
    url: str | None = None,
    readonly: bool = False,
    zero_tools: bool = False,
):
    if harness:
        thebees_config.seat(cfg, harness)
        entry = {} if model else thebees_config.named_seat_model(cfg, role, harness)
        resolved_model = model or entry.get("model") or ""
        resolved_effort = effort or entry.get("effort") or ""
        if resolved_model:
            resolved_model = thebees_config.resolve_model(cfg, harness, resolved_model)
        return {"harness": harness, "model": resolved_model, "effort": resolved_effort}

    pick_cfg = cfg
    if zero_tools:
        pick_cfg = _cfg_for_kinds(cfg, ("claude",))
    elif readonly:
        pick_cfg = _cfg_for_kinds(cfg, READONLY_KINDS)

    r = None
    picked_room = None
    if not cloud_only:
        explicit_room = bool(room_given or track)
        if explicit_room:
            picked_room = room or store.env_room()
            r = store.connect(url or store.default_url())
            picked_room = store.moved_to(r, picked_room)
        else:
            ns = type("_Args", (), {"url": url or store.default_url()})()
            r = headroom.connect_if_local(ns, pick_cfg)
    chosen = headroom.pick(
        pick_cfg, role, r,
        room=picked_room,
        track=track,
        needs_tools=needs_tools,
        lens=lens_label,
    )
    if model:
        chosen["model"] = model
    if effort:
        chosen["effort"] = effort
    if chosen.get("model"):
        chosen["model"] = thebees_config.resolve_model(cfg, chosen["harness"], chosen["model"])
    return chosen


def _pick_seat(cfg, args, role: str, *, needs_tools: bool, lens_label: str | None, readonly: bool = False):
    return _resolve_seat(
        cfg,
        role=role,
        harness=args.harness,
        model=args.model,
        effort=args.effort,
        cloud_only=args.cloud_only,
        needs_tools=needs_tools,
        lens_label=lens_label,
        room=getattr(args, "room", None),
        room_given=bool(getattr(args, "room_given", False)),
        track=getattr(args, "track", None),
        url=getattr(args, "url", None),
        readonly=readonly,
    )


def _git_snapshot(workspace: str) -> tuple[str, str] | None:
    """Return `(HEAD_sha, full_porcelain_status)` or None on any git failure (fail-closed)."""
    try:
        head_res = subprocess.run(
            ["git", "-C", workspace, "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        status_res = subprocess.run(
            ["git", "-C", workspace, "status", "--porcelain", "--untracked-files=all"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if head_res.returncode != 0 or status_res.returncode != 0:
        return None
    head = head_res.stdout.strip()
    if not review_gate.FULL_SHA_RE.fullmatch(head):
        return None
    return head, status_res.stdout


def _close_pipes(proc) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _drain_after_kill(proc, drain_timeout: float = 1.0) -> tuple[str, str]:
    try:
        stdout, stderr = proc.communicate(timeout=drain_timeout)
        return stdout or "", stderr or ""
    except subprocess.TimeoutExpired as exc:
        _close_pipes(proc)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=1.0)
        out = exc.output.decode("utf-8", "replace") if isinstance(exc.output, bytes) else (exc.output or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return out, err


def _run_process(argv, stdin_text, env, cwd, timeout_s: float):
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_s)
        return proc.returncode, stdout, stderr, False
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = _drain_after_kill(proc)
        return 124, stdout, stderr + f"\nthebees run: timed out after {timeout_s:g}s\n", True
    except KeyboardInterrupt:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGINT)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = _drain_after_kill(proc)
        return 130, stdout, stderr or "interrupted\n", False


def _open_stream_log(stream_log_path: str) -> int:
    parent, name = os.path.split(os.path.abspath(stream_log_path))
    dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _feed_stdin(pipe, payload: bytes) -> None:
    try:
        pipe.write(payload)
        pipe.flush()
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _read_stream_log(stream_log_path: str, max_log_bytes: int) -> str:
    try:
        data = staging.read_path_nofollow(stream_log_path, max_bytes=max_log_bytes)
    except (OSError, ValueError):
        return ""
    return data.decode("utf-8", "replace")


def _drain_stream_fds(streams: dict[int, object], on_chunk, deadline: float) -> None:
    while streams:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select(list(streams), [], [], min(remaining, 0.05))
        except (OSError, ValueError):
            break
        if not ready:
            continue
        for fd in ready:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                chunk = b""
            if not chunk:
                stream = streams.pop(fd)
                with contextlib.suppress(OSError):
                    stream.close()
                continue
            on_chunk(fd, chunk)
    for stream in list(streams.values()):
        with contextlib.suppress(OSError):
            stream.close()
    streams.clear()


def _kill_and_drain(
    proc,
    streams: dict[int, object],
    on_chunk,
    *,
    term_first: bool = False,
    first_sig: int | None = None,
    wait_s: float = 0.3,
) -> None:
    if first_sig is not None:
        worker.signal_group(proc, first_sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=wait_s)
    elif term_first:
        worker.signal_group(proc, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=wait_s)
    worker.signal_group(proc, signal.SIGKILL)
    _drain_stream_fds(streams, on_chunk, time.monotonic() + 1.0)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=1.0)


def _run_process_streaming(
    argv,
    stdin_text: str | None,
    env: dict,
    cwd: str,
    *,
    timeout_s: float,
    hard_timeout_s: float | None = None,
    stream_log_path: str | None = None,
    max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    on_poll: Callable[[str, int, float], bool | str] | None = None,
    extend_timeout_fn: Callable[[], bool] | None = None,
) -> tuple[int, str, str, bool, bool]:
    log_fd = _open_stream_log(stream_log_path) if stream_log_path is not None else None
    proc = None
    streams: dict[int, object] = {}
    stdin_thread = None
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_written = 0
    stdout_truncated = False
    timed_out = False
    stopped_by_poll = False
    code = 0

    def handle_chunk(fd: int, chunk: bytes) -> None:
        nonlocal stdout_written, stdout_truncated
        if fd == out_fd:
            remaining = max_log_bytes - stdout_written
            if remaining > 0:
                kept = chunk[:remaining]
                if log_fd is not None:
                    staging.write_all(log_fd, kept)
                else:
                    stdout_buf.extend(kept)
                stdout_written += len(kept)
            if len(chunk) > remaining and not stdout_truncated:
                stdout_truncated = True
                note = f"\nthebees run: stdout truncated at {max_log_bytes} bytes\n".encode("utf-8")
                if len(stderr_buf) < _MAX_STDERR_BYTES:
                    stderr_buf.extend(note[: _MAX_STDERR_BYTES - len(stderr_buf)])
        elif len(stderr_buf) < _MAX_STDERR_BYTES:
            stderr_buf.extend(chunk[: _MAX_STDERR_BYTES - len(stderr_buf)])

    try:
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=cwd,
                bufsize=0,
                start_new_session=True,
            )
        except OSError as exc:
            return 127, "", f"cannot start {argv[0]}: {exc}\n", False, False
        if stdin_text is not None and proc.stdin is not None:
            stdin_thread = threading.Thread(
                target=_feed_stdin,
                args=(proc.stdin, stdin_text.encode("utf-8")),
                daemon=True,
            )
            stdin_thread.start()

        out_fd = proc.stdout.fileno()
        err_fd = proc.stderr.fileno()
        os.set_blocking(out_fd, False)
        os.set_blocking(err_fd, False)
        streams = {out_fd: proc.stdout, err_fd: proc.stderr}

        poll_step = min(_POLL_INTERVAL_S, timeout_s)
        started = time.monotonic()
        last_tick = started
        active_elapsed = 0.0
        next_poll_at = started + poll_step
        extending = bool(extend_timeout_fn()) if extend_timeout_fn is not None else False
        exit_drain_deadline: float | None = None

        while True:
            wait_s = min(poll_step, max(0.01, next_poll_at - time.monotonic()))
            if not extending:
                wait_s = min(wait_s, max(0.01, timeout_s - active_elapsed))
            if hard_timeout_s is not None:
                wait_s = min(wait_s, max(0.01, hard_timeout_s - (time.monotonic() - started)))

            if streams:
                try:
                    ready, _, _ = select.select(list(streams), [], [], wait_s)
                except (OSError, ValueError):
                    ready = []
                for fd in ready:
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        stream = streams.pop(fd)
                        with contextlib.suppress(OSError):
                            stream.close()
                        continue
                    handle_chunk(fd, chunk)
            else:
                time.sleep(wait_s)

            now = time.monotonic()
            dt = max(0.0, now - last_tick)
            last_tick = now
            total_elapsed = now - started
            if not extending:
                active_elapsed += dt

            if hard_timeout_s is not None and total_elapsed >= hard_timeout_s:
                _kill_and_drain(proc, streams, handle_chunk)
                stderr_buf.extend(f"\nthebees run: hard timed out after {hard_timeout_s:g}s\n".encode("utf-8"))
                code = 124
                timed_out = True
                break

            if on_poll is not None and (now >= next_poll_at or (active_elapsed >= timeout_s and not extending)):
                next_poll_at = now + poll_step
                poll_res = on_poll(stream_log_path or "", stdout_written, total_elapsed)
                # Pause active_elapsed while on_poll runs (e.g. referee latency).
                last_tick = time.monotonic()
                if poll_res is True:
                    _kill_and_drain(proc, streams, handle_chunk, term_first=True)
                    code = proc.returncode if proc.returncode is not None else 137
                    stopped_by_poll = True
                    break
                if poll_res == POLL_KEEP:
                    active_elapsed = 0.0
                if extend_timeout_fn is not None:
                    extending = bool(extend_timeout_fn())
            elif now >= next_poll_at:
                next_poll_at = now + poll_step
                if extend_timeout_fn is not None:
                    extending = bool(extend_timeout_fn())

            if active_elapsed >= timeout_s:
                if extend_timeout_fn is not None and extend_timeout_fn():
                    extending = True
                else:
                    _kill_and_drain(proc, streams, handle_chunk)
                    stderr_buf.extend(f"\nthebees run: timed out after {timeout_s:g}s\n".encode("utf-8"))
                    code = 124
                    timed_out = True
                    break

            if proc.poll() is not None:
                if not streams:
                    code = proc.returncode
                    break
                if exit_drain_deadline is None:
                    exit_drain_deadline = now + 0.5
                elif now >= exit_drain_deadline:
                    _drain_stream_fds(streams, handle_chunk, now)
                    code = proc.returncode
                    break
    except KeyboardInterrupt:
        if proc is not None:
            _kill_and_drain(proc, streams, lambda _fd, _chunk: None, first_sig=signal.SIGINT, wait_s=2.0)
        return 130, "", "interrupted\n", False, False
    finally:
        if proc is not None:
            # Reap the full process group on both normal exit (background children) and exceptions in on_poll.
            worker.signal_group(proc, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=1.0)
        for stream in list(streams.values()):
            with contextlib.suppress(OSError):
                stream.close()
        if log_fd is not None:
            os.close(log_fd)
        if stdin_thread is not None:
            stdin_thread.join(timeout=0.2)

    stdout = _read_stream_log(stream_log_path, max_log_bytes) if stream_log_path is not None else stdout_buf.decode("utf-8", "replace")
    stderr = stderr_buf.decode("utf-8", "replace")
    return code, stdout, stderr, timed_out, stopped_by_poll


def _record_block_if_fatal(cfg, seat_name: str, seat: dict, model: str, code: int, stdout: str, stderr: str, *, record_blocks: bool) -> str | None:
    failure = blocks.classify(seat["kind"], code, stdout, stderr)
    if failure is None:
        return None
    if record_blocks:
        keys = thebees_config.block_keys(cfg, seat_name, model)
        if keys:
            auth, billing, plan = keys
            key = {"auth": auth, "billing": billing, "plan": plan}[failure.code]
            default, cap = (
                (blocks.CODEX_BILLING_DELAY, blocks.CODEX_BILLING_MAX_DELAY)
                if failure.code == "billing" and seat["kind"] == "codex"
                else (blocks.INITIAL_DELAY, blocks.MAX_DELAY)
            )
            mark = blocks.Mark.new(failure, default=default, cap=cap)
            with contextlib.suppress(OSError):
                blocks.record(key, mark, cap=cap)
    return failure.code


def _validate_timeout(value: float, name: str) -> None:
    if not math.isfinite(value) or value <= 0 or value > MAX_TIMEOUT_S:
        raise ValueError(f"{name} must be a finite number in (0, {MAX_TIMEOUT_S:g}], got {value!r}")


def invoke_oneshot(
    prompt: str,
    role: str,
    workspace: str,
    *,
    system_prompt: str = "",
    harness: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    readonly: bool = False,
    zero_tools: bool = False,
    no_snapshot: bool = False,
    no_build_cache: bool = False,
    cargo_target_dir: str | None = None,
    record_blocks: bool = True,
    env_drop: Sequence[str] = (),
    env_extra: dict[str, str] | None = None,
    timeout_s: float = 1800.0,
    hard_timeout_s: float | None = None,
    stream_log_path: str | None = None,
    max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    on_poll: Callable[[str, int, float], bool | str] | None = None,
    extend_timeout_fn: Callable[[], bool] | None = None,
    cfg: dict | None = None,
    base: str | None = None,
) -> OneShotResult:
    """Invoke a configured seat once without Redis and return structured output."""
    _validate_timeout(timeout_s, "timeout_s")
    if hard_timeout_s is not None:
        _validate_timeout(hard_timeout_s, "hard_timeout_s")
    if max_log_bytes < 0:
        raise ValueError(f"max_log_bytes must be >= 0, got {max_log_bytes!r}")

    active_cfg = thebees_config.load() if cfg is None else cfg
    chosen = _resolve_seat(
        active_cfg,
        role=role,
        harness=harness,
        model=model,
        effort=effort,
        readonly=readonly,
        zero_tools=zero_tools,
    )
    seat_name = chosen["harness"]
    seat = thebees_config.seat(active_cfg, seat_name)
    resolved_model = chosen.get("model") or ""
    resolved_effort = chosen.get("effort") or ""

    with tempfile.TemporaryDirectory(prefix="thebees-run-") as state_dir:
        stub = _OneShotStub(
            cfg=active_cfg,
            seat_name=seat_name,
            seat=seat,
            model=resolved_model,
            effort=resolved_effort,
            workspace=workspace,
            role=role,
            system_text=system_prompt,
            state_dir=state_dir,
            no_snapshot=bool(no_snapshot),
            no_build_cache=no_build_cache,
            cargo_target_dir=cargo_target_dir,
            base=base,
        )
        argv, stdin_text, raw_env = _build_command(
            stub,
            prompt,
            readonly,
            zero_tools=zero_tools,
        )
        env = _child_env(raw_env, env_drop=env_drop, env_extra=env_extra, strip_ssh_auth=zero_tools)

        started = time.monotonic()
        use_streaming = (
            stream_log_path is not None
            or on_poll is not None
            or extend_timeout_fn is not None
            or hard_timeout_s is not None
        )
        if use_streaming:
            code, stdout, stderr, timed_out, stopped_by_poll = _run_process_streaming(
                argv,
                stdin_text,
                env,
                workspace,
                timeout_s=float(timeout_s),
                hard_timeout_s=float(hard_timeout_s) if hard_timeout_s is not None else None,
                stream_log_path=stream_log_path,
                max_log_bytes=max_log_bytes,
                on_poll=on_poll,
                extend_timeout_fn=extend_timeout_fn,
            )
        else:
            try:
                code, stdout, stderr, timed_out = _run_process(argv, stdin_text, env, workspace, float(timeout_s))
                stopped_by_poll = False
            except OSError as exc:
                duration = round(time.monotonic() - started, 2)
                return OneShotResult(
                    exit_code=127,
                    stdout="",
                    stderr=f"cannot start {argv[0]}: {exc}\n",
                    parsed={"text": ""},
                    seat_name=seat_name,
                    harness=seat["kind"],
                    model=resolved_model,
                    duration_s=duration,
                    timed_out=False,
                    stopped_by_poll=False,
                    block_kind=None,
                )
        duration = round(time.monotonic() - started, 2)

    parsed = worker.parse_output(stdout) if seat["kind"] != "cmd" else {"text": stdout}
    if seat["kind"] == "agy" and parsed.get("session"):
        usage_live.clean_agy_conversation(list(seat.get("command") or ["agy"]), parsed["session"], env=env)
    block_kind = None
    if code != 0 and not timed_out and not stopped_by_poll:
        block_kind = _record_block_if_fatal(
            active_cfg, seat_name, seat, resolved_model, code, stdout, stderr, record_blocks=record_blocks,
        )

    return OneShotResult(
        exit_code=code,
        stdout=stdout,
        stderr=stderr,
        parsed=parsed,
        seat_name=seat_name,
        harness=seat["kind"],
        model=resolved_model,
        duration_s=duration,
        timed_out=timed_out,
        stopped_by_poll=stopped_by_poll,
        block_kind=block_kind,
    )


def cmd_run(args) -> int:
    if (refused := spawn.refuse_if_worker("run")) is not None:
        return refused

    try:
        _validate_timeout(args.timeout, "--timeout")
    except ValueError as exc:
        sys.stderr.write(f"thebees run: {exc}\n")
        return 2

    cfg = thebees_config.load()
    mark_sha = args.mark_gate_sha
    if mark_sha and not review_gate.FULL_SHA_RE.fullmatch(mark_sha):
        sys.stderr.write(f"thebees run: --mark-gate-sha must be a full 40-hex commit SHA, got {mark_sha!r}\n")
        return 2

    role = args.role or ("verifier" if mark_sha else ("verifier-lite" if args.lens else "worker"))
    if mark_sha and not thebees_config.is_readonly_role(cfg, role):
        sys.stderr.write(
            f"thebees run: --mark-gate-sha requires a read-only role (such as 'verifier' or 'verifier-lite'), got {role!r}\n"
        )
        return 2

    lens_obj = None
    needs_tools = False
    lens_label = None
    if args.lens:
        try:
            lens_obj = lenses.resolve_lens(args.lens)
        except lenses.LensError as exc:
            sys.stderr.write(f"thebees run: {exc}\n")
            return 2
        if not thebees_config.is_readonly_role(cfg, role):
            sys.stderr.write(
                f"thebees run: --lens requires a read-only role (such as 'verifier' or 'verifier-lite'), got {role!r}\n"
            )
            return 2
        if lens_obj.min_role == "verifier" and role == "verifier-lite":
            role = "verifier"
        needs_tools = lens_obj.needs_tools
        lens_label = lens_obj.label

    readonly = bool(args.readonly or mark_sha or lens_obj is not None or thebees_config.is_readonly_role(cfg, role))

    workspace = os.path.abspath(args.workspace or ".")
    if not os.path.isdir(workspace):
        sys.stderr.write(f"thebees run: workspace does not exist: {workspace}\n")
        return 2

    git_before = None
    if mark_sha and not args.dry_run:
        git_before = _git_snapshot(workspace)
        if git_before is None:
            sys.stderr.write(f"thebees run: --mark-gate-sha requires a git checkout at {mark_sha}, but git failed in {workspace}\n")
            return 2
        head_before, status_before = git_before
        if head_before != mark_sha:
            sys.stderr.write(f"thebees run: workspace HEAD {head_before} does not match --mark-gate-sha {mark_sha}\n")
            return 2
        if status_before.strip():
            sys.stderr.write("thebees run: workspace has uncommitted or untracked files; commit or clean before --mark-gate-sha\n")
            return 2

    try:
        if args.dry_run and args.prompt is None and not args.prompt_file:
            prompt = "<dry-run>"
        else:
            prompt = _read_prompt(args)
        system_text = _read_system_prompt(args, lens_obj)
    except (OSError, UnicodeDecodeError) as exc:
        sys.stderr.write(f"thebees run: cannot read prompt: {exc}\n")
        return 2
    if not prompt and not args.dry_run:
        sys.stderr.write("thebees run: empty prompt (pass PROMPT, --prompt-file PATH, or pipe stdin)\n")
        return 2

    try:
        chosen = _pick_seat(cfg, args, role, needs_tools=needs_tools, lens_label=lens_label, readonly=readonly)
    except (ValueError, KeyError, OSError, *store.redis_errors("RedisError"), local.Refused, SystemExit) as exc:
        sys.stderr.write(f"thebees run: cannot pick seat: {exc}\n")
        return 2

    seat_name = chosen["harness"]
    seat = thebees_config.seat(cfg, seat_name)
    model = chosen.get("model") or ""
    effort = chosen.get("effort") or ""

    if args.dry_run:
        with tempfile.TemporaryDirectory(prefix="thebees-run-") as state_dir:
            stub = _OneShotStub(
                cfg=cfg,
                seat_name=seat_name,
                seat=seat,
                model=model,
                effort=effort,
                workspace=workspace,
                role=role,
                system_text=system_text,
                state_dir=state_dir,
                no_snapshot=bool(args.no_snapshot),
                base=args.base,
            )
            try:
                argv, _stdin_text, _raw_env = _build_command(stub, prompt or "<dry-run>", readonly)
            except (ValueError, KeyError, OSError, SystemExit) as exc:
                sys.stderr.write(f"thebees run: cannot build command for {seat_name}: {exc}\n")
                return 2
        payload = {
            "seat": seat_name,
            "kind": seat["kind"],
            "role": role,
            "model": model,
            "effort": effort,
            "readonly": readonly,
            "workspace": workspace,
            "argv": argv,
        }
        if args.json:
            print(json.dumps(payload))
        else:
            print(f"seat={seat_name} kind={seat['kind']} role={role} model={model or '-'} effort={effort or '-'} readonly={readonly}")
            shown = [a if len(a) <= 240 else a[:237] + "..." for a in argv]
            print("argv: " + " ".join(shlex.quote(a) for a in shown))
        return 0

    sys.stderr.write(
        f"thebees run: seat={seat_name} model={model or '-'} effort={effort or '-'} role={role}"
        f"{' readonly' if readonly else ''}\n"
    )
    sys.stderr.flush()

    try:
        result = invoke_oneshot(
            prompt,
            role,
            workspace,
            system_prompt=system_text,
            harness=seat_name,
            model=model,
            effort=effort,
            readonly=readonly,
            no_snapshot=bool(args.no_snapshot),
            timeout_s=float(args.timeout),
            cfg=cfg,
            base=args.base,
        )
    except (ValueError, KeyError, OSError, SystemExit) as exc:
        sys.stderr.write(f"thebees run: cannot build command for {seat_name}: {exc}\n")
        return 2

    if result.exit_code == 127 and result.stderr.startswith("cannot start "):
        sys.stderr.write(f"thebees run: {result.stderr}")
        return 127

    code = result.exit_code
    stdout = result.stdout
    stderr = result.stderr
    timed_out = result.timed_out
    elapsed = result.duration_s
    parsed = result.parsed
    output = (parsed.get("text") or "").strip()
    if not output and code == 0:
        output = stdout.strip()

    marker_path = None
    if mark_sha and code == 0 and not timed_out:
        git_after = _git_snapshot(workspace)
        if git_after is None or git_after != git_before:
            sys.stderr.write("thebees run: workspace HEAD or files changed during gated review; marker NOT written\n")
            code = 2
        elif review_gate.output_passes_gate(output, mark_sha):
            detail = f"run seat={seat_name} model={model or '-'} sha={mark_sha}"
            marker_path = review_gate.write_marker(mark_sha, detail)
            if marker_path:
                sys.stderr.write(f"thebees run: gate marked PASSED for {mark_sha} ({marker_path})\n")
        else:
            sys.stderr.write(f"thebees run: output did not pass review gate for {mark_sha}; marker NOT written\n")

    if args.json:
        print(json.dumps({
            "seat": seat_name,
            "kind": seat["kind"],
            "role": role,
            "model": model,
            "effort": effort,
            "exit_code": code,
            "timed_out": timed_out,
            "elapsed_s": elapsed,
            "output": output,
            "stderr": stderr.strip(),
            "usage": {
                "in": parsed.get("in", 0),
                "cached": parsed.get("cached", 0),
                "out": parsed.get("out", 0),
                "cost": parsed.get("cost"),
            },
            "marker": marker_path,
        }))
    else:
        if output:
            print(output)
        if code != 0 and stderr.strip():
            sys.stderr.write(stderr.strip() + "\n")
    return code
