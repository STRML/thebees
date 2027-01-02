"""Fail-closed PR review-gate markers written by `thebees verdicts` and `thebees run --mark-gate-sha`.

Markers live at `${REVIEW_GATE_MARKER_DIR:-/tmp/claude/pr-review-markers}/<40-hex-sha>`.
Presence of a non-empty file proves a verified thebees panel (or gated one-shot review) passed on
that exact commit SHA. Each marker carries an HMAC-SHA256 provenance tag (`hmac=<hex>`) signed with
a private `0600` key under `store.account_state_root()` (outside child workspaces and env) so
callers using `verify_marker(sha)` reject forged markers. Refuses to write when `THEBEES_AGENT` is
set as a guard against accidental worker self-stamping.
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import hmac
import os
import re
import secrets
import stat
import tempfile

from thebees import store

DEFAULT_MARKER_DIR = "/tmp/claude/pr-review-markers"
KEY_FILENAME = "review-gate.key"
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GATE_PASS_LINE_RE = re.compile(r"^REVIEW-GATE:[ \t]*PASS[ \t]+([0-9a-f]{40})$")
GATE_BLOCK_RE = re.compile(r"REVIEW[-\s]+GATE\s*:\s*BLOCK\b", re.I)
_HMAC_SUFFIX_RE = re.compile(r"^(.*?) hmac=([0-9a-f]{64})$")


def marker_dir() -> str:
    return os.environ.get("REVIEW_GATE_MARKER_DIR") or DEFAULT_MARKER_DIR


def _key_path() -> str:
    return os.path.join(store.account_state_root(), KEY_FILENAME)


def _read_regular_owned(path: str, max_bytes: int = 8192) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > max_bytes:
            return None
        return os.read(fd, max_bytes + 1)[:max_bytes]
    except OSError:
        return None
    finally:
        os.close(fd)


def _load_or_create_key() -> bytes | None:
    path = _key_path()
    parent = os.path.dirname(path)
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        existing = _read_regular_owned(path, max_bytes=256)
        if existing is not None:
            raw = existing.strip()
            return raw if len(raw) >= 32 else None
        key_hex = secrets.token_hex(32).encode("ascii")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, key_hex + b"\n")
            return key_hex
        finally:
            os.close(fd)
    except FileExistsError:
        existing = _read_regular_owned(path, max_bytes=256)
        raw = existing.strip() if existing is not None else b""
        return raw if len(raw) >= 32 else None
    except OSError:
        return None


def _ensure_owned_dir(path: str) -> bool:
    if os.path.islink(path):
        return False
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()


def _sign(payload: str, key: bytes) -> str:
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _clean_token(value: str) -> str:
    return re.sub(r"[\s\x00-\x1f\x7f]+", "_", str(value or "").strip())


def write_marker(sha: str, detail: str) -> str | None:
    """Atomically write an HMAC-signed merge-gate pass marker for a full 40-hex commit SHA.

    Returns the marker path on success, or None if refused (invalid SHA, worker context, or unsafe path).
    """
    if store.worker_agent_env():
        return None
    if not isinstance(sha, str) or not FULL_SHA_RE.fullmatch(sha):
        return None
    mdir = marker_dir()
    if not _ensure_owned_dir(mdir):
        return None
    dst = os.path.join(mdir, sha)
    if os.path.islink(dst):
        return None
    key = _load_or_create_key()
    if key is None:
        return None
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = f"thebees {detail.strip()} at={stamp}"
    line = f"{payload} hmac={_sign(payload, key)}\n"
    fd, tmp = tempfile.mkstemp(dir=mdir, prefix=f".{sha}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(line)
        os.replace(tmp, dst)
        return dst
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return None


def verify_marker(sha: str) -> bool:
    """Verify that the marker for `sha` is an owned regular file with a valid HMAC-SHA256 tag."""
    if not isinstance(sha, str) or not FULL_SHA_RE.fullmatch(sha):
        return False
    mdir = marker_dir()
    if not _ensure_owned_dir(mdir):
        return False
    key = _read_regular_owned(_key_path(), max_bytes=256)
    if key is None:
        return False
    key = key.strip()
    if len(key) < 32:
        return False
    raw = _read_regular_owned(os.path.join(mdir, sha), max_bytes=8192)
    if raw is None:
        return False
    first = raw.decode("utf-8", errors="replace").splitlines()
    if not first:
        return False
    match = _HMAC_SUFFIX_RE.fullmatch(first[0].strip())
    if not match:
        return False
    payload, tag = match.group(1), match.group(2)
    if not payload.startswith("thebees ") or f"sha={sha}" not in payload.split():
        return False
    return hmac.compare_digest(_sign(payload, key), tag)


def mark_from_verdicts(result: dict, *, allow_track: bool = False) -> str | None:
    """Write a PR review-gate marker if `collect_verdicts` returned a non-vacuous PASS on a 40-hex SHA."""
    if store.worker_agent_env():
        return None
    if not isinstance(result, dict) or result.get("exit_code") != 0:
        return None
    track = result.get("track")
    if track and not allow_track:
        return None
    target = result.get("target") or ""
    if not FULL_SHA_RE.fullmatch(target):
        return None
    passing = [
        row for row in (result.get("rows") or [])
        if row.get("status") == "PASS" and row.get("target") == target
    ]
    if not passing:
        return None
    room = _clean_token(result.get("room") or "unknown")
    verifiers = ",".join(dict.fromkeys(_clean_token(r.get("verifier") or "") for r in passing if r.get("verifier")))
    lenses = ",".join(dict.fromkeys(_clean_token(r.get("lens") or "") for r in passing if r.get("lens")))
    models = ",".join(dict.fromkeys(_clean_token(r.get("model") or r.get("harness") or "") for r in passing if r.get("model") or r.get("harness")))
    parts = [f"panel room={room} sha={target}"]
    if track:
        parts.append(f"track={_clean_token(track)}")
    if verifiers:
        parts.append(f"verifiers={verifiers}")
    if lenses:
        parts.append(f"lenses={lenses}")
    if models:
        parts.append(f"models={models}")
    return write_marker(target, " ".join(parts))


def output_passes_gate(output: str, sha: str) -> bool:
    """Fail-closed check for `thebees run --mark-gate-sha <sha>` output.

    Rejects any case-insensitive `REVIEW-GATE: BLOCK` anywhere in `output`, and requires the last
    non-empty line to be an exact `REVIEW-GATE: PASS <sha>` on a single line.
    """
    if not output or not FULL_SHA_RE.fullmatch(sha):
        return False
    if GATE_BLOCK_RE.search(output):
        return False
    non_empty = [line.strip() for line in output.splitlines() if line.strip()]
    if not non_empty:
        return False
    match = GATE_PASS_LINE_RE.fullmatch(non_empty[-1])
    return bool(match and match.group(1) == sha)
