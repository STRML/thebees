"""Unified `thebees` CLI: durable agent rooms, multi-harness orchestration, and live TUI board."""
import argparse
import codecs
import contextlib
import importlib
import json
import math
import os
import re
import shutil
import stat
import sys
import time
from collections import deque
from pathlib import Path

from thebees import __version__, store
from thebees.settings import VIEWS

_LAZY_SUBMODULES = {
    "blocks": "thebees.blocks",
    "codex_rule": "thebees.codex_rule",
    "local": "thebees.local",
    "rates": "thebees.rates",
    "ratings": "thebees.ratings",
    "session_model": "thebees.session_model",
    "thebees_config": "thebees.config",
}


def _lazy(name):
    mod = globals().get(name)
    if mod is None:
        mod = importlib.import_module(_LAZY_SUBMODULES[name])
        globals()[name] = mod
    return mod


def __getattr__(name):
    if name in _LAZY_SUBMODULES:
        return _lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

DONE_SUMMARY = "thebees finished."
FOLLOW_POLL_SECONDS = 0.1
MAX_BODY_BYTES = 1024 * 1024
WAIT_MAX_POSTS = 100
WAIT_MAX_BYTES = 200 * 1024


def _post(r, room, frm, to, body, **fields):
    actual_room, receipt = store.append_post(r, room, store.make_fields(frm, to, body, **fields))
    store.touch_presence(r, actual_room, frm)
    return actual_room, receipt


def _read_body(body):
    """The stripped message body: stdin for '-' or a pipe with no argument, else the argument."""
    use_stdin = body == "-" or (body is None and not sys.stdin.isatty())
    return (sys.stdin.read() if use_stdin else body or "").strip()


def _open_body_file(path):
    path = Path(path)
    if path.is_absolute():
        try:
            path = path.relative_to(Path.cwd())
        except ValueError as exc:
            raise ValueError("body file must be inside the current directory") from exc
    if not path.parts or ".." in path.parts:
        raise ValueError("body file must be inside the current directory")
    directory = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)


