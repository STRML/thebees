"""Everything thebees keeps in Redis.

A room is one stream of posts plus a few keys per member. This module names those keys, validates what goes into
them, decides who receives a post, and manages the roster and the room's lifecycle.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

# Used when neither a flag nor the environment says otherwise.
DEFAULT_URL = "redis://127.0.0.1:6379/0"
DEFAULT_ROOM = "main"
DEFAULT_PREFIX = "thebees"
DEFAULT_STALL_MINUTES = 15
STALL_ALERT_TOPIC = "stall-alert"
SEAT_CRASH_TOPIC = "seat-crash"
SEAT_RECOVERY_TOPIC = "seat-recovery"
FAILURE_FIELDS = ("failure_id", "failure_at", "failure_kind", "failure_reason")
STALL_MEMBER_FIELDS = ("role", "state", "harness", "finished_id", *FAILURE_FIELDS)

# Seconds the client waits on the socket before it declares the server unreachable.
SOCKET_TIMEOUT = 5
# Longest single blocking read, in ms. It has to end well inside SOCKET_TIMEOUT.
BLOCK_CHUNK_MS = 1000
# Seconds a member still counts as present after its last sign of life.
PRESENCE_TTL = 90
# Number of newest entries searched for recent posts on one topic.
TOPIC_SCAN_CAP = 1000
# Batch hint for Redis SCAN; default (10) causes hundreds of round trips on a populated db.
SCAN_COUNT = 5000
ECHO = "echo"
SESSION_FIELDS = ("session_kind", "session_dir", "session_file", "session_pid", "session_model")
# Journaled omp compaction calls already in a member's totals (`file:id` keys, JSON); rolls carry it with them.
OMP_COMPACTIONS_COUNTED = "omp_compactions_counted"
PRIVATE_FIELDS = (
    "replay_floor", "backlog_floor", "auto_seat", "failover_at", "lens_needs_tools", "no_snapshot",
    "blind", "spawn_base", "spawn_coordinator", "worker_pid", "ultra", OMP_COMPACTIONS_COUNTED, *SESSION_FIELDS,
)
ULTRA_MODE_FIELD = "ultra_mode"
GOAL_FIELD = "goal"
GOAL_SUBTITLE_FIELD = "goal_subtitle"
SPAWN_BACKLOG = 20
BACKLOG_PAGE_SIZE = 100
MEMBER_CONTEXT_SCAN_CAP = 2000
NOTES_MAX_BYTES = 16 * 1024

# A post with this body tells its recipients to stop.
SHUTDOWN = "__SHUTDOWN__"
# Exit statuses of a read: posts delivered, nothing for this agent, told to stop.
RC_DELIVERED = 0
RC_NONE = 10
RC_SHUTDOWN = 11

# Kinds reserved for `thebees worker`: "auto" when a seat ended without posting, "echo" when replying to auto posts.
WORKER_KINDS = ("auto", ECHO)
MEMBER_FIELDS = ("role", "track", "harness", "model", "workspace", "conversation")

MAX_RETAIN_DAYS = 3650  # ten years; keeps EXPIRE inside Redis's range
MAX_IDLE_HOURS = 87600  # ten years

_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_RECIPIENT_RE = re.compile(r"^@?[A-Za-z0-9._-]+$")
ARCHIVE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+:[0-9]+$")


# ---- settings from the environment ----------------------------------------

def default_url():
    return os.environ.get("THEBEES_REDIS_URL") or DEFAULT_URL


def default_room():
    return os.environ.get("THEBEES_ROOM") or DEFAULT_ROOM


def key_prefix():
    raw = os.environ.get("THEBEES_KEY_PREFIX") or DEFAULT_PREFIX
    if not _ID_RE.fullmatch(raw):
        sys.stderr.write(f"thebees: THEBEES_KEY_PREFIX={raw!r} must match [A-Za-z0-9._-]+\n")
        raise SystemExit(2)
    return raw


def worker_agent_env():
    """Return the active worker identity from THEBEES_AGENT or legacy SWARM_AGENT, or empty string."""
    return os.environ.get("THEBEES_AGENT") or os.environ.get("SWARM_AGENT") or ""


def account_state_root():
    """Primary account-wide state directory (blocks, headroom caches) independent of Redis THEBEES_KEY_PREFIX."""
    if os.environ.get("THEBEES_STATE_DIR"):
        return os.path.abspath(os.environ["THEBEES_STATE_DIR"])
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(xdg, "thebees")


def account_state_roots():
    """Primary account-wide state root plus legacy `<xdg>/swarm` on read when `THEBEES_STATE_DIR` is unset."""
    primary = account_state_root()
    if os.environ.get("THEBEES_STATE_DIR"):
        return (primary,)
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    legacy = os.path.join(xdg, "swarm")
    try:
        if os.path.realpath(legacy) == os.path.realpath(primary):
            return (primary,)
    except OSError:
        pass
    return (primary, legacy)


def state_root():
    """Worker state directory: one isolated root per Redis prefix.

    `thebees` keeps `$XDG_STATE_HOME/thebees` and `swarm` keeps its pre-migration `$XDG_STATE_HOME/swarm`. Every
    other prefix gets `<xdg>/thebees-prefixes/<lowercased-prefix>-<sha256[:12]>`: a sibling of `thebees` (so a
    default-prefix room named `prefixes` cannot collide with it) whose hash keeps `team` and `Team` apart on a
    case-insensitive filesystem. The label is truncated to 64 characters, so the name stays under `NAME_MAX`.
    `THEBEES_STATE_DIR` overrides all of them."""
    if os.environ.get("THEBEES_STATE_DIR"):
        return os.path.abspath(os.environ["THEBEES_STATE_DIR"])
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    prefix = key_prefix()
    if prefix == DEFAULT_PREFIX:
        return os.path.join(xdg, "thebees")
    if prefix == "swarm":
        return os.path.join(xdg, "swarm")
    if prefix in (".", ".."):
        raise SystemExit(f"thebees: THEBEES_KEY_PREFIX={prefix!r} cannot be a state directory name")
    digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
    return os.path.join(xdg, "thebees-prefixes", f"{prefix.lower()[:64]}-{digest}")


def legacy_state_root():
    """Pre-migration `<xdg>/swarm` root for legacy `swarm` workers, or None when it is the primary root or overridden."""
    if os.environ.get("THEBEES_STATE_DIR"):
        return None
    xdg = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    legacy = os.path.join(xdg, "swarm")
    try:
        if os.path.realpath(legacy) == os.path.realpath(state_root()):
            return None
    except OSError:
        pass
    return legacy


def room_file(room, name):
    return os.path.join(state_root(), room, name)


# ---- room names ------------------------------------------------------------

# A --room value meaning "the repository I am standing in".
REPO_ROOM = "."


def _git_common_dir():
    command = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _repo_name():
    """The main working tree's basename, shared by all of its worktrees; the current directory's outside git."""
    common = _git_common_dir()
    if not common:
        return os.path.basename(os.getcwd())
    if os.path.basename(common) == ".git":
        return os.path.basename(os.path.dirname(common))
    return os.path.basename(common).removesuffix(".git")


def sanitize_room(name):
    """A directory name as a room name that is also safe as a path component."""
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", name).strip("-")
    return DEFAULT_ROOM if slug in ("", ".", "..") else slug


def resolve_room(value):
    return sanitize_room(_repo_name()) if value == REPO_ROOM else value


# ---- key layout ------------------------------------------------------------

def _key(kind, *parts, prefix=None):
    """`<prefix>:<kind>:<part>...`. Parts are joined untouched, so '' and '*' work for slicing and scanning."""
    return ":".join(map(str, (prefix or key_prefix(), kind, *parts)))


def k_stream(room, prefix=None):
    return _key("stream", room, prefix=prefix)


def k_cursor(room, agent, prefix=None):
    return _key("cursor", room, agent, prefix=prefix)


def k_presence(room, agent, prefix=None):
    return _key("presence", room, agent, prefix=prefix)


def k_member(room, agent, prefix=None):
    return _key("member", room, agent, prefix=prefix)


def k_groups(room, agent, prefix=None):
    return _key("groups", room, agent, prefix=prefix)


def k_meta(room, prefix=None):
    return _key("meta", room, prefix=prefix)


def k_notes(room, agent, prefix=None):
    return _key("notes", room, agent, prefix=prefix)


def k_moved(room, prefix=None):
    return _key("moved", room, prefix=prefix)


def k_ancestors(room, prefix=None):
    return _key("ancestors", room, prefix=prefix)


def room_ancestors(r, room, prefix=None):
    """Set of predecessor room names rolled into `room` (permanent ancestors plus live legacy redirects)."""
    p = prefix or key_prefix()
    ancestors = set(r.smembers(k_ancestors(room, p)))
    moved_prefix = k_moved("", p)
    for key in r.scan_iter(match=moved_prefix + "*", count=SCAN_COUNT):
        old = key[len(moved_prefix):]
        if old and old not in ancestors and moved_to(r, old, prefix=p) == room:
            ancestors.add(old)
    return ancestors


def claim_panel_owner(r, room, owner, prefix=None):
    """Atomically claim `panel_owner` on `room` if unset, returning the recorded owner id."""
    meta_key = k_meta(room, prefix)
    r.hsetnx(meta_key, "panel_owner", owner)
    return r.hget(meta_key, "panel_owner")


def k_spawn_lock(room, prefix=None):
    return _key("lock", "spawn", room, prefix=prefix)


def k_pool_lock(pool, prefix=None):
    return _key("lock", "pool", pool, prefix=prefix)


def archive_prefix(prefix=None):
    """Leading text of every archived key; the archive id and the original key follow it."""
    return _key("archived", "", prefix=prefix)


def archive_room_name(aid):
    return aid.rsplit(":", 1)[0]


def archive_key(aid, live_key, prefix=None):
    return f"{archive_prefix(prefix)}{aid}:{live_key}"


def archive_stream(aid, prefix=None):
    return archive_key(aid, k_stream(archive_room_name(aid), prefix), prefix)


def archive_meta(aid, prefix=None):
    return archive_key(aid, k_meta(archive_room_name(aid), prefix), prefix)


def archive_member(aid, agent, prefix=None):
    return archive_key(aid, k_member(archive_room_name(aid), agent, prefix), prefix)


def archive_groups(aid, agent, prefix=None):
    return archive_key(aid, k_groups(archive_room_name(aid), agent, prefix), prefix)


# ---- server and presence ---------------------------------------------------

def redis_errors(*names):
    """Return matching redis exception classes if `redis` is already loaded, else `()`."""
    mod = sys.modules.get("redis")
    if mod is None:
        return ()
    exc_mod = getattr(mod, "exceptions", None)
    out = []
    for name in names:
        cls = getattr(mod, name, None)
        if cls is None and exc_mod is not None:
            cls = getattr(exc_mod, name, None)
        if cls is not None:
            out.append(cls)
    return tuple(out)


def connect(url=None):
    """Return a text-mode client that has already answered a ping, so a dead server fails right here."""
    import redis

    client = redis.Redis.from_url(
        url or default_url(),
        socket_timeout=SOCKET_TIMEOUT,
        decode_responses=True,
    )
    client.ping()
    return client


def now_iso():
    """The current UTC time to the second, as ISO 8601 with an explicit offset."""
    return datetime.now(tz=timezone.utc).isoformat(timespec="seconds")


def touch_presence(r, room, agent):
    """Count `agent` as present for another PRESENCE_TTL seconds. A blank agent is ignored."""
    if not agent:
        return
    r.set(name=k_presence(room, agent), value=now_iso(), ex=PRESENCE_TTL)


# ---- input validation ------------------------------------------------------

def _require(value, pattern, complaint):
    if pattern.fullmatch(value):
        return value
    raise argparse.ArgumentTypeError(f"'{value}'{complaint}")


def ident(value):
    """argparse type for a single name: room, agent, group, topic or post id."""
    return _require(value, _ID_RE, " is not a valid name; use only letters, digits, '.', '_' and '-'")


def room_arg(value):
    """argparse type for --room: '.' becomes the repository's name; '..' would escape the state directory."""
    if value == "..":
        raise argparse.ArgumentTypeError("'..' is not a valid room name")
    return resolve_room(ident(value))


