"""Built-in and custom verifier lenses with anchored safe loading."""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import stat
import sys
from typing import NamedTuple

import yaml


class LensError(ValueError):
    """Raised on any lens validation or loading failure (CLI exits 2)."""


class LensMeta(NamedTuple):
    name: str
    description: str
    needs_tools: bool
    min_role: str
    phase: str
    avoid_vendors: tuple[str, ...] = ()


class Lens(NamedTuple):
    name: str
    label: str
    body: str
    needs_tools: bool
    min_role: str
    phase: str
    source: str


MAX_LENS_BYTES = 64 * 1024
VALID_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VALID_MIN_ROLES = ("verifier-lite", "verifier")
VALID_PHASES = ("plan", "diff", "both")

BUILTIN_LENSES: dict[str, LensMeta] = {
    "executor": LensMeta(
        name="executor",
        description="Runtime control flow: exit codes, quoting, races, error propagation",
        needs_tools=True,
        min_role="verifier-lite",
        phase="diff",
    ),
    "state": LensMeta(
        name="state",
        description="State & lifecycle: clean first run, stale second run, partial writes, round-tripping",
        needs_tools=True,
        min_role="verifier-lite",
        phase="diff",
    ),
    "grounder": LensMeta(
        name="grounder",
        description="Factual claims vs actual repo (CONFIRMED / WRONG / UNVERIFIABLE with file:line)",
        needs_tools=True,
        min_role="verifier-lite",
        phase="plan",
    ),
    "cartographer": LensMeta(
        name="cartographer",
        description="Blast radius & drift: callers, config keys, tests, docs left stale",
        needs_tools=True,
        min_role="verifier-lite",
        phase="diff",
    ),
    "pentester": LensMeta(
        name="pentester",
        description="Attacker view: injection, path traversal, auth/trust boundaries, secrets, TOCTOU",
        needs_tools=True,
        min_role="verifier",
        phase="both",
        avoid_vendors=("openai",),
    ),
    "simplifier": LensMeta(
        name="simplifier",
        description="Accidental complexity, YAGNI, shallow wrappers, concrete lines to delete",
        needs_tools=False,
        min_role="verifier-lite",
        phase="both",
    ),
    "architect": LensMeta(
        name="architect",
        description="Structural integrity, phase ordering, graceful degradation, missing alternatives",
        needs_tools=False,
        min_role="verifier",
        phase="plan",
    ),
    "operator": LensMeta(
        name="operator",
        description="3 AM reliability: observability, retries/backoff, timeouts, rollback, blast radius",
        needs_tools=False,
        min_role="verifier-lite",
        phase="both",
    ),
    "skeptic": LensMeta(
        name="skeptic",
        description="Unstated assumptions, hang/blocking paths, consumer-side parser gaps, fatal flaw",
        needs_tools=False,
        min_role="verifier",
        phase="plan",
    ),
    "contrarian": LensMeta(
        name="contrarian",
        description="Premise challenger & anti-anchoring synthesizer: reject framing lock-in, propose orthogonal alternatives",
        needs_tools=False,
        min_role="verifier",
        phase="plan",
    ),
    "deslop": LensMeta(
        name="deslop",
        description="Minimal reviewable diffs: AI tells, dead code, comment/lessons-learned bloat, defensive wrappers",
        needs_tools=True,
        min_role="verifier-lite",
        phase="diff",
    ),
    "chaos": LensMeta(
        name="chaos",
        description="Adversarial breaker: bypasses, boundary/fuzz inputs, failure/race traps, mutation-testing guards",
        needs_tools=True,
        min_role="verifier",
        phase="diff",
    ),
}


def _user_lenses_dirs(lenses_dir: str | None = None) -> list[str]:
    if lenses_dir is not None:
        return [lenses_dir]
    env_dir = os.environ.get("THEBEES_LENSES_DIR")
    if env_dir:
        return [env_dir]
    cfg_root = os.path.expanduser("~/.config")
    return [os.path.join(cfg_root, "thebees", "lenses"), os.path.join(cfg_root, "swarm", "lenses")]


