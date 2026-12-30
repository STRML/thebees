"""`thebees gc`: reclaim orphaned panel worktrees, stale shared build caches, and old room state.

Safe by design:
- Protects every panel worktree and build cache currently referenced by any non-retired worker/verifier
  in Redis, any active room's declared `panel_state:*` head checkout, OR any live PID file under
  `<state_dir>/<room>/*.pid` (both online and offline).
- Fails closed on Redis connect, `list_rooms`, or `list_roster` errors unless `--force` is passed.
- Protects reserved account-wide state directories (`blocked`, `.headroom`, and any dot-prefixed entries).
- Refuses to touch `panel-wt-*` directories, build caches, or room logs when Redis is unreachable or
  liveness data is incomplete unless `--force` is passed.
- Never follows symlinks, never deletes outside `<state_dir>` or `<build_cache.dir>`, and only cleans
  `.last_used`-stamped entries inside a `.thebees-build-cache`-marked cache root.
- Prefers `git worktree remove --force <path>` for linked panel worktrees (including bare and
  `--separate-git-dir` repositories) so repository worktree metadata stays clean; falls back to
  symlink-safe directory removal only for genuinely orphaned `panel-wt-*` directories.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time

from typing import NamedTuple

from thebees import build_cache, config as thebees_config, panel, panel_cmd, spawn, store

DEFAULT_MAX_AGE_DAYS = build_cache.DEFAULT_MAX_AGE_DAYS
PANEL_GRACE_SECONDS = 300.0
AUTO_GC_INTERVAL_SECS = 86400.0
AUTO_GC_STAMP_FILE = ".last-auto-gc"
AUTO_GC_LOCK_FILE = ".auto-gc.lock"
AUTO_GC_LOG_FILE = ".auto-gc.log"
AUTO_GC_ENV_GUARD = "THEBEES_IN_AUTO_GC"
_PANEL_WT_NAME_RE = re.compile(r"^panel-wt-(.+)-([0-9a-f]{12})$")
# Non-room subdirectories that share `store.state_root()` under the default prefix (blocks, headroom cache).
_RESERVED_STATE_DIRS = frozenset({"blocked", ".headroom"})


def _is_reserved_state_dir(name):
    return name in _RESERVED_STATE_DIRS or name.startswith(".")


def _dir_bytes(path):
    """Best-effort recursive byte count of `path` without following symlinks."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(st.st_mode):
                        total += st.st_size
        except OSError:
            continue
    return total


def _fmt_bytes(num):
    size = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{int(num)} B"


def _room_has_live_pid(room_dir):
    try:
        names = os.listdir(room_dir)
    except OSError:
        return False
    for name in names:
        if not name.endswith(".pid"):
            continue
        full = os.path.join(room_dir, name)
        if os.path.islink(full):
            continue
        if store.may_be_running(full):
            return True
    return False


class _ActiveState(NamedTuple):
    r: object
    workspaces: set
    rooms: set
    repo_ids: set
    cache_paths: set
    protected_rooms: set
    incomplete: bool
    room_to_canonical: dict
    room_family: dict
    zombie_rooms: set = frozenset()


_GHOST_MEMBER_GRACE_SECONDS = 3600.0