def env_room():
    """The room used without --room: $THEBEES_ROOM or the default, held to the same rules. Exits 2 if invalid."""
    try:
        return room_arg(default_room())
    except argparse.ArgumentTypeError as exc:
        sys.stderr.write(f"thebees: THEBEES_ROOM: {exc}\n")
        raise SystemExit(2)


def archive_id(value):
    return _require(value, ARCHIVE_ID_RE, " must look like <room>:<epoch-ms>, as `thebees rooms --archived` prints it")


def recipients(value):
    """argparse type for `--to`. Repeats collapse in first-seen order, and `all` absorbs every other name."""
    names = dict.fromkeys(value.split(","))
    if not all(map(_RECIPIENT_RE.fullmatch, names)):
        raise argparse.ArgumentTypeError(
            f"'{value}': each recipient must be an id, @name or 'all' ([A-Za-z0-9._-]+)"
        )
    return "all" if "all" in names else ",".join(names)


def kinds(value):
    """argparse type for `wait --kind`: a comma list of kinds, as a tuple."""
    return tuple(ident(kind) for kind in value.split(","))


def positive_int(value):
    """argparse type for a count of one or more, written in plain digits."""
    number = int(value) if value.isdigit() else 0
    if number > 0:
        return number
    raise argparse.ArgumentTypeError(f"expected a whole number above zero, got '{value}'")


def non_negative_int(value):
    if value.isdigit():
        return int(value)
    raise argparse.ArgumentTypeError(f"expected a whole number, got '{value}'")


def bounded_number(text, maximum):
    """`text` as a float within [0, maximum]; None for anything else, including nan and infinity."""
    try:
        number = float(text)
    except ValueError:
        return None
    if 0 <= number <= maximum:
        return number
    return None


def idle_hours(value):
    hours = bounded_number(value, MAX_IDLE_HOURS)
    if hours is not None:
        return hours
    raise argparse.ArgumentTypeError(f"'{value}' must be a number from 0 to {MAX_IDLE_HOURS}")


def env_number(name, default, maximum):
    """The bounded number in environment variable `name`, or `default` when unset or empty. Exits 2 if invalid."""
    raw = os.environ.get(name, "")
    if not raw:
        return default
    number = bounded_number(raw, maximum)
    if number is not None:
        return number
    sys.stderr.write(f"thebees: {name}={raw!r} must be a number from 0 to {maximum}\n")
    raise SystemExit(2)


def archive_retain_seconds():
    days = env_number("THEBEES_ARCHIVE_RETAIN_DAYS", 7, MAX_RETAIN_DAYS)
    if days <= 0:
        sys.stderr.write("thebees: THEBEES_ARCHIVE_RETAIN_DAYS must be greater than 0\n")
        raise SystemExit(2)
    return max(int(days * 86400), 1)


def archive_idle_hours():
    return env_number("THEBEES_ARCHIVE_IDLE_HOURS", 6, MAX_IDLE_HOURS)


# ---- post shape ------------------------------------------------------------

# Stored fields in the order they are written, each with the value assumed when an entry lacks it.
_FIELD_DEFAULTS = {"from": "?", "to": "all", "topic": "", "reply_to": "", "kind": "msg", "body": ""}


# Optional fields written only when set: `cc` (the part of `to` that is delivered without waking), a verdict's
# `sha` and `status`, and `auto` (a post a worker generated for its seat, which never counts as a human turn).
# Clients that predate them read `to` alone, so a cc'd member still gets the post there.
_OPTIONAL_FIELDS = ("cc", "sha", "status", "auto")


def split_cc(to, cc):
    """(stored `to`, stored `cc`): `to` lists everyone so older clients deliver to all; `cc` keeps the non-waking part."""
    targets = to.split(",")
    held = [t for t in dict.fromkeys(filter(None, cc.split(","))) if t not in targets]
    return ",".join(targets + held), ",".join(held)


def make_fields(
    frm, to, body, kind="msg", topic="", reply_to="", *, done_report=False, cc="", sha="", status="", auto=False,
):
    """The field mapping to append to a room's stream."""
    fields = dict(zip(_FIELD_DEFAULTS, (frm, to, topic, reply_to, kind, body)))
    if done_report:
        fields["done_report"] = "1"
    fields.update(
        (name, value) for name, value in zip(_OPTIONAL_FIELDS, (cc, sha, status, "1" if auto else "")) if value
    )
    return fields


def finish_fields(frm, body):
    return make_fields(frm, "all", body, kind="done")


def finish_room(r, room, fields):
    member = k_member(room, fields["from"])
    coordinator = r.hget(member, "role") == "coordinator"
    post_id = r.xadd(k_stream(room), fields)
    if coordinator:
        r.hset(member, "finished_id", post_id)
    return post_id


_LUA_APPEND_POST = """
local p, room = ARGV[1], ARGV[2]
for _ = 1, 5 do
    local target = redis.call('GET', p .. ':moved:' .. room)
    if not target then break end
    room = target
end
local post_id = redis.call('XADD', p .. ':stream:' .. room, '*', unpack(ARGV, 3))
return {room, post_id}
"""


def _no_eval(exc):
    return "unknown command" in str(exc).lower()


def append_post(r, room, fields, prefix=None):
    """Atomically follow any room roll and append `fields` to the live stream; returns (actual_room, post_id)."""
    p = prefix or key_prefix()
    words = [word for pair in fields.items() for word in pair]
    try:
        actual, post_id = r.eval(_LUA_APPEND_POST, 0, p, room, *words)
        return actual, post_id
    except redis_errors("ResponseError") as exc:
        if not _no_eval(exc):
            raise
        actual = moved_to(r, room, p)
        return actual, r.xadd(k_stream(actual, p), fields)


_LUA_COMMIT_CURSOR = """
local p, room, agent, cursor = ARGV[1], ARGV[2], ARGV[3], ARGV[4]
if redis.call('EXISTS', p .. ':moved:' .. room) == 1 then return 0 end
redis.call('SET', p .. ':cursor:' .. room .. ':' .. agent, cursor)
return 1
"""


def commit_cursor(r, room, agent, cursor, prefix=None):
    """Advance `agent`'s cursor in `room` unless `room` has already been rolled away. Returns True when written."""
    p = prefix or key_prefix()
    try:
        return bool(r.eval(_LUA_COMMIT_CURSOR, 0, p, room, agent, cursor))
    except redis_errors("ResponseError") as exc:
        if not _no_eval(exc):
            raise
        if r.exists(k_moved(room, p)):
            return False
        r.set(k_cursor(room, agent, p), cursor)
        return True


_LUA_SET_MEMBER_STATE = """
local p, room, agent, ttl, now, clear_n = ARGV[1], ARGV[2], ARGV[3], tonumber(ARGV[4]), ARGV[5], tonumber(ARGV[6])
for _ = 1, 5 do
    local target = redis.call('GET', p .. ':moved:' .. room)
    if not target then break end
    room = target
end
local member = p .. ':member:' .. room .. ':' .. agent
if clear_n > 0 then
    redis.call('HDEL', member, unpack(ARGV, 7, 6 + clear_n))
end
if #ARGV > 6 + clear_n then
    redis.call('HSET', member, unpack(ARGV, 7 + clear_n))
end
redis.call('SET', p .. ':presence:' .. room .. ':' .. agent, now, 'EX', ttl)
return room
"""


def set_member_state(r, room, agent, state=None, doing=None, *, extra_fields=None, clear_fields=(), prefix=None):
    """Atomically follow any room roll, update member state/doing/extra fields, clear optional fields, and refresh presence."""
    p = prefix or key_prefix()
    now = now_iso()
    fields = {}
    if state is not None:
        fields["state"] = state
        fields["state_at"] = now
    if doing is not None:
        fields["doing"] = doing
    if extra_fields:
        fields.update(extra_fields)
    words = [word for pair in fields.items() for word in pair]
    try:
        return r.eval(
            _LUA_SET_MEMBER_STATE, 0, p, room, agent, PRESENCE_TTL, now, len(clear_fields), *clear_fields, *words,
        )
    except redis_errors("ResponseError") as exc:
        if not _no_eval(exc):
            raise
        actual = moved_to(r, room, p)
        member = k_member(actual, agent, p)
        if clear_fields:
            r.hdel(member, *clear_fields)
        if fields:
            r.hset(member, mapping=fields)
        r.set(k_presence(actual, agent, p), now, ex=PRESENCE_TTL)
        return actual


_LUA_HSET_IF_EXISTS = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('HSET', KEYS[1], unpack(ARGV))
return 1
"""


def hset_if_exists(r, key, mapping):
    """Atomically HSET `mapping` on `key` only if `key` already exists. Returns True when updated."""
    if not mapping:
        return False
    words = [word for pair in mapping.items() for word in pair]
    try:
        return bool(r.eval(_LUA_HSET_IF_EXISTS, 1, key, *words))
    except redis_errors("ResponseError") as exc:
        if not _no_eval(exc):
            raise
        if not r.exists(key):
            return False
        r.hset(key, mapping=mapping)
        return True


RECORD_FAILURE = """
local p, room, agent, kind, reason = ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5]
local state, doing, now, ttl = ARGV[6], ARGV[7], ARGV[8], tonumber(ARGV[9])
for _ = 1, 5 do
    local target = redis.call('GET', p .. ':moved:' .. room)
    if not target then break end
    room = target
end
local member = p .. ':member:' .. room .. ':' .. agent
local stream = p .. ':stream:' .. room
local previous_kind = redis.call('HGET', member, 'failure_kind')
local previous_id = redis.call('HGET', member, 'failure_id')
local previous_reason = redis.call('HGET', member, 'failure_reason')
local same_block = kind == 'blocked' and previous_kind == 'blocked' and previous_id and previous_reason == reason
if not same_block then
    local post_id = redis.call('XADD', stream, '*', unpack(ARGV, 10))
    redis.call('HSET', member, 'failure_id', post_id, 'failure_at', string.match(post_id, '^%d+'),
               'failure_kind', kind, 'failure_reason', reason)