def _user_lenses_dir(lenses_dir: str | None = None) -> str:
    dirs = _user_lenses_dirs(lenses_dir)
    for d in dirs:
        if os.path.exists(d):
            return d
    return dirs[0]


def _validate_bytes(data: bytes, origin: str) -> str:
    if len(data) > MAX_LENS_BYTES:
        raise LensError(f"Lens {origin} exceeds {MAX_LENS_BYTES} bytes")
    if b"\x00" in data:
        raise LensError(f"Lens {origin} contains NUL bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LensError(f"Lens {origin} is not valid UTF-8: {exc}") from exc


def _read_lens_fd(dir_fd: int, filename: str, origin: str) -> str:
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        raise LensError(f"Cannot open lens {origin}: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise LensError(f"Lens {origin} must be a regular file")
            if info.st_size > MAX_LENS_BYTES:
                raise LensError(f"Lens {origin} exceeds {MAX_LENS_BYTES} bytes")
            data = handle.read(MAX_LENS_BYTES + 1)
    except LensError:
        raise
    except OSError as exc:
        raise LensError(f"Cannot read lens {origin}: {exc}") from exc
    return _validate_bytes(data, origin)


def _parse_frontmatter(text: str, origin: str) -> tuple[bool, str, str, str]:
    needs_tools = True
    min_role = "verifier-lite"
    phase = "both"

    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return needs_tools, min_role, phase, text

    lines = text.splitlines(keepends=True)
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].rstrip("\r\n") == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise LensError(f"Unclosed YAML frontmatter in lens {origin}")

    fm_raw = "".join(lines[1:end_idx])
    try:
        parsed = yaml.safe_load(fm_raw)
    except yaml.YAMLError as exc:
        raise LensError(f"Invalid YAML frontmatter in lens {origin}: {exc}") from exc

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise LensError(f"YAML frontmatter in lens {origin} must be a mapping")

    allowed_keys = {"needs_tools", "min_role", "phase", "description"}
    unknown = set(parsed.keys()) - allowed_keys
    if unknown:
        raise LensError(
            f"Unsupported frontmatter key(s) in lens {origin}: {', '.join(sorted(unknown))}"
        )

    if "needs_tools" in parsed:
        if not isinstance(parsed["needs_tools"], bool):
            raise LensError(f"Lens {origin}: frontmatter 'needs_tools' must be a boolean")
        needs_tools = parsed["needs_tools"]

    if "min_role" in parsed:
        if parsed["min_role"] not in VALID_MIN_ROLES:
            raise LensError(
                f"Lens {origin}: frontmatter 'min_role' must be one of {VALID_MIN_ROLES}"
            )
        min_role = parsed["min_role"]

    if "phase" in parsed:
        if parsed["phase"] not in VALID_PHASES:
            raise LensError(
                f"Lens {origin}: frontmatter 'phase' must be one of {VALID_PHASES}"
            )
        phase = parsed["phase"]

    if "description" in parsed and not isinstance(parsed["description"], str):
        raise LensError(f"Lens {origin}: frontmatter 'description' must be a string")

    body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")
    return needs_tools, min_role, phase, body


def _load_builtin(name: str) -> Lens:
    meta = BUILTIN_LENSES[name]
    try:
        resource = importlib.resources.files("thebees").joinpath("prompts", "lenses", f"{name}.md")
        data = resource.read_bytes()
    except OSError as exc:
        raise LensError(f"Built-in lens {name!r} could not be read: {exc}") from exc
    body = _validate_bytes(data, f"builtin:{name}")
    return Lens(
        name=meta.name,
        label=meta.name,
        body=body,
        needs_tools=meta.needs_tools,
        min_role=meta.min_role,
        phase=meta.phase,
        source="builtin",
    )


def _load_explicit_path(spec: str, cwd: str | None) -> Lens:
    raw_parts = spec.split("/")
    if ".." in raw_parts:
        raise LensError(f"Explicit lens path must not contain '..': {spec!r}")
    if not spec.endswith(".md"):
        raise LensError(f"Explicit lens path must end with '.md': {spec!r}")

    leaf = raw_parts[-1]
    stem = leaf[:-3]
    if not VALID_NAME_RE.fullmatch(stem):
        raise LensError(
            f"Explicit lens filename stem {stem!r} is invalid; "
            "must match ^[A-Za-z0-9][A-Za-z0-9._-]*$"
        )
    if stem in BUILTIN_LENSES:
        raise LensError(
            f"Explicit lens path {spec!r} cannot shadow built-in lens {stem!r}"
        )

    if os.path.isabs(spec):
        parent_raw, _ = os.path.split(spec)
        anchor = os.path.realpath(parent_raw or "/")
        try:
            dir_fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise LensError(f"Cannot open lens directory {parent_raw!r}: {exc}") from exc
        try:
            raw_text = _read_lens_fd(dir_fd, leaf, spec)
        finally:
            os.close(dir_fd)
    else:
        base_dir = os.path.realpath(cwd if cwd is not None else os.getcwd())
        parts = [part for part in raw_parts if part and part != "."]
        if not parts:
            raise LensError(f"Invalid explicit lens path: {spec!r}")
        dir_parts, leaf = parts[:-1], parts[-1]
        try:
            dir_fd = os.open(base_dir, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise LensError(f"Cannot open workspace directory {base_dir!r}: {exc}") from exc
        try:
            for part in dir_parts:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=dir_fd,
                    )
                except OSError as exc:
                    raise LensError(f"Cannot traverse lens path {spec!r}: {exc}") from exc
                os.close(dir_fd)
                dir_fd = next_fd
            raw_text = _read_lens_fd(dir_fd, leaf, spec)
        finally:
            os.close(dir_fd)

    needs_tools, min_role, phase, body = _parse_frontmatter(raw_text, spec)
    return Lens(
        name=stem,
        label=f"path:{stem}",
        body=body,
        needs_tools=needs_tools,
        min_role=min_role,
        phase=phase,
        source=spec,
    )


def _load_user_lens(name: str, lenses_dir: str | None) -> Lens:
    seen_dirs: set[str] = set()
    for raw_dir in _user_lenses_dirs(lenses_dir):
        resolved_dir = os.path.realpath(raw_dir)
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)
        try:
            dir_fd = os.open(resolved_dir, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LensError(f"Cannot open lenses directory {resolved_dir}: {exc}") from exc
        try:
            raw_text = _read_lens_fd(dir_fd, f"{name}.md", f"user:{name}")
        except LensError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                continue
            raise
        finally:
            os.close(dir_fd)

        needs_tools, min_role, phase, body = _parse_frontmatter(raw_text, f"user:{name}")
        if not body.strip():
            raise LensError(f"Lens user:{name} has an empty body")
        return Lens(
            name=name,
            label=f"user:{name}",
            body=body,
            needs_tools=needs_tools,
            min_role=min_role,
            phase=phase,
            source=os.path.join(resolved_dir, f"{name}.md"),
        )
    raise LensError(f"Unknown lens {name!r}")


def resolve_lens(
    spec: str, *, cwd: str | None = None, lenses_dir: str | None = None
) -> Lens:
    """Resolve a built-in lens name, user lens name, or explicit .md path."""
    if not isinstance(spec, str) or not spec or "\x00" in spec:
        raise LensError(f"Invalid lens specification: {spec!r}")

    if "/" in spec:
        return _load_explicit_path(spec, cwd)

    if spec.endswith(".md"):
        stem = spec[:-3]
        hint = stem if VALID_NAME_RE.fullmatch(stem) else "<name>"
        raise LensError(
            f"Bare lens name must not end with '.md': {spec!r}. "
            f"Use '--lens {hint}' or an explicit path containing '/'."
        )

    if not VALID_NAME_RE.fullmatch(spec):
        raise LensError(
            f"Invalid bare lens name {spec!r}; must match ^[A-Za-z0-9][A-Za-z0-9._-]*$"
        )

    if spec in BUILTIN_LENSES:
        return _load_builtin(spec)

    return _load_user_lens(spec, lenses_dir)


def list_lenses(*, lenses_dir: str | None = None) -> list[dict]:
    """List built-in lenses and valid non-shadowing user lenses."""
    rows: list[dict] = []
    for meta in BUILTIN_LENSES.values():
        rows.append(
            {
                "name": meta.name,
                "label": meta.name,
                "source": "builtin",
                "needs_tools": meta.needs_tools,
                "min_role": meta.min_role,
                "phase": meta.phase,
                "description": meta.description,
            }
        )

    seen_names: set[str] = set(BUILTIN_LENSES)
    seen_dirs: set[str] = set()
    prev_fds: list[int] = []
    try:
        for raw_dir in _user_lenses_dirs(lenses_dir):
            user_dir = os.path.realpath(raw_dir)
            if user_dir in seen_dirs:
                continue
            seen_dirs.add(user_dir)
            try:
                dir_fd = os.open(user_dir, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise LensError(f"Cannot open lenses directory {user_dir}: {exc}") from exc
            earlier_fds = tuple(prev_fds)
            prev_fds.append(dir_fd)

            try:
                with os.scandir(dir_fd) as entries:
                    candidates = sorted(entries, key=lambda e: e.name)
            except OSError as exc:
                raise LensError(f"Cannot scan lenses directory {user_dir}: {exc}") from exc

            for entry in candidates:
                if not entry.name.endswith(".md"):
                    continue
                stem = entry.name[:-3]
                if not VALID_NAME_RE.fullmatch(stem) or stem in seen_names:
                    continue
                # On case-insensitive filesystems, skip secondary entries shadowed by an earlier directory.
                shadowed = False
                for earlier_fd in earlier_fds:
                    try:
                        os.lstat(entry.name, dir_fd=earlier_fd)
                        shadowed = True
                        break
                    except FileNotFoundError:
                        continue
                    except OSError:
                        continue
                if shadowed:
                    continue
                seen_names.add(stem)
                try:
                    raw_text = _read_lens_fd(dir_fd, entry.name, f"user:{stem}")
                    needs_tools, min_role, phase, body = _parse_frontmatter(raw_text, f"user:{stem}")
                    if not body.strip():
                        continue
                except LensError:
                    continue
                rows.append(
                    {
                        "name": stem,
                        "label": f"user:{stem}",
                        "source": "user",
                        "needs_tools": needs_tools,
                        "min_role": min_role,
                        "phase": phase,
                        "description": f"User lens ({os.path.join(user_dir, entry.name)})",
                    }
                )
    finally:
        for fd in prev_fds:
            os.close(fd)

    return rows


def cmd_lenses(args) -> int:
    """CLI handler for `thebees lenses` (no Redis required)."""
    lenses_dir = getattr(args, "lenses_dir", None)
    try:
        rows = list_lenses(lenses_dir=lenses_dir)
    except LensError as exc:
        print(f"thebees lenses: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json", False):
        print(json.dumps(rows))
        return 0

    header = f"{'LENS':<16} {'SOURCE':<8} {'TOOLS':<6} {'MIN_ROLE':<14} {'PHASE':<6} DESCRIPTION"
    print(header)
    for row in rows:
        tools = "yes" if row["needs_tools"] else "no"
        print(
            f"{row['label']:<16} {row['source']:<8} {tools:<6} "
            f"{row['min_role']:<14} {row['phase']:<6} {row['description']}"
        )
    return 0
