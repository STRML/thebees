"""`thebees panel`: preflight a diff, launch its verifier panel, retarget it at a new commit, clean up after it.

A track has one panel. Its declaration lives in the room's meta as `panel_state:<track>` (expected lenses, base
and head commits, repository, worktrees), which `store.collect_verdicts` reads to hold the quorum. Every commit
a panel reviews gets its own detached worktree under the room's state directory; none is edited in place.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace
from typing import NamedTuple

from thebees import config as thebees_config
from thebees import lenses, panel, spawn, store

OPERATOR_RE = re.compile(r"^[A-Za-z0-9_<>=!&|+*/%~^-]{1,32}$")
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CLEAN_TRACK_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
TRACK_KEY_MAX = 24
NO_TRACK_KEY = "main"
AGENT_ID_MAX = 48
WORKTREE_PREFIX = "panel-wt-"
MAX_ATTACHED_BYTES = 1024 * 1024
MUTANT_STATUSES = ("KILLED", "SURVIVED", "TIMEOUT", "UNVERIFIED")
SURFACED_MUTANTS = ("SURVIVED", "TIMEOUT", "UNVERIFIED")
MAX_BRIEF_ROWS = 40
STAGES = ("all", "chaos-first")
GIT_TIMEOUT = 120
DONE_PID_WAIT_SECONDS = 2.0
ROUND_ROOM_RE = re.compile(r"(?:^|[-_])r(?:[2-9]|[1-9]\d+)$", re.IGNORECASE)
RETHINK_CHECKPOINT_ROUNDS = (4, 8)


class PanelError(Exception):
    """A refusal with the exit code `thebees panel` should return."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Repo(NamedTuple):
    root: str
    worktrees: frozenset


class Context(NamedTuple):
    r: object
    room: str
    track: str
    repo: Repo
    url: str
    frm: str
    readonly: object


# ---- hardened git -----------------------------------------------------------

def _git(cwd, *args, stdin=None):
    """(exit code, stdout bytes, stderr text) of a git call with hooks, fsmonitor and submodule recursion off."""
    try:
        res = panel.hardened_git(cwd, list(args), timeout=GIT_TIMEOUT, stdin=stdin)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, b"", str(exc)
    return res.returncode, res.stdout, res.stderr.decode("utf-8", "replace").strip()


def _git_out(cwd, *args, what, stdin=None):
    status, out, err = _git(cwd, *args, stdin=stdin)
    if status:
        raise PanelError(2, f"{what}: {err or 'git failed'}")
    return out


def _git_text(cwd, *args, what):
    return _git_out(cwd, *args, what=what).decode("utf-8", "replace")


def _load_repo(directory):
    """The repository `directory` belongs to: its main worktree and the real path of every worktree it lists."""
    listing = _git_text(directory, "worktree", "list", "--porcelain", what=f"{directory} is not a git repository")
    paths = [line[len("worktree "):] for line in listing.splitlines() if line.startswith("worktree ")]
    if not paths:
        raise PanelError(2, f"{directory} lists no git worktrees")
    return Repo(os.path.realpath(paths[0]), frozenset(os.path.realpath(p) for p in paths))


def _resolve_commit(cwd, ref):
    if not ref or ref.startswith("-"):
        raise PanelError(2, f"{ref!r} is not a commit")
    status, out, _ = _git(cwd, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    sha = out.decode("ascii", "replace").strip()
    if status or not FULL_SHA_RE.fullmatch(sha):
        raise PanelError(2, f"cannot resolve {ref!r} to a commit")
    return sha


def _is_clean(worktree, *, include_ignored=False):
    args = ["status", "--porcelain", "--untracked-files=normal"]
    if include_ignored:
        args.append("--ignored=matching")
    status, out, _ = _git(worktree, *args)
    return status == 0 and not out.strip()


def _validated_workspace(repo, workspace):
    """(real path, HEAD) of a clean workspace that is one of the repository's worktrees."""
    real = os.path.realpath(workspace)
    if real not in repo.worktrees:
        raise PanelError(2, f"--workspace {workspace} is not a worktree of {repo.root}")
    if not _is_clean(real):
        raise PanelError(2, f"--workspace {workspace} has uncommitted or untracked files; commit them first")
    return real, _resolve_commit(real, "HEAD")


def _is_ancestor(repo_root, older, newer):
    if not isinstance(older, str) or not FULL_SHA_RE.fullmatch(older) or older == newer:
        return False
    return _git(repo_root, "merge-base", "--is-ancestor", older, newer)[0] == 0


# ---- names ------------------------------------------------------------------

def _checked_ident(value, limit, what):
    try:
        store.ident(value)
    except argparse.ArgumentTypeError as exc:
        raise PanelError(2, f"{what} {exc}") from None
    if value in (".", "..") or len(value) > limit:
        raise PanelError(2, f"{what} '{value}' is not usable (at most {limit} characters, not '.' or '..')")
    return value


def track_key(track):
    """A track title as a short path-safe key. A title that is not already one gets a hash of itself appended,
    so two titles that slug alike never share a key."""
    raw = track or ""
    if not raw:
        return NO_TRACK_KEY
    if raw != NO_TRACK_KEY and len(raw) <= TRACK_KEY_MAX and CLEAN_TRACK_RE.fullmatch(raw):
        return _checked_ident(raw, TRACK_KEY_MAX, "track key")
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")[: TRACK_KEY_MAX - 7].rstrip("-_") or "track"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:6]
    return _checked_ident(f"{slug}-{digest}", TRACK_KEY_MAX, "track key")


def agent_id(track, lens_label):
    name = f"v-{track_key(track)}-{lens_label}" if track else f"v-{lens_label}"
    return _checked_ident(name, AGENT_ID_MAX, "verifier id")


def _worktree_path(room, track, sha):
    return store.room_file(room, f"{WORKTREE_PREFIX}{track_key(track)}-{sha[:12]}")


# ---- per-commit worktrees ---------------------------------------------------

def _inside(path, root):
    return os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)


def _escaping_link(worktree):
    """The first symlink in `worktree` that resolves, through any number of hops, to somewhere not inside it."""
    for folder, dirs, files in os.walk(worktree, followlinks=False):
        for name in (*dirs, *files):
            full = os.path.join(folder, name)
            if os.path.islink(full) and not _inside(full, worktree):
                return os.path.relpath(full, worktree)
    return None


def _tracked_links(repo_root, sha):
    """(path, target) of every symlink the commit tracks, read from git objects without a checkout."""
    listing = _git_out(repo_root, "ls-tree", "-r", "-z", sha, what=f"cannot list the tree of {sha[:12]}")
    links = []
    for entry in listing.split(b"\0"):
        if entry.startswith(b"120000 "):
            meta, _, path = entry.partition(b"\t")
            links.append((path.decode("utf-8", "replace"), meta.split()[2]))
    if not links:
        return []
    blobs = _git_out(
        repo_root, "cat-file", "--batch", stdin=b"".join(oid + b"\n" for _, oid in links),
        what=f"cannot read the symlinks of {sha[:12]}",
    )
    targets, pos = [], 0
    try:
        for path, _ in links:
            header_end = blobs.index(b"\n", pos)
            size = int(blobs[pos:header_end].split()[2])
            targets.append((path, blobs[header_end + 1:header_end + 1 + size].decode("utf-8", "replace")))
            pos = header_end + size + 2
    except (ValueError, IndexError):
        raise PanelError(2, f"cannot read the symlinks of {sha[:12]}") from None
    return targets


def _refuse_outward_links(repo_root, sha):
    for path, target in _tracked_links(repo_root, sha):
        landing = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
        if target.startswith("/") or landing.split("/")[0] == "..":
            raise PanelError(
                2, f"commit {sha[:12]} tracks a symlink that points outside the checkout: {panel.safe_path(path)}",
            )


def _remove_worktree(repo_root, path):
    status, _, err = _git(repo_root, "worktree", "remove", "--force", path)
    return status == 0, err


def _worktree_gitdir(worktree):
    dot_git = os.path.join(worktree, ".git")
    if os.path.islink(dot_git) or not os.path.isfile(dot_git):
        return None
    try:
        with open(dot_git, encoding="utf-8", errors="strict") as handle:
            line = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not line.startswith("gitdir:"):
        return None
    raw = line[len("gitdir:"):].strip()
    if not raw or "\x00" in raw:
        return None
    target = raw if os.path.isabs(raw) else os.path.join(worktree, raw)
    return _safe_realpath(target)


def _common_git_dir(repo_root):
    status, out, _ = _git(repo_root, "rev-parse", "--git-common-dir")
    if status != 0:
        return None
    raw = out.decode("utf-8", "replace").strip()
    if not raw or "\x00" in raw:
        return None
    target = raw if os.path.isabs(raw) else os.path.join(repo_root, raw)
    return _safe_realpath(target)