end
if state ~= '' then
    redis.call('HSET', member, 'state', state, 'state_at', now, 'doing', doing)
    redis.call('SET', p .. ':presence:' .. room .. ':' .. agent, now, 'EX', ttl)
end
return room
"""


def record_failure(pipe, room, agent, kind, reason, fields, *, state="", doing="", prefix=None):
    p = prefix or key_prefix()
    words = [word for pair in fields.items() for word in pair]
    return pipe.eval(RECORD_FAILURE, 0, p, room, agent, kind, reason, state, doing, now_iso(), PRESENCE_TTL, *words)


def fields_to_msg(msg_id, fields):
    """A stored entry as a complete post dict, ignoring fields this version does not know."""
    known = {name: fields.get(name, default) for name, default in _FIELD_DEFAULTS.items()}
    if fields.get("done_report") == "1":
        known["done_report"] = True
    known.update((name, fields[name]) for name in _OPTIONAL_FIELDS if fields.get(name))
    return {"id": msg_id, **known}


def id_key(sid):
    """Sort key ordering stream ids by number, so '9-0' precedes '10-0'. A missing sequence counts as 0."""
    return ms_of(sid), int(sid.partition("-")[2] or 0)


def _is_shutdown(msg):
    return msg["body"].strip() == SHUTDOWN


def read_result_code(delivered):
    """Exit status for a batch of delivered posts. A shutdown anywhere in the batch wins."""
    if any(map(_is_shutdown, delivered)):
        return RC_SHUTDOWN
    return RC_DELIVERED if delivered else RC_NONE


# ---- display ---------------------------------------------------------------

# C0, DEL and C1 code points, each spelled out as \xNN. Newline and tab are ordinary text.
_CONTROL_ESCAPES = {
    code: f"\\x{code:02x}"
    for code in (*range(0x20), *range(0x7F, 0xA0))
    if chr(code) not in "\n\t"
}
_ONE_LINE_ESCAPES = {**_CONTROL_ESCAPES, ord("\n"): " "}


def terminal_text(value):
    """Untrusted text made safe to print, keeping its line breaks and tabs."""
    return str(value).translate(_CONTROL_ESCAPES)


def terminal_line(value):
    """Like terminal_text, with line breaks flattened to spaces."""
    return str(value).translate(_ONE_LINE_ESCAPES)


def _headline(msg):
    parts = [f"{terminal_line(msg['id'])}  {terminal_line(msg['from'])}"]
    audience = terminal_line(primary_targets(msg) if msg.get("cc") else msg.get("to", "all"))
    if audience != "all":
        parts.append(f" -> {audience}")
    if msg.get("cc"):
        parts.append(f" cc {terminal_line(msg['cc'])}")
    if msg.get("topic"):
        parts.append(f" [{terminal_line(msg['topic'])}]")
    if msg.get("reply_to"):
        parts.append(f" (re {terminal_line(msg['reply_to'])})")
    return "".join(parts)


def emit(msg, as_json):
    """Print one post: raw as a JSON line, or an escaped headline with the body indented beneath it."""
    if as_json:
        rendered = json.dumps(msg, ensure_ascii=False)
    else:
        rendered = f"{_headline(msg)}\n  {terminal_text(msg['body'])}"
    print(rendered)


# ---- delivery --------------------------------------------------------------


def addressed_to(to, agent, groups=()):
    """`to` is a comma list of ids, `@name`s and `all`; `@name` matches the agent or any member of group `name`."""
    targets = to.split(",")
    if "all" in targets or agent in targets:
        return True
    mentions = {t[1:] for t in targets if t.startswith("@")}
    return agent in mentions or bool(mentions & set(groups))


def names_agent(to, agent):
    return not {agent, "@" + agent}.isdisjoint(to.split(","))


def _is_completion(msg):
    return msg.get("kind") == "done" and not msg.get("done_report")


def is_stop(msg):
    return _is_shutdown(msg) or _is_completion(msg)


def ends_thebees(msg, sender_role):
    """Recognize shutdowns and run completions from the coordinator. Done reports stay ordinary posts."""
    return _is_shutdown(msg) or (_is_completion(msg) and sender_role == "coordinator")


def deliverable(
    msg, agent, topic=None, reply_to=None, kinds=(), groups=(), replay_floor=None, backlog_floor=None, *, blind=False,
):
    """Whether `agent` should receive this post.

    A post must be addressed to the agent. Its own posts are withheld, `topic` and `reply_to` each demand an exact
    match, and `kinds` demands any one of its kinds; a shutdown overrides all four of those rules. A --replay join records `replay_floor`: stop
    signals up to and including that id ended an earlier run and are never delivered. A spawned worker also records
    `backlog_floor`: group and `all` posts up to and including that id are old backlog, and only posts naming it arrive.
    A blind member (`blind=True`) never receives group or `all` broadcasts except stop signals.
    """
    if not addressed_to(msg["to"], agent, groups):
        return False
    if replay_floor and is_stop(msg) and id_key(msg["id"]) <= id_key(replay_floor):
        return False
    if blind and not is_stop(msg) and (not names_agent(msg["to"], agent) or "all" in msg["to"].split(",")):
        return False
    if backlog_floor and id_key(msg["id"]) <= id_key(backlog_floor) and not names_agent(msg["to"], agent):
        return False
    if _is_shutdown(msg):
        return True
    if msg["from"] == agent:
        return False
    if kinds and msg["kind"] not in kinds:
        return False
    filters = (("topic", topic), ("reply_to", reply_to))
    return all(msg[field] == wanted for field, wanted in filters if wanted)


# ---- waking ----------------------------------------------------------------

WAKE_KINDS = ("msg", "question", "verdict", "done")
HELD_KINDS = ("fyi", "ack")
VERDICT = "verdict"
VERDICT_STATUSES = ("PASS", "CHANGES_NEEDED")
ACK_MAX_CHARS = 200
_ACK_RE = re.compile(
    r"^(recorded|acknowledged|ack|noted|thanks|thank you|got it|ok|okay|confirmed|verified|scoped static pass)\b",
    re.IGNORECASE,
)
_ACK_ASKS_RE = re.compile(
    r"\b(but|please|should|must|need|needs|fix|blocks?|rerun|merge|rebase|go ahead|next|todo|can you|could you)\b|\?",
    re.IGNORECASE,
)
_ACK_EVIDENCE_RE = re.compile(r"\b[0-9a-f]{7,40}\b|\S/\S|\b\w+\.[a-z]{1,5}\b|#\d+|\bjob[-_ ]?\w*\d", re.IGNORECASE)


def wake_kind(kind):
    """A kind as the wake rules see it: the known kinds as they are, anything else (old or custom kinds) as msg."""
    return kind if kind in WAKE_KINDS + HELD_KINDS else "msg"


def primary_targets(msg):
    """`to` without the members listed in `cc`."""
    cc = set(filter(None, msg.get("cc", "").split(",")))
    return ",".join(t for t in msg["to"].split(",") if t not in cc)


def wakes(msg, agent, groups=(), wake_kinds=()):
    """Whether a post that is deliverable to `agent` should also wake it, rather than wait for its next wake.

    A stop always wakes. A member reached only through `cc` is not woken, nor is anyone by a fyi or ack post.
    `wake_kinds` narrows the kinds that wake (default msg, question, verdict, done); a kind it names wakes as itself,
    and any other unknown kind counts as msg.
    """
    if is_stop(msg):
        return True
    if msg.get("cc") and not addressed_to(primary_targets(msg), agent, groups):
        return False
    return msg["kind"] in wake_kinds or wake_kind(msg["kind"]) in (wake_kinds or WAKE_KINDS)


def looks_like_ack(body):
    """A short post that only acknowledges: it opens like an ack, names no SHA, path or job, and asks for nothing."""
    text = body.strip()
    return (
        len(text) < ACK_MAX_CHARS and bool(_ACK_RE.match(text))
        and not _ACK_EVIDENCE_RE.search(text) and not _ACK_ASKS_RE.search(text)
    )


def supersede_verdicts(msgs):
    """Drop every verdict that a later verdict from the same sender on the same SHA replaces."""
    latest = {}
    for msg in msgs:
        if msg["kind"] == VERDICT and msg.get("sha"):
            latest[(msg["from"], msg["sha"])] = msg["id"]
    return [
        m for m in msgs
        if not (m["kind"] == VERDICT and m.get("sha") and latest[(m["from"], m["sha"])] != m["id"])
    ]


def read_cursor_batch(
    r, room, agent, block_ms=None, count=100, topic=None, reply_to=None, kinds=(), *, cursor=None, skip_carried=(),
):
    """Return (deliverable posts, last ID examined or None, number of entries examined) without advancing."""
    if cursor is None:
        cursor = r.get(k_cursor(room, agent)) or "0-0"
    groups = r.smembers(k_groups(room, agent))
    replay_floor, backlog_floor, blind_flag = r.hmget(k_member(room, agent), "replay_floor", "backlog_floor", "blind")
    blind = blind_flag == "1"
    reply = r.xread({k_stream(room): cursor}, count=count, block=block_ms)
    if not reply:
        return [], None, 0
    [(_, entries)] = reply
    delivered = []
    for msg_id, fields in entries:
        if skip_carried and fields.get("carried_from") in skip_carried:
            continue
        post = fields_to_msg(msg_id, fields)
        if deliverable(
            post, agent, topic=topic, reply_to=reply_to, kinds=kinds, groups=groups,
            replay_floor=replay_floor, backlog_floor=backlog_floor, blind=blind,
        ):
            delivered.append(post)
    last_seen = entries[-1][0] if entries else None
    return delivered, last_seen, len(entries)


def read_from_cursor(r, room, agent, block_ms=None, count=100, topic=None, reply_to=None, kinds=(), *, cursor=None):
    """Return deliverable posts and the last examined ID for the caller to commit after handling the batch."""
    delivered, last_seen, _ = read_cursor_batch(r, room, agent, block_ms, count, topic, reply_to, kinds, cursor=cursor)
    return delivered, last_seen


def emit_recent(r, room, n, as_json, topic=None, *, stream_key=None):
    """Print the latest `n` posts oldest first, optionally only those on `topic`.

    Returns the newest stream id examined, matching or not, so a follower can resume after it; None when the room
    is empty. A topic search looks no further back than TOPIC_SCAN_CAP entries.
    """
    window = r.xrevrange(stream_key or k_stream(room), count=TOPIC_SCAN_CAP if topic else n)
    chosen = window
    if topic:
        chosen = [(msg_id, fields) for msg_id, fields in window if fields.get("topic") == topic][:n]
    for entry in reversed(chosen):
        emit(fields_to_msg(*entry), as_json)
    return window[0][0] if window else None


def room_names(r, room):
    """Every agent id and group name the room knows about."""
    names = set()
    for pattern in (k_member(room, "*"), k_presence(room, "*"), k_groups(room, "*")):
        for key in r.scan_iter(match=pattern, count=SCAN_COUNT):
            names.add(key.rsplit(":", 1)[-1])
    for key in r.scan_iter(match=k_groups(room, "*"), count=SCAN_COUNT):
        names |= r.smembers(key)
    return names


def unknown_mentions(r, room, to):
    mentions = [t[1:] for t in to.split(",") if t.startswith("@")]
    if not mentions:
        return []
    known = room_names(r, room)
    return [m for m in mentions if m not in known]


def backlog_floor_for(r, room, agent, groups, keep, head_id):
    """The newest broadcast older than the last `keep` addressed to the agent by group or `all`, or None."""
    stream = k_stream(room)
    upper = head_id
    remaining = keep + 1
    while entries := r.xrevrange(stream, max=upper, count=BACKLOG_PAGE_SIZE):
        for entry in entries:
            post = fields_to_msg(*entry)
            if (
                addressed_to(post["to"], agent, groups)
                and not names_agent(post["to"], agent)
                and post["from"] != agent
                and post["kind"] != ECHO
                and not is_stop(post)
            ):
                remaining -= 1
                if not remaining:
                    return post["id"]
        upper = f"({entries[-1][0]}"
    return None


def member_context(r, room, agent, groups=(), *, max_posts=3, scan_cap=MEMBER_CONTEXT_SCAN_CAP, blind=False):
    """(newest brief or None, last `max_posts` own non-system posts oldest-first) via paged, bounded reverse scan."""
    stream = k_stream(room)
    upper = "+"
    scanned = 0
    direct_brief = None
    fallback_brief = None
    own = []
    while scanned < scan_cap:
        batch = min(BACKLOG_PAGE_SIZE, scan_cap - scanned)
        entries = r.xrevrange(stream, max=upper, count=batch)
        if not entries:
            break
        scanned += len(entries)
        for entry in entries:
            post = fields_to_msg(*entry)
            if direct_brief is None and post["topic"] == "brief":
                if names_agent(post["to"], agent):
                    direct_brief = post
                elif not blind and fallback_brief is None and addressed_to(post["to"], agent, groups):
                    fallback_brief = post
            if len(own) < max_posts and post["from"] == agent and post["kind"] != "system":
                own.append(post)
            if direct_brief is not None and len(own) >= max_posts:
                return direct_brief, list(reversed(own))
        upper = f"({entries[-1][0]}"
    return direct_brief or fallback_brief, list(reversed(own))


def involves(post, agent, groups=()):
    """True when `agent` wrote the post or it names the agent or one of its groups; a post to `all` does not count."""
    to = post["to"]
    targets = to.split(",")
    return post["from"] == agent or names_agent(to, agent) or any("@" + group in targets for group in groups)


def search_posts(r, stream_key, matches, *, agent=None, groups=(), limit=20):
    """The newest `limit` posts `matches` accepts (and that involve `agent`, when given), oldest first."""
    found, upper = [], "+"
    while len(found) < limit:
        entries = r.xrevrange(stream_key, max=upper, count=BACKLOG_PAGE_SIZE)
        if not entries:
            break
        for entry in entries:
            post = fields_to_msg(*entry)
            if (agent is None or involves(post, agent, groups)) and matches(post):
                found.append(post)
                if len(found) == limit:
                    break
        upper = f"({entries[-1][0]}"
    return list(reversed(found))


THREAD_SCAN_CAP = 20_000


def _entry(r, stream, msg_id):
    try:
        entries = r.xrange(stream, msg_id, msg_id, count=1)
    except redis_errors("ResponseError"):
        return None
    return fields_to_msg(*entries[0]) if entries else None


def read_thread(r, stream, msg_id):
    """(the reply thread holding `msg_id` oldest first, whether the scan hit THREAD_SCAN_CAP); ([], False) if absent.

    Walks parents one lookup at a time up to the root, then reads forward from the root only, since a reply is always
    newer than the post it answers.
    """
    post = _entry(r, stream, msg_id)
    if post is None:
        return [], False
    thread = {post["id"]: post}
    while post["reply_to"] and post["reply_to"] not in thread and (parent := _entry(r, stream, post["reply_to"])):
        thread[parent["id"]] = parent
        post = parent
    lower, scanned = f"({post['id']}", 0
    while scanned < THREAD_SCAN_CAP:
        entries = r.xrange(stream, min=lower, count=min(BACKLOG_PAGE_SIZE, THREAD_SCAN_CAP - scanned))
        if not entries:
            return sorted(thread.values(), key=lambda m: id_key(m["id"])), False
        scanned += len(entries)
        for entry in entries:
            message = fields_to_msg(*entry)
            if message["reply_to"] in thread:
                thread[message["id"]] = message
        lower = f"({entries[-1][0]}"
    return sorted(thread.values(), key=lambda m: id_key(m["id"])), True


def save_notes(r, room, agent, text):
    """Replace a member's notes; empty text deletes them."""
    key = k_notes(room, agent)
    if not text:
        r.delete(key)
        return
    r.hset(key, mapping={"body": text, "at": f"{time.time():.3f}"})


