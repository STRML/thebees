"""`thebees run`: one-shot, headroom-routed invocation across any configured seat (no Redis required).

Reuses thebees's seat picker (`headroom.pick`), lens resolver (`lenses.resolve_lens`), seat
command builders (`worker.SEATS`), output parser (`worker.parse_output`), quota-block recorder
(`blocks.classify` / `blocks.record`), and fail-closed PR review-gate marker (`review_gate`).
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from thebees import blocks, headroom, isolate, lenses, local, review_gate, spawn, store, usage_live, worker
from thebees import config as thebees_config

READONLY_KINDS = ("claude", "codex", "agy")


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

    def __init__(self, *, cfg, seat_name, seat, model, effort, workspace, role, system_text, state_dir, no_snapshot=False, base=None):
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
        self.base = base

    def system_prompt(self) -> str:
        return self._system_text

    def path(self, name: str) -> str:
        return os.path.join(self.state_dir, name)


def _build_command(stub: _OneShotStub, prompt: str, readonly: bool):
    kind = stub.seat["kind"]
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
        from_env = "THEBEES_CLAUDE_FLAGS" in os.environ
        flags = list(shlex.split(os.environ["THEBEES_CLAUDE_FLAGS"]) if from_env else stub.claude_flags)
        isolate.refuse_terminator(flags, "THEBEES_CLAUDE_FLAGS" if from_env else "claude_flags")
        flags = thebees_config.migrate_legacy_claude_flags(flags)
        if readonly:
            flags = worker._lockdown_claude_flags(flags)
        sys_prompt = stub.system_prompt()
        sys_args = ["--append-system-prompt", sys_prompt] if sys_prompt else []
        model = ["--model", stub.model] if stub.model else []
        effort = ["--effort", stub.effort] if stub.effort else []
        launch = worker.launcher(stub, "claude")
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


def _child_env(env: dict) -> dict:
    # Keep THEBEES_AGENT/SWARM_AGENT set so one-shot children cannot invoke coordinator-only verbs
    # (spawn, stop, done, panel, gc, run) or stamp merge-gate markers; strip room/URL bindings.
    out = dict(env)
    for key in ("THEBEES_ROOM", "SWARM_ROOM", "THEBEES_URL"):
        out.pop(key, None)
    out["THEBEES_AGENT"] = "run"
    out["SWARM_AGENT"] = "run"
    return out


def _pick_seat(cfg, args, role: str, *, needs_tools: bool, lens_label: str | None):
    if args.harness:
        thebees_config.seat(cfg, args.harness)
        entry = {} if args.model else thebees_config.named_seat_model(cfg, role, args.harness)
        model = args.model or entry.get("model") or ""
        effort = args.effort or entry.get("effort") or ""
        if model:
            model = thebees_config.resolve_model(cfg, args.harness, model)
        return {"harness": args.harness, "model": model, "effort": effort}

    r = None
    room = None
    if not args.cloud_only:
        explicit_room = bool(getattr(args, "room_given", False) or getattr(args, "track", None))
        if explicit_room:
            room = getattr(args, "room", None) or store.env_room()
            r = store.connect(args.url)
            room = store.moved_to(r, room)
        else:
            r = headroom.connect_if_local(args, cfg)
    chosen = headroom.pick(
        cfg, role, r,
        room=room,
        track=getattr(args, "track", None),
        needs_tools=needs_tools,
        lens=lens_label,
    )
    if args.model:
        chosen["model"] = args.model
    if args.effort:
        chosen["effort"] = args.effort
    if chosen.get("model"):
        chosen["model"] = thebees_config.resolve_model(cfg, chosen["harness"], chosen["model"])
    return chosen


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


def cmd_run(args) -> int:
    if (refused := spawn.refuse_if_worker("run")) is not None:
        return refused

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        sys.stderr.write(f"thebees run: --timeout must be a finite number > 0, got {args.timeout!r}\n")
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
        chosen = _pick_seat(cfg, args, role, needs_tools=needs_tools, lens_label=lens_label)
    except (ValueError, KeyError, OSError, *store.redis_errors("RedisError"), local.Refused, SystemExit) as exc:
        sys.stderr.write(f"thebees run: cannot pick seat: {exc}\n")
        return 2

    seat_name = chosen["harness"]
    seat = thebees_config.seat(cfg, seat_name)
    model = chosen.get("model") or ""
    effort = chosen.get("effort") or ""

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
            argv, stdin_text, raw_env = _build_command(stub, prompt or "<dry-run>", readonly)
        except (ValueError, KeyError, OSError, SystemExit) as exc:
            sys.stderr.write(f"thebees run: cannot build command for {seat_name}: {exc}\n")
            return 2
        env = _child_env(raw_env)

        if args.dry_run:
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

        started = time.monotonic()
        try:
            code, stdout, stderr, timed_out = _run_process(argv, stdin_text, env, workspace, float(args.timeout))
        except OSError as exc:
            sys.stderr.write(f"thebees run: cannot start {argv[0]}: {exc}\n")
            return 127
        elapsed = round(time.monotonic() - started, 2)

    parsed = worker.parse_output(stdout) if seat["kind"] != "cmd" else {"text": stdout}
    if seat["kind"] == "agy" and parsed.get("session"):
        usage_live.clean_agy_conversation(list(seat.get("command") or ["agy"]), parsed["session"], env=env)
    output = (parsed.get("text") or "").strip()
    if not output and code == 0:
        output = stdout.strip()

    if code != 0 and not timed_out:
        failure = blocks.classify(seat["kind"], code, stdout, stderr)
        if failure is not None:
            with contextlib.suppress(OSError):
                blocks.record(
                    seat_name,
                    seat.get("pool"),
                    failure.kind,
                    failure.reason,
                    until=failure.until,
                    limit=failure.limit,
                )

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