def _parse_iso_ts(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _is_dead_streamless_member(member, *, now, max_age_days):
    """True when a member in a streamless, metaless room is clearly a dead zombie key."""
    if member.get("present"):
        return False
    if member.get("state") == "retired":
        return True
    joined_ts = _parse_iso_ts(member.get("joined"))
    state_ts = _parse_iso_ts(member.get("state_at"))
    # Ghost member hash re-created after archive by a trailing set_state (no `joined` field).
    if joined_ts is None:
        if state_ts is None:
            return True
        return (now - state_ts) >= max(PANEL_GRACE_SECONDS, _GHOST_MEMBER_GRACE_SECONDS)
    latest_ts = max(joined_ts, state_ts) if state_ts is not None else joined_ts
    stale_secs = max(float(max_age_days), 1.0) * 86400.0
    return (now - latest_ts) >= stale_secs


def _room_family_has_live_pid(state_root, room_names):
    for name in room_names:
        if not isinstance(name, str) or not name or "\x00" in name:
            continue
        rdir = os.path.join(state_root, name)
        if not os.path.islink(rdir) and os.path.isdir(rdir) and _room_has_live_pid(rdir):
            return True
    return False


def _member_has_live_pid_in_rooms(state_root, room_names, agent):
    if not isinstance(agent, str) or not agent or "\x00" in agent:
        return False
    for name in room_names:
        if not isinstance(name, str) or not name or "\x00" in name:
            continue
        rdir = os.path.join(state_root, name)
        if os.path.islink(rdir) or not os.path.isdir(rdir):
            continue
        pid_file = os.path.join(rdir, f"{agent}.pid")
        if not os.path.islink(pid_file) and store.may_be_running(pid_file):
            return True
    return False


def _record_active_workspace(cfg, ws, active_workspaces, active_repo_ids, active_cache_paths):
    """Record an active workspace and its cache identities; returns False if Git identity discovery failed."""
    if not isinstance(ws, str) or not ws or "\x00" in ws:
        return True
    try:
        real = os.path.realpath(ws)
    except (OSError, ValueError):
        return True
    active_workspaces.add(real)
    if os.path.isdir(real):
        try:
            repo_id, _ = build_cache.repo_identity(real, strict=True)
            _, writable = build_cache.env_for_workspace(
                cfg, real, base_env={}, touch=False, respect_disable_env=False, strict_git=True,
            )
        except RuntimeError as exc:
            sys.stderr.write(
                f"thebees gc: warning: cannot identify repo for active workspace {store.terminal_line(real)} "
                f"({store.terminal_line(str(exc))}); treating scan as incomplete\n"
            )
            return False
        active_repo_ids.add(repo_id)
        active_repo_ids.add(f"{repo_id}-panel")
        for path in writable:
            try:
                active_cache_paths.add(os.path.realpath(path))
            except (OSError, ValueError):
                pass
    return True


def _discover_all_rooms(r):
    """Discover every room with a stream, live presence, member record, room meta, or ancestor set."""
    rooms = set()
    for row in store.list_rooms(r):
        rooms.add(row["room"] if isinstance(row, dict) else str(row))
    p = store.key_prefix()
    member_prefix = f"{p}:member:"
    for key in r.scan_iter(match=f"{member_prefix}*:*", count=store.SCAN_COUNT):
        parts = key.split(":", 3)
        if len(parts) >= 4 and parts[2]:
            rooms.add(parts[2])
    for kind in ("meta", "ancestors"):
        pref = f"{p}:{kind}:"
        for key in r.scan_iter(match=f"{pref}*", count=store.SCAN_COUNT):
            room = key[len(pref):]
            if room:
                rooms.add(room)
    return sorted(rooms)


def _record_raw_corrupt_panel_paths(r, room, track, cfg, active_workspaces, active_repo_ids, active_cache_paths):
    """Best-effort protection of any `sha_wts` paths inside a corrupt `panel_state:<track>` payload."""
    try:
        raw = r.hget(store.k_meta(room), store.panel_state_field(track))
        obj = json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return
    if isinstance(obj, dict) and isinstance(obj.get("sha_wts"), dict):
        for path in obj["sha_wts"].values():
            _record_active_workspace(cfg, path, active_workspaces, active_repo_ids, active_cache_paths)


def _active_state(url, cfg=None, *, r=None, state_root=None, max_age_days=DEFAULT_MAX_AGE_DAYS):
    """Snapshot live rooms, ancestors, workspaces, caches, and scan completeness from Redis."""
    if r is None:
        try:
            r = store.connect(url)
        except Exception:  # noqa: BLE001
            return _ActiveState(None, set(), set(), set(), set(), set(), True, {}, {}, set())

    sroot = state_root or os.path.realpath(store.state_root())
    now = time.time()
    active_workspaces = set()
    active_rooms = set()
    active_repo_ids = set()
    active_cache_paths = set()
    protected_rooms = set()
    zombie_rooms = set()
    room_to_canonical = {}
    room_family = {}
    incomplete = False
    try:
        discovered_rooms = _discover_all_rooms(r)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"thebees gc: warning: Redis room scan failed ({store.terminal_line(str(exc))}); treating as offline\n")
        return _ActiveState(None, active_workspaces, active_rooms, active_repo_ids, active_cache_paths, protected_rooms, True, room_to_canonical, room_family, zombie_rooms)

    for room in discovered_rooms:
        ancestors = set()
        try:
            ancestors = set(store.room_ancestors(r, room))
        except Exception as exc:  # noqa: BLE001
            active_rooms.add(room)
            protected_rooms.add(room)
            incomplete = True
            sys.stderr.write(
                f"thebees gc: warning: cannot read ancestors for room {store.terminal_line(room)} "
                f"({store.terminal_line(str(exc))}); protecting rooms and caches\n"
            )
        family = {room} | ancestors
        for name in family:
            room_to_canonical[name] = room
            room_family.setdefault(name, set()).update(family)

        try:
            roster = store.list_roster(r, room)
        except Exception as exc:  # noqa: BLE001
            active_rooms.update(family)
            protected_rooms.update(family)
            incomplete = True
            sys.stderr.write(
                f"thebees gc: warning: cannot read roster for room {store.terminal_line(room)} "
                f"({store.terminal_line(str(exc))}); protecting rooms and caches\n"
            )
            roster = None

        has_stream_or_meta = True
        if roster is not None and not ancestors:
            try:
                has_stream_or_meta = bool(r.exists(store.k_stream(room), store.k_meta(room)))
            except Exception:  # noqa: BLE001
                has_stream_or_meta = True

        if (
            not has_stream_or_meta
            and not ancestors
            and roster is not None
            and not _room_family_has_live_pid(sroot, family)
            and all(
                _is_dead_streamless_member(m, now=now, max_age_days=max_age_days)
                and not _member_has_live_pid_in_rooms(sroot, family, m.get("agent"))
                for m in roster
            )
        ):
            zombie_rooms.add(room)
            continue

        active_rooms.update(family)
        if roster is not None:
            for member in roster:
                if member.get("state") == "retired":
                    if not _member_has_live_pid_in_rooms(sroot, family, member.get("agent")):
                        continue
                if not _record_active_workspace(cfg, member.get("workspace"), active_workspaces, active_repo_ids, active_cache_paths):
                    incomplete = True

        try:
            states = store.parse_panel_states(r, room)
        except Exception as exc:  # noqa: BLE001
            protected_rooms.update(family)
            incomplete = True
            sys.stderr.write(
                f"thebees gc: warning: cannot read panel state for room {store.terminal_line(room)} "
                f"({store.terminal_line(str(exc))}); protecting rooms and caches\n"
            )
            continue
        for track, state in states.items():
            if state is None:
                protected_rooms.update(family)
                incomplete = True
                sys.stderr.write(
                    f"thebees gc: warning: corrupt panel state for room {store.terminal_line(room)} "
                    f"track {store.terminal_line(track or '-')}; treating scan as incomplete\n"
                )
                _record_raw_corrupt_panel_paths(r, room, track, cfg, active_workspaces, active_repo_ids, active_cache_paths)
                continue
            head_sha = state.get("head_sha")
            sha_wts = state.get("sha_wts")
            if not isinstance(head_sha, str) or not isinstance(sha_wts, dict):
                protected_rooms.update(family)
                incomplete = True
                sys.stderr.write(
                    f"thebees gc: warning: malformed panel state fields for room {store.terminal_line(room)} "
                    f"track {store.terminal_line(track or '-')}; treating scan as incomplete\n"
                )
                continue
            head_norm = head_sha.lower()
            for sha_key, wt_val in sha_wts.items():
                if isinstance(sha_key, str) and sha_key.lower() == head_norm:
                    if not _record_active_workspace(
                        cfg, wt_val, active_workspaces, active_repo_ids, active_cache_paths,
                    ):
                        incomplete = True
    return _ActiveState(
        r, active_workspaces, active_rooms, active_repo_ids, active_cache_paths,
        protected_rooms, incomplete, room_to_canonical, room_family, zombie_rooms,
    )