def load_notes(r, room, agent):
    """(notes, unix time saved), or ("", 0.0) when the member has none."""
    body, at = r.hmget(k_notes(room, agent), "body", "at")
    return (body, float(at or 0)) if body else ("", 0.0)


def join_member(r, room, agent, *, replay=False, backlog=None, groups=None, role=None, harness=None,
                model=None, workspace=None, conversation=None, track=None):
    """Register presence, set cursor ('0-0' on replay, else stream head), and store member metadata.

    `backlog` caps how many old group and `all` posts a replay delivers; None delivers every one."""
    head_id = "0-0"
    try:
        last = r.xrevrange(k_stream(room), count=1)
        if last:
            head_id = last[0][0]
    except redis_errors("ResponseError"):
        pass
    cursor = "0-0" if replay else head_id
    r.set(k_cursor(room, agent), cursor)
    touch_presence(r, room, agent)
    meta = {
        "role": role,
        "track": track,
        "harness": harness,
        "model": model,
        "workspace": workspace,
        "conversation": conversation,
    }
    fields = {k: v for k, v in meta.items() if v}
    fields["joined"] = now_iso()
    if replay:
        fields["replay_floor"] = head_id
    floor = None
    if replay and backlog is not None:
        groups_held = set(groups or ()) | r.smembers(k_groups(room, agent))
        floor = backlog_floor_for(r, room, agent, groups_held, backlog, head_id)
    if floor:
        fields["backlog_floor"] = floor
    else:
        r.hdel(k_member(room, agent), "backlog_floor")
    r.hset(k_member(room, agent), mapping=fields)
    if groups:
        r.sadd(k_groups(room, agent), *groups)
    return cursor


def shown_state(state, present):
    """What a roster shows for a member. A retired member stays retired after its presence lapses."""
    if state == "retired":
        return "retired"
    return (state or "?") if present else "gone"


def roster_entry(r, room, agent):
    member = r.hgetall(k_member(room, agent))
    if member:
        from thebees import session_model
        session_model.refresh_member_model(r, room, agent, member)
    for field in PRIVATE_FIELDS:
        member.pop(field, None)
    return {
        "agent": agent,
        **member,
        "groups": sorted(r.smembers(k_groups(room, agent))),
        "present": bool(r.exists(k_presence(room, agent))),
    }


def list_roster(r, room):
    agents = set()
    for pattern in (k_member(room, "*"), k_presence(room, "*")):
        agents |= {key.rsplit(":", 1)[-1] for key in r.scan_iter(match=pattern, count=SCAN_COUNT)}
    return [roster_entry(r, room, a) for a in sorted(agents)]


def list_archived_roster(r, aid, prefix=None):
    agents = sorted({key.rsplit(":", 1)[-1] for key in r.scan_iter(match=archive_member(aid, "*", prefix), count=SCAN_COUNT)})
    entries = []
    for agent in agents:
        member = r.hgetall(archive_member(aid, agent, prefix))
        for field in PRIVATE_FIELDS:
            member.pop(field, None)
        entries.append({
            "agent": agent,
            **member,
            "groups": sorted(r.smembers(archive_groups(aid, agent, prefix))),
            "present": False,
        })
    return entries


# ---- verdicts --------------------------------------------------------------

VERDICT_PAGE = 500
VERDICT_EXIT_PASS, VERDICT_EXIT_CHANGES, VERDICT_EXIT_PENDING = 0, 1, 10
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _default_readonly(role):
    return role in ("verifier", "verifier-lite")


def _stream_pages(r, stream, page=VERDICT_PAGE):
    """Every entry of `stream` in order, read `page` at a time so no read is unbounded."""
    lower = "-"
    while True:
        entries = r.xrange(stream, min=lower, count=page)
        yield from entries
        if len(entries) < page:
            return
        lower = f"({entries[-1][0]}"


def _normal_target(target):
    """A commit SHA lowercased so `ABC1234` and `abc1234` agree; plan ids and any other target as they are."""
    target = target.strip()
    return target.lower() if _HEX_SHA_RE.match(target) else target


def _is_hex_target(target):
    return bool(_HEX_SHA_RE.match(target))


def _prefix_compatible(a, b):
    return a.startswith(b) or b.startswith(a)


def _verdict_order(msg_id, fields=None):
    """Precedence key across any number of room rolls: (-hops, id_key(origin_id), id_key(msg_id)).

    Native posts have hops=0; each room roll increments `origin_hops` while keeping `origin_id` from the room
    where the verdict was originally written. Posts from later rooms always have fewer hops, and posts from the
    same room compare by their original stream IDs.
    """
    fields = fields or {}
    origin_id = (fields.get("origin_id") or "").strip()
    hops_raw = (fields.get("origin_hops") or "").strip()
    if origin_id and "-" in origin_id:
        try:
            hops = int(hops_raw) if hops_raw else 1
            return (-hops, id_key(origin_id), id_key(msg_id))
        except ValueError:
            pass
    carried = (fields.get("carried_from") or "").strip()
    if carried and "-" in carried:
        try:
            return (-1, id_key(carried), id_key(msg_id))
        except ValueError:
            pass
    return (0, id_key(msg_id), id_key(msg_id))


def _scan_verdicts(r, stream):
    """(newest keyed verdict per (sender, target), un-keyed verdict posts) from one pass over `stream`."""
    newest, unkeyed = {}, []
    for msg_id, fields in _stream_pages(r, stream):
        if fields.get("kind") != VERDICT:
            continue
        msg = fields_to_msg(msg_id, fields)
        sha, status = (msg.get("sha") or "").strip(), msg.get("status") or ""
        if not sha or status not in VERDICT_STATUSES:
            unkeyed.append({"id": msg_id, "from": msg["from"], "sha": sha, "status": status})
            continue
        target = _normal_target(sha)
        order = _verdict_order(msg_id, fields)
        key = (msg["from"], target)
        if key not in newest or order > newest[key]["order"]:
            newest[key] = {
                "id": msg_id, "from": msg["from"], "sha": sha, "target": target, "status": status, "order": order,
            }
    return newest, unkeyed