def _gitdir_head(gitdir):
    try:
        with open(os.path.join(gitdir, "HEAD"), encoding="ascii", errors="strict") as handle:
            return handle.read().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _acquire_git_lock(path):
    """Create a Git `.lock` file exclusively without following symlinks, or return None if already locked."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        return None
    os.close(fd)
    return path


def _release_git_lock(path):
    if not path:
        return
    with contextlib.suppress(OSError):
        os.unlink(path)


QUARANTINE_DIRNAME = ".pruning-quarantine"
QUARANTINE_TTL_SECS = 3600


def _purge_private_dir(path):
    """Remove an already-detached private backup directory without touching live paths."""
    if not path or not os.path.lexists(path):
        return
    for root_dir, subdirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(root_dir, name))
        for name in subdirs:
            sub = os.path.join(root_dir, name)
            with contextlib.suppress(OSError):
                if os.path.islink(sub):
                    os.unlink(sub)
                else:
                    os.rmdir(sub)
    with contextlib.suppress(OSError):
        os.rmdir(path)


def _purge_expired_quarantine(quarantine_root, now=None):
    """Remove quarantined backup directories older than `QUARANTINE_TTL_SECS` and drop the root when empty.

    Returns True when at least one entry or the root directory was removed.
    """
    if not os.path.isdir(quarantine_root) or os.path.islink(quarantine_root):
        return False
    current = time.time() if now is None else now
    try:
        entries = list(os.listdir(quarantine_root))
    except OSError:
        return False
    changed = False
    for name in entries:
        stamp_str, sep, _ = name.partition("-")
        if not sep or not stamp_str.isdigit():
            continue
        if current - int(stamp_str) >= QUARANTINE_TTL_SECS:
            _purge_private_dir(os.path.join(quarantine_root, name))
            changed = True
    try:
        os.rmdir(quarantine_root)
        changed = True
    except OSError:
        pass
    return changed


def _purge_sibling_expired_quarantine(state_root, *, skip_room=None, now=None):
    """Best-effort sweep of expired `.pruning-quarantine/` entries across sibling rooms."""
    if not state_root or os.path.islink(state_root) or not os.path.isdir(state_root):
        return False
    changed = False
    try:
        with os.scandir(state_root) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name == skip_room:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                qroot = os.path.join(entry.path, QUARANTINE_DIRNAME)
                if os.path.isdir(qroot) and not os.path.islink(qroot):
                    if _purge_expired_quarantine(qroot, now=now):
                        changed = True
    except OSError:
        pass
    return changed


def _quarantine_backup_dir(backup_dir, parent_dir, nonce):
    """Move `backup_dir` into a delayed quarantine folder instead of unlinking inodes immediately.

    Avoids destroying bytes written by an external process holding an open writable fd to a tracked
    file between the final `lstat` check and purge. Falls back to immediate purge only if the move fails.
    """
    if not backup_dir or not os.path.lexists(backup_dir):
        return None
    qroot = os.path.join(parent_dir, QUARANTINE_DIRNAME)
    try:
        if os.path.islink(qroot):
            _purge_private_dir(backup_dir)
            return None
        os.makedirs(qroot, mode=0o700, exist_ok=True)
        st = os.lstat(qroot)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            _purge_private_dir(backup_dir)
            return None
        now = time.time()
        _purge_expired_quarantine(qroot, now=now)
        os.makedirs(qroot, mode=0o700, exist_ok=True)
        dest = os.path.join(qroot, f"{int(now)}-{nonce}")
        os.rename(backup_dir, dest)
        with contextlib.suppress(OSError):
            _purge_sibling_expired_quarantine(
                os.path.dirname(parent_dir), skip_room=os.path.basename(parent_dir), now=now,
            )
        return dest
    except OSError:
        _purge_private_dir(backup_dir)
        return None


def _remove_clean_worktree(repo_root, wt_path, expected_sha):
    """Non-destructively remove a clean detached panel worktree without deleting local changes or commits.

    Quarantines via `git worktree move`, acquires Git's `HEAD.lock` and `index.lock` (`O_EXCL`), verifies
    HEAD and cleanliness (including ignored files and respecting `.gitattributes` checkout filters), moves
    tracked files into a private backup directory via `os.rename`, removes empty directories with kernel-atomic
    `os.rmdir`, re-verifies every moved file's stat signature, and detaches the single worktree admin dir via
    `os.rename` before purging the backup. Any concurrent change triggers a non-overwriting `os.link` rollback.
    """
    if not _head_matches(wt_path, expected_sha):
        return False, "has a modified HEAD"
    if not _is_clean(wt_path, include_ignored=True):
        return False, "has local changes"

    common_dir = _common_git_dir(repo_root)
    if not common_dir:
        return False, "cannot resolve repository gitdir"

    nonce = uuid.uuid4().hex[:8]
    parent_dir = os.path.dirname(wt_path)
    base_name = os.path.basename(wt_path)
    staging = os.path.join(parent_dir, f".pruning-{base_name}-{nonce}")
    backup_dir = os.path.join(parent_dir, f".pruning-bak-{base_name}-{nonce}")
    status, _, err = _git(repo_root, "worktree", "move", wt_path, staging)
    if status != 0:
        return False, err or "cannot quarantine worktree"

    gitdir = _worktree_gitdir(staging)
    expected_wt_parent = os.path.join(common_dir, "worktrees")
    head_lock = None
    index_lock = None
    moved_files = []  # [(rel, orig_path, bak_path, mode, blob_sha, stat_sig)]
    moved_dot_git = None

    def restore():
        nonlocal head_lock, index_lock
        os.makedirs(staging, exist_ok=True)
        if moved_dot_git and os.path.lexists(moved_dot_git):
            dot_dst = os.path.join(staging, ".git")
            with contextlib.suppress(OSError):
                os.link(moved_dot_git, dot_dst)
        keep_backup = False
        for _, orig_path, bak_path, _, _, sig in reversed(moved_files):
            os.makedirs(os.path.dirname(orig_path), exist_ok=True)
            linked = False
            try:
                os.link(bak_path, orig_path)
                linked = True
            except FileExistsError:
                pass
            except OSError:
                keep_backup = True
            if not linked:
                try:
                    cur = os.lstat(bak_path)
                    if (cur.st_ino, cur.st_mtime_ns, cur.st_size, cur.st_mode) != sig:
                        keep_backup = True
                except OSError:
                    pass
        _release_git_lock(index_lock)
        _release_git_lock(head_lock)
        index_lock = head_lock = None
        _git(repo_root, "worktree", "move", staging, wt_path)
        if keep_backup:
            _quarantine_backup_dir(backup_dir, parent_dir, nonce)
        else:
            _purge_private_dir(backup_dir)

    if (
        not gitdir
        or os.path.dirname(gitdir) != expected_wt_parent
        or os.path.exists(os.path.join(gitdir, "locked"))
    ):
        restore()
        return False, "cannot verify worktree metadata"

    head_lock = _acquire_git_lock(os.path.join(gitdir, "HEAD.lock"))
    if head_lock is None:
        restore()
        return False, "worktree HEAD is locked by a concurrent git operation"

    if _gitdir_head(gitdir) != expected_sha or os.path.exists(os.path.join(gitdir, "locked")):
        restore()
        return False, "has a modified HEAD"
    if not _is_clean(staging, include_ignored=True):
        restore()
        return False, "has local changes"

    index_lock = _acquire_git_lock(os.path.join(gitdir, "index.lock"))
    if index_lock is None:
        restore()
        return False, "worktree index is locked by a concurrent git operation"

    if _gitdir_head(gitdir) != expected_sha or os.path.exists(os.path.join(gitdir, "locked")):
        restore()
        return False, "has a modified HEAD"

    status, tree_out, tree_err = _git(repo_root, "ls-tree", "-r", "-z", expected_sha)
    if status != 0:
        restore()
        return False, tree_err or "cannot enumerate commit tree"

    expected_entries = []
    for raw_entry in tree_out.split(b"\x00"):
        if not raw_entry:
            continue
        try:
            meta_bytes, rel_bytes = raw_entry.split(b"\t", 1)
            mode, obj_type, blob_sha = meta_bytes.decode("ascii").split(" ")
        except (ValueError, UnicodeDecodeError):
            restore()
            return False, "invalid commit tree entry"
        if obj_type != "blob" or mode not in ("100644", "100755", "120000"):
            restore()
            return False, "contains unsupported tree entry"
        rel = os.fsdecode(rel_bytes)
        if not rel or os.path.isabs(rel) or "\x00" in rel:
            restore()
            return False, "invalid tracked path"
        parts = rel.split("/")
        if any(p in ("", ".", "..") for p in parts):
            restore()
            return False, "invalid tracked path"
        full = os.path.join(staging, *parts)
        try:
            st = os.lstat(full)
        except OSError:
            restore()
            return False, "has local changes"
        if stat.S_ISDIR(st.st_mode):
            restore()
            return False, "contains nested repository directory"
        expected_entries.append((rel, full, mode, blob_sha, (st.st_ino, st.st_mtime_ns, st.st_size, st.st_mode)))

    try:
        os.makedirs(backup_dir, mode=0o700, exist_ok=False)
    except OSError:
        restore()
        return False, "cannot create backup staging directory"

    for idx, (rel, orig_path, mode, blob_sha, sig) in enumerate(expected_entries):
        bak_path = os.path.join(backup_dir, f"f-{idx}")
        try:
            os.rename(orig_path, bak_path)
            moved_files.append((rel, orig_path, bak_path, mode, blob_sha, sig))
        except OSError:
            restore()
            return False, "has local changes"

    # Remove subdirectories strictly bottom-up with rmdir so any concurrent file raises ENOTEMPTY.
    dirs = []
    for root_dir, subdirs, files in os.walk(staging, topdown=False, followlinks=False):
        if root_dir == staging:
            if any(name != ".git" for name in files) or any(os.path.islink(os.path.join(root_dir, d)) for d in subdirs):
                restore()
                return False, "has local changes"
            continue
        if files:
            restore()
            return False, "has local changes"
        dirs.append(root_dir)
    for d in dirs:
        try:
            os.rmdir(d)
        except OSError:
            restore()
            return False, "has local changes"

    dot_git = os.path.join(staging, ".git")
    try:
        entries = os.listdir(staging)
    except OSError:
        restore()
        return False, "cannot inspect quarantined worktree"
    if entries != [".git"] or os.path.islink(dot_git):
        restore()
        return False, "has local changes"

    try:
        moved_dot_git = os.path.join(backup_dir, "dot-git")
        os.rename(dot_git, moved_dot_git)
        os.rmdir(staging)
    except OSError:
        restore()
        return False, "has local changes"

    # Re-verify every moved file's stat signature before discarding the private backup.
    for _, _, bak_path, _, _, sig in moved_files:
        try:
            cur = os.lstat(bak_path)
        except OSError:
            restore()
            return False, "has local changes"
        if (cur.st_ino, cur.st_mtime_ns, cur.st_size, cur.st_mode) != sig:
            restore()
            return False, "has local changes"

    if _gitdir_head(gitdir) != expected_sha or os.path.exists(os.path.join(gitdir, "locked")):
        restore()
        return False, "has a modified HEAD"

    backup_gitdir = os.path.join(backup_dir, "admin")
    try:
        os.rename(gitdir, backup_gitdir)
    except OSError as exc:
        restore()
        return False, str(exc)
    head_lock = index_lock = None
    _quarantine_backup_dir(backup_dir, parent_dir, nonce)
    return True, ""


def _reuse_problem(repo_root, path, sha):
    """Why an existing directory cannot serve as the panel worktree of `sha`, or None when it can."""
    if os.path.islink(path) or not os.path.isdir(path):
        return "is not a directory"
    if os.path.realpath(path) not in _load_repo(repo_root).worktrees:
        return "is not a worktree of the repository"
    status, head, _ = _git(path, "rev-parse", "HEAD")
    if status or head.decode("ascii", "replace").strip() != sha:
        return "is not at the expected commit"
    if not _is_clean(path):
        return "has local changes"
    if _escaping_link(path):
        return "holds a symlink that leaves it"
    return None


def _ensure_panel_worktree(repo, room, track, sha):
    """The detached worktree of `sha` for this track, created on first use and reused only while still pristine."""
    path = _worktree_path(room, track, sha)
    if os.path.lexists(path):
        if problem := _reuse_problem(repo.root, path, sha):
            raise PanelError(2, f"{path} exists but {problem}; remove it and run again")
        return path
    _refuse_outward_links(repo.root, sha)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    status, _, err = _git(repo.root, "worktree", "add", "--detach", path, sha)
    if status:
        raise PanelError(2, f"cannot create the panel worktree: {err}")
    if link := _escaping_link(path):
        _remove_worktree(repo.root, path)
        raise PanelError(
            2, f"commit {sha[:12]} has a symlink that leaves the checkout ({panel.safe_path(link)}); "
            "the panel worktree was removed",
        )
    return path


# ---- panel state and roster -------------------------------------------------

def _read_state(r, room, track, *, dry_run=False):
    raw = r.hget(store.k_meta(room), store.panel_state_field(track))
    if raw is None:
        return None, {}
    state = store.parse_panel_state(raw)
    repo_root = state.get("repo_root") if state is not None else None
    if state is None or not isinstance(repo_root, str) or not repo_root.strip():
        if not dry_run:
            sys.stderr.write(
                f"thebees panel spawn: warning: replacing unreadable panel state for track {track or '-'}\n"
            )
        return None, _sha_wts(state) if state is not None else {}
    return state, _sha_wts(state)


def _refuse_other_repo(state, repo):
    """Refuse to mix repositories in one panel: its recorded worktrees belong to the one that declared it."""
    if not state:
        return
    declared = state.get("repo_root")
    if not isinstance(declared, str) or not declared.strip():
        raise PanelError(2, "this track's panel state is missing repo_root; run `thebees panel spawn` to declare it again")
    if os.path.realpath(declared) != repo.root:
        raise PanelError(
            2, f"this track's panel was declared from {store.terminal_line(declared)}, not {repo.root}; "
            "run it from that repository, or pick another --track",
        )


def _write_state(r, room, track, state):
    field = store.panel_state_field(track)
    payload = json.dumps(state, sort_keys=True)
    target = store.moved_to(r, room)
    for _ in range(8):
        moved_key = store.k_moved(target)
        meta_key = store.k_meta(target)
        pipe = r.pipeline(transaction=True)
        try:
            pipe.watch(moved_key)
            if pipe.exists(moved_key):
                pipe.unwatch()
                target = store.moved_to(r, target)
                continue
            pipe.multi()
            pipe.hset(meta_key, field, payload)
            pipe.execute()
            return
        except store.redis_errors("WatchError"):
            target = store.moved_to(r, target)
            continue
        finally:
            pipe.reset()
    r.hset(store.k_meta(store.moved_to(r, target)), field, payload)


def _sha_wts(state):
    recorded = state.get("sha_wts")
    return dict(recorded) if isinstance(recorded, dict) else {}


def _track_verifiers(ctx):
    return [
        m for m in store.list_roster(ctx.r, ctx.room)
        if ctx.readonly(m.get("role")) and m.get("state") != "retired" and (m.get("track") or "") == ctx.track
    ]


def _verdict_statuses(ctx, sha):
    result = store.collect_verdicts(ctx.r, ctx.room, sha=sha, track=ctx.track, is_readonly=ctx.readonly)
    return {row["verifier"]: row["status"] for row in result["rows"]}


def _is_queued_review_post(msg, agent, sha, groups):
    """Whether `msg` is the direct waking review request queued for `agent` on `sha`."""
    return (
        msg.get("kind") == "msg"
        and msg.get("to") == agent
        and msg.get("topic") == store.panel_review_topic(sha)
        and store.wakes(msg, agent, groups)
    )


def _has_unread_wake(ctx, agent, *, ignore_review_sha=None):
    """Whether a post that would wake `agent` sits unread in its inbox."""
    groups = ctx.r.smembers(store.k_groups(ctx.room, agent))
    cursor = ctx.r.get(store.k_cursor(ctx.room, agent)) or "0-0"
    while True:
        msgs, last_seen, _ = store.read_cursor_batch(ctx.r, ctx.room, agent, cursor=cursor, count=500)
        if any(
            store.wakes(m, agent, groups)
            and not (ignore_review_sha and _is_queued_review_post(m, agent, ignore_review_sha, groups))
            for m in msgs
            if m["kind"] != store.ECHO or store.is_stop(m)
        ):
            return True
        if not last_seen:
            return False
        cursor = last_seen


def _busy_reason(ctx, member, *, ignore_review_sha=None, dead_pending_handoff=False):
    if dead_pending_handoff:
        return None
    agent = member["agent"]
    state = member.get("state")
    if state != "waiting":
        return f"{agent} is {state or 'in an unknown state'}, not waiting"
    if _has_unread_wake(ctx, agent, ignore_review_sha=ignore_review_sha):
        return f"{agent} has unread posts waiting"
    return None


# ---- briefs -----------------------------------------------------------------

def _listed(title, rows):
    if not rows:
        return []
    more = [f"  (+{len(rows) - MAX_BRIEF_ROWS} more)"] if len(rows) > MAX_BRIEF_ROWS else []
    return [title, *(f"  {row}" for row in rows[:MAX_BRIEF_ROWS]), *more]


def _signal_rows(check):
    return [
        f"{panel.safe_path(sig['path'])}:{sig['line']} [{sig['rule']}]"
        + (" removed line" if sig["kind"] == "chaos_removed" else "")
        for sig in (*check["slop_signals"], *check["chaos_signals"])
    ]


def review_brief(*, lens, head, base, range_from, check, invariants=None, mutants=(), note="", review_round=1):
    """The review request posted to one verifier.

    Everything in it is generated here or validated first: full commit ids, counts, paths reduced to a plain
    character set, closed-vocabulary rule ids and validated mutation rows. No line of the diff, and nothing a
    test printed, is copied into it.
    """
    context = [panel.safe_path(c["path"]) for c in check["repo_context"] if not c["untrusted_in_diff"]]
    delta_lines = (
        [
            f"Re-verification round {review_round}: check ONLY whether your prior blocking findings are fixed and "
            f"whether the delta {range_from[:12]}..{head[:12]} introduced a new P0/P1 regression. Do NOT raise new "
            "blocking findings on unchanged code already reviewed in earlier rounds, and do NOT block on P2 "
            "hardening or synthetic inputs impossible from real callers."
        ]
        if range_from != base
        else []
    )
    lines = [
        f"Panel review, {lens} lens.",
        f"Commit under review (HEAD): {head}",
        f"Merge base: {base}",
        f"Review `git diff {range_from}..{head}` in your workspace, a detached checkout of that commit.",
        *delta_lines,
        f"Diff size: {check['files_changed']} files, +{check['lines_added']}/-{check['lines_removed']} lines.",
        *_listed("Changed files:", [panel.safe_path(p) for p in check["changed_paths"]]),
        *([f"Invariants the change must keep: {invariants}"] if invariants else []),
        *_listed("Repo instruction files the diff does not touch:", context),
        *_listed("Preflight signals, as path:line [rule]:", _signal_rows(check)),
        *_listed("Mutants the tests did not kill, as path:line operator status:", list(mutants)),
        *([f"Coordinator note: {note}"] if note else []),
        f"End your reply with one line: VERDICT: PASS {head} or VERDICT: CHANGES_NEEDED {head}",
        f"If your environment blocked a test suite you tried to run and need for the verdict, that line is VERDICT: HELD {head} instead.",
    ]
    return "\n".join(lines)


def _read_regular(path, what):
    """The bytes of a regular file opened without following a symlink, refused past MAX_ATTACHED_BYTES."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise PanelError(2, f"cannot open {what} {path}: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PanelError(2, f"{what} {path} is not a regular file")
        if info.st_size > MAX_ATTACHED_BYTES:
            raise PanelError(2, f"{what} {path} is larger than {MAX_ATTACHED_BYTES} bytes")
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(MAX_ATTACHED_BYTES)
    finally:
        os.close(fd)


