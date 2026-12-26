"""Spawn one thebees member: pick a seat, join the room, post its brief, launch a detached worker.

Exits 3 when that member's worker is already running; a member whose worker died is respawned with its
cursor kept. Exits 4 before joining anyone when run inside a macOS sandbox (children cannot drop Seatbelt).
Exits 5 before joining anyone when the room's local mode forbids every seat the spawn could use.
"""
import contextlib
import ctypes
import datetime
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from thebees import config as thebees_config
from thebees import blocks, isolate, lenses, local, session_model, store
from thebees import headroom as thebees_headroom

PICKER_TIMEOUT = 20
LOCK_LIFE = 120  # a spawn's locks outlive the most it can do under them: the wait below, the picker and the probes
LOCK_WAIT = 50  # all the locks of one spawn together, so waiting never eats into a lock's life
SCORE_ATTEMPTS = 3
RESTART_STOP_TIMEOUT = 15.0
RESTART_CONFIRM_TIMEOUT = 60.0
READ = object()  # pick_seat reads the room's mode itself unless it is handed the one read under the lock
ULTRA_ROLE_PROMOTION = {
    "simple": "worker",
    "worker": "deep",
    "verifier-lite": "verifier",
}


class NeedScores(Exception):
    """The room's mode, read under the lock, needs quota scores that were not read first. Nothing was joined."""


class LockBusy(Exception):
    """Another spawn held a lock for longer than this one would wait. Nothing was joined."""


class SpawnValidationError(Exception):
    """Invalid spawn flag or capability combination (CLI exits 2)."""


def picker_scores(cfg):
    """The picker's last output line as a dict, or a failed picker: it timed out, exited non-zero or printed no JSON object."""
    try:
        out = subprocess.run(list(cfg["picker"]), capture_output=True, text=True, check=True, timeout=PICKER_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"thebees spawn: picker {cfg['picker']} took over {PICKER_TIMEOUT}s; pass --harness or fix it")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"thebees spawn: picker {cfg['picker']} exited {exc.returncode}; pass --harness or fix it")
    lines = out.stdout.strip().splitlines()
    try:
        scores = json.loads(lines[-1]) if lines else None
    except ValueError:
        scores = None
    if not isinstance(scores, dict):
        shown = lines[-1][:40] if lines else "nothing"
        raise SystemExit(f"thebees spawn: picker {cfg['picker']} must print a JSON object of scores as its last line, not {shown!r}")
    return scores


def headroom(cfg, role=None, *, model_override=None, needs_tools=False, prefer=None):
    """Every score that reaches a pick, from the picker or the built-in meters, checked by one validator."""
    if cfg["picker"]:
        scores = picker_scores(cfg)
    elif cfg.get("headroom") is None:
        return {}
    else:
        scores = thebees_headroom.scores(
            cfg,
            thebees_headroom.seats_in_band(
                cfg, role, model_override=model_override, needs_tools=needs_tools, prefer=prefer,
            ),
        )
    return thebees_config.clean_scores(scores, sys.stderr.write)