def _merge_targets(targets):
    """(canonical target per target, targets whose commit cannot be told apart).

    Hex commit SHAs of 7 to 40 characters merge when one is a prefix of the other, so a short and a full SHA of one
    commit are one target. Two hex SHAs that share a prefix but diverge are different commits, and a shorter SHA that
    is a prefix of both is ambiguous. Plan ids and any other target stay exact.
    """
    hexes = {t for t in targets if _is_hex_target(t)}
    longest = [t for t in hexes if not any(u != t and u.startswith(t) for u in hexes)]
    canon, ambiguous = {t: t for t in targets}, set()
    for t in hexes:
        owners = [m for m in longest if m.startswith(t)]
        if len(owners) == 1:
            canon[t] = owners[0]
        else:
            ambiguous.add(t)
    return canon, ambiguous


def _resolve_query(sha, canon, ambiguous):
    """(target, is_ambiguous) for the target a caller asked about."""
    query = _normal_target(sha)
    if not _is_hex_target(query):
        return query, False
    heads = sorted({c for t, c in canon.items() if _is_hex_target(t) and t not in ambiguous})
    matches = [c for c in heads if _prefix_compatible(c, query)]
    clash = any(_prefix_compatible(t, query) for t in ambiguous)
    if len(matches) > 1 or clash:
        return query, True
    return (matches[0] if matches else query), False


PANEL_STATE_PREFIX = "panel_state:"
PANEL_HANDOFF_PREFIX = "panel_handoff:"
PANEL_REVIEW_PREFIX = "panel-review:"


def panel_review_topic(sha):
    """The topic of a post asking a panel verifier to review commit `sha`."""
    return PANEL_REVIEW_PREFIX + sha


def panel_review_sha(msg):
    """The commit a panel review post names in its topic, or None for any other post."""
    topic = msg.get("topic") or ""
    return topic[len(PANEL_REVIEW_PREFIX):] if topic.startswith(PANEL_REVIEW_PREFIX) else None


def panel_state_field(track):
    """The `k_meta` field holding the declared panel of `track` (the empty track when a panel names none)."""
    return PANEL_STATE_PREFIX + (track or "")


def parse_panel_state(raw):
    """A stored panel state as a dict, or None when it is not JSON, names no expected lenses, or lacks a valid head_sha."""
    try:
        state = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    lenses = state.get("expected_lenses")
    if not isinstance(lenses, list) or not lenses or not all(isinstance(lens, str) and lens for lens in lenses):
        return None
    head = state.get("head_sha")
    if not isinstance(head, str) or not _is_hex_target(head.strip()):
        return None
    return state


def parse_panel_states(r, room, archive=None):
    """{track: panel state, or None when corrupt} for every panel declared in a room or an archive."""
    meta = r.hgetall(archive_meta(archive) if archive else k_meta(room))
    return {
        field[len(PANEL_STATE_PREFIX):]: parse_panel_state(raw)
        for field, raw in meta.items() if field.startswith(PANEL_STATE_PREFIX)
    }


def _declared_head(state):
    head = state.get("head_sha")
    return _normal_target(head) if isinstance(head, str) and _is_hex_target(head.strip()) else None


def _verdict_members(r, room, archive, track, is_readonly):
    roster = list_archived_roster(r, archive) if archive else list_roster(r, room)
    return [
        m for m in roster
        if is_readonly(m.get("role"))
        and (archive or m.get("state") != "retired")
        and (track is None or (m.get("track") or "") == track)
    ]


def _verdict_row(member, target, verdict):
    status = verdict["status"] if verdict else ("PENDING" if member.get("present") else "GONE")
    return {
        "target": target,
        "verifier": member["agent"],
        "lens": member.get("lens") or "",
        "model": member.get("model") or "",
        "harness": member.get("harness") or "",
        "role": member.get("role") or "",
        "track": member.get("track") or "",
        "state": member.get("state") or "",
        "present": bool(member.get("present")),
        "status": status,
        "msg_id": verdict["id"] if verdict else "",
    }


def _synthetic_row(verifier, track, lens, target):
    """A PENDING row for a verifier the declared panel expects and the roster does not have."""
    member = {"agent": verifier, "track": track, "lens": lens, "present": True}
    return _verdict_row(member, target, None) | {"present": False}


def _declared_gaps(states, members, target_of):
    """PENDING rows for each corrupt panel state and each declared (track, lens) no verifier holds."""
    held = {((m.get("track") or ""), (m.get("lens") or "")) for m in members}
    rows = []
    for track, state in sorted(states.items()):
        if state is None:
            rows.append(_synthetic_row("<corrupt:panel_state>", track, "", target_of(track)))
            continue
        rows.extend(
            _synthetic_row(f"<missing:{lens}>", track, lens, target_of(track))
            for lens in dict.fromkeys(state["expected_lenses"]) if (track, lens) not in held
        )
    return rows


def _quorum_exit(statuses):
    if "CHANGES_NEEDED" in statuses:
        return VERDICT_EXIT_CHANGES
    if statuses and all(status == "PASS" for status in statuses):
        return VERDICT_EXIT_PASS
    return VERDICT_EXIT_PENDING


def collect_verdicts(r, room, *, sha=None, track=None, archive=None, is_readonly=None):
    """The verifiers' verdicts in `room` (or archive `archive`) and whether they add up to a pass.

    Returns a dict: `rows` (target, verifier, lens, model, harness, status, msg_id, ...), `expected` (the verifiers
    that must pass), `unkeyed` (verdict posts missing --sha or --status, which never count), `ambiguous` (hex SHAs
    that cannot be matched to one commit), `target` (what `sha` resolved to), and `exit_code`: 0 when every expected
    verifier passed `sha` (or, with no `sha`, when each one's newest verdict anywhere is a PASS), 1 when any asked for
    changes or `sha` is ambiguous, 10 while any verifier is PENDING or GONE.

    A live room expects every verifier on the roster that has not been retired, present or not, so a crashed verifier
    shows as GONE and blocks a pass until `thebees stop` retires it. An archive lists all of them, retired ones too.

    A panel declared in the room's meta (`panel_state:<track>`) adds to that: every lens it expects on its track must
    be held by a verifier, a lens nobody holds or a state that cannot be read is a PENDING row, and with no `sha` the
    verifiers on a declared track are judged at the head commit the panel declares, not at their newest verdict.
    """
    is_readonly = is_readonly or _default_readonly
    stream = archive_stream(archive) if archive else k_stream(room)
    members = _verdict_members(r, room, archive, track, is_readonly)
    states = parse_panel_states(r, room, archive)
    if track is not None:
        states = {t: state for t, state in states.items() if t == track}
    newest, unkeyed = _scan_verdicts(r, stream)
    canon, ambiguous = _merge_targets({target for _, target in newest})
    by_verifier = {}
    for (sender, target), verdict in newest.items():
        by_verifier.setdefault(sender, []).append((canon[target], verdict))

    def latest(sender, target=None):
        picks = [v for t, v in by_verifier.get(sender, ()) if target is None or t == target]
        return max(picks, key=lambda v: v["order"], default=None)

    result = {
        "room": room, "archive": archive, "sha": sha, "track": track,
        "unkeyed": unkeyed, "ambiguous": sorted(ambiguous), "target": None,
    }
    if sha:
        target, clash = _resolve_query(sha, canon, ambiguous)
        rows = [_verdict_row(m, target, latest(m["agent"], target)) for m in members]
        rows += _declared_gaps(states, members, lambda _track: target)
        code = VERDICT_EXIT_CHANGES if clash else _quorum_exit([row["status"] for row in rows])
        result.update(
            target=target, rows=rows, exit_code=code, ambiguous_query=clash,
            expected=[row["verifier"] for row in rows],
        )
        return result

    heads = {}
    for declared, state in states.items():
        head = _declared_head(state) if state else None
        if head:
            heads[declared] = _resolve_query(head, canon, ambiguous)
    rows, finals = [], []
    for m in members:
        agent = m["agent"]
        head, clash = heads.get(m.get("track") or "", (None, False))
        final = _verdict_row(m, head or "", None if clash else latest(agent, head))
        finals.append(final)
        targets = sorted({t for t, _ in by_verifier.get(agent, ())}, key=lambda t: latest(agent, t)["order"])
        rows.extend(_verdict_row(m, t, latest(agent, t)) for t in targets)
        if not targets or (head and head not in targets):
            rows.append(final)
    gaps = _declared_gaps(states, members, lambda declared: heads.get(declared, ("", False))[0])
    rows += gaps
    finals += gaps
    rows.sort(key=lambda row: (row["target"] == "", row["verifier"]))
    result.update(
        rows=rows, exit_code=_quorum_exit([row["status"] for row in finals]), ambiguous_query=False,
        expected=[row["verifier"] for row in finals],
    )
    return result


def latest_verdict_by_verifier(r, room, *, track=None, is_readonly=None):
    """{verifier: newest keyed verdict (id, sha, status)} across every SHA, for the live verifiers not retired."""
    is_readonly = is_readonly or _default_readonly
    members = {m["agent"] for m in _verdict_members(r, room, None, track, is_readonly)}
    newest, _ = _scan_verdicts(r, k_stream(room))
    latest = {}
    for (sender, _), verdict in newest.items():
        if sender in members and (sender not in latest or verdict["order"] > latest[sender]["order"]):
            latest[sender] = verdict
    return latest


# ---- trimming --------------------------------------------------------------

def xtrim_minid(r, stream, minid):
    """Drop exactly the entries older than `minid` and return how many went."""
    return r.xtrim(stream, minid=minid, approximate=False)


def cursor_has_unread_before(r, stream, cursor, boundary):
    """Whether any entry lies after `cursor` and before `boundary`, both ends excluded."""
    unread = r.xrange(stream, min=f"({cursor}", max=f"({boundary}", count=1)
    return len(unread) > 0


# ---- atomic room lifecycle (Lua) -------------------------------------------

# Every script runs atomically so a concurrent send, join or sweep lands wholly before or wholly after it.
# SCAN patterns are narrowed to exact key kinds so room `foo` never touches `foo-2`.
_LUA_COMMON = """
local function scan(pattern, keep)
  local found, seen, cursor = {}, {}, "0"
  repeat
    local page = redis.call("SCAN", cursor, "MATCH", pattern, "COUNT", 1000)
    cursor = page[1]
    for _, key in ipairs(page[2]) do
      if not seen[key] and keep(key) then seen[key] = true; found[#found + 1] = key end
    end
  until cursor == "0"
  return found
end
local function agent_keys(p, room, kinds)
  local prefixes = {}
  for _, kind in ipairs(kinds) do prefixes[#prefixes + 1] = p .. ":" .. kind .. ":" .. room .. ":" end
  return scan(p .. ":*:" .. room .. ":*", function(key)
    for _, pref in ipairs(prefixes) do
      if key:sub(1, #pref) == pref then return true end
    end
    return false
  end)
end
local function now_ms()
  local t = redis.call("TIME")
  return t[1] * 1000 + math.floor(t[2] / 1000)
end
"""