def _checked_invariants(path, workspace, check):
    """The invariants file as a brief may name it, refused when the diff under review could have written it."""
    if not path:
        return None
    _read_regular(path, "--invariants")
    shown = os.path.realpath(path)
    if _inside(shown, workspace):
        rel = os.path.relpath(shown, os.path.realpath(workspace)).replace(os.sep, "/")
        if rel in check["changed_paths"] or rel in check["untracked_paths"]:
            raise PanelError(2, f"--invariants {path} is changed by the diff under review; name a file it does not touch")
        if _git(workspace, "ls-files", "--error-unmatch", "--", rel)[0] != 0:
            raise PanelError(2, f"--invariants {path} is inside the workspace but not a file it tracks")
        shown = rel
    if panel.safe_path(shown) != shown:
        raise PanelError(2, f"--invariants {path} has characters a brief cannot carry")
    return shown


def _mutant_row(mutant):
    """(status, brief row) of one validated mutant."""
    valid = (
        isinstance(mutant, dict)
        and mutant.get("status") in MUTANT_STATUSES
        and isinstance(mutant.get("operator"), str) and OPERATOR_RE.fullmatch(mutant["operator"])
        and type(mutant.get("line")) is int and mutant["line"] >= 0
        and isinstance(mutant.get("path"), str)
    )
    if not valid:
        raise PanelError(2, "--mutate-file has a mutant row that does not match the report schema")
    row = f"{panel.safe_path(mutant['path'])}:{mutant['line']} {mutant['operator']} {mutant['status']}"
    return mutant["status"], row