class RoomLoad(dict):
    """Live members per quota pool, live working/panel vendor counts by pool, and track writer vendors."""

    def __init__(self, *args, vendors=None, track_vendors=None, panel_vendors=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.vendors = vendors if vendors is not None else {}
        self.track_vendors = track_vendors if track_vendors is not None else set()
        self.panel_vendors = panel_vendors if panel_vendors is not None else {}


def room_load(r, cfg, room, agent, track=None):
    """Live members per quota pool, live working/panel members per vendor/pool, and vendors that wrote on `track`.

    Everything comes from the single member scan (no extra Redis reads under the spawn lock)."""
    load = RoomLoad()
    for key in r.scan_iter(match=store.k_member(room, "*")):
        name = key.rsplit(":", 1)[-1]
        member = r.hgetall(key)
        if name == agent:
            continue
        writer = thebees_config.is_writer_member(cfg, member)
        if track and member.get("track") == track and writer:
            member_vendor = thebees_config.vendor(cfg, member.get("harness"), member.get("model"))
            if member_vendor:
                load.track_vendors.add(member_vendor)
        if member.get("state") == "retired" or not member.get("harness"):
            continue
        if not r.exists(store.k_presence(room, name)):
            continue
        seat_pool = thebees_config.pool(cfg, member["harness"])
        load[seat_pool] = load.get(seat_pool, 0) + 1
        if writer and member.get("state") == "working":
            member_vendor = thebees_config.vendor(cfg, member["harness"], member.get("model"))
            if member_vendor:
                by_pool = load.vendors.setdefault(member_vendor, {})
                by_pool[seat_pool] = by_pool.get(seat_pool, 0) + 1
        if (
            member.get("role") != "coordinator"
            and thebees_config.is_readonly_role(cfg, member.get("role"))
            and (member.get("track") or "") == (track or "")
        ):
            member_vendor = thebees_config.vendor(cfg, member["harness"], member.get("model"))
            if member_vendor:
                by_pool = load.panel_vendors.setdefault(member_vendor, {})
                by_pool[seat_pool] = by_pool.get(seat_pool, 0) + 1
    return load


def prefetch_scores(cfg, args, r):
    """Quota scores for an automatic pick, read before any lock is taken, so a slow meter or picker never holds one.

    None when this spawn names its seat, or its room is local-only, where the picker never runs. A room whose mode changes
    before the lock is taken is handled by the caller: it leaves the locks and reads the scores again."""
    if args.harness or local.get_mode(r, args.room) == "only":
        return None
    needs_tools = bool(getattr(args, "lens_needs_tools", False))
    prefer = thebees_config.prefer_for(cfg, args.role, getattr(args, "lens_label", None))
    return headroom(cfg, args.role, model_override=args.model, needs_tools=needs_tools, prefer=prefer)


def pick_auto(cfg, args, r, now, mode, scores):
    """The role band and headroom pick. Local seats join it as the room's mode, config's hours and preferences allow."""
    skip = (args.room, args.agent)
    load = room_load(r, cfg, args.room, args.agent, track=getattr(args, "track", None))
    vendor_load = getattr(load, "vendors", None)
    track_vendors = getattr(load, "track_vendors", None)
    panel_vendors = getattr(load, "panel_vendors", None)
    needs_tools = bool(getattr(args, "lens_needs_tools", False))
    lens_label = getattr(args, "lens_label", None)
    prefer = thebees_config.prefer_for(cfg, args.role, lens_label)
    avoid = thebees_config.avoid_for(cfg, args.role, lens_label)
    if mode == "prefer":
        rows = local.status(r, cfg, skip)
        chosen = thebees_config.choose_local(
            cfg, args.role, local.scores_of(rows), args.model, needs_tools=needs_tools, prefer=prefer, avoid=avoid,
        )
        if chosen:
            return chosen
        chosen = thebees_config.choose(
            cfg, args.role, scores, load, model_override=args.model,
            vendor_load=vendor_load, track_vendors=track_vendors,
            panel_vendors=panel_vendors, needs_tools=needs_tools, prefer=prefer, avoid=avoid,
        )
        sys.stderr.write(local.fallback_note(args.room, cfg, rows, chosen))
        return chosen
    offered, below, prefer_only_seats = local.offer_scores(
        cfg, args.role, now, prefer, r, skip=skip, model_override=args.model,
    )
    return thebees_config.choose(
        cfg, args.role, scores, load, offered, below, args.model, model_override=args.model,
        vendor_load=vendor_load, track_vendors=track_vendors,
        panel_vendors=panel_vendors, needs_tools=needs_tools,
        prefer=prefer, prefer_only_seats=prefer_only_seats, avoid=avoid,
    )


def pick_seat(cfg, args, r, now=None, mode=READ, scores=None):
    now = now or datetime.datetime.now()
    mode = local.get_mode(r, args.room) if mode is READ else mode
    needs_tools = bool(getattr(args, "lens_needs_tools", False))
    if args.harness and needs_tools:
        seat_cfg = thebees_config.seat(cfg, args.harness)
        if not thebees_config.has_tools(seat_cfg):
            label = getattr(args, "lens_label", None) or "active"
            raise SpawnValidationError(
                f"thebees spawn: seat {args.harness!r} has no filesystem/shell tools, which lens {label!r} requires"
            )
    if mode == "only":
        seat = local.pick_only(cfg, args, local.status(r, cfg, skip=(args.room, args.agent)), needs_tools=needs_tools)
    elif args.harness:
        local.check_named(r, cfg, args)
        entry = {} if args.model else thebees_config.named_seat_model(cfg, args.role, args.harness)
        seat = {
            "harness": args.harness,
            "model": args.model or entry.get("model"),
            "effort": args.effort or entry.get("effort"),
        }
    elif args.model and "*" in args.model:
        raise SystemExit(f"thebees spawn: --model '{args.model}' needs --harness, because only codex seats resolve '*'")
    else:
        if scores is None:
            raise NeedScores
        chosen = pick_auto(cfg, args, r, now, mode, scores)
        seat = {
            "harness": chosen["harness"],
            "model": args.model or chosen["model"],
            "effort": args.effort or chosen["effort"],
        }
    model = thebees_config.resolve_model(cfg, seat["harness"], seat["model"])
    if args.harness:
        if found := blocks.find(thebees_config.block_keys(cfg, args.harness, model)):
            key, mark = found
            raise SystemExit(
                f"thebees spawn: {key.description} blocked: {mark.reason}. "
                f"To retry manually, run thebees unblock {args.harness}."
            )
    return {**seat, "model": model}


@contextlib.contextmanager
def held(r, key, deadline, label):
    """One lock, waited for until the shared deadline. A lock that expired by the time it is released is not an error:
    the work under it is done, and failing here would leave a joined member with no worker."""
    lock = r.lock(key, timeout=LOCK_LIFE)
    if not lock.acquire(blocking_timeout=max(0.05, deadline - time.monotonic())):
        raise LockBusy(label)
    try:
        yield
    finally:
        with contextlib.suppress(*store.redis_errors("LockError")):
            lock.release()


@contextlib.contextmanager
def spawn_locks(r, cfg, args, now):
    """The room's spawn lock, then the room's mode read once inside it, then one lock per local pool in name order, so two
    rooms cannot both take a last slot. Yields the mode. A spawn that cannot end on a local seat leaves the pools alone."""
    deadline = time.monotonic() + LOCK_WAIT
    with held(r, store.k_spawn_lock(args.room), deadline, f"room {args.room}"):
        mode = local.get_mode(r, args.room)
        pools = local.pools(cfg) if local.may_pick(cfg, args, mode, now) else []
        with contextlib.ExitStack() as stack:
            for pool in pools:
                stack.enter_context(held(r, store.k_pool_lock(pool), deadline, f"pool {pool}"))
            yield mode


def state_dir(room):
    path = os.path.join(store.state_root(), room)
    os.makedirs(path, exist_ok=True)
    return path


def sandboxed():
    """True inside a macOS Seatbelt sandbox. Children inherit it and cannot drop it."""
    if sys.platform != "darwin":
        return False
    return ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check(os.getpid(), None, 0) != 0


def refuse_if_sandboxed():
    if not sandboxed():
        return
    sys.stderr.write(
        "thebees spawn: running inside a sandbox, which every member would inherit; nothing was spawned. "
        "Re-run thebees spawn with the sandbox disabled.\n"
    )
    sys.exit(4)


def refuse_if_worker(cmd_name):
    """2 after saying why when the caller is a worker's seat (THEBEES_AGENT is set), else None.

    Spawning, restarting and panel orchestration belong to the coordinator: a seat that could run them could
    replace its own verifiers."""
    agent = store.worker_agent_env()
    if not agent:
        return None
    sys.stderr.write(
        f"thebees {cmd_name}: refused for worker {store.terminal_line(agent)} (THEBEES_AGENT is set); "
        "only the coordinator runs this\n"
    )
    return 2


def refuse_if_running(room, agent, *, r=None):
    try:
        pid = int(open(os.path.join(state_dir(room), f"{agent}.pid")).read().strip())
        os.kill(pid, 0)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        pid = None
    if pid is None:
        _legacy_path, pid = find_legacy_worker_pid(room, agent, store.key_prefix(), r=r)
    if pid is not None:
        sys.stderr.write(f"thebees spawn: {agent} is already running in room={room} (pid {pid})\n")
        sys.exit(3)


def clear_stop_sentinel(room, agent):
    try:
        os.remove(os.path.join(state_dir(room), f"stop-{agent}"))
    except FileNotFoundError:
        pass


def join_or_rejoin(r, args, seat, *, preserve_stop=False, preserve_auto_seat=False, preserve_verified=False):
    """First spawn replays every post naming the member, and the newest SPAWN_BACKLOG group and `all` posts.

    A respawn keeps the existing cursor so work resumes where it stopped, clears any leftover stop sentinel, and
    advances replay_floor past earlier stop signals. With `preserve_stop=True` (used by failover), any stop
    sentinel and existing replay_floor are kept so an in-flight `thebees stop` or `thebees done` is never lost."""
    if not preserve_stop:
        clear_stop_sentinel(args.room, args.agent)
    auto_seat = preserve_auto_seat or (not getattr(args, "harness", None) and not getattr(args, "model", None))
    lens_label = getattr(args, "lens_label", None) or ""
    lens_needs_tools = bool(getattr(args, "lens_needs_tools", False))
    no_snapshot = bool(getattr(args, "no_snapshot", False))
    blind = bool(getattr(args, "blind", False))
    ultra = bool(getattr(args, "ultra", False))
    effort = seat.get("effort") or ""
    spawn_base = getattr(args, "base", None) or ""
    coordinator = getattr(args, "frm", None) or ""
    spawn_coordinator = coordinator if coordinator and coordinator != "coordinator" else ""
    member = store.k_member(args.room, args.agent)
    if r.exists(member):
        fields = {
            "role": args.role,
            "track": args.track,
            "harness": seat["harness"],
            "model": seat["model"],
            "effort": effort,
            "workspace": args.workspace,
            "state": "waiting",
        }
        if not preserve_stop:
            last = r.xrevrange(store.k_stream(args.room), count=1)
            fields["replay_floor"] = last[0][0] if last else "0-0"
        if auto_seat:
            fields["auto_seat"] = "1"
        if lens_label:
            fields["lens"] = lens_label
        if lens_needs_tools:
            fields["lens_needs_tools"] = "1"
        if no_snapshot:
            fields["no_snapshot"] = "1"
        if blind:
            fields["blind"] = "1"
        if ultra:
            fields["ultra"] = "1"
        if spawn_base:
            fields["spawn_base"] = spawn_base
        if spawn_coordinator:
            fields["spawn_coordinator"] = spawn_coordinator
        previous_seat, failure_id = r.hmget(member, "harness", "failure_id")
        pipe = r.pipeline()
        pipe.hset(member, mapping={k: v for k, v in fields.items() if v})
        drop = [*store.FAILURE_FIELDS, *store.SESSION_FIELDS]
        if not preserve_verified:
            drop.append("verified")
        if not auto_seat:
            drop.append("auto_seat")
        if not lens_needs_tools:
            drop.append("lens_needs_tools")
        if not no_snapshot:
            drop.append("no_snapshot")
        if not blind:
            drop.append("blind")
        if not ultra:
            drop.append("ultra")
        if not effort:
            drop.append("effort")
        if not spawn_base:
            drop.append("spawn_base")
        if not spawn_coordinator:
            drop.append("spawn_coordinator")
        pipe.hdel(member, *drop)
        if failure_id or previous_seat != seat["harness"]:
            pipe.hdel(member, "doing")
        pipe.execute()
        if not seat["model"]:
            r.hdel(member, "model")
        if args.group:
            r.sadd(store.k_groups(args.room, args.agent), *args.group)
        store.touch_presence(r, args.room, args.agent)
        return
    store.join_member(
        r,
        args.room,
        args.agent,
        replay=True,
        backlog=store.SPAWN_BACKLOG,
        groups=args.group,
        role=args.role,
        track=args.track,
        harness=seat["harness"],
        model=seat["model"],
        workspace=args.workspace,
    )
    extra = {}
    if effort:
        extra["effort"] = effort
    if auto_seat:
        extra["auto_seat"] = "1"
    if lens_label:
        extra["lens"] = lens_label
    if lens_needs_tools:
        extra["lens_needs_tools"] = "1"
    if no_snapshot:
        extra["no_snapshot"] = "1"
    if blind:
        extra["blind"] = "1"
    if ultra:
        extra["ultra"] = "1"
    if spawn_base:
        extra["spawn_base"] = spawn_base
    if spawn_coordinator:
        extra["spawn_coordinator"] = spawn_coordinator
    if extra:
        r.hset(member, mapping=extra)


def post_brief(r, args):
    """Post the member's first instructions: `brief_text` under `brief_topic` when a caller built them, else --brief."""
    text = getattr(args, "brief_text", None)
    if text is None:
        if not args.brief:
            return
        text = sys.stdin.read() if args.brief == "-" else open(args.brief).read()
    topic = getattr(args, "brief_topic", None) or "brief"
    r.xadd(store.k_stream(args.room), store.make_fields(args.frm, "@" + args.agent, text.strip(), topic=topic))


def launch_worker(args, seat, *, extra_env=None):
    log = os.path.join(state_dir(args.room), f"{args.agent}.log")
    argv = [
        sys.executable, "-m", "thebees",
        "--url", args.url,
        "--room", args.room,
        "worker", args.agent, seat["harness"],
    ]
    for flag, value in (("--model", seat["model"]), ("--effort", seat["effort"]), ("--workspace", args.workspace)):
        if value:
            argv += [flag, value]
    env = dict(os.environ, THEBEES_REDIS_URL=args.url, THEBEES_ROOM=args.room, THEBEES_COORDINATOR=args.frm)
    if args.base:
        env["THEBEES_BASE"] = args.base
    if extra_env:
        env.update(extra_env)
    with open(log, "a") as out:
        proc = subprocess.Popen(
            argv,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    return proc, log


def start_worker(args, seat):
    proc, log = launch_worker(args, seat)
    return proc.pid, log


def _write_lens_file(room, agent, body):
    """Atomically write `<state_dir>/<room>/<agent>.lens` after seat selection succeeds."""
    directory = state_dir(room)
    dest = os.path.join(directory, f"{agent}.lens")
    fd, tmp_path = tempfile.mkstemp(prefix=f".{agent}.lens.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp_path, dest)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def promote_ultra_role(cfg, role):
    """Return the promoted role in ultra mode, preserving readonly/writing boundaries."""
    promoted = ULTRA_ROLE_PROMOTION.get(role)
    if (
        promoted
        and cfg.get("roles", {}).get(promoted)
        and thebees_config.is_readonly_role(cfg, promoted) == thebees_config.is_readonly_role(cfg, role)
    ):
        return promoted
    return role


def _resolve_spawn_options(cfg, args, r):
    """Resolve --lens, --role inheritance/promotion, and --no-snapshot before score prefetch.

    Returns None on success or an error message (caller prints to stderr and exits 2).
    """
    lens_spec = getattr(args, "lens", None)
    resolved_lens = None
    if lens_spec:
        try:
            resolved_lens = lenses.resolve_lens(lens_spec)
        except lenses.LensError as exc:
            return str(exc)

    existing = r.hgetall(store.k_member(args.room, args.agent))
    role_inherited = False
    if not existing:
        lens_label = resolved_lens.label if resolved_lens else ""
        lens_needs_tools = resolved_lens.needs_tools if resolved_lens else False
        lens_body = resolved_lens.body if resolved_lens else None
        if args.role is None:
            args.role = resolved_lens.min_role if resolved_lens else "worker"
        no_snapshot = bool(getattr(args, "no_snapshot", False))
        blind = bool(getattr(args, "blind", False))
    else:
        if resolved_lens:
            lens_label = resolved_lens.label
            lens_needs_tools = resolved_lens.needs_tools
            lens_body = resolved_lens.body
            if args.role is None:
                args.role = resolved_lens.min_role
        else:
            lens_label = existing.get("lens") or ""
            lens_needs_tools = existing.get("lens_needs_tools") == "1"
            lens_body = None
            if args.role is None:
                args.role = existing.get("role") or "worker"
                role_inherited = True
        no_snapshot = bool(getattr(args, "no_snapshot", False)) or (existing.get("no_snapshot") == "1")
        blind = bool(getattr(args, "blind", False)) or (existing.get("blind") == "1")

    if (resolved_lens or lens_label) and not thebees_config.is_readonly_role(cfg, args.role):
        return (
            f"--lens cannot be used with writing role {args.role!r}; "
            "use a read-only role such as 'verifier' or 'verifier-lite'"
        )

    if resolved_lens and resolved_lens.min_role == "verifier" and args.role == "verifier-lite":
        if not thebees_config.is_readonly_role(cfg, "verifier"):
            return (
                f"lens {resolved_lens.label!r} promotes 'verifier-lite' to 'verifier', "
                "but role 'verifier' is configured as a writing role (set writes: false)"
            )
        args.role = "verifier"
        if getattr(args, "harness", None) or getattr(args, "model", None):
            sys.stderr.write(
                f"thebees spawn: lens {resolved_lens.label!r} requires role 'verifier'; "
                "promoted from 'verifier-lite' (explicit --harness/--model override respected)\n"
            )
        else:
            sys.stderr.write(
                f"thebees spawn: lens {resolved_lens.label!r} requires role 'verifier'; "
                "promoted from 'verifier-lite'\n"
            )

    member_ultra = bool(getattr(args, "ultra", False)) or (existing.get("ultra") == "1")
    effective_ultra = member_ultra or store.is_ultra(r, args.room)
    if effective_ultra and not role_inherited:
        promoted = promote_ultra_role(cfg, args.role)
        if promoted != args.role:
            orig_role = args.role
            args.role = promoted
            note = " (explicit --harness/--model override respected)" if (
                getattr(args, "harness", None) or getattr(args, "model", None)
            ) else ""
            sys.stderr.write(f"thebees spawn: ultra mode promoted role {orig_role!r} -> {promoted!r}{note}\n")

    args.lens_label = lens_label
    args.lens_needs_tools = lens_needs_tools
    args.no_snapshot = no_snapshot
    args.blind = blind
    args.lens_body = lens_body
    args.ultra = member_ultra
    return None


def pick_and_join(cfg, args, r, now):
    """Pick and join under the locks, so parallel spawns see each other and spread across seats. The scores come first, outside
    every lock; if the mode read under the lock turns out to need scores that were skipped, leave the locks and read them."""
    for _ in range(SCORE_ATTEMPTS):
        scores = prefetch_scores(cfg, args, r)
        try:
            with spawn_locks(r, cfg, args, now) as mode:
                seat = pick_seat(cfg, args, r, now, mode, scores)
                thebees_config.seat(cfg, seat["harness"])
                lens_body = getattr(args, "lens_body", None)
                if lens_body is not None:
                    _write_lens_file(args.room, args.agent, lens_body)
                join_or_rejoin(r, args, seat)
            return seat
        except NeedScores:
            continue
    raise NeedScores


def failover_pick_and_join(cfg, args, r, now, current_seat):
    """Pick another seat for a blocked role-spawned member using the spawn path and its locks.

    Scores are prefetched outside every lock. Returns (seat, old_member) if another seat won and Redis
    was updated, or (None, None) when the pick is the same seat or no seat qualifies."""
    for _ in range(SCORE_ATTEMPTS):
        scores = prefetch_scores(cfg, args, r)
        try:
            with spawn_locks(r, cfg, args, now) as mode:
                try:
                    seat = pick_seat(cfg, args, r, now, mode, scores)
                except (SystemExit, local.Refused, SpawnValidationError):
                    return None, None
                if seat["harness"] == current_seat:
                    return None, None
                thebees_config.seat(cfg, seat["harness"])
                member_key = store.k_member(args.room, args.agent)
                old_member = r.hgetall(member_key)
                join_or_rejoin(r, args, seat, preserve_stop=True)
                r.hset(member_key, "failover_at", str(time.time()))
            return seat, old_member
        except NeedScores:
            continue
    raise NeedScores


def run_spawn(args):
    if (refused := refuse_if_worker("spawn")) is not None:
        return refused
    if not getattr(args, "room_given", False):
        sys.stderr.write("thebees spawn: --room is required (joining replays the room's broadcasts)\n")
        return 2
    refuse_if_sandboxed()
    r = store.connect(args.url)
    refuse_if_running(args.room, args.agent, r=r)
    cfg = thebees_config.load()
    if err := _resolve_spawn_options(cfg, args, r):
        sys.stderr.write(f"thebees spawn: {err}\n")
        return 2
    now = datetime.datetime.now()
    try:
        seat = pick_and_join(cfg, args, r, now)
    except SpawnValidationError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    except local.Refused as exc:
        sys.stderr.write(f"thebees spawn: {exc}\n")
        return local.EXIT_REFUSED
    except LockBusy as exc:
        sys.stderr.write(f"thebees spawn: another spawn holds the lock for {exc} and did not let go within {LOCK_WAIT}s; nothing was joined, run it again\n")
        return 1
    except NeedScores:
        sys.stderr.write(f"thebees spawn: the mode of room {args.room} kept changing; nothing was joined, run it again\n")
        return 1
    post_brief(r, args)
    session_model.sync_caller_session(r, args.room, args.frm)
    pid, log = start_worker(args, seat)
    out = {
        "agent": args.agent,
        "harness": seat["harness"],
        "model": seat["model"],
        "pid": pid,
        "log": log,
    }
    if getattr(args, "lens_label", None):
        out["lens"] = args.lens_label
    print(json.dumps(out))
    return 0


def _pid_alive(pid):
    """True when `pid` is running (reaping a direct zombie child if this process spawned it)."""
    with contextlib.suppress(ChildProcessError, OSError):
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid_file(room, agent):
    path = store.room_file(room, f"{agent}.pid")
    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.read().strip()
    except FileNotFoundError:
        return None, path, f"no pid file: {path}"
    except OSError as exc:
        return None, path, f"cannot read pid file {path}: {exc}"
    try:
        pid = int(raw)
    except ValueError:
        return None, path, f"invalid pid in {path}: {raw!r}"
    if pid <= 1:
        return None, path, f"invalid pid in {path}: {pid}"
    return pid, path, None


def _process_command(pid):
    """Command line of `pid` from `ps`, or None if the process is gone or ps failed."""
    try:
        res = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    cmd = res.stdout.strip()
    return cmd or None


_VALUE_FLAGS = ("--url", "--room", "--model", "--effort", "--workspace")
_PY_VALUE_FLAGS = ("-X", "-W", "-Q")
_PY_INTERP_RE = re.compile(r"python(?:\d+(?:\.\d+)*)?|pypy\d*(?:\.\d+)*", re.I)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _program_and_start(tokens):
    """`(program, index)` when `tokens` invokes thebees/swarm and `tokens[index:]` follows the CLI, else `(None, 0)`.

    Accepts a direct executable, a Python interpreter running `-m thebees`/`-m swarm`, and a Python interpreter
    running a script named `thebees`/`swarm`. `-c`, `-m <other>` and any unrelated script or tool are rejected."""
    exe_base = os.path.basename(tokens[0])
    if exe_base in ("thebees", "swarm"):
        return exe_base, 1
    if not _PY_INTERP_RE.fullmatch(exe_base):
        return None, 0
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("-c"):
            return None, 0
        if tok == "-m" or tok.startswith("-m"):
            module = tokens[i + 1] if tok == "-m" and i + 1 < len(tokens) else tok[2:]
            if module in ("thebees", "swarm"):
                return module, i + (2 if tok == "-m" else 1)
            return None, 0
        if tok in _PY_VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith(("-X", "-W", "-Q")):
            i += 1
            continue
        if tok.startswith("-"):
            if tok == "-":
                return None, 0
            i += 1
            continue
        script_base = os.path.basename(tok)
        if script_base in ("thebees", "swarm"):
            return script_base, i + 1
        return None, 0
    return None, 0


def _worker_index(tokens, start):
    """Index of the `worker` subcommand after the CLI's global options, or -1 when the first positional is not it."""
    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok in _VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i if tok == "worker" else -1
    return -1


def _parse_worker_cmd_full(cmd):
    """Parse a running worker command line; returns `(info, program)` or `(None, None)`.

    `info` carries the six spawn fields (`agent`, `harness`, `room`, `model`, `effort`, `workspace`) and `program`
    is `'thebees'` or legacy `'swarm'`."""
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return None, None
    program, start = _program_and_start(tokens)
    if program is None:
        return None, None
    w_idx = _worker_index(tokens, start)
    if w_idx < 0 or w_idx + 1 >= len(tokens):
        return None, None
    info = {
        "agent": tokens[w_idx + 1],
        "harness": None,
        "room": None,
        "model": None,
        "effort": None,
        "workspace": None,
    }
    if w_idx + 2 < len(tokens) and not tokens[w_idx + 2].startswith("-"):
        info["harness"] = tokens[w_idx + 2]
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        for flag, key in (("--room", "room"), ("--model", "model"), ("--effort", "effort"), ("--workspace", "workspace")):
            if tok == flag and i + 1 < len(tokens):
                info[key] = tokens[i + 1]
                i += 1
                break
            if tok.startswith(flag + "="):
                info[key] = tok.split("=", 1)[1]
                break
        i += 1
    return info, program


def _parse_worker_cmd(cmd):
    """Parse a running `thebees worker` (or legacy `swarm worker`) command line; returns a dict or None."""
    info, _program = _parse_worker_cmd_full(cmd)
    return info


def _process_env(pid):
    """Environment of `pid` from `/proc` or `ps`, or None when it cannot be read."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            raw = handle.read()
    except OSError:
        raw = None
    if raw is not None:
        env = {}
        for item in raw.split(b"\x00"):
            if b"=" in item:
                key, value = item.split(b"=", 1)
                env[key.decode("utf-8", "ignore")] = value.decode("utf-8", "ignore")
        return env
    cmd = _process_command(pid)
    if cmd is None:
        return None
    flags = ["-Eww"] if sys.platform == "darwin" else ["eww"]
    try:
        res = subprocess.run(["ps", *flags, "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    out = res.stdout.strip()
    if not out.startswith(cmd):
        return None
    tail = out[len(cmd):].strip()
    if not tail:
        return None
    env = {}
    for token in tail.split():
        if _ENV_ASSIGN_RE.match(token):
            key, value = token.split("=", 1)
            env[key] = value
    return env or None


def _process_effective_prefix(pid, *, is_legacy):
    """`(known, prefix)` for the Redis namespace `pid` actually reads.

    A legacy `swarm` worker reads only `SWARM_KEY_PREFIX`; a `thebees` worker reads only `THEBEES_KEY_PREFIX`.
    `known` is False when the environment cannot be inspected, so callers can fail closed."""
    env = _process_env(pid)
    if env is None:
        return False, None
    if is_legacy:
        return True, env.get("SWARM_KEY_PREFIX") or "swarm"
    return True, env.get("THEBEES_KEY_PREFIX") or "thebees"


def _read_pid(pid_path):
    """`(pid, unreadable)` from `pid_path`; pid is None when the file is absent, invalid or stale."""
    try:
        with open(pid_path, encoding="utf-8") as handle:
            raw = handle.read().strip()
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        pid = int(raw)
    except ValueError:
        return None, False
    if pid <= 1 or not _pid_alive(pid):
        return None, False
    return pid, False


def _worker_at(pid_path, room, agent, *, r=None):
    """`(pid, program, known, prefix)` for a live worker recorded at `pid_path`, or None."""
    pid, _unreadable = _read_pid(pid_path)
    if pid is None:
        return None
    cmd = _process_command(pid)
    if cmd is None:
        return None
    info, program = _parse_worker_cmd_full(cmd)
    if info is None or info["agent"] != agent:
        return None
    cmd_room = info.get("room")
    if cmd_room and cmd_room != room and (r is None or store.moved_to(r, cmd_room) != room):
        return None
    known, proc_prefix = _process_effective_prefix(pid, is_legacy=(program == "swarm"))
    return pid, program, known, proc_prefix


def _legacy_worker(room, agent, *, r=None):
    """Live worker recorded at `<xdg>/swarm/<room>/<agent>.pid`, or None.

    Both legacy `swarm` workers and pre-fix `thebees` workers wrote pid files there; the program decides which
    key-prefix variable is authoritative."""
    legacy_root = store.legacy_state_root()
    if legacy_root is None:
        return None
    pid_path = os.path.join(legacy_root, room, f"{agent}.pid")
    found = _worker_at(pid_path, room, agent, r=r)
    if found is None:
        return None
    return (pid_path, *found)


def find_legacy_worker_pid(room, agent, target_prefix, *, r=None):
    """`(pid_path, pid)` for a live worker on `target_prefix` under `<xdg>/swarm`, else `(None, None)`.

    Accepts a legacy `swarm` worker (verified through `SWARM_KEY_PREFIX`) or a pre-fix `thebees` worker
    (verified through `THEBEES_KEY_PREFIX`) and follows a rolled room when `r` is given."""
    worker = _legacy_worker(room, agent, r=r)
    if worker is None:
        return None, None
    pid_path, pid, _program, known, proc_prefix = worker
    if not known or proc_prefix != target_prefix:
        return None, None
    return pid_path, pid


def write_stop_sentinels(room, agent, reason, *, r=None):
    """Write the stop sentinel(s) that reach a worker for `(room, agent)` in the current Redis namespace.

    When the primary root is the shared `<xdg>/swarm` (the `swarm` prefix), a live worker there that verifiably
    belongs to another prefix keeps the file: writing it would stop that worker instead. An existing pid file that
    cannot be read is treated the same way (fail closed, no ownership evidence). Otherwise the primary file is
    always written, and the shared `<xdg>/swarm` file too when a matching legacy worker owns it."""
    target_prefix = store.key_prefix()
    primary = store.room_file(room, f"stop-{agent}")
    paths = []
    if store.legacy_state_root() is None and not os.environ.get("THEBEES_STATE_DIR"):
        shared_pid = os.path.join(os.path.dirname(primary), f"{agent}.pid")
        pid, unreadable = _read_pid(shared_pid)
        if not unreadable:
            if pid is None:
                paths.append(primary)
            else:
                worker = _worker_at(shared_pid, room, agent, r=r)
                if worker is not None and worker[2] and worker[3] == target_prefix:
                    paths.append(primary)
                elif worker is None or not worker[2]:
                    recorded_pid = r.hget(store.k_member(room, agent), "worker_pid") if r is not None else None
                    if recorded_pid == str(pid):
                        paths.append(primary)
    else:
        paths.append(primary)
        legacy_path, legacy_pid = find_legacy_worker_pid(room, agent, target_prefix, r=r)
        if legacy_pid is not None:
            paths.append(os.path.join(os.path.dirname(legacy_path), f"stop-{agent}"))
    for path in paths:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"{reason}\n" if reason else "")


def _verify_worker_pid(r, pid, room, agent):
    """Confirm `pid` belongs to a worker for `(room, agent)` in the current Redis namespace (rolled rooms allowed)."""
    cmd = _process_command(pid)
    if cmd is None:
        return False, {}, f"pid {pid} is not running"
    info, program = _parse_worker_cmd_full(cmd)
    if info is None:
        return False, {}, f"pid {pid} is not a thebees worker: {cmd}"
    if info["agent"] != agent:
        return False, {}, f"pid {pid} belongs to seat {info['agent']!r}, not {agent!r}"
    cmd_room = info.get("room")
    if cmd_room and cmd_room != room and store.moved_to(r, cmd_room) != room:
        return False, {}, f"pid {pid} belongs to room {cmd_room!r}, not {room!r}"
    target_prefix = store.key_prefix()
    recorded_pid = r.hget(store.k_member(room, agent), "worker_pid")
    if recorded_pid and recorded_pid != str(pid):
        return False, {}, f"pid {pid} does not match recorded worker pid {recorded_pid} for prefix {target_prefix!r}"
    known, proc_prefix = _process_effective_prefix(pid, is_legacy=(program == "swarm"))
    if known and proc_prefix != target_prefix:
        return False, {}, f"pid {pid} belongs to key prefix {proc_prefix!r}, not {target_prefix!r}"
    if not known and recorded_pid != str(pid):
        return False, {}, f"cannot confirm worker pid {pid} belongs to key prefix {target_prefix!r}"
    return True, info, None


def _wait_for_exit(pid, timeout):
    deadline = time.monotonic() + max(0.0, timeout)
    while _pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _wait_for_restart_confirm(r, room, agent, new_pid, ready_path, timeout):
    """Wait until the respawned worker writes its handoff-ready file and reports waiting/working."""
    deadline = time.monotonic() + max(0.1, timeout)
    state = None
    while True:
        if not _pid_alive(new_pid):
            return False, state, f"respawned worker pid {new_pid} exited before becoming ready"
        ready = False
        with contextlib.suppress(OSError):
            with open(ready_path, encoding="utf-8") as handle:
                ready = handle.read().strip() == str(new_pid)
        if ready:
            state = r.hget(store.k_member(room, agent), "state")
            if state in ("waiting", "working"):
                return True, state, None
        if time.monotonic() >= deadline:
            state = r.hget(store.k_member(room, agent), "state")
            return False, state, f"not confirmed within {timeout:g}s (pid {new_pid}, state {state or 'unknown'})"
        time.sleep(0.05)


def _restart_model(cfg, harness, seat_cfg, member, cmd_info):
    """Model to pass on restart, preserving `<provider>/` for omp seats when Redis recorded a bare model id."""
    model = member.get("model") or cmd_info.get("model") or None
    if seat_cfg.get("kind") != "omp" or not model or "/" in model:
        return model
    cmd_model = cmd_info.get("model") or ""
    if "/" in cmd_model and (
        cmd_model.rpartition("/")[2] == model
        or (thebees_config.is_local(seat_cfg) and not isolate.omp_model_problem(cmd_model))
    ):
        return cmd_model
    served = [
        entry["model"]
        for entry in (cfg.get("models") or ())
        if isinstance(entry, dict) and harness in (entry.get("seats") or ()) and isinstance(entry.get("model"), str)
    ]
    exact = [m for m in served if "/" in m and m.rpartition("/")[2] == model]
    if len(exact) == 1:
        return exact[0]
    if thebees_config.is_local(seat_cfg):
        valid = [m for m in served if not isolate.omp_model_problem(m)]
        if len(valid) == 1:
            return valid[0]
    return model


def run_restart(args, *, before_launch=None):
    """Stop one worker process and respawn it in place with its recorded spawn flags.

    `before_launch` runs once the old process has exited and before its replacement starts, so a caller can
    queue posts that only the replacement may read."""
    if (refused := refuse_if_worker("restart")) is not None:
        return refused
    refuse_if_sandboxed()
    try:
        r = store.connect(args.url)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"thebees restart: cannot reach Redis at {args.url}: {exc}\n")
        return 3

    room = store.moved_to(r, args.room)
    if room != args.room:
        sys.stderr.write(f"thebees restart: room {args.room} moved to {room}; using {room}\n")
        args.room = room
    agent = args.agent

    member = r.hgetall(store.k_member(room, agent))
    if not member:
        sys.stderr.write(f"thebees restart: no member {agent!r} in room={room}\n")
        return 1

    allow_dead = bool(getattr(args, "allow_dead_recovery", False))
    old_pid, pid_path, pid_err = _read_pid_file(room, agent)
    if pid_err or not _pid_alive(old_pid):
        legacy_path, legacy_pid = find_legacy_worker_pid(room, agent, store.key_prefix(), r=r)
        if legacy_pid is not None:
            old_pid, pid_path, pid_err = legacy_pid, legacy_path, None
    if pid_err:
        if not allow_dead:
            sys.stderr.write(f"thebees restart: {pid_err}\n")
            return 1
        alive = False
        old_pid = None
    else:
        alive = _pid_alive(old_pid)

    cmd_info = {}
    if not alive:
        if not args.force and not allow_dead:
            sys.stderr.write(
                f"thebees restart: pid {old_pid} for {agent} in room={room} is not running (stale pid file; "
                "pass --force to respawn anyway)\n"
            )
            return 1
    else:
        ok, cmd_info, reason = _verify_worker_pid(r, old_pid, room, agent)
        if not ok:
            sys.stderr.write(f"thebees restart: refusing to signal pid {old_pid}: {reason}\n")
            return 1

    state = member.get("state") or ""
    if state != "waiting" and not args.force and not (allow_dead and not alive):
        sys.stderr.write(
            f"thebees restart: {agent} in room={room} has state {state!r}, not 'waiting' "
            "(pass --force to restart anyway)\n"
        )
        return 1

    harness = member.get("harness") or cmd_info.get("harness")
    if not harness:
        sys.stderr.write(f"thebees restart: member {agent!r} in room={room} has no recorded harness\n")
        return 1

    cfg = thebees_config.load()
    try:
        seat_cfg = thebees_config.seat(cfg, harness)
    except SystemExit as exc:
        sys.stderr.write(f"thebees restart: {exc}\n")
        return 1

    model = _restart_model(cfg, harness, seat_cfg, member, cmd_info)
    effort = member.get("effort") or cmd_info.get("effort") or None
    workspace = getattr(args, "workspace", None) or member.get("workspace") or cmd_info.get("workspace") or None
    role = member.get("role") or "worker"
    track = member.get("track") or None
    base = member.get("spawn_base") or None
    coordinator = member.get("spawn_coordinator") or "coordinator"
    groups = sorted(r.smembers(store.k_groups(room, agent)))

    if local.get_mode(r, room) == "only":
        if problem := local.only_violation(cfg, room, harness, model):
            sys.stderr.write(f"thebees restart: {problem}\n")
            return local.EXIT_REFUSED

    # Re-check state right before SIGTERM to avoid killing a worker that just started a turn.
    if alive and not args.force:
        current_state = r.hget(store.k_member(room, agent), "state") or ""
        if current_state != "waiting":
            sys.stderr.write(
                f"thebees restart: {agent} in room={room} changed state to {current_state!r}; nothing stopped\n"
            )
            return 1

    if alive:
        try:
            os.kill(old_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            sys.stderr.write(f"thebees restart: could not send SIGTERM to pid {old_pid}: {exc}\n")
            return 1
        if not _wait_for_exit(old_pid, args.timeout):
            sys.stderr.write(
                f"thebees restart: pid {old_pid} for {agent} did not exit within {args.timeout:g}s; not respawning\n"
            )
            return 1

    # Remove stale pid file if the exited worker did not unlink it.
    if old_pid is not None and pid_path:
        with contextlib.suppress(OSError, ValueError):
            with open(pid_path, encoding="utf-8") as handle:
                on_disk_pid = int(handle.read().strip())
            if on_disk_pid == old_pid:
                os.remove(pid_path)

    seat = {"harness": harness, "model": model, "effort": effort}
    spawn_args = SimpleNamespace(
        url=args.url,
        room=room,
        agent=agent,
        role=role,
        track=track,
        workspace=workspace,
        group=groups,
        base=base,
        frm=coordinator,
        harness=harness,
        model=model,
        effort=effort,
        lens_label=member.get("lens") or "",
        lens_needs_tools=member.get("lens_needs_tools") == "1",
        no_snapshot=member.get("no_snapshot") == "1",
        blind=member.get("blind") == "1",
        ultra=member.get("ultra") == "1",
    )
    join_or_rejoin(
        r,
        spawn_args,
        seat,
        preserve_auto_seat=(member.get("auto_seat") == "1"),
        preserve_verified=True,
    )

    if before_launch is not None:
        before_launch()

    ready_fd, ready_path = tempfile.mkstemp(prefix=f".restart-ready-{agent}-", dir=state_dir(room))
    os.close(ready_fd)
    with contextlib.suppress(OSError):
        os.unlink(ready_path)
    try:
        proc, log = launch_worker(spawn_args, seat, extra_env={"THEBEES_HANDOFF_READY": ready_path})
        ok, new_state, err = _wait_for_restart_confirm(
            r, room, agent, proc.pid, ready_path, args.confirm_timeout,
        )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(ready_path)

    if not ok:
        sys.stderr.write(f"thebees restart: {agent} respawned as pid {proc.pid} but failed confirmation: {err}\n")
        return 1

    out = {
        "agent": agent,
        "room": room,
        "old_pid": old_pid,
        "pid": proc.pid,
        "state": new_state,
        "harness": harness,
        "model": model,
        "effort": effort,
        "role": role,
        "workspace": workspace,
        "groups": groups,
        "log": log,
    }
    if getattr(args, "json", False):
        print(json.dumps(out))
    else:
        details = [f"state={new_state}", f"harness={harness}"]
        if model:
            details.append(f"model={model}")
        if effort:
            details.append(f"effort={effort}")
        print(f"restarted {agent} in room={room}: pid {old_pid} -> {proc.pid} ({', '.join(details)})")
    return 0