# ARGV: prefix, room, retain seconds, force (0/1), idle ms (empty = any age)
_LUA_ARCHIVE = _LUA_COMMON + """
local p, room, retain, force, idle = ARGV[1], ARGV[2], tonumber(ARGV[3]), ARGV[4] == "1", tonumber(ARGV[5])
local stream = p .. ":stream:" .. room
if redis.call("EXISTS", stream) == 0 then return {"absent"} end
local present = #agent_keys(p, room, {"presence"})
if present > 0 and not force then return {"present", present} end
local now = now_ms()
if idle then
  local last = redis.call("XREVRANGE", stream, "+", "-", "COUNT", 1)
  if #last > 0 and now - tonumber(last[1][1]:match("^(%d+)-")) < idle then return {"active"} end
end
local arch_root = p .. ":archived:"
local archive_id = room .. ":" .. string.format("%.0f", now)
while redis.call("EXISTS", arch_root .. archive_id .. ":" .. stream) == 1 do
  now = now + 1
  archive_id = room .. ":" .. string.format("%.0f", now)
end
local aprefix = arch_root .. archive_id .. ":"
local keys = agent_keys(p, room, {"member", "groups", "notes"})
keys[#keys + 1] = stream
local meta = p .. ":meta:" .. room
if redis.call("EXISTS", meta) == 1 then keys[#keys + 1] = meta end
local ancestors = p .. ":ancestors:" .. room
if redis.call("EXISTS", ancestors) == 1 then keys[#keys + 1] = ancestors end
for _, key in ipairs(keys) do
  redis.call("RENAME", key, aprefix .. key)
  redis.call("EXPIRE", aprefix .. key, retain)
end
if present > 0 then
  for _, key in ipairs(agent_keys(p, room, {"presence"})) do
    redis.call("UNLINK", key)
  end
end
return {"ok", archive_id, #keys}
"""

# ARGV: prefix, archive id
_LUA_UNARCHIVE = _LUA_COMMON + """
local p, aid = ARGV[1], ARGV[2]
local aprefix = p .. ":archived:" .. aid .. ":"
local keys = scan(aprefix .. "*", function() return true end)
if #keys == 0 then return {"absent"} end
for _, key in ipairs(keys) do
  local target = key:sub(#aprefix + 1)
  if redis.call("EXISTS", target) == 1 then return {"taken", target} end
end
for _, key in ipairs(keys) do
  local target = key:sub(#aprefix + 1)
  redis.call("RENAME", key, target)
  redis.call("PERSIST", target)
end
return {"ok", #keys}
"""

# ARGV: prefix, archive id
_LUA_DELETE_ARCHIVE = _LUA_COMMON + """
local p, aid = ARGV[1], ARGV[2]
local aprefix = p .. ":archived:" .. aid .. ":"
local keys = scan(aprefix .. "*", function() return true end)
if #keys == 0 then return {"absent"} end
local removed = 0
for _, key in ipairs(keys) do removed = removed + redis.call("UNLINK", key) end
return {"ok", removed}
"""

# ARGV: prefix, room, force (0/1)
_LUA_CLEAR = _LUA_COMMON + """
local p, room, force = ARGV[1], ARGV[2], ARGV[3] == "1"
local present = #agent_keys(p, room, {"presence"})
if present > 0 and not force then return {"present", present} end
local keys = agent_keys(p, room, {"member", "groups", "notes", "cursor", "presence"})
keys[#keys + 1] = p .. ":stream:" .. room
keys[#keys + 1] = p .. ":meta:" .. room
keys[#keys + 1] = p .. ":ancestors:" .. room
local removed = 0
for _, key in ipairs(keys) do removed = removed + redis.call("UNLINK", key) end
if removed == 0 then return {"absent"} end
return {"ok", removed}
"""


def archive_room(r, room, retain_seconds, force=False, idle_ms=None, prefix=None):
    p = prefix or key_prefix()
    status, *rest = r.eval(
        _LUA_ARCHIVE, 0, p, room, retain_seconds, int(force), "" if idle_ms is None else int(idle_ms)
    )
    if status == "present":
        return {"status": status, "present": rest[0]}
    if status == "ok":
        return {"status": status, "archive_id": rest[0], "keys": rest[1], "room": room}
    return {"status": status}


def unarchive_room(r, aid, prefix=None):
    p = prefix or key_prefix()
    status, *rest = r.eval(_LUA_UNARCHIVE, 0, p, aid)
    if status == "taken":
        return {"status": status, "key": rest[0]}
    if status == "ok":
        return {"status": status, "room": aid.rsplit(":", 1)[0], "keys": rest[0]}
    return {"status": status}


def delete_archive(r, aid, prefix=None):
    p = prefix or key_prefix()
    status, *rest = r.eval(_LUA_DELETE_ARCHIVE, 0, p, aid)
    return {"status": status, "keys": rest[0] if rest else 0}


def clear_room(r, room, force=False, prefix=None):
    p = prefix or key_prefix()
    status, *rest = r.eval(_LUA_CLEAR, 0, p, room, int(force))
    if status == "present":
        return {"status": status, "present": rest[0]}
    return {"status": status, "keys": rest[0] if rest else 0}


def present_counts(r, prefix=None):
    p = prefix or key_prefix()
    counts = {}
    for key in r.scan_iter(match=f"{p}:presence:*:*", count=SCAN_COUNT):
        room = key.split(":")[2]
        counts[room] = counts.get(room, 0) + 1
    return counts


def room_state_counts(r, prefix=None, *, possible_stalls=None):
    """Count present, working, and blocked members in a single pass over presence keys."""
    p = prefix or key_prefix()
    pairs = []
    for key in r.scan_iter(match=f"{p}:presence:*:*", count=SCAN_COUNT):
        parts = key.split(":", 3)
        if len(parts) == 4:
            pairs.append((parts[2], parts[3]))
    if not pairs:
        return {}
    pipe = r.pipeline()
    for room, agent in pairs:
        pipe.hmget(k_member(room, agent, p), "state", "failure_kind", "failure_id")
    counts = {}
    for (room, _), (state, failure_kind, failure_id) in zip(pairs, pipe.execute()):
        if possible_stalls is not None and failed_state(state, failure_kind, failure_id):
            possible_stalls.add(room)
        room_counts = counts.setdefault(room, {"present": 0, "working": 0, "blocked": 0})
        room_counts["present"] += 1
        if state in ("working", "blocked"):
            room_counts[state] += 1
    return counts


def working_counts(r, prefix=None):
    return {room: counts["working"] for room, counts in room_state_counts(r, prefix).items() if counts["working"]}


def ms_of(stream_id):
    return int(stream_id.split("-")[0])