def _mutant_rows(path, workspace, head, base):
    """Brief rows for the mutants a `thebees mutate --json` report left alive, after checking it is for this diff."""
    if not path:
        return []
    if _inside(path, workspace):
        raise PanelError(2, "--mutate-file must be outside the workspace under review")
    try:
        report = json.loads(_read_regular(path, "--mutate-file"))
    except ValueError:
        raise PanelError(2, f"--mutate-file {path} is not JSON") from None
    if not isinstance(report, dict):
        raise PanelError(2, f"--mutate-file {path} is not a JSON object")
    demands = (
        (type(report.get("version")) is int and report["version"] == 1, "has an unsupported version"),
        (report.get("dirty") is False, "was produced from a workspace with uncommitted changes"),
        (report.get("head") == head, "is for another commit"),
        (report.get("base") == base, "is for another merge base"),
        (report.get("baseline_ok") is True, "has no passing baseline run"),
        (isinstance(report.get("canary_killed"), bool), "has no canary result"),
        (isinstance(report.get("mutants"), list), "has no mutant list"),
    )
    for met, complaint in demands:
        if not met:
            raise PanelError(2, f"--mutate-file {path} {complaint}")
    rows = [_mutant_row(mutant) for mutant in report["mutants"]]
    if not report["canary_killed"]:
        sys.stderr.write(
            "thebees panel spawn: warning: the mutation report's canary survived, so its UNVERIFIED mutants "
            "were never exercised by the tests\n"
        )
    return [row for status, row in rows if status in SURFACED_MUTANTS]


# ---- retargeting and spawning -----------------------------------------------

def _run_quiet(fn, *args, **kwargs):
    """(exit code, stdout, stderr) of a spawn-module command run in this process."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fn(*args, **kwargs) or 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        if exc.code and not isinstance(exc.code, int):
            err.write(str(exc.code))
    return code, out.getvalue(), err.getvalue().strip()


def _handoff_field(agent):
    return f"panel_handoff:{agent}"


def _handoff_sha(raw):
    """Extract the target SHA from a `<sha>:<nonce>` (or bare `<sha>`) handoff token."""
    if not isinstance(raw, str) or not raw:
        return None
    return raw.split(":", 1)[0]


def _new_handoff_token(sha):
    return f"{sha}:{uuid.uuid4().hex[:12]}"


def _mutate_handoff(r, room, field, value):
    """Set (`value` is str) or delete (`value` is None) a handoff field on the current room, following rolls."""
    target = store.moved_to(r, room)
    for _ in range(8):
        moved_key = store.k_moved(target)
        meta_key = store.k_meta(target)
        pipe = r.pipeline(transaction=True)
        try:
            pipe.watch(moved_key)
            if pipe.exists(moved_key):
                pipe.unwatch()
                target = store.moved_to(r, target)
                continue
            pipe.multi()
            if value is None:
                pipe.hdel(meta_key, field)
            else:
                pipe.hset(meta_key, field, value)
            pipe.execute()
            return
        except store.redis_errors("WatchError"):
            target = store.moved_to(r, target)
            continue
        finally:
            pipe.reset()
    final_meta = store.k_meta(store.moved_to(r, target))
    if value is None:
        r.hdel(final_meta, field)
    else:
        r.hset(final_meta, field, value)


def _retarget_one(ctx, member, new_wt, new_sha, brief, report, *, room_roots=()):
    """Move one verifier to `new_wt`, with its review request queued while no process of its is running."""
    agent = member["agent"]
    key = store.k_member(ctx.room, agent)
    meta_key = store.k_meta(ctx.room)
    handoff_field = _handoff_field(agent)

    def enqueue():
        if not _has_unread_review_post(ctx, agent, new_sha):
            fields = store.make_fields(ctx.frm, agent, brief, topic=store.panel_review_topic(new_sha))
            store.append_post(ctx.r, ctx.room, fields)

    if not member["present"]:
        if _member_has_live_pid(room_roots, agent):
            pid_hint = store.terminal_line(store.room_file(ctx.room, f"{agent}.pid"))
            err = (
                f"process is still running despite expired presence; workspace kept at previous checkout "
                f"(stop the worker in {pid_hint} and re-run reverify)"
            )
            sys.stderr.write(f"thebees panel: warning: {store.terminal_line(agent)}: {err}\n")
            report["failed"].append({"agent": agent, "exit": 1, "error": err})
            return
        _mutate_handoff(ctx.r, ctx.room, handoff_field, _new_handoff_token(new_sha))
        ctx.r.hset(key, "workspace", new_wt)
        enqueue()
        _mutate_handoff(ctx.r, ctx.room, handoff_field, None)
        sys.stderr.write(
            f"thebees panel: warning: {agent} is not present; its workspace and review request are set for "
            f"{new_sha[:12]}, respawn it to run the review\n"
        )
        report["not_present"].append(agent)
        return
    dead_pending = (
        _handoff_sha(ctx.r.hget(meta_key, handoff_field)) == new_sha
        and ctx.r.hget(key, "workspace") == new_wt
        and not _member_has_live_pid(room_roots, agent)
    )
    _mutate_handoff(ctx.r, ctx.room, handoff_field, _new_handoff_token(new_sha))
    restart = SimpleNamespace(
        url=ctx.url, room=ctx.room, agent=agent, force=False, allow_dead_recovery=dead_pending,
        json=True, workspace=new_wt,
        timeout=spawn.RESTART_STOP_TIMEOUT, confirm_timeout=spawn.RESTART_CONFIRM_TIMEOUT,
    )
    code, _, err = _run_quiet(spawn.run_restart, restart, before_launch=enqueue)
    if code == 0:
        _mutate_handoff(ctx.r, ctx.room, handoff_field, None)
        report["retargeted"].append(agent)
        return
    if dead_pending and not _member_has_live_pid(room_roots, agent) and ctx.r.hget(key, "workspace") == new_wt:
        # Prior failed launch left fresh presence with no running PID: recover as not_present so operator can respawn.
        ctx.r.delete(store.k_presence(ctx.room, agent))
        enqueue()
        _mutate_handoff(ctx.r, ctx.room, handoff_field, None)
        report["not_present"].append(agent)
        return
    # Keep handoff marker if workspace already moved to new_wt (so retry does not mask an unconfirmed worker as current).
    if ctx.r.hget(key, "workspace") != new_wt:
        _mutate_handoff(ctx.r, ctx.room, handoff_field, None)
    report["failed"].append({"agent": agent, "exit": code, "error": err})


def _safe_realpath(path):
    """Return os.path.realpath(path), or None when `path` is not a valid non-NUL path string."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def _safe_lexists(path):
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    try:
        return os.path.lexists(path)
    except (OSError, ValueError):
        return False


def _path_in_use(real_path, in_use):
    prefix = real_path + os.sep
    return any(ws == real_path or ws.startswith(prefix) for ws in in_use)


def _safe_room_dir(state_root, room_name):
    """Return the non-symlinked directory path `<state_root>/<room_name>` if `room_name` is a single safe segment."""
    if not isinstance(room_name, str) or not room_name or "\x00" in room_name:
        return None
    if room_name in (".", "..") or os.sep in room_name or (os.altsep and os.altsep in room_name):
        return None
    candidate = os.path.join(state_root, room_name)
    if os.path.islink(candidate):
        return None
    real = _safe_realpath(candidate)
    if real is None or real != candidate or not real.startswith(state_root + os.sep):
        return None
    return candidate


def _room_state_roots(r, room, state_root):
    """Non-symlinked paths of `room` and any ancestor rooms rolled into it under `state_root`."""
    roots = set()
    for name in (room, *store.room_ancestors(r, room)):
        if rr := _safe_room_dir(state_root, name):
            roots.add(rr)
    return roots


def _member_has_live_pid(room_roots, agent):
    if not isinstance(agent, str) or not agent or "\x00" in agent:
        return False
    return any(store.may_be_running(os.path.join(root, f"{agent}.pid")) for root in room_roots)


def _drop_sha_wts(r, room, track, removed, *, allow_head=False):
    """Subtract removed `(sha, path)` pairs from `panel_state:<track>` via CAS without clobbering concurrent updates."""
    if not removed:
        return
    field = store.panel_state_field(track)
    target = store.moved_to(r, room)
    for _ in range(8):
        moved_key = store.k_moved(target)
        meta_key = store.k_meta(target)
        pipe = r.pipeline(transaction=True)
        try:
            pipe.watch(meta_key, moved_key)
            if pipe.exists(moved_key):
                pipe.unwatch()
                target = store.moved_to(r, target)
                continue
            raw = pipe.hget(meta_key, field)
            current = store.parse_panel_state(raw)
            if current is None:
                pipe.unwatch()
                return
            cur_wts = _sha_wts(current)
            head_sha = current.get("head_sha")
            kept = {
                sha: path for sha, path in cur_wts.items()
                if not (sha in removed and removed[sha] == path and (allow_head or sha != head_sha))
            }
            if kept == cur_wts:
                pipe.unwatch()
                return
            current["sha_wts"] = kept
            pipe.multi()
            pipe.hset(meta_key, field, json.dumps(current, sort_keys=True))
            pipe.execute()
            return
        except store.redis_errors("WatchError"):
            target = store.moved_to(r, target)
            continue
        finally:
            pipe.reset()
    raise PanelError(1, f"concurrent updates to panel state for track {store.terminal_line(track or '-')} exhausted retries")


def _head_matches(worktree, expected_sha):
    status, out, _ = _git(worktree, "rev-parse", "HEAD")
    return status == 0 and out.decode("ascii", "replace").strip() == expected_sha