def _read_body_file(path):
    fd = _open_body_file(path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("expected a regular file")
        if info.st_nlink != 1:
            raise ValueError("body file must have exactly one link")
        if info.st_size > MAX_BODY_BYTES:
            raise ValueError("body file is too large (limit 1 MiB)")
        with os.fdopen(fd, "rb", closefd=False) as body:
            data = body.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("body file changed while reading")
        return data.decode("utf-8").strip()
    finally:
        os.close(fd)


_split_cc = store.split_cc


def _verdict_problem(args):
    verdict = args.kind == store.VERDICT
    sha, status = getattr(args, "sha", None), getattr(args, "status", None)
    if verdict and bool(sha) != bool(status):
        return "--kind verdict takes --sha <commit> and --status PASS|CHANGES_NEEDED together"
    if not verdict and (sha or status):
        return "--sha and --status go with --kind verdict"
    return None


def _send_lint(to, kind, body):
    """Warnings for posts that wake more seats than they need to; the post is sent either way."""
    warnings = []
    if len(to.split(",")) > 2:
        warnings.append(
            f"{len(to.split(','))} --to recipients will each be woken; keep --to to who must act and use --cc for the rest"
        )
    if store.wake_kind(kind) not in store.HELD_KINDS and store.looks_like_ack(body):
        warnings.append("this looks like a bare acknowledgment and will wake its readers; send it with --kind fyi")
    return warnings


def cmd_send(r, args):
    session_model = _lazy("session_model")
    body_file = getattr(args, "body_file", None)
    try:
        body = _read_body(args.body) if body_file is None else _read_body_file(body_file)
    except (OSError, ValueError) as exc:
        print(f"thebees send: cannot read body: {exc}", file=sys.stderr)
        return 2
    if not body:
        print("thebees send: empty body", file=sys.stderr)
        return 2
    if args.kind in store.WORKER_KINDS:
        print(f"thebees send: --kind {args.kind} is reserved for thebees worker's own posts", file=sys.stderr)
        return 2
    if body == store.SHUTDOWN:
        print("thebees send: use thebees stop to stop a member", file=sys.stderr)
        return 2
    topic = args.topic or ""
    if topic.startswith(store.PANEL_REVIEW_PREFIX):
        sender_role = r.hget(store.k_member(args.room, args.frm), "role")
        if store.worker_agent_env() or sender_role != "coordinator":
            print(
                f"thebees send: --topic {store.PANEL_REVIEW_PREFIX}* is reserved for the coordinator",
                file=sys.stderr,
            )
            return 2
    done_report = args.kind == "done"
    if done_report and r.hget(store.k_member(args.room, args.frm), "role") == "coordinator":
        print("thebees send: use thebees done to finish thebees", file=sys.stderr)
        return 2
    verdict_problem = _verdict_problem(args)
    if verdict_problem:
        print(f"thebees send: {verdict_problem}", file=sys.stderr)
        return 2
    to, cc = store.split_cc(args.to, getattr(args, "cc", None) or "")
    doing = getattr(args, "doing", None)
    member_key = store.k_member(args.room, args.frm)
    if doing is not None and not r.exists(member_key):
        print(f"thebees send: no member '{args.frm}' in room={args.room}", file=sys.stderr)
        return 1
    actual_room, receipt = _post(
        r,
        args.room,
        args.frm,
        to,
        body,
        kind=args.kind,
        topic=args.topic or "",
        reply_to=args.reply_to or "",
        done_report=done_report,
        cc=cc,
        sha=getattr(args, "sha", None) or "",
        status=getattr(args, "status", None) or "",
    )
    if actual_room != args.room:
        args.room = actual_room
        member_key = store.k_member(args.room, args.frm)
    if doing is not None and r.exists(member_key):
        r.hset(member_key, "doing", doing)
    session_model.sync_caller_session(r, args.room, args.frm)
    for warning in _send_lint(args.to, args.kind, body):
        print(f"thebees send: warning: {warning}", file=sys.stderr)
    for mention in store.unknown_mentions(r, args.room, to):
        print(
            f"thebees send: warning: no agent or group '@{mention}' in room={args.room} yet; "
            "it will be delivered if one joins with --replay",
            file=sys.stderr,
        )
    confirmation = (
        json.dumps({"id": receipt, "room": args.room})
        if args.json else f"sent {receipt} to room={args.room} to={args.to}" + (f" cc={cc}" if cc else "")
    )
    print(confirmation)
    return 0


def cmd_done(r, args):
    session_model = _lazy("session_model")
    body = _read_body(args.body)
    if not body and args.body is not None:
        print("thebees done: empty body", file=sys.stderr)
        return 2
    is_coordinator = r.hget(store.k_member(args.room, args.frm), "role") == "coordinator"
    if not is_coordinator:
        print(
            f"thebees done: warning: '{args.frm}' does not have the coordinator role in room={args.room}, "
            "so workers will not retire; pass --from <coordinator id>",
            file=sys.stderr,
        )
    receipt = store.finish_room(r, args.room, store.finish_fields(args.frm, body or DONE_SUMMARY))
    store.touch_presence(r, args.room, args.frm)
    session_model.sync_caller_session(r, args.room, args.frm)
    if is_coordinator and not store.worker_agent_env():
        from thebees import panel_cmd
        if panel_cmd.cleanup_room_panel_worktrees(r, args.room, allow_present=True, all_repos=True) != 0:
            print(
                f"thebees done: note: some panel worktrees were left in place; run "
                f"`thebees panel clean --room {args.room} --all-repos` once workers exit",
                file=sys.stderr,
            )
    print(
        json.dumps({"id": receipt, "room": args.room, "kind": "done"})
        if args.json else f"sent {receipt} to room={args.room} to=all (done)"
    )
    return 0


def cmd_stop(r, args):
    room, agent = args.room, args.agent
    if agent == "all":
        print("thebees stop: 'all' would retire every worker; use `thebees done` to end thebees", file=sys.stderr)
        return 2
    if not r.exists(store.k_member(room, agent), store.k_presence(room, agent)):
        print(f"thebees stop: warning: no agent '{agent}' in room={room}", file=sys.stderr)
    room, receipt = _post(r, room, args.frm, agent, store.SHUTDOWN)
    args.room = room
    from thebees import spawn
    try:
        spawn.write_stop_sentinels(room, agent, args.reason, r=r)
    except OSError as exc:
        print(f"thebees stop: the shutdown was sent ({receipt}) but the stop file failed: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps({"stopped": agent, "room": room, "id": receipt})
        if args.json else f"stopped {agent} in room={room} (sent {receipt})"
    )
    return 0


def _read_and_advance(r, args, *, block_ms=None, reply_to=None, kinds=()):
    messages, examined_through = store.read_from_cursor(
        r, args.room, args.as_agent, topic=args.topic, block_ms=block_ms, reply_to=reply_to, kinds=kinds,
    )
    if examined_through:
        r.set(store.k_cursor(args.room, args.as_agent), examined_through)
    return messages


def _report_delivery(messages, as_json, empty_text):
    if not messages and not as_json:
        print(empty_text)
    for message in messages:
        store.emit(message, as_json)
    return store.read_result_code(messages)


def cmd_poll(r, args):
    session_model = _lazy("session_model")
    store.touch_presence(r, args.room, args.as_agent)
    session_model.sync_caller_session(r, args.room, args.as_agent)
    return _report_delivery(_read_and_advance(r, args), args.json, "(no new messages)")


def _wait_post_bytes(msg):
    topic = f" [{msg['topic']}]" if msg.get("topic") else ""
    header = f"--- {msg['id']} from {msg['from']} to {msg['to']}{topic}\n"
    return len(header.encode("utf-8")) + len(msg["body"].encode("utf-8")) + 2


def _trim_held(held, max_posts, max_bytes):
    """Keep the newest contiguous suffix of held posts fitting in (max_posts, max_bytes); return (kept, dropped)."""
    held = store.supersede_verdicts(held)
    kept, used_bytes = [], 0
    for msg in reversed(held):
        size = _wait_post_bytes(msg)
        if len(kept) >= max_posts or used_bytes + size > max_bytes:
            break
        kept.append(msg)
        used_bytes += size
    kept.reverse()
    return kept, len(held) - len(kept)


def _cap_wait_batch(held, waking, omitted_before, *, max_posts=WAIT_MAX_POSTS, max_bytes=WAIT_MAX_BYTES):
    """Keep every waking/stop post plus the newest held posts fitting within (max_posts, max_bytes), oldest first."""
    waking_ids = {m["id"] for m in waking}
    waking_verdict_keys = {(m["from"], m["sha"]) for m in waking if m["kind"] == store.VERDICT and m.get("sha")}
    chronological = sorted(held + waking, key=lambda m: store.id_key(m["id"]))
    combined = store.supersede_verdicts(chronological)

    def must_keep(m):
        return (
            m["id"] in waking_ids
            or store.is_stop(m)
            or (m["kind"] == store.VERDICT and bool(m.get("sha")) and (m["from"], m["sha"]) in waking_verdict_keys)
        )

    kept_waking = [m for m in combined if must_keep(m)]
    remaining_held = [m for m in combined if not must_keep(m)]
    used_posts = len(kept_waking)
    used_bytes = sum(_wait_post_bytes(m) for m in kept_waking)
    kept_held = []
    for msg in reversed(remaining_held):
        size = _wait_post_bytes(msg)
        if used_posts >= max_posts or used_bytes + size > max_bytes:
            break
        kept_held.append(msg)
        used_posts += 1
        used_bytes += size
    omitted = omitted_before + (len(remaining_held) - len(kept_held))
    deliver = sorted(kept_waking + kept_held, key=lambda m: store.id_key(m["id"]))
    return deliver, omitted


def cmd_wait(r, args):
    """Block until a post wakes this member; posts that only ride along (cc, fyi, other kinds) come with it.

    The cursor moves past everything examined once a post wakes the member. Until then it moves only while nothing is
    held, so held posts stay unread and the next wait hands them over. Held posts are capped at WAIT_MAX_POSTS /
    WAIT_MAX_BYTES so a cc-only reader cannot dump an unbounded backlog on wake.
    """
    room, agent = args.room, args.as_agent
    session_model = _lazy("session_model")
    session_model.sync_caller_session(r, room, agent)
    cursor_key = store.k_cursor(room, agent)
    scan = r.get(cursor_key) or "0-0"
    groups = r.smembers(store.k_groups(room, agent))
    wake_kinds = args.wake_kinds or args.kind
    deadline = time.monotonic() + args.timeout
    held = []
    omitted = 0
    while (seconds_left := deadline - time.monotonic()) > 0:
        target = store.moved_to(r, room)
        if target != room:
            print(f"thebees wait: room {room} moved to {target}; using {target}", file=sys.stderr)
            room = target
            args.room = target
            session_model.sync_caller_session(r, room, agent)
            cursor_key = store.k_cursor(room, agent)
            scan = r.get(cursor_key) or "0-0"
            groups = r.smembers(store.k_groups(room, agent))
            held = []
            omitted = 0
        store.touch_presence(r, room, agent)
        chunk_ms = min(store.BLOCK_CHUNK_MS, max(1, int(seconds_left * 1000)))
        batch, last_seen, _ = store.read_cursor_batch(
            r, room, agent, block_ms=chunk_ms, topic=args.topic, reply_to=args.reply_to, kinds=args.kind, cursor=scan,
        )
        if not last_seen:
            continue
        scan = last_seen
        waking = [m for m in batch if store.wakes(m, agent, groups, wake_kinds)]
        non_waking = [m for m in batch if not store.wakes(m, agent, groups, wake_kinds)]
        if waking:
            if not store.commit_cursor(r, room, agent, scan):
                scan = r.get(cursor_key) or "0-0"
                held = []
                omitted = 0
                continue
            deliver, omitted = _cap_wait_batch(held + non_waking, waking, omitted)
            if omitted:
                print(
                    f"thebees wait: omitted {omitted:,} older held post(s) "
                    f"(limit {WAIT_MAX_POSTS} posts / {WAIT_MAX_BYTES // 1024} KiB); "
                    f"run `thebees tail --room {room} -n 50` to read them",
                    file=sys.stderr,
                )
            return _report_delivery(deliver, args.json, "")
        if non_waking:
            held, dropped = _trim_held(held + non_waking, WAIT_MAX_POSTS, WAIT_MAX_BYTES)
            omitted += dropped
        if not held and not omitted:
            if not store.commit_cursor(r, room, agent, scan):
                scan = r.get(cursor_key) or "0-0"
                continue
    return _report_delivery([], args.json, "(timeout, no messages)")


def _read_stream(r, args):
    """The live room's stream, or the `--archive` one; None (after a message) when that archive is gone."""
    archive = getattr(args, "archive", None)
    if not archive:
        return store.k_stream(args.room)
    stream_key = store.archive_stream(archive)
    if r.exists(stream_key):
        return stream_key
    sys.stderr.write(f"thebees {args.cmd}: no archive {store.terminal_line(archive)}\n")
    return None


def cmd_tail(r, args):
    stream_key = _read_stream(r, args)
    if stream_key is None:
        return 1
    store.emit_recent(r, room=args.room, n=args.n, as_json=args.json, stream_key=stream_key)
    return 0


def cmd_history(r, args):
    stream_key = _read_stream(r, args)
    if stream_key is None:
        return 1
    for entry in r.xrange(stream_key, count=args.n):
        store.emit(store.fields_to_msg(*entry), args.json)
    return 0


def cmd_search(r, args):
    try:
        pattern = re.compile(args.term if args.regex else re.escape(args.term), re.IGNORECASE)
    except re.error as exc:
        print(f"thebees search: bad --regex pattern: {exc}", file=sys.stderr)
        return 2
    stream_key = _read_stream(r, args)
    if stream_key is None:
        return 1
    groups = r.smembers(store.k_groups(args.room, args.agent)) if args.agent and not args.archive else ()
    found = store.search_posts(
        r, stream_key, lambda post: bool(pattern.search(post["body"]) or pattern.search(post["topic"])),
        agent=args.agent, groups=groups, limit=args.n,
    )
    if not found and not args.json:
        print("(no matches)")
    for post in found:
        store.emit(post, args.json)
    return 0


def cmd_notes(r, args):
    room, agent = args.room, args.as_agent
    if args.clear:
        store.save_notes(r, room, agent, "")
        print(f"cleared the notes of {agent}")
        return 0
    if args.body is None and args.body_file is None:
        notes, at = store.load_notes(r, room, agent)
        if args.json:
            print(json.dumps({"agent": agent, "room": room, "notes": notes, "at": at}))
        else:
            print(notes or "(no notes)")
        return 0
    try:
        notes = _read_body(args.body) if args.body_file is None else _read_body_file(args.body_file)
    except (OSError, ValueError) as exc:
        print(f"thebees notes: cannot read notes: {exc}", file=sys.stderr)
        return 2
    if not notes:
        print("thebees notes: empty notes; use --clear to delete them", file=sys.stderr)
        return 2
    size = len(notes.encode("utf-8"))
    if size > store.NOTES_MAX_BYTES:
        print(
            f"thebees notes: {size:,} bytes is over the {store.NOTES_MAX_BYTES} byte limit; "
            "keep decisions, state and next steps, and point at files for the rest",
            file=sys.stderr,
        )
        return 2
    store.save_notes(r, room, agent, notes)
    print(f"saved {size:,} bytes of notes for {agent}")
    return 0


def cmd_watch(r, args):
    stream_key = store.k_stream(args.room)
    start = store.emit_recent(r, args.room, args.n, args.json, topic=args.topic) if args.n > 0 else None
    offset = start or "$"
    sys.stdout.flush()
    try:
        while True:
            for _, batch in r.xread({stream_key: offset}, block=store.BLOCK_CHUNK_MS):
                for offset, fields in batch:
                    if not args.topic or fields.get("topic") == args.topic:
                        store.emit(store.fields_to_msg(offset, fields), args.json)
                sys.stdout.flush()
    except KeyboardInterrupt:
        return 0


def cmd_thread(r, args):
    thread, capped = store.read_thread(r, store.k_stream(args.room), args.id)
    if not thread:
        print(f"thebees thread: message {args.id} not in room {args.room}", file=sys.stderr)
        return 1
    for message in thread:
        store.emit(message, args.json)
    if capped:
        print(f"thebees thread: stopped after {store.THREAD_SCAN_CAP:,} posts past the thread's root", file=sys.stderr)
    return 0


def _inbox_line(message):
    marker = "Q" if message["kind"] == "question" else "@"
    entry_id = store.terminal_line(message["id"])
    sender = store.terminal_line(message["from"])
    topic = f" [{store.terminal_line(message['topic'])}]" if message["topic"] else ""
    excerpt = store.terminal_line(message["body"])[:100]
    return f"{marker} {entry_id}  {sender}{topic}: {excerpt}"


def cmd_inbox(r, args):
    room, agent = args.room, args.as_agent
    store.touch_presence(r, room, agent)
    limit = 1000
    messages, _, examined = store.read_cursor_batch(r, room, agent, count=limit)
    visible = [
        message for message in messages
        if message["from"] != agent and (message["to"] != "all" or message["kind"] == "question")
    ]

    if examined == limit:
        print(f"thebees inbox: showing the oldest {limit} unread; more remain - poll to advance", file=sys.stderr)
    if not args.json and not visible:
        print("(inbox empty - no unread directed messages or questions)")
    for message in visible:
        if args.json:
            store.emit(message, True)
        else:
            print(_inbox_line(message))
    return 0


def _lagging_readers(r, room, stream, boundary):
    for cursor_key in r.scan_iter(match=store.k_cursor(room, "*"), count=store.SCAN_COUNT):
        offset = r.get(cursor_key)
        if offset and store.cursor_has_unread_before(r, stream, offset, boundary):
            agent = cursor_key.rsplit(":", 1)[-1]
            yield agent, offset


def cmd_prune(r, args):
    room, keep = args.room, args.keep
    stream = store.k_stream(room)
    before = r.xlen(stream)
    if before <= keep:
        print(f"room {room}: {before} messages <= keep {keep}; nothing to trim")
        return 0

    boundary, _ = r.xrevrange(stream, count=keep)[-1]
    lagging = list(_lagging_readers(r, room, stream, boundary))
    if lagging and not args.force:
        readers = ", ".join(
            f"{store.terminal_line(agent)}@{store.terminal_line(offset)}" for agent, offset in lagging
        )
        print(
            f"thebees prune: REFUSING - {len(lagging)} agent cursor(s) behind the keep-window "
            f"boundary {store.terminal_line(boundary)}; trimming would drop unread messages ({readers}). "
            "Re-run with --force to override.",
            file=sys.stderr,
        )
        return 1
    if lagging:
        print(f"thebees prune: --force: dropping unread for {len(lagging)} lagging agent(s)", file=sys.stderr)
    removed = store.xtrim_minid(r, stream, boundary)
    print(f"pruned room {room}: removed {removed}, kept {r.xlen(stream)} (was {before})")
    return 0


def cmd_join(r, args):
    session_model = _lazy("session_model")
    room, agent = args.room, args.as_agent
    metadata = {field: getattr(args, field) for field in store.MEMBER_FIELDS}
    member_key = store.k_member(room, agent)
    prev_kind, prev_conv = r.hmget(member_key, "session_kind", "conversation")
    drop_session = bool(
        prev_kind and (
            (metadata["harness"] and not session_model.harness_matches_kind(metadata["harness"], prev_kind))
            or (metadata["conversation"] and metadata["conversation"] != prev_conv)
        )
    )
    cursor = store.join_member(
        r, room, agent, replay=args.replay, groups=args.group, **metadata,
    )
    if drop_session:
        fields_to_drop = list(store.SESSION_FIELDS)
        if not metadata["conversation"]:
            fields_to_drop.append("conversation")
        r.hdel(member_key, *fields_to_drop)
    session_model.sync_caller_session(
        r,
        room,
        agent,
        joining=True,
        explicit_model=metadata["model"],
        explicit_conversation=metadata["conversation"],
        explicit_harness=metadata["harness"],
    )
    if args.json:
        print(json.dumps({"joined": agent, "room": room, "cursor": cursor}))
        return 0
    print(f"{agent} joined room={room} (cursor at {cursor})")
    return 0


def cmd_state(r, args):
    session_model = _lazy("session_model")
    state = getattr(args, "state", None)
    doing = getattr(args, "doing", None)
    model = getattr(args, "model", None)
    if state is None and doing is None and model is None:
        print("thebees state: give a state, --doing, or --model", file=sys.stderr)
        return 2
    if model is not None:
        clean_model = session_model.sanitize_model(model)
        if not clean_model:
            print("thebees state: --model must be a non-empty single-line model id", file=sys.stderr)
            return 2
        model = clean_model
    extra = {}
    if model is not None:
        extra["model"] = model
        observed = session_model.current_bound_model(r, args.room, args.as_agent)
        if observed:
            extra["session_model"] = observed
    clear = store.FAILURE_FIELDS if (state is not None and state != "blocked") else ()
    actual_room = store.set_member_state(
        r, args.room, args.as_agent, state=state, doing=doing, extra_fields=extra, clear_fields=clear,
    )
    args.room = actual_room
    if state != "retired":
        session_model.sync_caller_session(r, actual_room, args.as_agent, explicit_model=model)
    return 0


def cmd_verify(r, args):
    thebees_config = _lazy("thebees_config")
    key = store.k_member(args.room, args.agent)
    if not r.exists(key):
        print(f"thebees verify: no member '{args.agent}' in room={args.room}", file=sys.stderr)
        return 1
    if args.undo:
        r.hdel(key, "verified")
    else:
        r.hset(key, "verified", store.now_iso())
        member_track = r.hget(key, "track") or None
        cfg = thebees_config.load()
        latest = store.latest_verdict_by_verifier(
            r,
            args.room,
            track=member_track,
            is_readonly=lambda role: thebees_config.is_readonly_role(cfg, role),
        )
        changes = [
            f"{verifier} ({v['sha']})"
            for verifier, v in sorted(latest.items())
            if v.get("status") == "CHANGES_NEEDED"
        ]
        if changes:
            sys.stderr.write(
                f"thebees verify: warning: active verifier(s) still have CHANGES_NEEDED as newest verdict: "
                f"{', '.join(changes)}\n"
            )
    if args.json:
        print(json.dumps({"agent": args.agent, "room": args.room, "verified": not args.undo}))
        return 0
    print(f"{args.agent} {'is no longer verified' if args.undo else 'verified'} in room={args.room}")
    return 0


def _track_verdict_is_mark_safe(r, room, result, is_readonly) -> bool:
    """Allow `--track` verdicts to stamp a 40-hex SHA only when backed by a declared panel_state
    for that exact SHA and no other track/verifier in the room has a non-PASS verdict on it."""
    track = result.get("track")
    target = result.get("target") or ""
    if not track or not target:
        return False
    states = store.parse_panel_states(r, room)
    state = states.get(track)
    if not isinstance(state, dict) or store._declared_head(state) != target:
        return False
    if not (state.get("expected_lenses") or ()):
        return False
    for other_track, other_state in states.items():
        if other_track == track:
            continue
        if other_state is None or store._declared_head(other_state) == target:
            return False
    all_members = store._verdict_members(r, room, None, None, is_readonly)
    outside = {m["agent"] for m in all_members if (m.get("track") or "") != track}
    if not outside:
        return True
    newest, _ = store._scan_verdicts(r, store.k_stream(room))
    canon, _ = store._merge_targets({t for _, t in newest})
    for (sender, raw_t), verdict in newest.items():
        if sender in outside and canon.get(raw_t) == target and verdict.get("status") != "PASS":
            return False
    return True


def cmd_verdicts(r, args):
    thebees_config = _lazy("thebees_config")
    archive = getattr(args, "archive", None)
    if archive and not r.exists(store.archive_stream(archive)):
        sys.stderr.write(f"thebees verdicts: no archive {store.terminal_line(archive)}\n")
        return 1
    room = getattr(args, "room", None) or (archive.split(":", 1)[0] if archive else store.env_room())
    cfg = thebees_config.load()
    is_readonly = lambda role: thebees_config.is_readonly_role(cfg, role)
    result = store.collect_verdicts(
        r,
        room,
        sha=getattr(args, "sha", None),
        track=getattr(args, "track", None),
        archive=archive,
        is_readonly=is_readonly,
    )
    if result["exit_code"] == 0 and not archive:
        from thebees import review_gate
        allow_track = bool(result.get("track")) and _track_verdict_is_mark_safe(r, room, result, is_readonly)
        review_gate.mark_from_verdicts(result, allow_track=allow_track)
    if args.json:
        print(json.dumps(result))
        return result["exit_code"]

    line = store.terminal_line
    print("\t".join(("TARGET", "VERIFIER", "LENS", "MODEL (HARNESS)", "STATUS", "MSG_ID")))
    for row in result["rows"]:
        model_harness = (
            f"{row['model']} ({row['harness']})"
            if row["model"] and row["harness"]
            else (row["model"] or row["harness"] or "-")
        )
        print("\t".join(line(v or "-") for v in (
            row["target"],
            row["verifier"],
            row["lens"],
            model_harness,
            row["status"],
            row["msg_id"],
        )))
    if result.get("ambiguous_query"):
        sys.stderr.write(
            f"thebees verdicts: ambiguous --sha {args.sha!r}; matches multiple commits "
            f"({', '.join(result.get('ambiguous') or [])})\n"
        )
    if result.get("unkeyed"):
        sys.stderr.write(
            f"WARNINGS: {len(result['unkeyed'])} unkeyed verdict post(s) missing --sha or --status "
            "(ignored for quorum):\n"
        )
        for item in result["unkeyed"]:
            sys.stderr.write(
                f"  {line(item['id'])} from {line(item['from'])} "
                f"(sha={line(item['sha'] or '-')}, status={line(item['status'] or '-')})\n"
            )
    return result["exit_code"]


def cmd_usage(r, args):
    key = store.k_member(args.room, args.as_agent)
    pipe = r.pipeline()
    pipe.hincrby(key, "tokens_in", args.tokens_in)
    pipe.hincrby(key, "tokens_cached", args.tokens_cached)
    pipe.hincrby(key, "tokens_out", args.tokens_out)
    pipe.hincrby(key, "turns", 1)
    if args.cost is not None:
        pipe.hincrbyfloat(key, "cost_usd", args.cost)
    pipe.execute()
    return 0


def cmd_title(r, args):
    if args.text:
        r.hset(store.k_meta(args.room), "title", args.text)
    print(r.hget(store.k_meta(args.room), "title") or args.room)
    return 0


def cmd_goal(r, args):
    text = getattr(args, "text", None)
    subtitle = getattr(args, "subtitle", None)
    clear = bool(getattr(args, "clear", False))
    if clear and (text is not None or subtitle is not None):
        sys.stderr.write("thebees goal: --clear cannot be combined with goal text or --subtitle\n")
        return 2
    if clear or text is not None or subtitle is not None:
        from thebees import spawn
        if (refused := spawn.refuse_if_worker("goal")) is not None:
            return refused
        store.set_goal(r, args.room, goal=text, subtitle=subtitle, clear=clear)
    goal, sub = store.get_goal(r, args.room)
    if args.json:
        print(json.dumps({"room": args.room, "goal": goal, "subtitle": sub}))
        return 0
    if goal and sub:
        print(f"{store.terminal_line(goal)} — {store.terminal_line(sub)}")
    elif goal:
        print(store.terminal_line(goal))
    elif sub:
        print(store.terminal_line(sub))
    else:
        print(f"room {store.terminal_line(args.room)}: no goal set")
    return 0


def cmd_ultra(r, args):
    mode = getattr(args, "mode", None)
    if mode is not None:
        from thebees import spawn
        if (refused := spawn.refuse_if_worker("ultra")) is not None:
            return refused
        if not getattr(args, "room_given", False):
            sys.stderr.write("thebees ultra: --room is required to set a mode (it never falls back to the default room)\n")
            return 2
        store.set_ultra(r, args.room, mode == "on")
    enabled = store.is_ultra(r, args.room)
    if args.json:
        print(json.dumps({"room": args.room, "ultra": enabled}))
    else:
        print(f"room {store.terminal_line(args.room)}: ultra mode {'on' if enabled else 'off'}")
    return 0


def cmd_roster(r, args):
    thebees_config = _lazy("thebees_config")
    archive = getattr(args, "archive", None)
    if archive:
        if not r.exists(store.archive_stream(archive)):
            sys.stderr.write(f"thebees roster: no archive {store.terminal_line(archive)}\n")
            return 1
        roster = store.list_archived_roster(r, archive)
    else:
        roster = store.list_roster(r, args.room)
    stalled = not archive and bool(store.stalled_room(
        r, args.room, thebees_config.stall_minutes(), members={member["agent"]: member for member in roster},
    ))
    if args.json:
        print(json.dumps([dict(member, stalled=True) for member in roster] if stalled else roster))
        return 0
    if stalled:
        print("Room stalled")
    for m in roster:
        state = store.shown_state(m.get("state"), m["present"])
        groups = ",".join("@" + g for g in m["groups"])
        runtime = " ".join(filter(None, (m.get("model"), f"({m['harness']})" if m.get("harness") else "")))
        print(
            f"{store.terminal_line(m['agent'])}\t{state}\t{store.terminal_line(m.get('role', ''))}\t"
            f"{store.terminal_line(runtime)}\t{store.terminal_line(groups)}"
        )
    return 0


def cmd_agents(r, args):
    presence_keys = list(r.scan_iter(match=store.k_presence(args.room, "*"), count=store.SCAN_COUNT))
    timestamps = r.mget(presence_keys) if presence_keys else ()
    agents = [(key.rsplit(":", 1)[-1], stamp) for key, stamp in zip(presence_keys, timestamps)]
    agents.sort(key=lambda entry: entry[0])
    if args.json:
        print(json.dumps([{"agent": agent, "last_seen": stamp} for agent, stamp in agents]))
        return 0
    if not agents:
        print(f"(no agents present in room={args.room})")
    for agent, stamp in agents:
        print(f"{agent}\tlast_seen={stamp}")
    return 0


# ---- room lifecycle commands -----------------------------------------------

def report_swept(swept):
    for result in swept:
        sys.stderr.write(
            f"thebees: auto-archived idle room {store.terminal_line(result['room'])} as {result['archive_id']}\n"
        )


def _warn_busy(rooms, r):
    now_ms = int(time.time() * 1000)
    for room in sorted(store.busy_rooms(r, rooms, now_ms)):
        print(
            f"thebees rooms: warning: room {store.terminal_line(room)} had more than {store.BUSY_DAY_POSTS:,} posts in "
            "the last 24 h; every post "
            f"wakes its readers. Consider `thebees room roll {room} {room}-2` and --cc / --kind fyi for news.",
            file=sys.stderr,
        )


def cmd_room(r, args):
    if args.old == args.new:
        print("thebees room roll: the new room needs a different name", file=sys.stderr)
        return 2
    status, aid = store.roll_room(r, args.old, args.new, store.archive_retain_seconds())
    if status == "absent":
        print(f"thebees room roll: no room {store.terminal_line(args.old)}", file=sys.stderr)
        return 1
    if status == "taken":
        print(f"thebees room roll: room {store.terminal_line(args.new)} already exists; pick another name", file=sys.stderr)
        return 1
    if status == "moved":
        print(f"thebees room roll: {store.terminal_line(args.new)} was rolled into {store.terminal_line(aid)}; "
              "pick another name", file=sys.stderr)
        return 1
    if status == "failed":
        print(f"thebees room roll: {aid}; the new room was removed and {store.terminal_line(args.old)} is unchanged",
              file=sys.stderr)
        return 1
    summary = {"rolled": args.old, "into": args.new, "archive_id": aid}
    print(json.dumps(summary) if args.json else
          f"rolled {args.old} into {args.new}; history archived as {aid}. Members keep their ids and cursors start fresh.")
    return 0


def cmd_stats(r, args):
    from thebees import wakeups
    since_ms = max(0, int(time.time() * 1000 - args.hours * 3_600_000))
    posts = [store.fields_to_msg(*e) for e in r.xrange(store.k_stream(args.room), min=str(since_ms))]
    roster = store.list_roster(r, args.room)
    seats = wakeups.seats_from_roster(roster)
    seats += [wakeups.Seat(a) for a in sorted({p["from"] for p in posts} - {s.agent for s in seats})]
    for seat in seats:
        seat.blind = r.hget(store.k_member(args.room, seat.agent), "blind") == "1"
    counts = wakeups.count_room(posts, seats)
    rows = {
        agent: {"posts": c.posts, "bytes": c.bytes, "acks": c.acks, "deliveries": c.deliveries, "wakes": c.wakes,
                "held": c.held}
        for agent, c in counts.items()
    }
    result = {"room": args.room, "hours": args.hours, "posts": len(posts),
              "wakes": sum(c.wakes for c in counts.values()), "seats": rows}
    if args.json:
        print(json.dumps(result))
        return 0
    print(f"room {args.room}: {len(posts):,} posts and {result['wakes']:,} wakes in the last {args.hours:g} h")
    print(f"{'seat':<20}{'posts':>7}{'KB':>8}{'ack %':>7}{'deliv':>7}{'wakes':>7}{'held':>6}")
    active = {agent: row for agent, row in rows.items() if row["posts"] or row["deliveries"]}
    for agent, row in sorted(active.items(), key=lambda kv: -kv[1]["wakes"]):
        ack = f"{100 * row['acks'] / row['posts']:.0f}" if row["posts"] else "-"
        print(f"{store.terminal_line(agent):<20}{row['posts']:>7}{row['bytes'] / 1024:>8.1f}{ack:>7}"
              f"{row['deliveries']:>7}{row['wakes']:>7}{row['held']:>6}")
    return 0


def cmd_rooms(r, args):
    thebees_config = _lazy("thebees_config")
    if args.archived:
        rows = store.list_archived(r)
        columns = ("archive_id", "title", "messages", "archived", "expires")
    else:
        report_swept(store.sweep_idle(r, store.archive_idle_hours(), store.archive_retain_seconds()))
        rows = store.list_rooms(r, stall_minutes=thebees_config.stall_minutes())
        _warn_busy([row["room"] for row in rows], r)
        columns = ("room", "title", "messages", "last_activity", "present", "working", "blocked", "status")
    if args.json:
        print(json.dumps(rows))
        return 0
    if not rows:
        print("no archived rooms" if args.archived else "no rooms")
        return 0
    print("\t".join(c.upper() for c in columns))
    for row in rows:
        values = dict(row, status="stalled" if row.get("stalled") else "-")
        print("\t".join(store.terminal_line(str(values[c]) or "-") for c in columns))
    return 0


def require_room(args, verb):
    if args.room_given:
        return True
    sys.stderr.write(f"thebees {verb}: --room is required (it never falls back to the default room)\n")
    return False


def refuse_present(verb, room, count):
    sys.stderr.write(
        f"thebees {verb}: REFUSING - {count} member(s) present in room {store.terminal_line(room)}. "
        "Re-run with --force to override.\n"
    )
    return 1


def cmd_archive(r, args):
    if args.idle_hours is not None:
        if args.room_given or args.force:
            sys.stderr.write(
                "thebees archive: --idle-hours sweeps every idle room; it takes no --room or --force "
                "(a room with a present member is never auto-archived)\n"
            )
            return 2
        swept = store.sweep_idle(r, args.idle_hours, store.archive_retain_seconds())
        if swept and not store.worker_agent_env():
            from thebees import panel_cmd
            for item in swept:
                room_name = item.get("room") if isinstance(item, dict) else None
                if room_name:
                    with contextlib.suppress(Exception):
                        panel_cmd.cleanup_room_panel_worktrees(r, room_name, allow_present=True, all_repos=True)
        report_swept(swept)
        print(json.dumps(swept) if args.json else f"archived {len(swept)} idle room(s)")
        return 0
    if not require_room(args, "archive"):
        return 2
    retain = store.archive_retain_seconds()
    result = store.archive_room(r, args.room, retain, force=args.force)
    if result["status"] == "present":
        return refuse_present("archive", args.room, result["present"])
    if result["status"] != "ok":
        sys.stderr.write(f"thebees archive: no room {store.terminal_line(args.room)}\n")
        return 1
    if not store.worker_agent_env():
        from thebees import panel_cmd
        with contextlib.suppress(Exception):
            panel_cmd.cleanup_room_panel_worktrees(r, args.room, allow_present=True, all_repos=True)
    if args.json:
        print(json.dumps(result))
    else:
        print(
            f"archived room={args.room} as {result['archive_id']} "
            f"({result['keys']} keys, kept {retain // 86400}d; undo with: thebees unarchive {result['archive_id']})"
        )
    return 0


def cmd_unarchive(r, args):
    result = store.unarchive_room(r, args.archive_id)
    if result["status"] == "absent":
        sys.stderr.write(f"thebees unarchive: no archive {store.terminal_line(args.archive_id)} (expired or never existed)\n")
        return 1
    if result["status"] == "taken":
        sys.stderr.write(
            f"thebees unarchive: REFUSING - the live key {store.terminal_line(result['key'])} already exists; "
            "clear or archive the live room first.\n"
        )
        return 1
    print(json.dumps(result) if args.json else f"restored room={result['room']} ({result['keys']} keys)")
    return 0


def cmd_clear(r, args):
    if not require_room(args, "clear"):
        return 2
    result = store.clear_room(r, args.room, force=args.force)
    if result["status"] == "present":
        return refuse_present("clear", args.room, result["present"])
    if result["status"] != "ok":
        sys.stderr.write(f"thebees clear: no room {store.terminal_line(args.room)}\n")
        return 1
    print(json.dumps(result) if args.json else f"cleared room={args.room} ({result['keys']} keys deleted)")
    return 0


# ---- worker logs -----------------------------------------------------------

def _fmt_size(num_bytes):
    if num_bytes < 1024:
        return f"{num_bytes} B"
    for unit, scale in (("MB", 1024 * 1024), ("KB", 1024)):
        if num_bytes >= scale:
            return f"{num_bytes / scale:.1f} {unit}"
    return f"{num_bytes} B"


def _fmt_age(mtime, now):
    secs = max(int(now - mtime), 0)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return f"{secs}s ago"


def _list_room_logs(room):
    if room in (".", "..") or not store._ID_RE.fullmatch(room):
        return []
    directory = os.path.join(store.state_root(), room)
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    logs = []
    for entry in entries:
        if not entry.name.endswith(".log"):
            continue
        agent = entry.name[:-4]
        if not agent or agent in (".", "..") or not store._ID_RE.fullmatch(agent):
            continue
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        logs.append({
            "room": room,
            "agent": agent,
            "path": entry.path,
            "bytes": stat.st_size,
            "mtime": stat.st_mtime,
        })
    return sorted(logs, key=lambda item: (-item["mtime"], item["agent"]))


def _list_all_logs():
    root = store.state_root()
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    rooms = []
    for entry in entries:
        if entry.name in (".", "..") or not store._ID_RE.fullmatch(entry.name) or not entry.is_dir():
            continue
        logs = _list_room_logs(entry.name)
        if logs:
            rooms.append((entry.name, logs))
    return sorted(rooms, key=lambda pair: (-pair[1][0]["mtime"], pair[0]))


def _print_room_log_list(room, logs):
    now = time.time()
    directory = os.path.join(store.state_root(), room)
    print(f"Worker logs in room={store.terminal_line(room)} ({directory}):")
    width = max(len(item["agent"]) for item in logs)
    for item in logs:
        size = _fmt_size(item["bytes"])
        age = _fmt_age(item["mtime"], now)
        print(f"  {store.terminal_line(item['agent']):<{width}}  {size:>8}  {age}")
    print(f"\nRun: thebees logs --room {room} <agent> [-f]")
    print(f"For room chat messages, run: thebees tail --room {room}")


def _print_other_rooms_with_logs(rooms_with_logs):
    if not rooms_with_logs:
        return
    print(f"\nRooms with worker logs ({store.state_root()}):")
    width = max(len(name) for name, _ in rooms_with_logs)
    for name, logs in rooms_with_logs:
        agents = ", ".join(store.terminal_line(item["agent"]) for item in logs)
        print(f"  {store.terminal_line(name):<{width}}  {agents}")
    print("\nRun: thebees logs --room <room> <agent> [-f]")


def _cmd_logs_list(args):
    if args.follow:
        print("thebees logs: -f/--follow needs an agent id; run `thebees logs` to list available worker logs", file=sys.stderr)
        return 2
    explicit = args.room_given or bool(os.environ.get("THEBEES_ROOM"))
    if explicit:
        logs = _list_room_logs(args.room)
        if args.json:
            print(json.dumps(logs))
            return 0
        if logs:
            _print_room_log_list(args.room, logs)
            return 0
        print(
            f"No worker logs in room={store.terminal_line(args.room)} "
            f"(worker logs are written for headless workers launched by `thebees spawn`)."
        )
        print(f"For room chat messages, run: thebees tail --room {args.room}  (or `thebees` for the TUI)")
        _print_other_rooms_with_logs(_list_all_logs())
        return 0

    repo_room = store.resolve_room(store.REPO_ROOM)
    repo_logs = _list_room_logs(repo_room)
    if repo_logs:
        if args.json:
            print(json.dumps(repo_logs))
            return 0
        _print_room_log_list(repo_room, repo_logs)
        return 0

    all_rooms = _list_all_logs()
    if args.json:
        print(json.dumps([item for _, logs in all_rooms for item in logs]))
        return 0
    if all_rooms:
        print(
            f"No worker logs for room={store.terminal_line(repo_room)} "
            f"(worker logs are written for headless workers launched by `thebees spawn`)."
        )
        print(f"For room chat messages, run: thebees tail --room {repo_room}  (or `thebees` for the TUI)")
        _print_other_rooms_with_logs(all_rooms)
        return 0
    print(f"No worker logs found in {store.state_root()}.")
    print("Worker logs are written for headless workers launched by `thebees spawn`.")
    print("For room chat messages, run: thebees tail --room <room>  (or `thebees` for the TUI)")
    return 0


def _print_log(log, count, follow):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    chunk = b"".join(deque(log, maxlen=count))
    while True:
        sys.stdout.write(store.terminal_text(decoder.decode(chunk, final=not follow)))
        sys.stdout.flush()
        if not follow:
            return
        chunk = log.read(65536)
        if not chunk:
            time.sleep(FOLLOW_POLL_SECONDS)


def cmd_logs(args):
    if args.agent is None:
        return _cmd_logs_list(args)
    if args.agent in (".", ".."):
        print(f"thebees logs: '{args.agent}' is not a valid agent id", file=sys.stderr)
        return 2
    path = store.room_file(args.room, f"{args.agent}.log")
    try:
        with open(path, "rb") as log:
            _print_log(log, args.n, args.follow)
    except FileNotFoundError:
        print(f"thebees logs: no log for '{args.agent}' in room={args.room}: {path}", file=sys.stderr)
        room_logs = _list_room_logs(args.room)
        if not args.room_given and _list_room_logs(args.agent):
            agents = ", ".join(item["agent"] for item in _list_room_logs(args.agent))
            print(
                f"  hint: '{args.agent}' is a room with worker logs ({agents}); "
                f"run: thebees logs --room {args.agent} <agent>",
                file=sys.stderr,
            )
        elif room_logs:
            agents = ", ".join(item["agent"] for item in room_logs)
            print(f"  available in room={args.room}: {agents}", file=sys.stderr)
        else:
            other = _list_all_logs()
            if other:
                summary = ", ".join(f"{name} ({len(logs)})" for name, logs in other[:5])
                print(f"  rooms with worker logs: {summary}", file=sys.stderr)
            if not args.room_given:
                print(
                    "  tip: pass --room <room> (or --room . for this repo), "
                    "or run `thebees tail` for room chat messages",
                    file=sys.stderr,
                )
        return 1
    except OSError as exc:
        print(f"thebees logs: cannot read {path}: {exc.strerror}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


# ---- doctor ----------------------------------------------------------------

ENV_OPTIONS_WITH_VALUE = ("-u", "--unset", "-C", "--chdir")


def launcher_binary(launcher):
    """The program a launcher runs: its first word, after `env`, its options and any VAR=value words."""
    i = 0
    if os.path.basename(launcher[0]) == "env":
        i = 1
        while i < len(launcher) and (launcher[i].startswith("-") or "=" in launcher[i]):
            i += 2 if launcher[i] in ENV_OPTIONS_WITH_VALUE else 1
    return launcher[i] if i < len(launcher) else None


def seat_binary(seat_cfg):
    kind = seat_cfg["kind"]
    if kind in ("claude", "omp", "codex"):
        return launcher_binary(seat_cfg.get("launcher") or [kind])
    cmd = seat_cfg.get("command") or ([kind] if kind == "agy" else [])
    return cmd[0] if cmd else None


def cmd_unblock(args):
    blocks = _lazy("blocks")
    thebees_config = _lazy("thebees_config")
    cfg = thebees_config.load()
    seat = thebees_config.seat(cfg, args.seat)
    removed = []
    try:
        for key in thebees_config.block_inventory(cfg, args.seat):
            recovered_at = time.time() if seat["kind"] == "codex" and key.scope == "pool" else None
            if (recovered_at is not None or blocks.read(key) is not None) and blocks.remove(key, recovered_at=recovered_at):
                record = {"scope": key.scope, "name": key.name}
                if key.scope == "plan":
                    record["model"] = key.partition
                removed.append(record)
    except OSError as exc:
        print(f"thebees unblock: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"seat": args.seat, "removed": removed}))
    elif removed:
        print("Removed block for " + ", ".join(f"{mark['scope']} {mark['name']}" for mark in removed))
    else:
        print(f"No block mark for {args.seat}.")
    return 0


def cmd_doctor(args):
    blocks = _lazy("blocks")
    codex_rule = _lazy("codex_rule")
    local = _lazy("local")
    thebees_config = _lazy("thebees_config")
    report = {
        "redis": {"url": args.url, "ok": False},
        "config": {"path": thebees_config.config_path(), "exists": False, "ok": False},
        "seats": {},
        "state_dir": store.state_root(),
        "key_prefix": store.key_prefix(),
    }
    try:
        r = store.connect(args.url)
        info = r.info("server")
        report["redis"].update(ok=True, version=info.get("redis_version", "unknown"))
    except Exception as exc:  # noqa: BLE001
        report["redis"]["error"] = str(exc)

    cfg_path = thebees_config.config_path()
    report["config"]["exists"] = thebees_config._path_present(cfg_path)
    try:
        cfg = thebees_config.load(cfg_path)
        report["config"]["ok"] = True
        marked = thebees_config.blocks_for(cfg)
        for name, entry in sorted(cfg["seats"].items()):
            binary = seat_binary(entry)
            found = shutil.which(binary) if binary else None
            report["seats"][name] = {"kind": entry["kind"], "binary": binary, "found": bool(found), "path": found}
            report["seats"][name].update({key: entry[key] for key in ("endpoint", "profile") if key in entry})
            if name in marked:
                report["seats"][name]["blocked"] = [
                    {
                        "scope": key.scope, "name": key.name, "reason": mark.reason,
                        **({"model": key.partition} if key.scope == "plan" else {}),
                    }
                    for key, mark in marked[name]
                ]
        for name, (up, reason) in local.probe_all(cfg).items():
            if cfg["seats"][name].get("probe"):
                report["seats"][name]["probe"] = {"up": up, "reason": reason}
    except SystemExit as exc:
        report["config"]["error"] = str(exc)

    codex_seats = [seat for seat in report["seats"].values() if seat["kind"] == "codex"]
    if codex_seats:
        report["codex_rule"] = codex_rule.status(codex_seats[0]["path"])
        thebees_binary = shutil.which("thebees")
        if report["codex_rule"] != codex_rule.MISSING and codex_rule.legacy_thebees(thebees_binary):
            report["codex_rule"] = "unsafe: upgrade thebees"
        report["warnings"] = codex_rule.workspace_warnings(thebees_binary)
        if report["codex_rule"] != codex_rule.MISSING:
            report["codex_rule_scope"] = codex_rule.SCOPE

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        redis_line = f"ok (redis {report['redis'].get('version')})" if report["redis"]["ok"] else f"FAIL ({report['redis'].get('error')})"
        print(f"redis:   {redis_line}  [{args.url}]")
        cfg_note = "loaded" if report["config"]["exists"] else "built-in defaults"
        cfg_line = f"ok ({cfg_note})" if report["config"]["ok"] else f"FAIL ({report['config'].get('error')})"
        print(f"config:  {cfg_line}  [{cfg_path}]")
        print(f"prefix:  {report['key_prefix']}  state: {report['state_dir']}")
        if report["seats"]:
            print("seats:")
            for name, s in report["seats"].items():
                status = s["path"] if s["found"] else (f"not on PATH ({s['binary']})" if s["binary"] else "env THEBEES_SEAT_CMD")
                probe = f"  probe {'up' if s['probe']['up'] else 'down (' + s['probe']['reason'] + ')'}" if "probe" in s else ""
                target = f"  endpoint {s['endpoint']}" if "endpoint" in s else f"  profile {s['profile']}" if "profile" in s else ""
                print(f"  {name:<12} ({s['kind']:<6})  {status}{target}{probe}")
                for mark in s.get("blocked", ()):
                    reason = store.terminal_line(mark["reason"])
                    target = blocks.Key(mark["scope"], mark["name"], mark.get("model", "")).description
                    print(f"    Blocked ({target}). {reason} Run thebees unblock {name} to retry.")
        if "codex_rule" in report:
            print(f"codex rule: {report['codex_rule']}")
        if "codex_rule_scope" in report:
            print(report["codex_rule_scope"])
        for warning in report.get("warnings", ()):
            print(f"warning: {warning}")
    return 0 if report["redis"]["ok"] and report["config"]["ok"] else 1


# ---- rates -----------------------------------------------------------------

def resolved_model(cfg, entry):
    """A config model's id with its `*` filled in, or as written when the catalog cannot fill it."""
    thebees_config = _lazy("thebees_config")
    seats = entry.get("seats") or [None]
    try:
        return thebees_config.resolve_model(cfg, seats[0], entry["model"])
    except SystemExit:
        return entry["model"]


def rate_rows(cfg, role):
    rates = _lazy("rates")
    ratings = _lazy("ratings")
    thebees_config = _lazy("thebees_config")
    band = thebees_config.role_band(cfg, role) if role else None
    local_roles = set((cfg.get("local") or {}).get("roles") or ())
    rows = []
    for entry in cfg["models"]:
        index, seats = entry.get("index"), entry.get("seats") or []
        local = bool(seats) and all(cfg["seats"].get(seat, {}).get("local") for seat in seats)
        if band:
            if not thebees_config.role_allowed(entry, role) or index is None:
                continue
            if local and role in local_roles:
                if index > band["max"]:
                    continue
            elif not band["min"] <= index <= band["max"]:
                continue
        rows.append((resolved_model(cfg, entry), entry.get("effort"), index, seats, local, entry.get("cost_scale"), entry.get("roles")))
    if not role:
        listed = {row[0] for row in rows}
        rows += [(model, None, None, [], False, None, None) for model in {**rates.RATES, **cfg["rates"]} if model not in listed]
    found = ratings.load()
    table = [rate_row(cfg, found, *row) for row in rows]
    for row in table:
        better = ratings.beaten_by(row, table, check_roles=role is None)
        row["beaten_by"] = better and " ".join(filter(None, (better["model"], better["effort"])))
    return found, table


def rate_row(cfg, found, model, effort, index, seats, local, cost_scale=None, roles=None):
    rates = _lazy("rates")
    ratings = _lazy("ratings")
    rate = rates.Rate(0, 0, 0) if local else rates.lookup(model, cfg["rates"])
    rating = ratings.lookup(found, model, effort)
    task_usd = 0 if local else rating and rating.task_usd
    if not local and task_usd is not None and cost_scale is not None:
        scaled = task_usd * float(cost_scale)
        task_usd = scaled if math.isfinite(scaled) else None
    row = {
        "model": model, "effort": effort, "index": index, "rated": rating and rating.index, "seats": seats, "local": local,
        **(rate._asdict() if rate else dict.fromkeys(rates.Rate._fields)),
        "agent_100m": round(rates.agent_cost(rate), 2) if rate else None,
        "task_usd": task_usd,
    }
    if not local and cost_scale is not None:
        row["cost_scale"] = float(cost_scale)
    if roles:
        row["roles"] = list(roles)
    return row


def cheapest_first(row):
    """Local seats, then rated models by cost per benchmark task, then the rest by price per token."""
    cost = row["task_usd"]
    agent = row["agent_100m"]
    return not row["local"], cost is None, cost or 0, agent is None, agent or 0, -(row["index"] or 0), row["model"]


def rate_notes(row):
    if row["rated"] is not None and row["index"] is not None and round(row["rated"]) != round(row["index"]):
        yield f"config says {row['index']:g}, rated {row['rated']:g}"
    if row.get("cost_scale") is not None and row["cost_scale"] != 1:
        yield f"cost_scale {row['cost_scale']:g}"
    if row["beaten_by"]:
        yield f"beaten by {row['beaten_by']}"
    if row["seats"] and row["effort"] is None and row["rated"] is None:
        yield "no effort set"


def cell(value, form="{:g}", missing="-"):
    return missing if value is None else form.format(value)


def cmd_rates(args):
    rates = _lazy("rates")
    ratings = _lazy("ratings")
    thebees_config = _lazy("thebees_config")
    found, rows = rate_rows(thebees_config.load(), args.role)
    rows.sort(key=cheapest_first)
    if args.json:
        print(json.dumps({"as_of": rates.AS_OF, "ratings": found.source, "ratings_as_of": found.as_of, "rates": rows}))
        return 0
    print(f"USD per 1M tokens at API list price, {rates.AS_OF}. AGENT is 100M tokens of a long-lived worker (99% cached).")
    if found.models:
        print(f"RATED and TASK use {found.source or 'your ratings file'}, {found.as_of or 'undated'}. TASK is its cost per task in USD.")
    else:
        print(f"No ratings in {ratings.default_path()}. AGENT alone does not rank models: they use very different numbers of tokens.")
    print("\t".join(("MODEL", "EFFORT", "INDEX", "RATED", "TASK", "INPUT", "CACHED", "OUTPUT", "AGENT", "SEATS", "NOTES")))
    for row in rows:
        print("\t".join((
            row["model"], row["effort"] or "-", cell(row["index"]), cell(row["rated"]), "local" if row["local"] else cell(row["task_usd"], "{:.2f}"),
            *(cell(row[field], missing="?") for field in ("input", "cached", "output")),
            "local" if row["local"] else cell(row["agent_100m"], "{:.2f}", "?"),
            ",".join(row["seats"]) or "-", "; ".join(rate_notes(row)) or "-",
        )))
    return 0


# ---- argparse --------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="thebees",
        description="Durable Redis Streams rooms and multi-harness agent orchestration.",
        allow_abbrev=False,
    )
    default_url = store.default_url()
    parser.add_argument("--url", default=default_url, help=f"Redis URL (default {default_url})")
    parser.add_argument(
        "--room", type=store.room_arg,
        help=f"room name, or . for this git repository's name (default {store.default_room()})",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--version", action="version", version=f"thebees {__version__}")

    shared = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS, allow_abbrev=False)
    shared.add_argument("--json", action="store_true", help="machine-readable output")
    commands = parser.add_subparsers(dest="cmd")

    def command(name, help_text, *, agent=False, topic=False, aliases=()):
        options = commands.add_parser(name, aliases=aliases, parents=[shared], help=help_text, allow_abbrev=False)
        options.add_argument("--room", type=store.room_arg, default=argparse.SUPPRESS,
                             help="room name, or . for this git repository's name")
        if agent:
            options.add_argument("--as", dest="as_agent", type=store.ident, required=True, help="your agent id")
        if topic:
            options.add_argument("--topic", type=store.ident, help="only deliver messages with this exact topic")
        return options

    options = command("send", "publish a message to a room")
    options.add_argument("--from", dest="frm", type=store.ident, required=True, help="your agent id")
    options.add_argument(
        "--to", type=store.recipients, default="all",
        help="comma list of agent ids, @name (agent or group) and 'all' (default all)",
    )
    options.add_argument("--topic", type=store.ident, help="optional topic slug ([A-Za-z0-9._-]+)")
    options.add_argument("--reply-to", default="", help="message id you're replying to")
    options.add_argument(
        "--cc", type=store.recipients,
        help="also deliver to these ids or @names without waking them; they get it with their next wake",
    )
    options.add_argument(
        "--kind", default="msg",
        help="msg|question|verdict|done wake recipients; fyi|ack never wake; other kinds count as msg (default msg)",
    )
    options.add_argument("--sha", type=store.ident, help="with --kind verdict: the commit the verdict is on")
    options.add_argument("--status", choices=store.VERDICT_STATUSES, help="with --kind verdict: PASS or CHANGES_NEEDED")
    options.add_argument("--doing", help="also update your roster doing text in the same call")
    body = options.add_mutually_exclusive_group()
    body.add_argument("body", nargs="?", help="message text, or '-' / piped stdin")
    body.add_argument("--body-file", metavar="PATH", help="read the message from a regular UTF-8 file")

    options = command("done", "end thebees: post --kind done to all")
    options.add_argument(
        "--from", dest="frm", type=store.ident, default="coordinator", help="coordinator id (default coordinator)"
    )
    options.add_argument("body", nargs="?", help=f"summary, or '-' / piped stdin (default {DONE_SUMMARY!r})")

    options = command("stop", "retire one worker and leave the rest of the room running")
    options.add_argument("agent", type=store.ident, help="member id to stop")
    options.add_argument("reason", nargs="?", help="why, recorded in the worker's stop file")
    options.add_argument(
        "--from", dest="frm", type=store.ident, default="coordinator", help="sender id (default coordinator)"
    )

    options = command("logs", "list or show worker stdout/stderr logs (no Redis needed)", aliases=("log",))
    options.add_argument("agent", nargs="?", type=store.ident, help="worker id (omit to list available logs)")
    options.add_argument("-n", type=store.non_negative_int, default=50, help="last N lines (default 50)")
    options.add_argument("-f", "--follow", action="store_true", help="keep printing as the log grows")

    command("poll", "read new messages addressed to you (non-blocking)", agent=True, topic=True)
    options = command("wait", "block until a message addressed to you arrives", agent=True, topic=True)
    options.add_argument("--timeout", type=float, default=30.0, help="seconds (default 30)")
    options.add_argument("--reply-to", type=store.ident, help="only wake on replies to this id")
    options.add_argument(
        "--kind", type=store.kinds, default=(),
        help="only take posts of these kinds and skip the rest, a comma list such as done,question,system",
    )
    options.add_argument(
        "--wake-kinds", type=store.kinds, default=(),
        help="wake only on these kinds and hold the rest for the next wake (default msg,question,verdict,done)",
    )

    options = command("tail", "show recent messages without moving your cursor")
    options.add_argument("-n", type=int, default=20)
    options.add_argument("--archive", type=store.archive_id, help="read an archived room (<room>:<epoch-ms>)")
    options = command("history", "print the first N posts of a room, oldest first")
    options.add_argument("-n", type=int, default=1000)
    options.add_argument("--archive", type=store.archive_id, help="read an archived room (<room>:<epoch-ms>)")
    options = command("watch", "live-follow all messages in a room (read-only observer)", topic=True)
    options.add_argument("-n", type=int, default=10, help="show last N for context before following (default 10)")

    options = command("search", "find posts by text, newest N shown oldest first")
    options.add_argument("term", help="text to find in post bodies and topics (case-insensitive)")
    options.add_argument("--agent", type=store.ident, help="only posts this agent sent or that name it or its groups")
    options.add_argument("--regex", action="store_true", help="read TERM as a Python regular expression")
    options.add_argument("-n", type=store.positive_int, default=20, help="newest N matches (default 20)")
    options.add_argument("--archive", type=store.archive_id, help="search an archived room (<room>:<epoch-ms>)")
    options = command("notes", "show or replace your notes, which a restarted session gets back", agent=True)
    body = options.add_mutually_exclusive_group()
    body.add_argument("body", nargs="?", help="new notes, or '-' for stdin; omit to print them")
    body.add_argument("--body-file", metavar="PATH", help="read the new notes from a regular UTF-8 file")
    body.add_argument("--clear", action="store_true", help="delete your notes")

    options = command("thread", "print the full reply_to thread containing a message id")
    options.add_argument("id", type=store.ident, help="a message id somewhere in the thread")
    command("inbox", "peek unread directed messages or questions; cursor untouched", agent=True)

    options = command("prune", "trim a room to the newest --keep messages (destructive, guarded)")
    options.add_argument("--keep", type=store.positive_int, default=5000, help="messages to keep (default 5000)")
    options.add_argument("--force", action="store_true", help="trim even if it drops unread for lagging agents")

    options = command("room", "room upkeep: `thebees room roll OLD NEW` moves a busy room's people into a fresh one")
    options.add_argument("action", choices=("roll",))
    options.add_argument("old", type=store.ident, help="the room to roll")
    options.add_argument("new", type=store.ident, help="the fresh room's name")
    options = command("stats", "posts, wakes, bytes and acknowledgment share per seat over the last --hours")
    options.add_argument("--hours", type=store.idle_hours, default=24.0, help="window in hours (default 24)")
    options = command("rooms", "list live rooms (and sweep idle ones); --archived lists archives")
    options.add_argument("--archived", action="store_true", help="list archived rooms instead")
    options = command("archive", "archive a room (--room R) or sweep idle rooms (--idle-hours N)")
    options.add_argument(
        "--idle-hours", type=store.idle_hours,
        help="archive every room idle longer than N hours with nobody present (0 disables)",
    )
    options.add_argument("--force", action="store_true", help="archive even though members are present")
    options = command("unarchive", "restore an archived room (refuses if live name is taken)")
    options.add_argument("archive_id", type=store.archive_id, help="<room>:<epoch-ms> from `thebees rooms --archived`")
    options = command("clear", "delete a room and every key of it now (destructive, guarded)")
    options.add_argument("--force", action="store_true", help="clear even though members are present")

    options = command("join", "register presence and set cursor to now (or the start with --replay)", agent=True)
    options.add_argument("--replay", action="store_true", help="start cursor at the beginning of the room")
    options.add_argument("--group", action="append", type=store.ident, help="join group NAME (repeatable); reached as @NAME")
    for field in store.MEMBER_FIELDS:
        options.add_argument(f"--{field}", help=f"record this member's {field} for the roster")
    command("agents", "list agents currently present in a room")

    options = command("state", "set your roster state, doing line, or model", agent=True)
    options.add_argument("state", nargs="?", choices=("working", "waiting", "blocked", "retired"))
    options.add_argument("--doing", help="one line on what you are doing now, shown on the board")
    options.add_argument("--model", help="update this member's model shown on the board and roster")
    options = command("verify", "mark a member's work as verified, so its track counts it as done")
    options.add_argument("agent", type=store.ident, help="member id")
    options.add_argument("--undo", action="store_true", help="clear the mark")
    options = command("usage", "add one turn's token usage to your roster totals", agent=True)
    options.add_argument("--tokens-in", type=int, default=0, help="fresh input tokens (not served from prompt cache)")
    options.add_argument("--tokens-cached", type=int, default=0, help="input tokens read from the prompt cache")
    options.add_argument("--tokens-out", type=int, default=0)
    options.add_argument("--cost", type=float, help="USD for this turn, when reported")
    command("title", "print or set the room title").add_argument("text", nargs="?")
    options = command("goal", "print or set the room overview goal headline and optional subtitle")
    options.add_argument("text", nargs="?", help="short bold goal headline shown in the board Overview")
    options.add_argument("--subtitle", help="optional one-line summary shown beside the goal headline")
    options.add_argument("--clear", action="store_true", help="clear the room goal and subtitle")
    options = command("roster", "list members with role, model, state, groups and presence")
    options.add_argument("--archive", type=store.archive_id, help="read an archived room (<room>:<epoch-ms>)")

    command("unblock", "remove the seat and quota pool block marks").add_argument("seat")
    options = command("local", "show or set the room's local inference mode: prefer, only or off")
    options.add_argument("mode", nargs="?", choices=("prefer", "only", "off"), help="omit to show the mode, seats and free slots")
    options = command("ultra", "show or set the room's ULTRA COOK ambition mode: on or off")
    options.add_argument("mode", nargs="?", choices=("on", "off"), help="omit to show the current mode")

    options = command("headroom", "show each seat's spare quota, refresh live caches, wrap a status line (tee) or detect local servers")
    options.add_argument(
        "action", nargs="?", choices=("tee", "detect", "refresh"),
        help="refresh: refresh cloud seats live; tee: cache a status line's rate limits; detect: read-only inventory",
    )
    options.add_argument("--scores", action="store_true", help="print one JSON object of seat scores, as a picker does")
    options.add_argument("--cloud-only", action="store_true", help="report: leave out local seats, with no Redis connection or server probe")
    options.add_argument("--refresh", action="store_true", help="report: read every cloud seat live first, then print as usual")
    options.add_argument("--pick", metavar="ROLE", help="print the seat a spawn would choose for this role")
    options.add_argument("--track", help="pick: track title, for cross-vendor verifier picking")
    options.add_argument("--lens", help="pick: verifier lens name or path to .md file")
    options.add_argument("--account", help="tee: the Claude account the status line belongs to (default: from CLAUDE_CONFIG_DIR)")
    options.add_argument("--if-older", type=float, metavar="MINUTES", help="refresh: skip seats with a reading newer than MINUTES old")

    options = command("spawn", "pick a seat, join a member, post its brief and start its worker")
    options.add_argument("--as", dest="agent", type=store.ident, required=True, help="member id")
    options.add_argument("--harness", help="seat name from config; omit to pick by role band and quota")
    options.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    options.add_argument("--model")
    options.add_argument("--role", default=None)
    options.add_argument("--lens", help="verifier lens name or path to .md file")
    options.add_argument(
        "--no-snapshot", action="store_true",
        help="skip git workspace snapshot on read-only prompt seats (e.g. plan review)",
    )
    options.add_argument(
        "--blind", action="store_true",
        help="withhold group and `all` room chatter from this member (auto-enabled by panel spawn)",
    )
    options.add_argument("--track", help="title of the track this member works on; the hive draws one cell per track")
    options.add_argument("--group", action="append", type=store.ident)
    options.add_argument("--workspace")
    options.add_argument("--brief", help="file with the member's brief, or - for stdin")
    options.add_argument("--from", dest="frm", type=store.ident, default="coordinator", help="who posts the brief")
    options.add_argument("--base", help="ref the member's work starts from; read-only seats see commits since it")
    options.add_argument(
        "--ultra", action="store_true",
        help="enable ULTRA COOK ambition mode for this spawn (auto-enabled in ultra rooms)",
    )

    options = command("restart", "stop a waiting worker and respawn it in place with its recorded flags")
    options.add_argument("agent", type=store.ident, help="member id to restart")
    options.add_argument(
        "--force", action="store_true", help="restart even if the seat is not waiting (or its pid is stale)",
    )
    options.add_argument(
        "--timeout", type=float, default=15.0,
        help="seconds to wait for the old worker to exit after SIGTERM (default: 15)",
    )
    options.add_argument(
        "--confirm-timeout", type=float, default=60.0,
        help="seconds to wait for the respawned worker to report ready (default: 60)",
    )
    options.add_argument(
        "--workspace", help="override the worker's recorded workspace directory",
    )

    options = command("verdicts", "show verifier verdicts and quorum status for a commit or plan")
    options.add_argument("--sha", help="commit SHA (7-40 hex chars) or plan target id")
    options.add_argument("--track", help="only include verifiers on this track")
    options.add_argument("--archive", type=store.archive_id, help="read an archived room (<room>:<epoch-ms>)")

    options = command("run", "one-shot headroom-routed invocation across any configured seat (no Redis required)")
    options.add_argument("prompt", nargs="?", help="prompt text, or '-' for stdin; omit when piping stdin or using --prompt-file")
    options.add_argument("--prompt-file", metavar="PATH", help="read prompt from PATH (or '-' for stdin)")
    options.add_argument("--role", default=None, help="role band for seat picking (default: worker, or verifier-lite with --lens)")
    options.add_argument("--lens", help="verifier lens name or .md path (implies --readonly and enforces lens min_role)")
    options.add_argument("--harness", help="explicit seat override (omit to pick via headroom)")
    options.add_argument("--model", help="explicit model override")
    options.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    options.add_argument("--workspace", "--cwd", dest="workspace", default=".", help="working directory for the child CLI (default: .)")
    options.add_argument("--base", help="git base ref for read-only snapshot seats")
    options.add_argument("--readonly", action="store_true", help="enforce read-only sandbox and tool lockdown")
    options.add_argument("--no-snapshot", action="store_true", help="skip workspace snapshot on tool-less read-only seats")
    options.add_argument("--system-prompt", help="optional system prompt text")
    options.add_argument("--system-prompt-file", metavar="PATH", help="read optional system prompt from PATH")
    options.add_argument("--timeout", type=float, default=900.0, help="timeout in seconds (default: 900)")
    options.add_argument("--cloud-only", action="store_true", help="skip local servers and Redis when picking seat")
    options.add_argument("--track", help="optional track title for cross-vendor verifier picking")
    options.add_argument("--mark-gate-sha", metavar="SHA", help="write PR review-gate marker for 40-hex SHA if output passes gate")
    options.add_argument("--dry-run", action="store_true", help="print picked seat and command argv without running")

    options = command("lenses", "list built-in and user verifier lenses (no Redis needed)")
    options.add_argument("--lenses-dir", help="user lenses directory (default: $THEBEES_LENSES_DIR or ~/.config/thebees/lenses)")

    options = command("panel-check", "deterministic preflight check for diff or plan review (no Redis needed)")
    options.add_argument("--base", help="base git ref for merge-base diff (default: main or master)")
    options.add_argument("--workspace", default=".", help="git workspace directory (default: .)")
    options.add_argument("--diff-file", help="unified diff file to analyze instead of git diff")
    options.add_argument("--plan", help="plan markdown file to analyze instead of diff")
    options.add_argument("--min-lenses", type=store.positive_int, default=2, help="fewest lenses a code diff gets (default 2)")

    from thebees import panel_cmd
    options = command("panel", "preflight, spawn, reverify or clean a verifier panel")
    panel_cmd.add_arguments(options)

    from thebees import queens
    options = command("queens", "coordinate across engineers via a hosted Queens mesh hub (no Redis needed)")
    queens.add_arguments(options)

    options = command("mutate", "run diff-scoped guard mutations in isolated scratch copies (no Redis needed)")
    options.add_argument("--workspace", default=".", help="git repository root to mutate (default: .)")
    options.add_argument("--base", help="base git ref for merge-base diff (default: main or master)")
    options.add_argument("--path", action="append", help="restrict mutations to this repo-relative path (repeatable)")
    options.add_argument("--max", type=store.positive_int, default=12, help="maximum mutants to run (default: 12)")
    options.add_argument("--timeout", type=float, default=60.0, help="seconds per test run before SIGKILL (default: 60)")
    options.add_argument("--quiet", action="store_true", help="suppress unsandboxed warning and stderr progress")

    options = command("worker", "run one headless worker loop (usually launched by `thebees spawn`)")
    options.add_argument("agent", type=store.ident)
    options.add_argument("harness", help="seat name from the thebees config")
    options.add_argument("--model")
    options.add_argument("--effort")
    options.add_argument("--workspace")

    options = command("board", "open the terminal TUI board (or room picker when --room is omitted)")
    options.add_argument("--archived", action="store_true", help="open the room picker on the archived rooms view")
    options.add_argument("--archive", type=store.archive_id, help="open one archived room read-only (<room>:<epoch-ms>)")
    options.add_argument("--bell", action="store_true", help="ring terminal bell on questions, worker alerts, and done")
    options = command("view", "open the board with a roster view for this run: hive fills the screen")
    options.add_argument("view", choices=VIEWS)
    options.add_argument("--archive", type=store.archive_id, help="open one archived room read-only (<room>:<epoch-ms>)")
    options.add_argument("--bell", action="store_true", help="ring terminal bell on questions, worker alerts, and done")
    options = command("office", "install, uninstall, or launch the optional 3D walkable office addon")
    options.add_argument("office_action", nargs="?", choices=("install", "uninstall"), default=None,
                         help="install or uninstall the optional 3D office addon (omit to install if needed and launch)")
    options.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    options.add_argument("--port", type=int, default=8766, help="bind port (default: 8766; falls back if busy)")
    options.add_argument("--demo", action="store_true", help="start on an interactive 3-room demo floor")
    options.add_argument("--no-open", action="store_true", help="print the URL without opening a browser tab")
    options = command("rates", "list model prices per token, lowest first (no Redis needed)")
    options.add_argument("--role", help="only models in this role's band")
    options = command("ratings", "fetch benchmark ratings into your private ratings file (no Redis needed)")
    options.add_argument("action", choices=("fetch",))
    command("doctor", "check Redis connectivity, config file and seat binaries")
    options = command("gc", "reclaim orphaned panel worktrees, stale shared build caches, and old room state")
    options.add_argument("--dry-run", action="store_true", help="preview what would be removed without deleting anything")
    options.add_argument("--max-age", type=float, default=None, help="age threshold in days for caches and logs (default: build_cache.max_age_days or 14)")
    options.add_argument("--all-caches", action="store_true", help="remove all unused shared build caches regardless of age")
    options.add_argument("--panels", action="store_true", help="clean unreferenced panel-wt-* worktrees")
    options.add_argument("--caches", action="store_true", help="clean stale shared build caches")
    options.add_argument("--logs", action="store_true", help="clean archived/inactive room state directories older than --max-age")
    options.add_argument("--force", action="store_true", help="allow offline panel/log cleanup when Redis is unreachable")
    options = command("init", "write a starter config for the harnesses found on PATH")
    options.add_argument("--force", action="store_true", help="overwrite an existing config")
    options.add_argument(
        "--link-skills", action="store_true", help="symlink the bundled skills into your harness skills directories"
    )
    options.add_argument("--codex-rule", action="store_true", help="allow thebees room commands outside the Codex sandbox")
    options.add_argument(
        "--queens-hooks",
        action="store_true",
        help="install Queens auto-notification hooks (Claude, agy) and OMP push extension",
    )
    options = command(
        "selfupdate", "pull the latest commits from git and rebuild thebees (no Redis needed)", aliases=("self-update",),
    )
    options.add_argument("--repo", help="path to the local thebees git checkout (default: detected from install metadata)")
    options.add_argument("--check", action="store_true", help="fetch and report available updates without pulling or rebuilding")
    return parser


DISPATCH = {
    "room": cmd_room,
    "stats": cmd_stats,
    "send": cmd_send,
    "done": cmd_done,
    "stop": cmd_stop,
    "poll": cmd_poll,
    "wait": cmd_wait,
    "tail": cmd_tail,
    "history": cmd_history,
    "watch": cmd_watch,
    "thread": cmd_thread,
    "search": cmd_search,
    "notes": cmd_notes,
    "inbox": cmd_inbox,
    "prune": cmd_prune,
    "rooms": cmd_rooms,
    "archive": cmd_archive,
    "unarchive": cmd_unarchive,
    "clear": cmd_clear,
    "join": cmd_join,
    "agents": cmd_agents,
    "state": cmd_state,
    "usage": cmd_usage,
    "verify": cmd_verify,
    "verdicts": cmd_verdicts,
    "title": cmd_title,
    "goal": cmd_goal,
    "ultra": cmd_ultra,
    "roster": cmd_roster,
    "local": lambda r, args: _lazy("local").cmd_local(r, args),
}


OPTIONS_WITH_VALUE = (
    "--url", "--room", "--account", "--pick", "--track", "--if-older", "--lens",
    "--workspace", "--base", "--path", "--max", "--timeout",
)


def split_tail_command(argv):
    """Split `-- CMD ARGS...` for verbs that wrap an external command (`headroom tee`, `mutate`).

    Splits only at the first `--`, so literal `--` inside `CMD ARGS...` is preserved verbatim."""
    if "--" not in argv:
        return argv, []
    cut, words, i = argv.index("--"), [], 0
    while i < cut:
        if argv[i] in OPTIONS_WITH_VALUE:
            i += 1
        elif not argv[i].startswith("-"):
            words.append(argv[i])
        i += 1
    if words[:2] == ["headroom", "tee"] or words[:1] == ["mutate"]:
        return argv[:cut], argv[cut + 1:]
    return argv, []


split_tee_command = split_tail_command


def _uses_room(args):
    if args.cmd in (
        "doctor", "gc", "init", "selfupdate", "self-update", "rates", "ratings",
        "rooms", "board", "view", "office", "unarchive", "room", "panel-check", "lenses", "mutate", "queens", "run",
    ):
        return False
    if args.cmd == "panel" and getattr(args, "panel_action", None) == "check":
        return False
    if getattr(args, "archive", None) or getattr(args, "idle_hours", None) is not None:
        return False
    if args.cmd in ("logs", "log"):
        return args.agent is not None or bool(os.environ.get("THEBEES_ROOM"))
    return True


BLIND_BLOCKED_CMDS = ("tail", "history", "search", "thread", "watch", "logs", "log", "board", "view")


def _blind_candidate_rooms(r, args):
    rooms = []
    archive = getattr(args, "archive", None)
    archive_room = archive.rsplit(":", 1)[0] if isinstance(archive, str) and ":" in archive else None
    for candidate in (getattr(args, "room", None), archive_room, store.env_room()):
        if candidate and candidate not in rooms:
            rooms.append(candidate)
            moved = store.moved_to(r, candidate)
            if moved and moved not in rooms:
                rooms.append(moved)
    return rooms


def _refuse_if_blind(r, args):
    worker_agent = args.worker_agent
    if not worker_agent:
        return None
    if any(r.hget(store.k_member(room, worker_agent), "blind") == "1" for room in _blind_candidate_rooms(r, args)):
        print(
            f"thebees {args.cmd}: {worker_agent} is in blind review mode and cannot read room chatter; "
            "use `thebees poll` for posts addressed to you",
            file=sys.stderr,
        )
        return 2
    return None


def _refuse_pre_connect_if_blind(args):
    if not args.worker_agent or args.cmd not in BLIND_BLOCKED_CMDS:
        return None
    try:
        r = store.connect(args.url)
    except Exception as exc:  # noqa: BLE001
        print(
            f"thebees {args.cmd}: cannot reach Redis at {args.url}: {exc}",
            file=sys.stderr,
        )
        return 3
    return _refuse_if_blind(r, args)


def _worker_scope_error(args):
    scoped = (*_lazy("codex_rule").VERBS, "inbox")
    if args.worker_agent is None or args.cmd not in scoped:
        return None
    if not args.room_given and not os.environ.get("THEBEES_ROOM"):
        return "workers need --room or THEBEES_ROOM"
    identity = args.frm if args.cmd == "send" else getattr(args, "as_agent", args.worker_agent)
    if identity != args.worker_agent:
        return "worker identity must match THEBEES_AGENT"
    return None


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "climb":
        from thebees import climb_cmd
        return climb_cmd.dispatch(raw_argv[1:])
    argv, tail = split_tail_command(raw_argv)
    args = build_parser().parse_args(argv)
    args.tail = tail
    if args.cmd == "headroom" and args.action == "tee":
        from thebees import headroom
        return headroom.run(args)  # before anything that can exit: it runs someone's status line
    args.room_given = args.room is not None

    if args.cmd is None:
        if not args.json and sys.stdin.isatty() and sys.stdout.isatty():
            args.cmd = "board"
        else:
            args.cmd = "rooms"
            args.archived = False

    args.worker_agent = store.worker_agent_env() or None
    if error := _worker_scope_error(args):
        print(f"thebees {args.cmd}: {error}", file=sys.stderr)
        return 2
    if args.cmd in ("stop", "done", "office"):
        from thebees import spawn
        if (refused := spawn.refuse_if_worker(args.cmd)) is not None:
            return refused
    if not args.room_given and _uses_room(args):
        args.room = store.env_room()

    _maybe_trigger_auto_gc(args)

    if args.cmd == "ratings":
        from thebees import ratings_fetch
        return ratings_fetch.run(_lazy("thebees_config").load())
    if args.cmd == "lenses":
        from thebees import lenses
        return lenses.cmd_lenses(args)
    if args.cmd == "panel-check":
        from thebees import panel
        return panel.cmd_panel_check(args)
    if args.cmd == "panel":
        from thebees import panel_cmd
        return panel_cmd.cmd_panel(args)
    if args.cmd == "queens":
        from thebees import queens
        return queens.cmd_queens(args)
    if args.cmd == "mutate":
        from thebees import mutate
        return mutate.cmd_mutate(args)
    if args.cmd == "rates":
        return cmd_rates(args)
    if args.cmd == "doctor":
        return cmd_doctor(args)
    if args.cmd == "gc":
        from thebees import gc
        return gc.run_gc(args)
    if args.cmd == "unblock":
        return cmd_unblock(args)
    if args.cmd in ("logs", "log"):
        if (refused := _refuse_pre_connect_if_blind(args)) is not None:
            return refused
        return cmd_logs(args)
    if args.cmd == "init":
        from thebees import setup
        return setup.run_init(args)
    if args.cmd in ("selfupdate", "self-update"):
        from thebees import selfupdate
        return selfupdate.run(args)
    if args.cmd == "headroom":
        from thebees import headroom
        return headroom.run(args)
    if args.cmd == "run":
        from thebees import run_cmd
        return run_cmd.cmd_run(args)
    if args.cmd == "spawn":
        from thebees import spawn
        return spawn.run_spawn(args)
    if args.cmd == "restart":
        from thebees import spawn
        return spawn.run_restart(args)
    if args.cmd == "worker":
        from thebees import worker
        return worker.run_worker(args)
    if args.cmd in ("board", "view"):
        if (refused := _refuse_pre_connect_if_blind(args)) is not None:
            return refused
        from thebees import board
        return board.run_board(args)
    if args.cmd == "office":
        from thebees import office_addon
        return office_addon.run_office_command(args)

    try:
        r = store.connect(args.url)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"thebees: cannot reach Redis at {args.url}: {exc}\n")
        sys.stderr.write("  run `thebees doctor` or start Redis locally\n")
        return 3
    if _uses_room(args) and args.cmd not in ROOM_SCOPED_ADMIN:
        _follow_move(r, args)
    if args.cmd in BLIND_BLOCKED_CMDS and (refused := _refuse_if_blind(r, args)) is not None:
        return refused
    return DISPATCH[args.cmd](r, args)


# Commands that act on the named room itself, so they never follow a roll to its successor.
ROOM_SCOPED_ADMIN = ("archive", "clear", "prune")
_AUTO_GC_SKIP_CMDS = frozenset({
    "gc", "worker", "queens", "headroom", "ratings", "lenses", "init", "selfupdate", "self-update",
})


def _maybe_trigger_auto_gc(args):
    """Cheap stat-gated trigger (~0.05ms hot path) that spawns background `thebees gc` at most once per 24h."""
    if args.worker_agent or args.cmd in _AUTO_GC_SKIP_CMDS:
        return
    if os.environ.get("THEBEES_IN_AUTO_GC") == "1":
        return
    if os.environ.get("THEBEES_AUTO_GC", "").strip().lower() in ("0", "false", "no", "off"):
        return
    if "PYTEST_CURRENT_TEST" in os.environ or "unittest" in sys.modules:
        return
    raw_interval = os.environ.get("THEBEES_AUTO_GC_INTERVAL", "").strip()
    interval = 86400.0
    if raw_interval:
        try:
            interval = float(raw_interval)
        except ValueError:
            interval = 86400.0
    if not math.isfinite(interval) or interval <= 0:
        return
    try:
        stamp = os.path.join(store.state_root(), ".last-auto-gc")
        if (time.time() - os.stat(stamp).st_mtime) < interval:
            return
    except OSError:
        pass
    from thebees import gc
    gc.maybe_spawn_auto_gc(url=getattr(args, "url", None))


def _follow_move(r, args):
    target = store.moved_to(r, args.room)
    if target != args.room:
        print(f"thebees {args.cmd}: room {args.room} moved to {target}; using {target}", file=sys.stderr)
        args.room = target


if __name__ == "__main__":
    sys.exit(main())