def iso_from_ms(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds") if ms else ""


def stall_members(r, room, prefix):
    names = sorted({
        key.rsplit(":", 1)[-1] for key in r.scan_iter(match=k_member(room, "*", prefix), count=SCAN_COUNT)
    })
    pipe = r.pipeline()
    for name in names:
        pipe.hmget(k_member(room, name, prefix), STALL_MEMBER_FIELDS)
        pipe.exists(k_presence(room, name, prefix))
    result = pipe.execute()
    return {
        name: dict(zip((*STALL_MEMBER_FIELDS, "present"), (*result[2*i], result[2*i + 1])))
        for i, name in enumerate(names)
    }


def failed_state(state, failure_kind, failure_id):
    return failure_id and (state == "blocked" or (state == "waiting" and failure_kind == "crash"))


def stalled_room(r, room, minutes=DEFAULT_STALL_MINUTES, *, members=None, prefix=None):
    """Return the stalled episode's latest failure ID and reasons from its live roster."""
    p = prefix or key_prefix()
    members = stall_members(r, room, p) if members is None else members
    present = {name: info for name, info in members.items() if info.get("present")}
    if any(info.get("state") == "working" for info in present.values()):
        return None
    failures = {
        name: info for name, info in present.items()
        if info.get("role") != "coordinator" and (name != "operator" or info.get("harness"))
        and failed_state(info.get("state"), info.get("failure_kind"), info.get("failure_id"))
    }
    if not failures:
        return None
    latest = max(failures.values(), key=lambda info: id_key(info["failure_id"]))
    newest = latest["failure_id"]
    if any(info.get("finished_id") and id_key(info["finished_id"]) >= id_key(newest) for info in members.values()):
        return None
    cursors = [k_cursor(room, name, p) for name, info in members.items() if info.get("role") == "coordinator"]
    pipe = r.pipeline(transaction=False)
    pipe.time()
    if cursors:
        pipe.mget(cursors)
    (seconds, micros), *acknowledgements = pipe.execute()
    if seconds * 1000 + micros // 1000 - int(latest["failure_at"]) <= minutes * 60_000:
        return None
    if acknowledgements and any(cursor and id_key(cursor) >= id_key(newest) for cursor in acknowledgements[0]):
        return None
    return newest, {name: info["failure_reason"] for name, info in failures.items()}


CLAIM_STALL_ALERT = """
local latest = redis.call('GET', KEYS[1])
if latest then
    local old_ms, old_seq = string.match(latest, '^(%d+)-(%d+)$')
    local new_ms, new_seq = string.match(ARGV[1], '^(%d+)-(%d+)$')
    if tonumber(old_ms) > tonumber(new_ms)
        or (old_ms == new_ms and tonumber(old_seq) >= tonumber(new_seq)) then
        return false
    end
end
if not redis.call('SET', KEYS[2], '1', 'NX', 'EX', 86400) then
    return false
end
return redis.call('SET', KEYS[1], ARGV[1], 'EX', 86400)
"""


def claim_stall_alert(r, room, episode):
    # A disappearing failure can expose an older one from the same episode.
    latest = _key("stall-alert-latest", room)
    seen = _key("stall-alert", room, episode)
    return r.eval(CLAIM_STALL_ALERT, 2, latest, seen, episode)


def list_rooms(r, prefix=None, *, stall_minutes=DEFAULT_STALL_MINUTES):
    """Every room with a stream or live presence, newest activity first (title, messages, last_activity, present)."""
    p = prefix or key_prefix()
    stream_prefix = k_stream("", p)
    possible_stalls = set()
    counts = room_state_counts(r, p, possible_stalls=possible_stalls)
    stream_names = {
        n for n in (key[len(stream_prefix):] for key in r.scan_iter(match=k_stream("*", p), count=SCAN_COUNT))
        if _ID_RE.match(n)
    }
    names = sorted(stream_names | {n for n in counts if _ID_RE.match(n)})
    if not names:
        return []
    pipe = r.pipeline()
    for name in names:
        pipe.hmget(k_meta(name, p), "title", ULTRA_MODE_FIELD)
        pipe.xinfo_stream(k_stream(name, p))
    results = pipe.execute(raise_on_error=False)
    rows = []
    for i, name in enumerate(names):
        meta_vals, summary = results[2 * i:2 * i + 2]
        if isinstance(meta_vals, redis_errors("RedisError")):
            raise meta_vals
        title, ultra_val = meta_vals if isinstance(meta_vals, (list, tuple)) and len(meta_vals) == 2 else (None, None)
        if isinstance(summary, redis_errors("ResponseError")) and str(summary) == "no such key":
            summary = {}
        if isinstance(summary, redis_errors("RedisError")):
            raise summary
        last = summary.get("last-entry")
        last_ms = ms_of(last[0]) if last else None
        room_counts = counts.get(name, dict.fromkeys(("present", "working", "blocked"), 0))
        stalled = bool(
            last and name in possible_stalls and not room_counts["working"]
            and stalled_room(r, name, stall_minutes, prefix=p)
        )
        rows.append({
            "room": name,
            "title": title or "",
            "ultra": ultra_val == "1",
            "messages": summary.get("length", 0),
            "last_activity_ms": last_ms,
            "last_activity": iso_from_ms(last_ms),
            **room_counts,
            "stalled": stalled,
        })
    return sorted(rows, key=lambda row: (row["last_activity_ms"] or 0, row["present"]), reverse=True)


def list_archived(r, prefix=None):
    """Archived rooms, newest archive first, with remaining retention."""
    p = prefix or key_prefix()
    aprefix = archive_prefix(p)
    keys = list(r.scan_iter(match=f"{aprefix}*:{p}:stream:*", count=SCAN_COUNT))
    if not keys:
        return []
    parsed = []
    pipe = r.pipeline()
    for key in keys:
        room, stamp, _ = key[len(aprefix):].split(":", 2)
        aid = f"{room}:{stamp}"
        parsed.append((aid, room, int(stamp)))
        pipe.ttl(key)
        pipe.hget(f"{aprefix}{aid}:{k_meta(room, p)}", "title")
        pipe.xlen(key)
    results = pipe.execute()
    now_ms = int(time.time() * 1000)
    rows = []
    for i, (aid, room, stamp_ms) in enumerate(parsed):
        raw_ttl, title, length = results[3 * i:3 * i + 3]
        ttl = max(raw_ttl, 0)
        rows.append({
            "archive_id": aid,
            "room": room,
            "archived_ms": stamp_ms,
            "archived": iso_from_ms(stamp_ms),
            "title": title or "",
            "messages": length,
            "expires_in": ttl,
            "expires": iso_from_ms(now_ms + ttl * 1000),
        })
    return sorted(rows, key=lambda row: row["archived_ms"], reverse=True)


def has_worker_process(room):
    """True when a worker of `room` runs on this machine. Presence expires while the machine sleeps; the process stays."""
    return any(may_be_running(path) for path in glob.glob(os.path.join(glob.escape(room_file(room, "")), "*.pid")))


def may_be_running(pid_file):
    try:
        with open(pid_file) as f:
            os.kill(int(f.read()), 0)
    except PermissionError:  # a sandbox hides whether it runs
        return True
    except (OSError, ValueError, OverflowError):
        return False
    return True


def sweep_idle(r, hours, retain_seconds, archived=None, prefix=None):
    """Archive every idle room with nobody present and no worker running here; returns archive results. 0 hours disables."""
    archived = [] if archived is None else archived
    if not hours:
        return archived
    idle_ms = hours * 3_600_000
    cutoff = time.time() * 1000 - idle_ms
    for row in list_rooms(r, prefix=prefix):
        if row["present"] or (row["last_activity_ms"] or 0) > cutoff:
            continue
        if has_worker_process(row["room"]):
            continue
        result = archive_room(r, row["room"], retain_seconds, idle_ms=idle_ms, prefix=prefix)
        if result["status"] == "ok":
            archived.append(result)
    return archived


# ---- rollover --------------------------------------------------------------

MOVE_HOPS = 5
BUSY_DAY_POSTS = 1500
CARRY_FIELDS_SKIPPED = ("finished_id", "replay_floor", "backlog_floor")
ROLL_UNREAD_CAP = 100
ROLL_UNREAD_SCAN_CAP = 1000


def moved_to(r, room, prefix=None):
    """The room `room` was rolled into, following up to MOVE_HOPS moves; `room` itself when it never moved."""
    for _ in range(MOVE_HOPS):
        target = r.get(k_moved(room, prefix))
        if not target:
            break
        room = target
    return room


def _pinned_summary(old, aid, roster):
    lines = [f"Room {old} was rolled into this one; its history is archive {aid} (thebees tail --archive {aid})."]
    for member in roster:
        lines.append(f"- {member['agent']} ({member.get('role') or 'member'}, {member.get('state') or '?'}): "
                     f"{member.get('doing') or '-'}")
        if member.get("notes"):
            lines.append("  notes: " + " ".join(member["notes"].split())[:400])
    return "\n".join(lines)


def _narrow_fields(raw_fields, post, needed, groups_by_agent):
    """Copy `raw_fields` with `to` and `cc` narrowed to `needed`, preserving who wakes vs who stays held."""
    wake_targets = [
        a for a in needed
        if not (post.get("cc") and not addressed_to(primary_targets(post), a, groups_by_agent[a]))
    ]
    cc_targets = [a for a in needed if a not in wake_targets]
    fields = dict(raw_fields)
    fields["to"] = ",".join(wake_targets + cc_targets)
    if cc_targets:
        fields["cc"] = ",".join(cc_targets)
    else:
        fields.pop("cc", None)
    return fields


def _carried_fields(raw_fields, msg_id):
    """Copy `raw_fields` into a successor room, preserving verdict origin ID and incrementing roll hops."""
    out = {**raw_fields, "carried_from": msg_id}
    if raw_fields.get("kind") == VERDICT:
        origin_id = (raw_fields.get("origin_id") or "").strip()
        if origin_id:
            try:
                hops = int(raw_fields.get("origin_hops") or 1) + 1
            except ValueError:
                hops = 2
        elif (raw_fields.get("carried_from") or "").strip():
            origin_id = raw_fields["carried_from"].strip()
            hops = 2
        else:
            origin_id = msg_id
            hops = 1
        out["origin_id"] = origin_id
        out["origin_hops"] = str(hops)
    return out


def _held_verdict(raw_fields, msg_id):
    """A verdict copied into the successor room. `cc` names everyone in `to`, so no one is woken by a recorded verdict."""
    return {**_carried_fields(raw_fields, msg_id), "cc": raw_fields.get("to", "all")}


def _carry_latest_verdicts(r, old, snapshot_head, p):
    """(id, fields) of the newest verdict per (sender, sha) in `old` up to `snapshot_head` (all when None), in order."""
    if snapshot_head == "0-0":
        return []
    latest = {}
    for msg_id, fields in _stream_pages(r, k_stream(old, p)):
        if snapshot_head and id_key(msg_id) > id_key(snapshot_head):
            break
        if fields.get("kind") == VERDICT and fields.get("sha") and fields.get("status") in VERDICT_STATUSES:
            key = (fields.get("from", "?"), fields["sha"])
            order = _verdict_order(msg_id, fields)
            if key not in latest or order > latest[key][0]:
                latest[key] = (order, msg_id, fields)
    return [(msg_id, fields) for _, msg_id, fields in sorted(latest.values(), key=lambda entry: entry[0])]


def _carry_pending_posts(r, old, new, aid, roster, snapshot_head, p):
    """Replay unread posts (up to ROLL_UNREAD_CAP per active member) and roll-window posts into `new`."""
    stream_arch = archive_stream(aid, p)
    stream_new = k_stream(new, p)
    active = [m for m in roster if m.get("state") != "retired"]
    groups_by_agent = {m["agent"]: set(m.get("groups") or ()) for m in active}
    old_cursors = {}
    floors = {}
    for m in active:
        agent = m["agent"]
        cur = r.get(k_cursor(old, agent, p))
        old_cursors[agent] = cur if cur is not None else snapshot_head
        floors[agent] = r.hmget(archive_member(aid, agent, p), "replay_floor", "backlog_floor", "blind")

    def can_deliver(post, agent):
        replay_floor, backlog_floor, blind_flag = floors[agent]
        return deliverable(
            post, agent, groups=groups_by_agent[agent],
            replay_floor=replay_floor, backlog_floor=backlog_floor, blind=(blind_flag == "1"),
        )

    # Part 1: Pre-roll unread posts (<= snapshot_head) for lagging active members, bounded reverse scan.
    still_lagging = {a for a in old_cursors if id_key(old_cursors[a]) < id_key(snapshot_head)}
    unread_counts = dict.fromkeys(still_lagging, 0)
    pre_roll = []
    if still_lagging and snapshot_head != "0-0":
        upper, scanned = snapshot_head, 0
        while still_lagging and scanned < ROLL_UNREAD_SCAN_CAP:
            batch = min(BACKLOG_PAGE_SIZE, ROLL_UNREAD_SCAN_CAP - scanned)
            entries = r.xrevrange(stream_arch, max=upper, count=batch)
            if not entries:
                break
            scanned += len(entries)
            for msg_id, raw_fields in entries:
                post = fields_to_msg(msg_id, raw_fields)
                needed = []
                for agent in list(still_lagging):
                    if id_key(msg_id) <= id_key(old_cursors[agent]):
                        still_lagging.discard(agent)
                        continue
                    if can_deliver(post, agent):
                        needed.append(agent)
                        unread_counts[agent] += 1
                        if unread_counts[agent] >= ROLL_UNREAD_CAP:
                            still_lagging.discard(agent)
                if needed:
                    pre_roll.append((msg_id, raw_fields, post, needed, False))
                if not still_lagging:
                    break
            upper = f"({entries[-1][0]}"
    pre_roll.reverse()

    # Part 2: Roll-window posts (> snapshot_head) written to `old` between snapshot and archive.
    roll_window = []
    lower = f"({snapshot_head}" if snapshot_head != "0-0" else "-"
    while True:
        entries = r.xrange(stream_arch, min=lower, count=BACKLOG_PAGE_SIZE)
        if not entries:
            break
        for msg_id, raw_fields in entries:
            post = fields_to_msg(msg_id, raw_fields)
            needed = [a for a in old_cursors if id_key(msg_id) > id_key(old_cursors[a]) and can_deliver(post, a)]
            roll_window.append((msg_id, raw_fields, post, needed, True))
        lower = f"({entries[-1][0]}"

    if not pre_roll and not roll_window:
        return
    pipe = r.pipeline(transaction=False)
    queued = 0
    for msg_id, raw_fields, post, needed, is_window in pre_roll + roll_window:
        eligible = [a for a in old_cursors if can_deliver(post, a)]
        if not needed:
            if is_window and post["kind"] == VERDICT:
                pipe.xadd(stream_new, _held_verdict(raw_fields, msg_id))
                queued += 1
            elif is_window and not eligible:
                pipe.xadd(stream_new, _carried_fields(raw_fields, msg_id))
                queued += 1
            continue
        if len(needed) == len(eligible):
            pipe.xadd(stream_new, _carried_fields(raw_fields, msg_id))
        else:
            pipe.xadd(stream_new, _carried_fields(_narrow_fields(raw_fields, post, needed, groups_by_agent), msg_id))
        queued += 1
    if queued:
        pipe.execute()


def _delete_room_cursors(r, room, p):
    keys = list(r.scan_iter(match=k_cursor(room, "*", p), count=SCAN_COUNT))
    if keys:
        r.delete(*keys)


def _room_archive_ids(r, room, p):
    """Archive IDs (`<room>:<stamp>`) currently holding an archived stream for `room`."""
    aprefix = archive_prefix(p)
    suffix = f":{k_stream(room, p)}"
    ids = set()
    for key in r.scan_iter(match=f"{aprefix}{room}:*{suffix}", count=SCAN_COUNT):
        aid = key[len(aprefix):-len(suffix)]
        name, sep, stamp = aid.rpartition(":")
        if sep and name == room and stamp.isdigit():
            ids.add(aid)
    return ids


def roll_room(r, old, new, retain_seconds, prefix=None):
    """Open `new` with `old`'s title, members, groups, notes and newest briefs; archive `old`; point `old` at `new`.

    Returns (status, detail): ("ok", archive id), ("absent", None), ("taken", None), ("moved", target) when `new` was
    itself rolled away, or ("failed", reason) after undoing the new room. The new room and every member's cursor exist
    before the redirect does, so a post that follows the redirect is never skipped, and the redirect lives as long as
    the archive. Unread posts for active members and posts written to `old` during the roll window are carried into
    `new` after the pinned summary.
    """
    p = prefix or key_prefix()
    if not r.exists(k_stream(old, p)):
        return "absent", None
    if r.exists(k_moved(new, p)):
        return "moved", r.get(k_moved(new, p))
    if r.exists(k_stream(new, p), k_meta(new, p)) or any(r.scan_iter(match=k_member(new, "*", p), count=SCAN_COUNT)):
        return "taken", None
    head = r.xrevrange(k_stream(old, p), count=1)
    snapshot_head = head[0][0] if head else "0-0"
    roster = [{**m, "notes": load_notes(r, old, m["agent"])[0]} for m in list_roster(r, old)]
    prior_archives = _room_archive_ids(r, old, p)
    pre_meta = r.hgetall(k_meta(old, p))
    archiving = False
    try:
        copied_meta = _open_successor(r, old, new, roster, p, snapshot_head)
        snap_meta = copied_meta if isinstance(copied_meta, dict) else pre_meta
        r.set(k_moved(old, p), new, ex=max(retain_seconds, 1))
        archiving = True
        archived = archive_room(r, old, retain_seconds, force=True, prefix=p)
        if archived["status"] != "ok":
            raise RuntimeError(f"archiving {old} returned {archived['status']}")
        aid = archived["archive_id"]
    except (*redis_errors("RedisError"), RuntimeError) as exc:
        if archiving and not r.exists(k_stream(old, p)):
            recovered = _room_archive_ids(r, old, p) - prior_archives
            if not recovered:
                _delete_room_cursors(r, old, p)
                return "ok", "?"
            aid = max(recovered, key=lambda a: int(a.rsplit(":", 1)[1]))
        else:
            r.delete(k_moved(old, p))
            clear_room(r, new, force=True, prefix=p)
            return "failed", str(exc)
    r.xadd(k_stream(new, p), make_fields("thebees", "all", _pinned_summary(old, aid, roster), kind="fyi", topic="pinned"))
    if aid and aid != "?":
        _reconcile_rolled_meta(r, new, aid, snap_meta, p)
    _carry_pending_posts(r, old, new, aid, roster, snapshot_head, p)
    _delete_room_cursors(r, old, p)
    return "ok", aid


def is_ultra(r, room, archive_id=None):
    key = archive_meta(archive_id) if archive_id else k_meta(room)
    return r.hget(key, ULTRA_MODE_FIELD) == "1"


def set_ultra(r, room, enabled):
    key = k_meta(room)
    if enabled:
        r.hset(key, ULTRA_MODE_FIELD, "1")
    else:
        r.hdel(key, ULTRA_MODE_FIELD)


def get_goal(r, room, archive_id=None):
    key = archive_meta(archive_id) if archive_id else k_meta(room)
    goal, subtitle = r.hmget(key, GOAL_FIELD, GOAL_SUBTITLE_FIELD)
    return goal or "", subtitle or ""


def set_goal(r, room, goal=None, subtitle=None, *, clear=False):
    key = k_meta(room)
    if clear:
        r.hdel(key, GOAL_FIELD, GOAL_SUBTITLE_FIELD)
        return
    if goal is not None:
        cleaned = goal.strip()
        if cleaned:
            r.hset(key, GOAL_FIELD, cleaned)
        else:
            r.hdel(key, GOAL_FIELD)
        if subtitle is None:
            r.hdel(key, GOAL_SUBTITLE_FIELD)
    if subtitle is not None:
        cleaned_sub = subtitle.strip()
        if cleaned_sub:
            r.hset(key, GOAL_SUBTITLE_FIELD, cleaned_sub)
        else:
            r.hdel(key, GOAL_SUBTITLE_FIELD)


def _is_carried_meta_field(field, value):
    if field.startswith(PANEL_STATE_PREFIX) or field.startswith(PANEL_HANDOFF_PREFIX):
        return True
    return bool(value and field in (
        "title", "local_mode", ULTRA_MODE_FIELD, GOAL_FIELD, GOAL_SUBTITLE_FIELD, "panel_owner",
    ))


def _is_panel_meta_field(field):
    return field == "panel_owner" or field.startswith(PANEL_STATE_PREFIX) or field.startswith(PANEL_HANDOFF_PREFIX)


def _can_apply_archived_field(field, cur_val, snap_val, final_val):
    """Whether `k_meta(new)` still holds the exact pre-roll token so an archived roll-window delta applies safely."""
    if field.startswith(PANEL_HANDOFF_PREFIX):
        # Only reconcile deletions/updates of tokenized handoffs (`<sha>:<nonce>`) whose unique token is still unchanged;
        # a bare legacy SHA or a fresh successor handoff has a different token and cannot be clobbered by ABA.
        if snap_val is None:
            return cur_val is None
        return ":" in snap_val and cur_val == snap_val
    return cur_val == snap_val


def _reconcile_rolled_meta(r, new, aid, snap_meta, p):
    """Apply roll-window panel meta additions, updates, and deletions from `archive_meta(aid)` onto `k_meta(new)`."""
    final_meta = r.hgetall(archive_meta(aid, p))
    changed = [
        f for f in (snap_meta.keys() | final_meta.keys())
        if _is_panel_meta_field(f) and final_meta.get(f) != snap_meta.get(f)
    ]
    if not changed:
        return
    new_meta_key = k_meta(new, p)
    for field in changed:
        snap_val = snap_meta.get(field)
        final_val = final_meta.get(field)
        for _ in range(8):
            pipe = r.pipeline(transaction=True)
            try:
                pipe.watch(new_meta_key)
                cur_val = pipe.hget(new_meta_key, field)
                if field == "panel_owner":
                    if cur_val is None and final_val:
                        pipe.multi()
                        pipe.hset(new_meta_key, field, final_val)
                        pipe.execute()
                    else:
                        pipe.unwatch()
                    break
                if _can_apply_archived_field(field, cur_val, snap_val, final_val):
                    pipe.multi()
                    if final_val is None:
                        pipe.hdel(new_meta_key, field)
                    else:
                        pipe.hset(new_meta_key, field, final_val)
                    pipe.execute()
                    break
                if field.startswith(PANEL_STATE_PREFIX) and cur_val and final_val:
                    cur_obj = parse_panel_state(cur_val)
                    final_obj = parse_panel_state(final_val)
                    snap_obj = parse_panel_state(snap_val) if snap_val else None
                    if isinstance(cur_obj, dict) and isinstance(final_obj, dict):
                        snap_wts = snap_obj.get("sha_wts", {}) if isinstance(snap_obj, dict) else {}
                        final_wts = final_obj.get("sha_wts", {}) if isinstance(final_obj.get("sha_wts"), dict) else {}
                        cur_wts = dict(cur_obj.get("sha_wts", {})) if isinstance(cur_obj.get("sha_wts"), dict) else {}
                        added = {k: v for k, v in final_wts.items() if k not in snap_wts and k not in cur_wts}
                        if added:
                            cur_wts.update(added)
                            cur_obj["sha_wts"] = cur_wts
                            pipe.multi()
                            pipe.hset(new_meta_key, field, json.dumps(cur_obj, sort_keys=True))
                            pipe.execute()
                            break
                pipe.unwatch()
                break
            except redis_errors("WatchError"):
                continue
            finally:
                pipe.reset()


def _open_successor(r, old, new, roster, p, snapshot_head=None):
    stream = k_stream(new, p)
    meta_src = r.hgetall(k_meta(old, p))
    ancestors = {old} | set(r.smembers(k_ancestors(old, p)))
    pipe = r.pipeline(transaction=True)
    initial_meta = {
        field: value for field, value in meta_src.items()
        if _is_carried_meta_field(field, value)
    }
    if initial_meta:
        pipe.hset(k_meta(new, p), mapping=initial_meta)
    if ancestors:
        pipe.sadd(k_ancestors(new, p), *ancestors)
    for member in roster:
        agent = member["agent"]
        fields = {k: v for k, v in r.hgetall(k_member(old, agent, p)).items() if k not in CARRY_FIELDS_SKIPPED}
        if fields:
            pipe.hset(k_member(new, agent, p), mapping=fields)
        groups = r.smembers(k_groups(old, agent, p))
        if groups:
            pipe.sadd(k_groups(new, agent, p), *groups)
        notes = r.hgetall(k_notes(old, agent, p))
        if notes:
            pipe.hset(k_notes(new, agent, p), mapping=notes)
        if r.exists(k_presence(old, agent, p)):
            pipe.set(k_presence(new, agent, p), now_iso(), ex=PRESENCE_TTL)
        brief, _ = member_context(r, old, agent, groups, max_posts=0)
        if brief and names_agent(brief["to"], agent):
            pipe.xadd(stream, {**make_fields(brief["from"], agent, brief["body"], topic="brief"), "carried_from": brief["id"]})
    for msg_id, fields in _carry_latest_verdicts(r, old, snapshot_head, p):
        pipe.xadd(stream, _held_verdict(fields, msg_id))
    pipe.execute()
    head = r.xrevrange(stream, count=1)
    start = head[0][0] if head else "0-0"
    pipe = r.pipeline(transaction=True)
    for member in roster:
        pipe.set(k_cursor(new, member["agent"], p), start)
    pipe.execute()
    return meta_src


def busy_rooms(r, rooms, now_ms, limit=BUSY_DAY_POSTS, prefix=None):
    """The rooms with more than `limit` posts in the last 24 h; only streams longer than `limit` are read."""
    p = prefix or key_prefix()
    pipe = r.pipeline(transaction=False)
    for room in rooms:
        pipe.xlen(k_stream(room, p))
    long_rooms = [room for room, length in zip(rooms, pipe.execute()) if length > limit]
    for room in long_rooms:
        pipe.xrange(k_stream(room, p), min=str(now_ms - 86_400_000), count=limit + 1)
    return [room for room, entries in zip(long_rooms, pipe.execute()) if len(entries) > limit]