def _read_owner_id(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PanelError(
            2, f"cannot read panel owner id {store.terminal_line(path)}: {store.terminal_line(str(exc))}"
        ) from None
    try:
        with os.fdopen(fd, encoding="ascii", errors="strict") as handle:
            raw = handle.read(64).strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise PanelError(
            2, f"cannot read panel owner id {store.terminal_line(path)}: {store.terminal_line(str(exc))}"
        ) from None
    if len(raw) == 32 and all(ch in "0123456789abcdef" for ch in raw):
        return raw
    raise PanelError(2, f"panel owner id file {store.terminal_line(path)} is corrupted")


def _read_local_owner_id():
    """Read `<state_root>/.panel-owner-id` without creating any directories or files."""
    state_root = os.path.realpath(store.state_root())
    return _read_owner_id(os.path.join(state_root, ".panel-owner-id"))


def _ensure_local_owner_id():
    """Stable random UUID persisted atomically inside `<state_root>/.panel-owner-id`, immune to hostname/path flips."""
    state_root = os.path.realpath(store.state_root())
    path = os.path.join(state_root, ".panel-owner-id")
    owner = _read_owner_id(path)
    if owner is not None:
        return owner
    os.makedirs(state_root, exist_ok=True)
    candidate = uuid.uuid4().hex
    tmp_path = os.path.join(state_root, f".panel-owner-id.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp_path, flags, 0o600)
        try:
            os.write(fd, (candidate + "\n").encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp_path, path)
            return candidate
        except FileExistsError:
            pass
    except OSError as exc:
        raise PanelError(2, f"cannot persist panel owner id: {store.terminal_line(str(exc))}") from None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    owner = _read_owner_id(path)
    if owner is None:
        raise PanelError(2, f"panel owner id file {store.terminal_line(path)} is missing after concurrent create")
    return owner


def _claim_or_verify_panel_owner(r, room):
    """Bind `room`'s panel mutations to one `THEBEES_STATE_DIR` owner UUID; refuse foreign state dirs fail-closed."""
    meta_key = store.k_meta(room)
    existing = r.hget(meta_key, "panel_owner")
    if existing is not None:
        local_id = _read_local_owner_id()
        if local_id != existing:
            raise PanelError(
                2,
                f"room {store.terminal_line(room)} panel state is owned by state dir {store.terminal_line(existing)}, "
                f"not this THEBEES_STATE_DIR ({local_id or 'uninitialized'}); run from the owning host and THEBEES_STATE_DIR",
            )
        return local_id
    # Legacy room without panel_owner: if any panel worktrees are recorded, require all of them inside this
    # state root AND positive local proof (at least one recorded non-symlink checkout is registered by its repo).
    state_root = os.path.realpath(store.state_root())
    prefix = state_root + os.sep
    recorded = []
    for state in store.parse_panel_states(r, room).values():
        if not isinstance(state, dict):
            continue
        declared_repo = state.get("repo_root")
        for path in _sha_wts(state).values():
            recorded.append((declared_repo, path))
    if recorded:
        repo_cache = {}
        has_local_checkout = False
        for declared_repo, path in recorded:
            real = _safe_realpath(path)
            if real is None or not real.startswith(prefix):
                raise PanelError(
                    2,
                    f"room {store.terminal_line(room)} has panel worktrees outside this THEBEES_STATE_DIR; "
                    "run from the owning host and THEBEES_STATE_DIR",
                )
            if (
                not has_local_checkout
                and isinstance(declared_repo, str)
                and declared_repo.strip()
                and not _has_symlink_component_under(path, state_root)
            ):
                if declared_repo not in repo_cache:
                    try:
                        repo_cache[declared_repo] = _load_repo(declared_repo)
                    except PanelError:
                        repo_cache[declared_repo] = None
                loaded_repo = repo_cache[declared_repo]
                if (
                    loaded_repo is not None
                    and real in loaded_repo.worktrees
                    and real != loaded_repo.root
                    and os.path.basename(real).startswith(WORKTREE_PREFIX)
                ):
                    has_local_checkout = True
        if not has_local_checkout:
            raise PanelError(
                2,
                f"room {store.terminal_line(room)} has legacy panel state with no verified local worktrees under this "
                "THEBEES_STATE_DIR; run from the owning host and THEBEES_STATE_DIR",
            )
    local_id = _ensure_local_owner_id()
    owner = store.claim_panel_owner(r, room, local_id)
    if owner != local_id:
        raise PanelError(
            2,
            f"room {store.terminal_line(room)} panel state is owned by state dir {store.terminal_line(owner or '?')}, "
            f"not this THEBEES_STATE_DIR ({local_id}); run from the owning host and THEBEES_STATE_DIR",
        )
    return local_id


def _track_lock_path(repo_root, track):
    state_root = os.path.realpath(store.state_root())
    digest = hashlib.sha256(f"{os.path.realpath(repo_root)}\x00{track_key(track)}".encode("utf-8")).hexdigest()[:16]
    return os.path.join(state_root, f".panel-lock-{digest}.lock")


@contextlib.contextmanager
def _track_lock(r, room, track, repo_root):
    """Serialize panel spawn/reverify/prune/clean for `(repo_root, track)` with a roll-invariant kernel flock.

    Held for the lifetime of the open O_CLOEXEC descriptor: never expires during long git/restart calls,
    is roll-invariant across `roll_room`, is not inherited by spawned worker children, and releases on crash.
    """
    path = _track_lock_path(repo_root, track)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise PanelError(1, f"cannot open panel track lock: {store.terminal_line(str(exc))}") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PanelError(1, "another panel operation is in progress for this track; try again") from None
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _prune_superseded_worktrees(ctx, state, *, new_sha, new_wt):
    """Remove clean recorded worktrees for older commits on this track once no live verifier uses them."""
    recorded = _sha_wts(state)
    if not any(sha != new_sha for sha in recorded):
        return []
    state_root = os.path.realpath(store.state_root())
    room_roots = _room_state_roots(ctx.r, ctx.room, state_root)
    roster = store.list_roster(ctx.r, ctx.room)
    in_use = {p for p in (_safe_realpath(new_wt),) if p}
    for member in roster:
        is_retired = member.get("state") == "retired"
        if (not is_retired or _member_has_live_pid(room_roots, member.get("agent"))) and (
            ws := _safe_realpath(member.get("workspace"))
        ):
            in_use.add(ws)
    try:
        repo = _load_repo(ctx.repo.root)
    except PanelError as exc:
        sys.stderr.write(
            f"thebees panel: warning: cannot inspect worktrees for pruning: {store.terminal_line(str(exc))}\n"
        )
        return []
    removed_entries, pruned = {}, []
    for sha, path in recorded.items():
        if sha == new_sha:
            continue
        if not isinstance(path, str) or not path or "\x00" in path:
            continue
        if not _safe_lexists(path):
            removed_entries[sha] = path
            continue
        real = _safe_realpath(path)
        if real is None or _path_in_use(real, in_use):
            continue
        if _recorded_path_problem(path, state_root, repo, allowed_room_roots=room_roots) is not None:
            continue
        current, _ = _read_state(ctx.r, ctx.room, ctx.track, dry_run=True)
        if current and current.get("head_sha") == sha:
            continue
        removed, err = _remove_clean_worktree(repo.root, path, sha)
        if removed:
            pruned.append(path)
            removed_entries[sha] = path
        elif err in ("has a modified HEAD", "has local changes"):
            sys.stderr.write(
                f"thebees panel: warning: superseded worktree {store.terminal_line(path)} {err}; "
                "kept in place (remove with `thebees panel clean --force`)\n"
            )
        else:
            sys.stderr.write(
                f"thebees panel: warning: cannot prune superseded worktree {store.terminal_line(path)}: "
                f"{store.terminal_line(err)}\n"
            )
    if removed_entries:
        _drop_sha_wts(ctx.r, ctx.room, ctx.track, removed_entries, allow_head=False)
        state["sha_wts"] = {
            sha: path for sha, path in recorded.items()
            if not (sha in removed_entries and removed_entries[sha] == path)
        }
    return pruned


def _has_unread_review_post(ctx, agent, sha):
    """True when `agent` has an unread direct waking review request for `sha` after its stream cursor."""
    groups = ctx.r.smembers(store.k_groups(ctx.room, agent))
    cursor = ctx.r.get(store.k_cursor(ctx.room, agent)) or "0-0"
    while True:
        msgs, last_seen, _ = store.read_cursor_batch(ctx.r, ctx.room, agent, cursor=cursor, count=500)
        if any(_is_queued_review_post(m, agent, sha, groups) for m in msgs):
            return True
        if not last_seen:
            return False
        cursor = last_seen


def _retarget_track_verifiers(ctx, state, new_sha, *, check=None, invariants=None, mutants=(), note="", dry_run=False, after_rethink=False):
    """Point the track's panel at `new_sha`; the one path `panel spawn` and `panel reverify` share.

    Verifiers that passed `new_sha` or already work in its worktree are left alone. Every other live one must be
    waiting with no unread post that would wake it, and that is checked for all of them before anything changes:
    a refusal here (exit 1) leaves the panel state, the roster and the stream as they were. Then the commit gets
    its worktree, the state names it as head, and each verifier is stopped, given the review request for
    `new_sha`, and started again in the new worktree, in that order, so no process ever reads that request from
    another commit's checkout. Returns (worktree path, report).
    """
    new_wt = _worktree_path(ctx.room, ctx.track, new_sha)
    prev_sha = state.get("head_sha")
    prev_rounds = max(int(state.get("rounds") or 0), len(_sha_wts(state)))
    next_round = prev_rounds if (prev_sha == new_sha and prev_rounds > 0) else (prev_rounds + 1)
    if (
        prev_sha
        and prev_sha != new_sha
        and (next_round in RETHINK_CHECKPOINT_ROUNDS or next_round >= RETHINK_CHECKPOINT_ROUNDS[-1])
        and not after_rethink
        and int(state.get("rethink_cleared_round") or 0) < next_round
    ):
        raise PanelError(
            2,
            f"review round {next_round} blocked for track {ctx.track or '-'}: already ran {next_round - 1} rounds "
            "without quorum. Stop patching edge cases, run /rethink to cut scope/complexity or consult the user, "
            "then pass --after-rethink",
        )
    statuses = _verdict_statuses(ctx, new_sha)
    report = {"passed": [], "current": [], "retargeted": [], "not_present": [], "failed": [], "pruned": [], "round": next_round}
    meta_key = store.k_meta(ctx.room)
    targets = []
    for member in _track_verifiers(ctx):
        agent = member["agent"]
        pending_handoff = ctx.r.hget(meta_key, _handoff_field(agent))
        if statuses.get(agent) == "PASS":
            report["passed"].append(agent)
        elif (
            member.get("workspace") == new_wt
            and not pending_handoff
            and (member["present"] or _has_unread_review_post(ctx, agent, new_sha))
        ):
            report["current"].append(agent)
        else:
            targets.append(member)
    state_root = os.path.realpath(store.state_root())
    room_roots = _room_state_roots(ctx.r, ctx.room, state_root)
    busy = []
    for m in targets:
        if not m["present"]:
            continue
        is_pending = _handoff_sha(ctx.r.hget(meta_key, _handoff_field(m["agent"]))) == new_sha
        dead_pending = is_pending and m.get("workspace") == new_wt and not _member_has_live_pid(room_roots, m["agent"])
        if reason := _busy_reason(
            ctx,
            m,
            ignore_review_sha=new_sha if is_pending else None,
            dead_pending_handoff=dead_pending,
        ):
            busy.append(reason)
    if busy:
        raise PanelError(1, f"{'; '.join(busy)}; nothing was changed, run it again once they are idle")
    if dry_run:
        report["would_retarget"] = [m["agent"] for m in targets]
        return new_wt, report

    existed = os.path.lexists(new_wt)
    _ensure_panel_worktree(ctx.repo, ctx.room, ctx.track, new_sha)
    prev_sha, base_sha = state.get("head_sha"), state["base_sha"]
    try:
        check = check or panel.check_diff(base=base_sha, workspace=new_wt)
        report["required_lenses"] = check["required_lenses"]
        delta = _is_ancestor(ctx.repo.root, prev_sha, new_sha)
        reviewed_prev = _verdict_statuses(ctx, prev_sha) if delta else {}
        briefs = [
            (
                member,
                review_brief(
                    lens=panel.safe_path(member.get("lens") or "verifier"), head=new_sha, base=base_sha,
                    range_from=prev_sha if reviewed_prev.get(member["agent"]) in store.VERDICT_STATUSES else base_sha,
                    check=check, invariants=invariants, mutants=mutants, note=note, review_round=next_round,
                ),
            )
            for member in targets
        ]
    except Exception:
        if not existed:
            _remove_worktree(ctx.repo.root, new_wt)
        raise

    state.update(head_sha=new_sha, sha_wts={**_sha_wts(state), new_sha: new_wt}, rounds=next_round)
    if after_rethink:
        state["rethink_cleared_round"] = next_round
    _write_state(ctx.r, ctx.room, ctx.track, state)
    for member, brief in briefs:
        _retarget_one(ctx, member, new_wt, new_sha, brief, report, room_roots=room_roots)
    report["pruned"] = _prune_superseded_worktrees(ctx, state, new_sha=new_sha, new_wt=new_wt)
    return new_wt, report


def _spawn_verifier(ctx, spec, label, base, workspace, sha, brief, *, ultra=False):
    """Spawn one lens verifier in the panel worktree; returns (agent id, None) or (agent id, failure dict)."""
    agent = agent_id(ctx.track, label)
    args = SimpleNamespace(
        url=ctx.url, room=ctx.room, room_given=True, agent=agent, harness=None, effort=None, model=None,
        role=None, lens=spec, no_snapshot=False, blind=True, ultra=ultra, track=ctx.track or None, group=None,
        workspace=workspace, brief=None, brief_text=brief, brief_topic=store.panel_review_topic(sha),
        frm=ctx.frm, base=base,
    )
    code, _, err = _run_quiet(spawn.run_spawn, args)
    return agent, (None if code == 0 else {"agent": agent, "exit": code, "error": err})


def _resolved_lenses(specs):
    """[(spec, label)] in order, one per label."""
    resolved = {}
    for spec in specs:
        try:
            resolved.setdefault(lenses.resolve_lens(spec).label, spec)
        except lenses.LensError as exc:
            raise PanelError(2, str(exc)) from None
    return [(spec, label) for label, spec in resolved.items()]


def _refuse_mismatched_member(ctx, label):
    """Refuse to spawn over a member that holds the verifier id but is not this track's verifier for this lens."""
    agent = agent_id(ctx.track, label)
    existing = ctx.r.hgetall(store.k_member(ctx.room, agent))
    if not existing:
        return
    same = (
        ctx.readonly(existing.get("role"))
        and (existing.get("lens") or "") == label
        and (existing.get("track") or "") == ctx.track
    )
    if not same:
        raise PanelError(
            2, f"member {agent} already exists with another role, lens or track; "
            "retire it or pick another --track before spawning this panel",
        )


# ---- commands ---------------------------------------------------------------

def _room(args, r):
    return store.moved_to(r, getattr(args, "room", None) or store.env_room())


def _context(args, r, room, track, repo):
    cfg = thebees_config.load()
    return Context(
        r=r, room=room, track=track, repo=repo, url=args.url,
        frm=getattr(args, "frm", None) or "coordinator",
        readonly=lambda role: thebees_config.is_readonly_role(cfg, role),
    )


def _lens_plan(args, check, *, ultra=False):
    """(every expected lens, the ones this run may spawn), each as [(spec, label)]."""
    if getattr(args, "lenses", None):
        specs = [spec for spec in args.lenses.split(",") if spec]
        skipped = [lens for lens in check["required_lenses"] if lens not in specs]
        if skipped:
            sys.stderr.write(
                f"thebees panel spawn: warning: --lenses leaves out required lens(es) {', '.join(skipped)}\n"
            )
    else:
        specs = list(check["required_lenses"]) + (list(check["suggested_lenses"]) if getattr(args, "include_suggested", False) else [])
        if ultra and not check.get("docs_only") and "simplifier" not in specs:
            specs.append("simplifier")
    expected = _resolved_lenses(specs)
    if not expected:
        raise PanelError(2, "no lenses to spawn")
    chaos_first = [pair for pair in expected if pair[1] == "chaos"] if getattr(args, "stage", "all") == "chaos-first" else []
    return expected, chaos_first or expected


def _cmd_spawn(args, r):
    room = _room(args, r)
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        spawn.refuse_if_sandboxed()
    repo = _load_repo(getattr(args, "repo", None) or os.getcwd())
    if not getattr(args, "workspace", None):
        raise PanelError(2, "--workspace is required")
    workspace, head = _validated_workspace(repo, args.workspace)
    merge_base, problem = panel.resolve_merge_base(workspace, getattr(args, "base", None))
    if problem or not merge_base or not FULL_SHA_RE.fullmatch(merge_base):
        raise PanelError(2, f"cannot resolve the merge base: {problem or 'no commit'}")
    min_lenses = getattr(args, "min_lenses", None) or 2
    check = panel.check_diff(base=merge_base, workspace=workspace, min_code_lenses=min_lenses)
    if not check["files_changed"]:
        raise PanelError(2, f"{head[:12]} has no changes since {merge_base[:12]}; nothing to review")

    track = getattr(args, "track", None) or ""
    ctx = _context(args, r, room, track, repo)
    explicit_ultra = bool(getattr(args, "ultra", False))
    ultra = explicit_ultra or store.is_ultra(r, room)
    expected, staged = _lens_plan(args, check, ultra=ultra)
    invariants = _checked_invariants(getattr(args, "invariants", None), workspace, check)
    mutants = _mutant_rows(getattr(args, "mutate_file", None), workspace, head, merge_base)
    if not dry_run:
        _claim_or_verify_panel_owner(r, room)
    lock_cm = contextlib.nullcontext() if dry_run else _track_lock(r, room, track, repo.root)
    with lock_cm:
        held = {m.get("lens") or "" for m in _track_verifiers(ctx)}
        to_spawn = [(spec, label) for spec, label in staged if label not in held]
        for _, label in to_spawn:
            _refuse_mismatched_member(ctx, label)
        state, prior_wts = _read_state(r, room, track, dry_run=dry_run)
        if not state and ROUND_ROOM_RE.search(room) and not getattr(args, "allow_new_room", False):
            raise PanelError(
                2,
                f"room {room!r} looks like a fresh fix-round room (-rN); reuse the existing room with "
                f"`thebees panel reverify --room <room> --sha {head}` instead (or pass --allow-new-room)",
            )
        _refuse_other_repo(state, repo)
        state = state or {}
        state.update(
            expected_lenses=[label for _, label in expected], base_sha=merge_base, repo_root=repo.root,
            sha_wts=prior_wts,
        )
        panel_wt, report = _retarget_track_verifiers(
            ctx, state, head, check=check, invariants=invariants, mutants=mutants, dry_run=dry_run,
            after_rethink=bool(getattr(args, "after_rethink", False)),
        )
        result = {
            "room": room, "track": track, "head_sha": head, "base_sha": merge_base, "workspace": panel_wt,
            "expected_lenses": state["expected_lenses"], "required_lenses": check["required_lenses"],
            "suggested_lenses": check["suggested_lenses"], "dry_run": dry_run, **report,
            "spawned": [], "would_spawn": [agent_id(track, label) for _, label in to_spawn] if dry_run else [],
        }
        if not dry_run:
            for spec, label in to_spawn:
                brief = review_brief(
                    lens=label, head=head, base=merge_base, range_from=merge_base, check=check,
                    invariants=invariants, mutants=mutants,
                )
                agent, failure = _spawn_verifier(ctx, spec, label, merge_base, panel_wt, head, brief, ultra=explicit_ultra)
                result["failed" if failure else "spawned"].append(failure or agent)
    return _finish(args, "spawn", result)


def _pick_track(requested, states):
    if requested is not None:
        if requested not in states:
            raise PanelError(2, f"no panel is declared for track {requested!r}; run `thebees panel spawn` first")
        return requested
    if not states:
        raise PanelError(2, "no panel is declared in this room; run `thebees panel spawn` first")
    if len(states) > 1:
        raise PanelError(2, f"the room has {len(states)} panels; pass --track")
    return next(iter(states))


def _cmd_reverify(args, r):
    room = _room(args, r)
    states = store.parse_panel_states(r, room)
    track = _pick_track(getattr(args, "track", None), states)
    state = states[track]
    if state is None or not FULL_SHA_RE.fullmatch(str(state.get("base_sha") or "")):
        raise PanelError(2, f"the panel state of track {track!r} cannot be read; run `thebees panel spawn` to declare it again")
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        spawn.refuse_if_sandboxed()
    repo = _load_repo(getattr(args, "repo", None) or str(state.get("repo_root") or ""))
    _refuse_other_repo(state, repo)
    new_sha = _resolve_commit(repo.root, getattr(args, "sha", None) or "")
    if getattr(args, "workspace", None):
        _, head = _validated_workspace(repo, args.workspace)
        if head != new_sha:
            raise PanelError(2, f"--workspace is at {head[:12]}, not at --sha {new_sha[:12]}")

    ctx = _context(args, r, room, track, repo)
    if not dry_run:
        _claim_or_verify_panel_owner(r, room)
    lock_cm = contextlib.nullcontext() if dry_run else _track_lock(r, room, track, repo.root)
    with lock_cm:
        fresh_state, _ = _read_state(r, room, track, dry_run=dry_run)
        if fresh_state is None or not FULL_SHA_RE.fullmatch(str(fresh_state.get("base_sha") or "")):
            raise PanelError(2, f"the panel state of track {track!r} cannot be read; run `thebees panel spawn` to declare it again")
        _refuse_other_repo(fresh_state, repo)
        state = fresh_state
        panel_wt, report = _retarget_track_verifiers(
            ctx, state, new_sha, note=" ".join((getattr(args, "note", None) or "").split()), dry_run=dry_run,
            after_rethink=bool(getattr(args, "after_rethink", False)),
        )
    undeclared = [lens for lens in report.get("required_lenses", ()) if lens not in state["expected_lenses"]]
    if undeclared:
        sys.stderr.write(
            f"thebees panel reverify: warning: the diff now requires lens(es) {', '.join(undeclared)} that the panel "
            "does not expect; run `thebees panel spawn` to add them\n"
        )
    result = {
        "room": room, "track": track, "head_sha": new_sha, "base_sha": state["base_sha"], "workspace": panel_wt,
        "expected_lenses": state["expected_lenses"], "undeclared_required_lenses": undeclared,
        "dry_run": dry_run, **report,
    }
    return _finish(args, "reverify", result)


def _finish(args, action, result):
    lines = [f"panel {action}: track {result['track'] or '-'} at {result['head_sha'][:12]} in room={result['room']}"]
    for label in ("spawned", "would_spawn", "retargeted", "would_retarget", "passed", "current", "not_present", "pruned"):
        if result.get(label):
            lines.append(f"{label}: {', '.join(result[label])}")
    for failure in result["failed"]:
        lines.append(f"failed: {failure['agent']} (exit {failure['exit']}) {failure['error']}")
    print(json.dumps(result) if getattr(args, "json", False) else "\n".join(lines))
    return 1 if result["failed"] else 0


def _has_symlink_component_under(path, state_root):
    """True when `path` or any directory between `state_root` and `path` is a symlink."""
    norm_path = os.path.normpath(os.path.abspath(path))
    if os.path.islink(norm_path):
        return True
    cur = norm_path
    while True:
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        if os.path.islink(cur):
            return True
        if _safe_realpath(parent) == state_root:
            return os.path.islink(cur)
        cur = parent
    return False


def _recorded_path_problem(path, state_root, repo, *, allowed_room_roots=None):
    """Why a worktree path read from Redis must not be removed, or None when it may be."""
    if not isinstance(path, str) or not path or "\x00" in path:
        return "is not a path"
    real = _safe_realpath(path)
    if real is None:
        return "is not a path"
    if not real.startswith(state_root + os.sep):
        return "is outside the thebees state directory"
    if _has_symlink_component_under(path, state_root):
        return "is a symlink"
    if allowed_room_roots is not None and not any(real.startswith(root + os.sep) for root in allowed_room_roots):
        return "belongs to another room"
    if not (os.path.basename(real).startswith(WORKTREE_PREFIX) and os.path.basename(path).startswith(WORKTREE_PREFIX)):
        return "is not named like a panel worktree"
    if real not in repo.worktrees:
        return "is not a worktree of this repository"
    return None


def _live_pid_workspaces(roster, room_roots):
    live_ws = set()
    for member in roster:
        if _member_has_live_pid(room_roots, member.get("agent")):
            if ws := _safe_realpath(member.get("workspace")):
                live_ws.add(ws)
    return live_ws


def _clean_track(
    r, room, track, repo, state_root, *, room_roots=None, keep_dirty=False,
    force=False, allow_present=False, all_repos=False, cfg=None,
):
    """Remove one track's recorded worktrees under `_track_lock` and subtract removed `sha_wts`."""
    safe_track = store.terminal_line(track or "-")
    try:
        pre_state = store.parse_panel_state(r.hget(store.k_meta(room), store.panel_state_field(track)))
        if pre_state is None:
            return False
        pre_declared = pre_state.get("repo_root")
        pre_real = _safe_realpath(pre_declared) if isinstance(pre_declared, str) and pre_declared.strip() else None
        if all_repos:
            if pre_real is None:
                sys.stderr.write(f"thebees panel clean: track {safe_track} has no valid repo_root; skipped\n")
                return False
            lock_repo = pre_real
        else:
            if pre_real is None or pre_real != repo.root:
                sys.stderr.write(
                    f"thebees panel clean: track {safe_track} belongs to another repository than {repo.root}; skipped\n"
                )
                return False
            lock_repo = repo.root
        with _track_lock(r, room, track, lock_repo):
            fresh_state = store.parse_panel_state(r.hget(store.k_meta(room), store.panel_state_field(track)))
            if fresh_state is None:
                return False
            state = fresh_state
            recorded = _sha_wts(state)
            if not recorded:
                return True
            roster = store.list_roster(r, room)
            if not (force or allow_present):
                cfg_eff = cfg if cfg is not None else thebees_config.load()
                live = sorted(
                    m["agent"] for m in roster
                    if m["present"] and m.get("state") != "retired" and (m.get("track") or "") == track
                    and thebees_config.is_readonly_role(cfg_eff, m.get("role"))
                )
                if live:
                    safe_live = ", ".join(store.terminal_line(agent) for agent in live)
                    sys.stderr.write(
                        f"thebees panel clean: verifier(s) {safe_live} are still present; stop them or pass --force. "
                        "Nothing was removed.\n"
                    )
                    return False
            declared = state.get("repo_root")
            declared_real = _safe_realpath(declared) if isinstance(declared, str) and declared.strip() else None
            if all_repos:
                if declared_real is None:
                    sys.stderr.write(f"thebees panel clean: track {safe_track} has no valid repo_root; skipped\n")
                    return False
                try:
                    track_repo = _load_repo(declared)
                except PanelError as exc:
                    sys.stderr.write(
                        f"thebees panel clean: track {safe_track} ({store.terminal_line(declared)}): "
                        f"{store.terminal_line(str(exc))}; skipped\n"
                    )
                    return False
            else:
                if declared_real is None or declared_real != repo.root:
                    sys.stderr.write(
                        f"thebees panel clean: track {safe_track} belongs to another repository than {repo.root}; skipped\n"
                    )
                    return False
                track_repo = _load_repo(repo.root)
            if declared_real != track_repo.root:
                sys.stderr.write(
                    f"thebees panel clean: track {safe_track} belongs to another repository than {track_repo.root}; skipped\n"
                )
                return False
            busy_workspaces = _live_pid_workspaces(roster, room_roots or ()) if not force else set()
            ok, to_drop = True, {}
            for sha, path in recorded.items():
                if isinstance(path, str) and "\x00" not in path and not _safe_lexists(path):
                    to_drop[sha] = path
                    continue
                if problem := _recorded_path_problem(path, state_root, track_repo, allowed_room_roots=room_roots):
                    sys.stderr.write(
                        f"thebees panel clean: recorded worktree {store.terminal_line(repr(path))} {problem}; left in place\n"
                    )
                    if problem not in ("belongs to another room", "is a symlink"):
                        to_drop[sha] = path
                    ok = False
                    continue
                real = _safe_realpath(path)
                if busy_workspaces and real is not None and _path_in_use(real, busy_workspaces):
                    sys.stderr.write(
                        f"thebees panel clean: warning: {store.terminal_line(path)} still has a live worker process; left in place\n"
                    )
                    ok = False
                    continue
                if keep_dirty:
                    removed, err = _remove_clean_worktree(track_repo.root, path, sha)
                    if not removed and err in ("has a modified HEAD", "has local changes"):
                        sys.stderr.write(
                            f"thebees panel clean: warning: {store.terminal_line(path)} {err}; "
                            "kept in place (remove with `thebees panel clean --force`)\n"
                        )
                        ok = False
                        continue
                else:
                    if not _is_clean(path):
                        sys.stderr.write(
                            f"thebees panel clean: warning: {store.terminal_line(path)} has local changes that are removed with it\n"
                        )
                    removed, err = _remove_worktree(track_repo.root, path)
                if removed:
                    to_drop[sha] = path
                else:
                    sys.stderr.write(
                        f"thebees panel clean: cannot remove {store.terminal_line(path)}: {store.terminal_line(err)}\n"
                    )
                    ok = False
            _drop_sha_wts(r, room, track, to_drop, allow_head=True)
            return ok
    except PanelError as exc:
        sys.stderr.write(f"thebees panel clean: track {safe_track}: {store.terminal_line(str(exc))}; skipped\n")
        return False


def _stop_panel_verifiers(r, room, agents, *, frm="coordinator", reason="panel clean --force"):
    """Post `__SHUTDOWN__` and write stop sentinels for present panel verifiers."""
    stopped = []
    for agent in agents:
        r.xadd(store.k_stream(room), store.make_fields(frm, agent, store.SHUTDOWN))
        try:
            spawn.write_stop_sentinels(room, agent, reason, r=r)
        except OSError as exc:
            sys.stderr.write(
                f"thebees panel clean: warning: stop file for {store.terminal_line(agent)} failed: {exc}\n"
            )
        stopped.append(agent)
    return stopped


def _track_matches_repo(state, repo, *, all_repos=False):
    declared = state.get("repo_root")
    real = _safe_realpath(declared) if isinstance(declared, str) and declared.strip() else None
    if real is None:
        return False
    return True if all_repos else real == repo.root


def cleanup_room_panel_worktrees(r, room, *, repo_dir=None, force=False, allow_present=False, track=None, all_repos=False):
    """Remove the panel worktrees a room recorded; returns 0, or 1 when anything was refused or left behind.

    Only `sha_wts` is emptied. Each panel's expected lenses and base and head commits stay in the room's meta,
    so the quorum is as pending or as passed after the cleanup as before it. Unless `force` or `allow_present`
    (for `thebees done`, which has just stopped the workers), nothing is removed while a verifier of a selected
    track is present. When `force` is set (and not `allow_present`), present read-only verifiers on the
    cleaned track(s) are sent `__SHUTDOWN__` and a stop sentinel before their worktrees are removed. By default,
    a recorded path is removed only when it is a panel worktree under the thebees state directory that the
    repository at `repo_dir` (default: the current directory) lists as its own; with `all_repos=True` (used by
    `thebees done` and `thebees panel clean --all-repos`), each track is validated against its own declared
    `repo_root` with the same state-directory, room-ownership, and `panel-wt-` checks.
    """
    states = store.parse_panel_states(r, room)
    if track is not None:
        states = {t: state for t, state in states.items() if t == track}
    corrupt = sorted(t for t, state in states.items() if state is None)
    for name in corrupt:
        sys.stderr.write(
            f"thebees panel clean: the panel state of track {store.terminal_line(name or '-')} cannot be read; skipped\n"
        )
    valid_tracks = {t: state for t, state in states.items() if state}
    pending = {t: state for t, state in valid_tracks.items() if _sha_wts(state)}
    roster = store.list_roster(r, room)
    cfg_loaded = thebees_config.load()
    if not pending:
        has_live_orphans = bool(
            force and not allow_present and any(
                m["present"] and m.get("state") != "retired" and (m.get("track") or "") in valid_tracks
                and thebees_config.is_readonly_role(cfg_loaded, m.get("role"))
                for m in roster
            )
        )
        if not has_live_orphans:
            return 1 if corrupt else 0
    try:
        _claim_or_verify_panel_owner(r, room)
    except PanelError as exc:
        sys.stderr.write(f"thebees panel clean: {store.terminal_line(str(exc))}; nothing was removed\n")
        return 1
    if pending and not (force or allow_present):
        live = sorted(
            m["agent"] for m in roster
            if m["present"] and m.get("state") != "retired" and (m.get("track") or "") in pending
            and thebees_config.is_readonly_role(cfg_loaded, m.get("role"))
        )
        if live:
            safe_live = ", ".join(store.terminal_line(agent) for agent in live)
            sys.stderr.write(
                f"thebees panel clean: verifier(s) {safe_live} are still present; stop them, run `thebees done`, "
                "or pass --force to stop them and remove worktrees. Nothing was removed.\n"
            )
            return 1
    repo = None
    if not all_repos:
        try:
            repo = _load_repo(repo_dir or os.getcwd())
        except PanelError as exc:
            sys.stderr.write(f"thebees panel clean: {store.terminal_line(str(exc))}; nothing was removed\n")
            return 1
    state_root = os.path.realpath(store.state_root())
    room_roots = _room_state_roots(r, room, state_root)
    if force and not allow_present:
        stop_tracks = {
            t for t, state in valid_tracks.items()
            if _track_matches_repo(state, repo, all_repos=all_repos)
        }
        live_to_stop = sorted(
            m["agent"] for m in roster
            if m["present"] and m.get("state") != "retired" and (m.get("track") or "") in stop_tracks
            and thebees_config.is_readonly_role(cfg_loaded, m.get("role"))
        )
        if live_to_stop:
            _stop_panel_verifiers(r, room, live_to_stop)
            if DONE_PID_WAIT_SECONDS > 0:
                deadline = time.monotonic() + DONE_PID_WAIT_SECONDS
                while any(_member_has_live_pid(room_roots, agent) for agent in live_to_stop) and time.monotonic() < deadline:
                    time.sleep(0.05)
    if not pending:
        return 1 if corrupt else 0
    if allow_present and not force and DONE_PID_WAIT_SECONDS > 0:
        deadline = time.monotonic() + DONE_PID_WAIT_SECONDS
        while _live_pid_workspaces(store.list_roster(r, room), room_roots) and time.monotonic() < deadline:
            time.sleep(0.05)
    keep_dirty = bool((allow_present or all_repos) and not force)
    if not all_repos:
        results = [
            _clean_track(
                r, room, name, repo, state_root,
                room_roots=room_roots, keep_dirty=keep_dirty,
                force=force, allow_present=allow_present, all_repos=False, cfg=cfg_loaded,
            )
            for name in sorted(pending)
        ]
        return 0 if all(results) and not corrupt else 1

    results = [
        _clean_track(
            r, room, name, None, state_root,
            room_roots=room_roots, keep_dirty=keep_dirty,
            force=force, allow_present=allow_present, all_repos=True, cfg=cfg_loaded,
        )
        for name in sorted(pending)
    ]
    return 0 if all(results) and not corrupt else 1


def _cmd_clean(args, r):
    repo_dir = getattr(args, "repo", None)
    all_repos = bool(getattr(args, "all_repos", False))
    if all_repos and repo_dir:
        raise PanelError(2, "--all-repos cannot be combined with --repo")
    return cleanup_room_panel_worktrees(
        r, _room(args, r), repo_dir=repo_dir, force=bool(getattr(args, "force", False)),
        track=getattr(args, "track", None), all_repos=all_repos,
    )


ACTIONS = {"spawn": _cmd_spawn, "reverify": _cmd_reverify, "clean": _cmd_clean}


def cmd_panel(args):
    """CLI handler for `thebees panel <check|spawn|reverify|clean>`."""
    action = getattr(args, "panel_action", None)
    if action == "check":
        return panel.cmd_panel_check(args)
    handler = ACTIONS.get(action)
    if handler is None:
        sys.stderr.write("thebees panel: choose one of check, spawn, reverify, clean\n")
        return 2
    if (refused := spawn.refuse_if_worker(f"panel {action}")) is not None:
        return refused
    try:
        r = store.connect(args.url)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"thebees: cannot reach Redis at {args.url}: {exc}\n")
        sys.stderr.write("  run `thebees doctor` or start Redis locally\n")
        return 3
    try:
        return handler(args, r)
    except PanelError as exc:
        sys.stderr.write(f"thebees panel {action}: {exc}\n")
        return exc.code


def add_arguments(options):
    """Add the `thebees panel` actions and their flags to the `panel` subcommand parser."""
    actions = options.add_subparsers(dest="panel_action", required=True)

    def action(name, help_text, *, room=True):
        sub = actions.add_parser(name, help=help_text, allow_abbrev=False, argument_default=argparse.SUPPRESS)
        sub.add_argument("--json", action="store_true", help="machine-readable output")
        if room:
            sub.add_argument("--room", type=store.room_arg, help="room name, or . for this git repository's name")
            sub.add_argument("--track", help="title of the track the panel verifies")
            sub.add_argument("--repo", help="the coordinator's repository (default: the current directory)")
        return sub

    sub = action("check", "deterministic preflight check for a diff or plan (same as panel-check)", room=False)
    sub.add_argument("--base", help="base git ref for the merge-base diff (default: main or master)")
    sub.add_argument("--workspace", default=".", help="git workspace directory (default: .)")
    sub.add_argument("--diff-file", help="unified diff file to analyze instead of git diff")
    sub.add_argument("--plan", help="plan markdown file to analyze instead of a diff")
    sub.add_argument("--min-lenses", type=store.positive_int, default=2, help="fewest lenses a code diff gets (default 2)")

    sub = action("spawn", "spawn the verifier panel a clean workspace's diff requires, once per lens")
    sub.add_argument("--workspace", required=True, help="clean git worktree whose HEAD is under review")
    sub.add_argument("--base", help="base git ref for the merge-base diff (default: main or master)")
    sub.add_argument("--lenses", help="comma list of lenses to expect instead of the preflight's")
    sub.add_argument("--include-suggested", action="store_true", help="also spawn the suggested lenses")
    sub.add_argument("--min-lenses", type=store.positive_int, default=2, help="fewest lenses a code diff gets (default 2)")
    sub.add_argument("--stage", choices=STAGES, default="all", help="chaos-first spawns only the chaos lens for now")
    sub.add_argument("--invariants", help="file of invariants for the verifiers, untouched by the diff")
    sub.add_argument("--mutate-file", help="`thebees mutate --json` report for this commit, kept outside the workspace")
    sub.add_argument("--from", dest="frm", type=store.ident, default="coordinator", help="who posts the review requests")
    sub.add_argument("--ultra", action="store_true", help="enable ULTRA COOK verifier bar (adds simplifier + promotes verifier-lite)")
    sub.add_argument("--allow-new-room", action="store_true", help="allow creating a new room whose name ends in -rN")
    sub.add_argument("--after-rethink", action="store_true", help="acknowledge /rethink or scope cut after a review-round checkpoint")
    sub.add_argument("--dry-run", action="store_true", help="show what would be spawned and change nothing")

    sub = action("reverify", "move a track's panel to a new commit and ask it to review again")
    sub.add_argument("--sha", required=True, help="the commit to review now")
    sub.add_argument("--workspace", help="clean git worktree that must be at --sha")
    sub.add_argument("--note", help="a line for the verifiers about what changed")
    sub.add_argument("--from", dest="frm", type=store.ident, default="coordinator", help="who posts the review requests")
    sub.add_argument("--after-rethink", action="store_true", help="acknowledge /rethink or scope cut after a review-round checkpoint")
    sub.add_argument("--dry-run", action="store_true", help="show who would be retargeted and change nothing")

    sub = action("clean", "remove a room's panel worktrees, keeping what the panels expect")
    sub.add_argument("--force", action="store_true", help="stop present verifiers on the cleaned track(s) and remove worktrees even if dirty")
    sub.add_argument("--all-repos", action="store_true", help="clean panel worktrees across every declared track repository")
    return actions