def _worktree_gitdir(wt_path):
    """Resolved gitdir path from a linked worktree's `.git` file, or None."""
    dot_git = os.path.join(wt_path, ".git")
    if os.path.islink(dot_git) or not os.path.isfile(dot_git):
        return None
    try:
        with open(dot_git, encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    gitdir = first[len("gitdir:"):].strip()
    if not gitdir or "\x00" in gitdir:
        return None
    if not os.path.isabs(gitdir):
        gitdir = os.path.join(wt_path, gitdir)
    try:
        return os.path.realpath(gitdir)
    except (OSError, ValueError):
        return None


def _owner_repo_from_worktree(wt_path):
    """Resolve the owning git repository (working tree or bare/separate git dir) for a linked worktree, or None."""
    real_gitdir = _worktree_gitdir(wt_path)
    if not real_gitdir:
        return None
    worktrees_dir = os.path.dirname(real_gitdir)
    if os.path.basename(worktrees_dir) != "worktrees":
        return None
    common_git_dir = os.path.dirname(worktrees_dir)
    if not os.path.isdir(common_git_dir):
        return None
    if os.path.basename(common_git_dir) == ".git":
        repo_root = os.path.dirname(common_git_dir)
        return repo_root if os.path.isdir(repo_root) else None
    return common_git_dir


def _worktree_is_locked(wt_path):
    real_gitdir = _worktree_gitdir(wt_path)
    if not real_gitdir:
        return False
    return os.path.exists(os.path.join(real_gitdir, "locked"))


def _load_owner_worktrees(owner_dir):
    """Return `(git_cwd, frozenset_of_worktree_realpaths)` for normal, bare, or `--separate-git-dir` repos."""
    try:
        repo = panel_cmd._load_repo(owner_dir)
        return repo.root, repo.worktrees
    except panel_cmd.PanelError:
        pass
    try:
        res = panel.hardened_git(owner_dir, ["worktree", "list", "--porcelain"], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    wts = set()
    for line in res.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("worktree "):
            p = line[len("worktree "):].strip()
            if p:
                wts.add(os.path.realpath(p))
    return owner_dir, frozenset(wts)


def _safe_rmtree_inside(path, boundary_root):
    """Remove `path` only when it is a non-symlink directory strictly inside `boundary_root`."""
    if os.path.islink(path):
        raise ValueError(f"refusing to remove symlink {path}")
    real_root = os.path.realpath(boundary_root)
    real_path = os.path.realpath(path)
    if not real_path.startswith(real_root + os.sep):
        raise ValueError(f"refusing to remove {path} outside {real_root}")
    shutil.rmtree(path)


def _resolve_canonical_room(r, room, room_to_canonical):
    if room in room_to_canonical:
        return room_to_canonical[room]
    if r is None:
        return room
    try:
        return store.moved_to(r, room)
    except Exception:  # noqa: BLE001
        return room


def _prune_redis_sha_wt(r, room, wt_path):
    """Drop `wt_path` from any `panel_state:*` `sha_wts` in `room` (following rolls) via CAS."""
    if r is None:
        return
    try:
        target = store.moved_to(r, room)
    except Exception:  # noqa: BLE001
        return
    real_target = os.path.realpath(wt_path)
    try:
        states = store.parse_panel_states(r, target)
    except Exception:  # noqa: BLE001
        return
    meta_key = store.k_meta(target)
    try:
        existing_owner = r.hget(meta_key, "panel_owner")
    except Exception:  # noqa: BLE001
        return
    if existing_owner is not None:
        try:
            local_owner = panel_cmd._read_local_owner_id()
        except panel_cmd.PanelError:
            return
        if existing_owner != local_owner:
            return
    for track, state in states.items():
        if state is None:
            continue
        field = store.panel_state_field(track)
        cur_room = target
        for _ in range(8):
            moved_key = store.k_moved(cur_room)
            cur_meta = store.k_meta(cur_room)
            pipe = r.pipeline(transaction=True)
            try:
                pipe.watch(cur_meta, moved_key)
                if pipe.exists(moved_key):
                    pipe.unwatch()
                    cur_room = store.moved_to(r, cur_room)
                    continue
                raw = pipe.hget(cur_meta, field)
                current = store.parse_panel_state(raw)
                if current is None:
                    pipe.unwatch()
                    break
                recorded = current.get("sha_wts")
                if not isinstance(recorded, dict):
                    pipe.unwatch()
                    break
                head_sha = current.get("head_sha")
                head_norm = head_sha.lower() if isinstance(head_sha, str) else None
                updated = {
                    sha: p for sha, p in recorded.items()
                    if not (
                        (not isinstance(sha, str) or sha.lower() != head_norm)
                        and isinstance(p, str)
                        and "\x00" not in p
                        and (p == wt_path or os.path.realpath(p) == real_target)
                    )
                }
                if updated == recorded:
                    pipe.unwatch()
                    break
                current["sha_wts"] = updated
                pipe.multi()
                pipe.hset(cur_meta, field, json.dumps(current, sort_keys=True))
                pipe.execute()
                break
            except store.redis_errors("WatchError"):
                try:
                    cur_room = store.moved_to(r, cur_room)
                except Exception:  # noqa: BLE001
                    break
                continue
            except Exception:  # noqa: BLE001
                break
            finally:
                pipe.reset()


def _workspace_uses_path(real_wt, active_workspaces):
    prefix = real_wt + os.sep
    return any(ws == real_wt or ws.startswith(prefix) for ws in active_workspaces)


def _recorded_track_and_sha(r, room, wt_path, real_wt):
    """Return `(canonical_room, track, expected_sha, has_corrupt)` for `wt_path` in `room` (following rolls)."""
    if r is None:
        return room, None, None, False
    try:
        canonical = store.moved_to(r, room)
        states = store.parse_panel_states(r, canonical)
    except Exception:  # noqa: BLE001
        return room, None, None, True
    has_corrupt = False
    for track, state in states.items():
        if state is None:
            has_corrupt = True
            continue
        sha_wts = state.get("sha_wts")
        if not isinstance(sha_wts, dict):
            continue
        for sha, path in sha_wts.items():
            if isinstance(path, str) and "\x00" not in path and (path == wt_path or os.path.realpath(path) == real_wt):
                return canonical, track, sha, has_corrupt
    return canonical, None, None, has_corrupt


def _parse_panel_wt_name(entry_name):
    """Parse `panel-wt-<track_key>-<12hex>` into `(lock_track, sha12)`, or `(None, None)`."""
    match = _PANEL_WT_NAME_RE.fullmatch(entry_name)
    if not match:
        return None, None
    tkey, sha12 = match.group(1), match.group(2)
    lock_track = "" if tkey == panel_cmd.NO_TRACK_KEY else tkey
    return lock_track, sha12


def _commit_is_referenced(git_cwd, sha):
    """True when `sha` is reachable from at least one ref (branch, tag, or remote) in `git_cwd`."""
    try:
        res = panel.hardened_git(git_cwd, ["for-each-ref", "--count=1", f"--contains={sha}"], timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0 and bool(res.stdout.strip())


def _verified_clean_head(git_cwd, wt_path, expected_sha, sha12):
    """Return `(verified_sha, None)` or `(None, skip_reason)` for non-force removal of a panel worktree."""
    if expected_sha:
        norm_sha = expected_sha.lower()
        if not panel_cmd._head_matches(wt_path, norm_sha):
            return None, "worktree has a modified HEAD (pass --force to remove)"
        return norm_sha, None
    cur_head = _current_head_sha(wt_path)
    if not cur_head or not sha12 or not cur_head.startswith(sha12):
        return None, "worktree HEAD does not match its checkout name (pass --force to remove)"
    if not _commit_is_referenced(git_cwd, cur_head):
        return None, "worktree HEAD is an unreferenced detached commit (pass --force to remove)"
    return cur_head, None


@contextlib.contextmanager
def _acquire_panel_track_flock(repo_root, track, *, create=True):
    """Acquire non-blocking exclusive flock matching `panel_cmd._track_lock` (probing read-only on dry-run)."""
    path = panel_cmd._track_lock_path(repo_root, track)
    base_flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags = base_flags | (os.O_CREAT if create else 0)
    if create:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError as exc:
            yield False, str(exc)
            return
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        if not create:
            yield True, ""
            return
        yield False, "cannot open panel track lock"
        return
    except OSError as exc:
        yield False, str(exc)
        return
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            yield False, "another panel operation is in progress for this track"
            return
        yield True, ""
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _force_remove_orphan_dir(directory, boundary_root):
    _safe_rmtree_inside(directory, boundary_root)


def _dir_is_empty(path):
    try:
        with os.scandir(path) as it:
            return next(it, None) is None
    except OSError:
        return False


def _current_head_sha(wt_path):
    try:
        res = panel.hardened_git(wt_path, ["rev-parse", "HEAD"], timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    sha = res.stdout.decode("ascii", "replace").strip()
    return sha if panel_cmd.FULL_SHA_RE.fullmatch(sha) else None


def _gc_panels(snap, state_root, cfg, url, *, dry_run, force):
    removed, skipped = [], []
    if (snap.r is None or snap.incomplete) and not force:
        skipped.append({
            "kind": "panel_worktree", "path": state_root, "bytes": 0,
            "reason": "Redis unreachable or scan incomplete (pass --force to clean panel worktrees offline)",
        })
        return removed, skipped

    if not os.path.isdir(state_root):
        return removed, skipped

    now = time.time()
    repo_cache = {}
    for room_name in sorted(os.listdir(state_root)):
        if _is_reserved_state_dir(room_name):
            continue
        room_dir = os.path.join(state_root, room_name)
        if os.path.islink(room_dir) or not os.path.isdir(room_dir):
            continue
        canonical_room = _resolve_canonical_room(snap.r, room_name, snap.room_to_canonical)
        family = {room_name, canonical_room} | snap.room_family.get(room_name, set()) | snap.room_family.get(canonical_room, set())
        live_pids = _room_family_has_live_pid(state_root, family)
        try:
            entries = sorted(os.listdir(room_dir))
        except OSError:
            continue
        for entry in entries:
            if not entry.startswith(panel_cmd.WORKTREE_PREFIX):
                continue
            wt_path = os.path.join(room_dir, entry)
            if os.path.islink(wt_path) or not os.path.isdir(wt_path):
                skipped.append({"kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0, "reason": "not a directory"})
                continue
            if (room_name in snap.protected_rooms or canonical_room in snap.protected_rooms) and not force:
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "room Redis state unreadable",
                })
                continue
            real_wt = os.path.realpath(wt_path)
            if _workspace_uses_path(real_wt, snap.workspaces):
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "in use by active verifier",
                })
                continue
            if live_pids:
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "room has live worker PID",
                })
                continue
            if not force and PANEL_GRACE_SECONDS > 0:
                try:
                    age_s = now - os.lstat(wt_path).st_mtime
                except OSError:
                    age_s = PANEL_GRACE_SECONDS
                if age_s < PANEL_GRACE_SECONDS:
                    skipped.append({
                        "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                        "reason": f"recent worktree ({int(max(0.0, age_s))}s < {int(PANEL_GRACE_SECONDS)}s grace)",
                    })
                    continue
            if _worktree_is_locked(wt_path):
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "worktree is locked",
                })
                continue

            dot_git = os.path.join(wt_path, ".git")
            has_dot_git = os.path.lexists(dot_git)
            owner = _owner_repo_from_worktree(wt_path)
            if has_dot_git and owner is None and not force:
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "unreadable or malformed .git metadata (pass --force to remove)",
                })
                continue
            owner_info = None
            if owner:
                real_owner = os.path.realpath(owner)
                if real_owner not in repo_cache:
                    repo_cache[real_owner] = _load_owner_worktrees(real_owner)
                owner_info = repo_cache[real_owner]

            is_registered_wt = owner_info is not None and real_wt in owner_info[1]
            if not is_registered_wt and not force:
                if has_dot_git:
                    if owner and os.path.exists(owner):
                        reason = "cannot inspect owning repository" if owner_info is None else "unregistered git checkout (pass --force to remove)"
                    else:
                        reason = "owning repository missing; checkout cleanliness unverifiable (pass --force to remove)"
                    skipped.append({"kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0, "reason": reason})
                    continue
                if not _dir_is_empty(wt_path):
                    skipped.append({
                        "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                        "reason": "unverifiable non-git panel directory contains files (pass --force to remove)",
                    })
                    continue

            rec_room, rec_track, rec_sha, rec_corrupt = _recorded_track_and_sha(snap.r, canonical_room, wt_path, real_wt)
            if rec_corrupt and not force:
                skipped.append({
                    "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                    "reason": "room has corrupt panel state (pass --force to remove)",
                })
                continue
            inferred_track, sha12 = _parse_panel_wt_name(entry)
            lock_track = inferred_track if rec_track is None else rec_track
            verified_sha = None
            if is_registered_wt and not force:
                if lock_track is None:
                    skipped.append({
                        "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                        "reason": "cannot infer panel track lock from worktree name (pass --force to remove)",
                    })
                    continue
                verified_sha, head_reason = _verified_clean_head(owner_info[0], wt_path, rec_sha, sha12)
                if head_reason is not None:
                    skipped.append({
                        "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                        "reason": head_reason,
                    })
                    continue
                if not panel_cmd._is_clean(wt_path, include_ignored=True):
                    skipped.append({
                        "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                        "reason": "worktree has local changes (pass --force to remove)",
                    })
                    continue

            with build_cache.try_lock_worktree_exclusive(state_root, real_wt, create=not dry_run) as wt_exclusive:
                if not wt_exclusive:
                    skipped.append({
                        "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                        "reason": "in use by live worker (worktree lock held)",
                    })
                    continue

                track_cm = (
                    _acquire_panel_track_flock(owner_info[0], lock_track, create=not dry_run)
                    if is_registered_wt and lock_track is not None
                    else contextlib.nullcontext((True, ""))
                )
                with track_cm as (track_ok, track_err):
                    if not track_ok:
                        skipped.append({
                            "kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": 0,
                            "reason": f"panel operation in progress: {track_err}",
                        })
                        continue

                    size = _dir_bytes(wt_path)
                    item = {"kind": "panel_worktree", "room": room_name, "path": wt_path, "bytes": size}
                    if dry_run:
                        removed.append(item)
                        continue

                    removed_ok = False
                    err_msg = ""
                    if is_registered_wt:
                        git_cwd, wts = owner_info
                        if _room_family_has_live_pid(state_root, family):
                            skipped.append({**item, "reason": "room has live worker PID"})
                            continue
                        if snap.r is not None and not force:
                            fresh = _active_state(url, cfg, r=snap.r, state_root=state_root)
                            if fresh.incomplete or _workspace_uses_path(real_wt, fresh.workspaces):
                                skipped.append({**item, "reason": "became active during gc"})
                                continue
                        if force:
                            removed_ok, err_msg = panel_cmd._remove_worktree(git_cwd, wt_path)
                        else:
                            removed_ok, err_msg = panel_cmd._remove_clean_worktree(git_cwd, wt_path, verified_sha)
                        if removed_ok:
                            repo_cache[os.path.realpath(owner)] = (git_cwd, wts - {real_wt})
                            _prune_redis_sha_wt(snap.r, rec_room, wt_path)
                            removed.append(item)
                            continue
                    if not removed_ok and os.path.exists(wt_path):
                        if is_registered_wt:
                            skipped.append({**item, "reason": f"git worktree remove failed: {err_msg or 'unknown error'}"})
                            continue
                        if owner and owner_info is None and os.path.isdir(owner):
                            skipped.append({**item, "reason": "cannot inspect owning repository"})
                            continue
                        if _room_family_has_live_pid(state_root, family):
                            skipped.append({**item, "reason": "room has live worker PID"})
                            continue
                        if snap.r is not None and not force:
                            fresh = _active_state(url, cfg, r=snap.r, state_root=state_root)
                            if fresh.incomplete or _workspace_uses_path(real_wt, fresh.workspaces):
                                skipped.append({**item, "reason": "became active during gc"})
                                continue
                        try:
                            if force:
                                _force_remove_orphan_dir(wt_path, state_root)
                            else:
                                os.rmdir(wt_path)
                            removed_ok = True
                        except (OSError, ValueError) as exc:
                            skipped.append({**item, "reason": f"cannot remove orphan: {exc}"})
                            continue
                    if removed_ok:
                        _prune_redis_sha_wt(snap.r, rec_room, wt_path)
                        removed.append(item)
    return removed, skipped


def _cache_snapshot_status(real_entry, entry_name, snap):
    """Return `'direct'` if `real_entry` (or an ancestor) is directly active, `'descendant'` if only a child is, else None."""
    if entry_name in snap.repo_ids or real_entry in snap.cache_paths:
        return "direct"
    for p in snap.cache_paths:
        if real_entry.startswith(p + os.sep):
            return "direct"
    prefix = real_entry + os.sep
    if any(p.startswith(prefix) for p in snap.cache_paths):
        return "descendant"
    return None


def _gc_caches(snap, cache_dir, cfg, url, state_root, *, max_age_days, all_caches, dry_run, force):
    removed, skipped = [], []
    if (snap.r is None or snap.incomplete) and not force:
        skipped.append({
            "kind": "build_cache", "path": cache_dir, "bytes": 0,
            "reason": "Redis unreachable or scan incomplete (pass --force to clean build caches offline)",
        })
        return removed, skipped
    if os.path.islink(cache_dir) or not os.path.isdir(cache_dir):
        return removed, skipped
    marker = os.path.join(cache_dir, build_cache.CACHE_ROOT_MARKER)
    if os.path.islink(marker) or not os.path.isfile(marker):
        skipped.append({
            "kind": "build_cache", "path": cache_dir, "bytes": 0,
            "reason": f"cache root missing {build_cache.CACHE_ROOT_MARKER} marker",
        })
        return removed, skipped

    now = time.time()
    cutoff = now - max_age_days * 86400.0
    real_cache_dir = os.path.realpath(cache_dir)
    skip_names = (build_cache.STAMP_FILE, build_cache.LOCK_DIR, build_cache.CACHE_ROOT_MARKER)

    def try_clean_stamped(entry_path, entry_name, tool_name, mtime):
        """Attempt to clean one `.last_used`-stamped cache dir.

        Returns `"removed"`, `"keep_subtree"` (recent, active, or directly leaf-locked — do not descend),
        or `"descend_children"` (stale and not leaf-locked, blocked solely by a locked descendant).
        """
        real_entry = os.path.realpath(entry_path)
        age_days = max(0.0, (now - mtime) / 86400.0)
        is_recent = not all_caches and mtime > cutoff
        snap_status = _cache_snapshot_status(real_entry, entry_name, snap)
        if snap_status is not None:
            skipped.append({
                "kind": "build_cache", "tool": tool_name, "repo_id": entry_name, "path": entry_path,
                "bytes": 0, "reason": "in use by active worker",
            })
            if snap_status == "descendant" and not is_recent:
                return "descend_children"
            return "keep_subtree"
        if is_recent:
            skipped.append({
                "kind": "build_cache", "tool": tool_name, "repo_id": entry_name, "path": entry_path,
                "bytes": 0, "reason": f"recent ({age_days:.1f}d < {max_age_days:g}d)",
            })
            return "keep_subtree"
        with build_cache.try_lock_cache_tree_exclusive(entry_path, root=real_cache_dir, create=not dry_run) as exclusive:
            if not exclusive:
                skipped.append({
                    "kind": "build_cache", "tool": tool_name, "repo_id": entry_name, "path": entry_path,
                    "bytes": 0, "reason": "in use by live worker (cache lock held)",
                })
                if build_cache.is_cache_leaf_locked(entry_path, root=real_cache_dir):
                    return "keep_subtree"
                return "descend_children"
            size = _dir_bytes(entry_path)
            item = {
                "kind": "build_cache", "tool": tool_name, "repo_id": entry_name, "path": entry_path,
                "bytes": size, "age_days": round(age_days, 1),
            }
            if dry_run:
                removed.append(item)
                return "removed"
            stamp = os.path.join(entry_path, build_cache.STAMP_FILE)
            try:
                if os.path.islink(stamp) or os.lstat(stamp).st_mtime != mtime:
                    skipped.append({**item, "reason": "cache stamped concurrently during gc"})
                    return "keep_subtree"
            except OSError:
                skipped.append({**item, "reason": "cache stamp vanished during gc"})
                return "keep_subtree"
            if snap.r is not None and not force:
                fresh = _active_state(url, cfg, r=snap.r, state_root=state_root)
                fresh_status = _cache_snapshot_status(real_entry, entry_name, fresh)
                if fresh.incomplete or fresh_status is not None:
                    skipped.append({**item, "reason": "in use by active worker"})
                    if not fresh.incomplete and fresh_status == "descendant":
                        return "descend_children"
                    return "keep_subtree"
            try:
                _safe_rmtree_inside(entry_path, real_cache_dir)
                removed.append(item)
                return "removed"
            except (OSError, ValueError) as exc:
                skipped.append({**item, "reason": f"cannot remove: {exc}"})
                return "keep_subtree"

    stack = [cache_dir]
    while stack:
        current = stack.pop()
        try:
            names = sorted(os.listdir(current))
        except OSError:
            continue
        for name in names:
            if name in skip_names:
                continue
            child = os.path.join(current, name)
            if os.path.islink(child) or not os.path.isdir(child):
                continue
            stamp = os.path.join(child, build_cache.STAMP_FILE)
            if not os.path.islink(stamp) and os.path.isfile(stamp):
                try:
                    mtime = os.lstat(stamp).st_mtime
                except OSError:
                    continue
                rel = os.path.relpath(child, cache_dir)
                tool = rel.split(os.sep, 1)[0]
                outcome = try_clean_stamped(child, name, tool, mtime)
                if outcome == "descend_children":
                    stack.append(child)
            else:
                stack.append(child)
    return removed, skipped


def _newest_mtime(room_dir):
    newest = 0.0
    try:
        newest = os.lstat(room_dir).st_mtime
        for entry in os.scandir(room_dir):
            try:
                mt = entry.stat(follow_symlinks=False).st_mtime
                if mt > newest:
                    newest = mt
            except OSError:
                continue
    except OSError:
        pass
    return newest


def _quarantine_has_live_entries(qroot, now):
    if not os.path.lexists(qroot):
        return False
    if os.path.islink(qroot) or not os.path.isdir(qroot):
        return True
    try:
        entries = os.listdir(qroot)
    except OSError:
        return True
    for name in entries:
        stamp_str, sep, _ = name.partition("-")
        if not sep or not stamp_str.isdigit():
            return True
        if now - int(stamp_str) < panel_cmd.QUARANTINE_TTL_SECS:
            return True
    return False


def _has_live_worktree_entries(room_dir, now):
    qroot = os.path.join(room_dir, panel_cmd.QUARANTINE_DIRNAME)
    for name in os.listdir(room_dir):
        if name == panel_cmd.QUARANTINE_DIRNAME:
            if _quarantine_has_live_entries(qroot, now):
                return True
            continue
        if name.startswith((panel_cmd.WORKTREE_PREFIX, ".pruning-", ".pruning-bak-")):
            return True
    return False


def _gc_logs(snap, state_root, cfg, url, *, max_age_days, dry_run, force):
    removed, skipped = [], []
    if (snap.r is None or snap.incomplete) and not force:
        skipped.append({
            "kind": "room_state", "path": state_root, "bytes": 0,
            "reason": "Redis unreachable or scan incomplete (pass --force to clean room logs offline)",
        })
        return removed, skipped
    if not os.path.isdir(state_root):
        return removed, skipped

    now = time.time()
    cutoff = now - max_age_days * 86400.0
    for room_name in sorted(os.listdir(state_root)):
        if _is_reserved_state_dir(room_name):
            continue
        room_dir = os.path.join(state_root, room_name)
        if os.path.islink(room_dir) or not os.path.isdir(room_dir):
            continue
        if room_name in snap.rooms or room_name in snap.protected_rooms:
            skipped.append({"kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0, "reason": "active room in Redis"})
            continue
        if _room_has_live_pid(room_dir):
            skipped.append({"kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0, "reason": "has live worker PID"})
            continue
        try:
            if _has_live_worktree_entries(room_dir, now):
                skipped.append({
                    "kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0,
                    "reason": "still contains panel-wt-* worktree(s)",
                })
                continue
        except OSError:
            continue
        mtime = _newest_mtime(room_dir)
        age_days = max(0.0, (now - mtime) / 86400.0)
        if mtime > cutoff:
            skipped.append({
                "kind": "room_state", "room": room_name, "path": room_dir, "bytes": 0,
                "reason": f"recent ({age_days:.1f}d < {max_age_days:g}d)",
            })
            continue
        size = _dir_bytes(room_dir)
        item = {"kind": "room_state", "room": room_name, "path": room_dir, "bytes": size, "age_days": round(age_days, 1)}
        if dry_run:
            removed.append(item)
            continue
        # Re-verify directory mtime, PIDs, worktrees, and live Redis state immediately before deleting.
        if _room_has_live_pid(room_dir) or _newest_mtime(room_dir) != mtime:
            skipped.append({**item, "reason": "room state updated concurrently during gc"})
            continue
        try:
            if _has_live_worktree_entries(room_dir, now):
                skipped.append({**item, "reason": "still contains panel-wt-* worktree(s)"})
                continue
        except OSError:
            continue
        if snap.r is not None and not force:
            fresh = _active_state(url, cfg, r=snap.r, state_root=state_root, max_age_days=max_age_days)
            if (
                fresh.incomplete
                or room_name in fresh.rooms
                or room_name in fresh.protected_rooms
                or snap.r.exists(store.k_stream(room_name))
                or snap.r.exists(store.k_meta(room_name))
            ):
                skipped.append({**item, "reason": "active room in Redis"})
                continue
        qroot = os.path.join(room_dir, panel_cmd.QUARANTINE_DIRNAME)
        if os.path.isdir(qroot) and not os.path.islink(qroot):
            panel_cmd._purge_expired_quarantine(qroot, now=now)
        try:
            if _has_live_worktree_entries(room_dir, now):
                skipped.append({**item, "reason": "still contains panel-wt-* worktree(s)"})
                continue
        except OSError:
            continue
        try:
            _safe_rmtree_inside(room_dir, state_root)
            removed.append(item)
        except (OSError, ValueError) as exc:
            skipped.append({**item, "reason": f"cannot remove: {exc}"})
    return removed, skipped


def _gc_quarantine(state_root, *, dry_run, now=None):
    """Purge expired `.pruning-quarantine/` backup directories across all rooms regardless of room age."""
    removed, skipped = [], []
    if not os.path.isdir(state_root) or os.path.islink(state_root):
        return removed, skipped
    current = time.time() if now is None else now
    for room_name in sorted(os.listdir(state_root)):
        if _is_reserved_state_dir(room_name):
            continue
        room_dir = os.path.join(state_root, room_name)
        if os.path.islink(room_dir) or not os.path.isdir(room_dir):
            continue
        qroot = os.path.join(room_dir, panel_cmd.QUARANTINE_DIRNAME)
        if os.path.islink(qroot) or not os.path.isdir(qroot):
            continue
        try:
            entries = sorted(os.listdir(qroot))
        except OSError:
            continue
        for name in entries:
            stamp_str, sep, _ = name.partition("-")
            if not sep or not stamp_str.isdigit():
                continue
            entry_path = os.path.join(qroot, name)
            age_s = current - int(stamp_str)
            if age_s < panel_cmd.QUARANTINE_TTL_SECS:
                skipped.append({
                    "kind": "quarantine", "room": room_name, "path": entry_path, "bytes": 0,
                    "reason": f"unexpired quarantine ({int(max(0.0, age_s))}s < {int(panel_cmd.QUARANTINE_TTL_SECS)}s TTL)",
                })
                continue
            size = _dir_bytes(entry_path)
            item = {"kind": "quarantine", "room": room_name, "path": entry_path, "bytes": size}
            if dry_run:
                removed.append(item)
                continue
            panel_cmd._purge_private_dir(entry_path)
            removed.append(item)
        if not dry_run:
            with contextlib.suppress(OSError):
                os.rmdir(qroot)
    return removed, skipped


def run_gc(args):
    if (refused := spawn.refuse_if_worker("gc")) is not None:
        return refused

    cfg = thebees_config.load()
    bc_cfg = cfg.get("build_cache") or build_cache.default_config()
    max_age = float(args.max_age) if args.max_age is not None else float(bc_cfg.get("max_age_days", DEFAULT_MAX_AGE_DAYS))
    if not math.isfinite(max_age) or max_age < 0:
        print("thebees gc: --max-age must be a non-negative finite number", file=sys.stderr)
        return 2

    explicit_targets = any((args.panels, args.caches, args.logs))
    do_panels = args.panels or not explicit_targets
    do_caches = args.caches or not explicit_targets
    do_logs = bool(args.logs)

    state_root = os.path.realpath(store.state_root())
    cache_dir = build_cache.cache_root(cfg)
    snap = _active_state(args.url, cfg, state_root=state_root, max_age_days=max_age)

    removed, skipped = [], []
    if do_panels:
        rem, sk = _gc_quarantine(state_root, dry_run=args.dry_run)
        removed.extend(rem)
        skipped.extend(sk)
        rem, sk = _gc_panels(snap, state_root, cfg, args.url, dry_run=args.dry_run, force=args.force)
        removed.extend(rem)
        skipped.extend(sk)
    if do_caches:
        rem, sk = _gc_caches(
            snap, cache_dir, cfg, args.url, state_root,
            max_age_days=max_age, all_caches=args.all_caches, dry_run=args.dry_run, force=args.force,
        )
        removed.extend(rem)
        skipped.extend(sk)
    if do_logs:
        rem, sk = _gc_logs(
            snap, state_root, cfg, args.url,
            max_age_days=max_age, dry_run=args.dry_run, force=args.force,
        )
        removed.extend(rem)
        skipped.extend(sk)
    if not args.dry_run and snap.r is not None and (do_panels or do_logs) and snap.zombie_rooms:
        for zroom in sorted(snap.zombie_rooms):
            with contextlib.suppress(Exception):
                store.clear_room(snap.r, zroom, force=False)
    if not args.dry_run and do_panels:
        _touch_auto_gc_stamp(state_root)

    total_bytes = sum(item.get("bytes", 0) for item in removed)
    result = {
        "dry_run": bool(args.dry_run),
        "redis_connected": snap.r is not None,
        "state_root": state_root,
        "cache_dir": cache_dir,
        "max_age_days": max_age,
        "removed": removed,
        "skipped": skipped,
        "total_bytes": total_bytes,
    }
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        verb = "would reclaim" if args.dry_run else "reclaimed"
        if not removed:
            print(f"thebees gc: nothing to clean ({verb} 0 B; {len(skipped)} skipped)")
        else:
            for item in removed:
                tag = "would remove" if args.dry_run else "removed"
                print(f"  {tag} [{item['kind']}] {_fmt_bytes(item['bytes']):>9}  {item['path']}")
            print(f"thebees gc: {verb} {_fmt_bytes(total_bytes)} across {len(removed)} item(s) ({len(skipped)} skipped)")
        if (snap.r is None or snap.incomplete) and not args.force:
            print(
                "thebees gc: warning: Redis unreachable or incomplete; offline cleanup skipped (pass --force to override)",
                file=sys.stderr,
            )
    return 0


def _auto_gc_interval(override=None):
    if override is not None:
        return float(override)
    if os.environ.get("THEBEES_AUTO_GC", "").strip().lower() in ("0", "false", "no", "off"):
        return 0.0
    raw = os.environ.get("THEBEES_AUTO_GC_INTERVAL", "").strip()
    if not raw:
        return AUTO_GC_INTERVAL_SECS
    try:
        val = float(raw)
    except ValueError:
        return AUTO_GC_INTERVAL_SECS
    return val if math.isfinite(val) and val >= 0 else AUTO_GC_INTERVAL_SECS


def _touch_auto_gc_stamp(state_root, now=None):
    stamp_path = os.path.join(state_root, AUTO_GC_STAMP_FILE)
    try:
        os.makedirs(state_root, exist_ok=True)
        with open(stamp_path, "ab"):
            pass
        if now is not None:
            os.utime(stamp_path, (now, now))
        else:
            os.utime(stamp_path, None)
    except OSError:
        pass


def maybe_spawn_auto_gc(*, url=None, state_root=None, now=None, interval=None, allow_in_test=False):
    """Spawn a detached background `thebees gc` if at least `interval` seconds (default 24h) elapsed.

    Returns True if a background GC process was spawned, else False. Fails open silently on any error.
    """
    if os.environ.get(AUTO_GC_ENV_GUARD) == "1":
        return False
    if store.worker_agent_env():
        return False
    if not allow_in_test and ("PYTEST_CURRENT_TEST" in os.environ or "unittest" in sys.modules):
        return False
    eff_interval = _auto_gc_interval(interval)
    if eff_interval <= 0:
        return False

    sroot = state_root or os.path.realpath(store.state_root())
    current = time.time() if now is None else float(now)
    stamp_path = os.path.join(sroot, AUTO_GC_STAMP_FILE)
    try:
        st = os.stat(stamp_path)
        if (current - st.st_mtime) < eff_interval:
            return False
    except OSError:
        pass

    lock_path = os.path.join(sroot, AUTO_GC_LOCK_FILE)
    try:
        os.makedirs(sroot, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return False

    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        try:
            st = os.stat(stamp_path)
            if (current - st.st_mtime) < eff_interval:
                return False
        except OSError:
            pass

        _touch_auto_gc_stamp(sroot, now=current)
        cmd = [sys.executable, "-m", "thebees.cli"]
        if url:
            cmd.extend(["--url", url])
        cmd.extend(["gc", "--panels", "--caches", "--logs"])
        env = os.environ.copy()
        env[AUTO_GC_ENV_GUARD] = "1"
        log_path = os.path.join(sroot, AUTO_GC_LOG_FILE)
        log_fh = None
        try:
            log_fh = open(log_path, "wb")
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
                env=env,
            )
            return True
        except OSError:
            return False
        finally:
            if log_fh is not None:
                with contextlib.suppress(OSError):
                    log_fh.close()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(lock_fd)
