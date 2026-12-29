"""Deterministic preflight checks (`thebees panel-check`) for diffs and plans."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from pathlib import PurePosixPath

PROSE_EXTENSIONS = frozenset({".md", ".txt", ".rst", ".adoc"})
UI_EXTENSIONS = frozenset({".tsx", ".jsx", ".html", ".css", ".scss", ".vue", ".svelte", ".astro"})
AGENT_MARKDOWN_BASENAMES = frozenset(
    {"claude.md", "agents.md", "context.md", "gemini.md", "contributing.md"}
)
EXECUTABLE_AGENT_DIRS = frozenset({".claude", ".gemini", ".agents", ".codex", ".swarm", ".thebees"})
EXECUTABLE_AGENT_PREFIXES = (
    "docs/adr/",
    "skills/",
    "src/thebees/prompts/",
    "src/swarm/prompts/",
    ".github/workflows/",
)
EXECUTABLE_AGENT_EXACT = frozenset({"examples/global-rules.md", ".mcp.json"})

SECURITY_GREP_RE = re.compile(
    r"auth|credential|password|passwd|secret|token|api[_-]?key|crypt|hmac|"
    r"signature|permission|sudo|chmod|eval|exec\(|subprocess|shell=True|"
    r"sanitiz|escape|injection|sandbox|symlink|O_NOFOLLOW|"
    r"refuse_if_sandboxed|os\.system|os\.popen|os\.exec|pickle|yaml\.load|"
    r"ctypes|r\.eval|verify\s*=\s*False|dangerously-skip-permissions|"
    r"allowedTools|claude_flags",
    re.IGNORECASE,
)

FILESYSTEM_RE = re.compile(
    r"os\.open|os\.replace|os\.unlink|os\.mkdir|os\.makedirs|os\.rename|"
    r"os\.symlink|os\.readlink|os\.lstat|os\.scandir|shutil\.|tempfile\.|"
    r"O_NOFOLLOW|O_DIRECTORY|\.write_text\(|\.write_bytes\(|"
    r"\.read_text\(|\.read_bytes\(|Path\(|fcntl\.flock"
)

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
MODE_755_RE = re.compile(r"^(?:new mode|new file mode) 100755$")
SPECIAL_MODE_RE = re.compile(
    r"^(?:(?:new file|new|old|deleted file) mode (?:120000|160000)"
    r"|index [0-9a-f]+\.\.[0-9a-f]+ (?:120000|160000))$"
)
BINARY_DIFF_RE = re.compile(r"^(?:Binary files .+ differ|GIT binary patch)$")
BACKTICK_RE = re.compile(r"`([^`\n]{2,200})`")
CITATION_RE = re.compile(
    r"(?:/|\.(?:py|md|toml|yaml|yml|json|sh|ts|tsx|js|jsx|rs|go|sql)\b|[a-z0-9]+_[a-z0-9_]+|\(\)$)"
)

MAX_UNTRACKED_BYTES = 1024 * 1024
MAX_SCAN_CHARS = 2000
MAX_SIGNALS = 20
MAX_SIGNALS_PER_FILE_RULE = 3
MAX_PATH_CHARS = 200
SANITIZED_PATH = "<sanitized-path>"
SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")

COMMENT_MARKERS = {
    **dict.fromkeys((".py", ".sh", ".rb", ".yaml", ".yml", ".toml"), "#"),
    **dict.fromkeys((".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".php", ".c", ".cpp", ".java", ".swift"), "//"),
    **dict.fromkeys((".sql", ".lua"), "--"),
}
# What follows the marker on a shebang or doc-comment line, which is never counted as a comment.
DOC_COMMENT_STARTS = {"#": ("!",), "//": ("/", "!"), "--": ("-",)}
COMMENT_EXEMPT_RE = re.compile(
    r"SPDX-License-Identifier|\bcopyright\b|\blicen[sc]e|noqa|type:\s?ignore|pragma|"
    r"eslint-disable|phpcs:ignore|shellcheck disable",
    re.IGNORECASE,
)
TEST_DIRS = frozenset({"tests", "test", "__tests__"})

SLOP_COMMENT_RULES = (
    ("ai_tell_comment", re.compile(
        r"\bstep \d+:|\bnow we\b|lessons learned|fix round \d|per review|"
        r"\b(?:delve|seamless|streamline|comprehensive|leverage|tapestry|pivotal)\b",
        re.IGNORECASE,
    )),
    ("excuse_comment", re.compile(
        r"\b(?:TODO|FIXME|HACK|XXX)\b|(?i:\bfor now\b|\bworkaround\b|\btemporary\b)"
    )),
)
DEBUG_LEFTOVER_RE = re.compile(
    r"\bbreakpoint\(\)|\bpdb\.set_trace\b|\bconsole\.log\(|\bvar_dump\(|\bdd\("
)
BROAD_EXCEPT_RE = re.compile(
    r"^except(?:\s+(?:Exception|BaseException)(?:\s+as\s+\w+)?)?\s*:\s*(pass)?$"
)
EMPTY_CATCH_RE = re.compile(r"\bcatch\s*\([^)]*\)\s*\{\s*\}")
UI_SLOP_RE = re.compile(
    r"\bborder-l-(?:[248]\b|\[[2-9]\d*px\])|"
    r"\bborder-left(?:-width)?\s*:\s*[2-9]\d*px\b|"
    r"(?i:\bwelcome back,\s*[^\n<]{1,40}(?:here(?:'s| is) what|what(?:'s| is) happening))"
)
CHAOS_RULES = (
    ("concurrency_lock", re.compile(
        r"\b(?:threading|multiprocessing|asyncio|flock|rlock|mutex|semaphore|lock)\b|"
        r"subprocess\.(?:Popen|run)|os\.(?:kill|killpg|replace)|shutil\.rmtree",
        re.IGNORECASE,
    )),
    ("database_sql", re.compile(
        r"\bSELECT\b.+\bFROM\b|"
        r"\b(?:INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|ALTER\s+TABLE|CREATE\s+TABLE)\b|"
        r"(?i:\b(?:wpdb|sqlite3|cursor\.execute|redis)\b)"
    )),
    ("parser_codec", re.compile(
        r"\b(?:re\.compile|json\.loads|yaml\.|pickle|struct\.|parse_|decode\(|encode\()|eval\("
    )),
    ("hooks_ipc", re.compile(
        r"\b(?:add_action|add_filter|wp_ajax\w*|socket|requests|urllib)\b|\bSIG[A-Z0-9_]+\b"
    )),
    ("money_state", re.compile(
        r"\b(?:invoice|payment|refund|billing|balance|ledger|state_machine)\b", re.IGNORECASE
    )),
)


def _has_curl_pipe_sh(text: str) -> bool:
    """Linear-time check for `curl ... | ... sh` without regex backtracking."""
    low = text.lower()
    idx = low.find("curl")
    if idx == -1:
        return False
    pipe = low.find("|", idx + 4)
    return pipe != -1 and "sh" in low[pipe + 1:]


def _matches_security_pattern(text: str) -> bool:
    return bool(SECURITY_GREP_RE.search(text)) or _has_curl_pipe_sh(text)


def _is_executable_agent_file(rel_path: str) -> bool:
    norm = PurePosixPath(rel_path).as_posix().lower()
    norm_path = PurePosixPath(norm)
    if norm in EXECUTABLE_AGENT_EXACT:
        return True
    if norm_path.name in AGENT_MARKDOWN_BASENAMES:
        return True
    if EXECUTABLE_AGENT_DIRS.intersection(norm_path.parts[:-1]):
        return True
    return any(norm.startswith(prefix) for prefix in EXECUTABLE_AGENT_PREFIXES)


def _split_lf_lines(text: str) -> list[str]:
    """Split strictly on LF (stripping one trailing CR for CRLF), never on form feed or Unicode breaks."""
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _is_prose_file(rel_path: str) -> bool:
    if _is_executable_agent_file(rel_path):
        return False
    p = PurePosixPath(rel_path)
    if p.name == "LICENSE":
        return True
    return p.suffix.lower() in PROSE_EXTENSIONS


def is_test_path(rel_path: str) -> bool:
    p = PurePosixPath(rel_path)
    name = p.name
    if TEST_DIRS.intersection(p.parts[:-1]):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return p.stem.endswith("_test") or ".spec." in name or ".test." in name


def safe_path(rel_path: str) -> str:
    """`rel_path` when it is short and made of plain path characters, else a fixed placeholder."""
    if len(rel_path) <= MAX_PATH_CHARS and SAFE_PATH_RE.fullmatch(rel_path):
        return rel_path
    return SANITIZED_PATH


def _mask_code(text: str, marker: str | None) -> str:
    """`text` with string-literal bodies dropped and a trailing comment cut, in one pass."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
                out.append(ch)
        elif ch in "\"'`":
            quote = ch
            out.append(ch)
        elif marker and text.startswith(marker, i):
            break
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class _SignalScan:
    """Accumulates diff stats, fail-closed security reasons, and closed-vocabulary slop/chaos signals."""

    def __init__(self) -> None:
        self.paths: set[str] = set()
        self.lines_added = 0
        self.lines_removed = 0
        self.sec_reasons: list[str] = []
        self.touches_fs = False
        self.special_mode = False
        self.code_lines = 0
        self.comment_lines = 0
        self.slop: list[dict] = []
        self.chaos: list[dict] = []
        self._per_file_rule: Counter = Counter()
        self._comment_spots: dict[str, list[int]] = {}
        self._pending_except: int | None = None
        self.start_file("<diff>")

    def start_file(self, path: str) -> None:
        self.path = path
        suffix = PurePosixPath(path).suffix.lower()
        self.marker = COMMENT_MARKERS.get(suffix)
        self.is_test = is_test_path(path)
        self.is_prose = _is_prose_file(path)
        self.is_ui = suffix in UI_EXTENSIONS
        self._pending_except = None

    def _emit(self, bucket: list[dict], kind: str, rule: str, line: int) -> None:
        key = (kind, rule, self.path)
        if len(bucket) >= MAX_SIGNALS or self._per_file_rule[key] >= MAX_SIGNALS_PER_FILE_RULE:
            return
        self._per_file_rule[key] += 1
        bucket.append({"kind": kind, "path": self.path, "line": line, "rule": rule})

    def _scan_chaos(self, kind: str, line: int, text: str) -> None:
        if self.is_prose:
            return
        for rule, pattern in CHAOS_RULES:
            if pattern.search(text):
                self._emit(self.chaos, kind, rule, line)

    def _comment_body(self, text: str) -> str | None:
        """The text after the marker on a comment-only line, else None."""
        stripped = text.lstrip()
        if not self.marker or not stripped.startswith(self.marker):
            return None
        return stripped[len(self.marker):]

    def _scan_comment(self, line: int, body: str) -> None:
        if body.startswith(DOC_COMMENT_STARTS[self.marker]) or COMMENT_EXEMPT_RE.search(body):
            return
        self.comment_lines += 1
        spot = self._comment_spots.setdefault(self.path, [0, line])
        spot[0] += 1
        for rule, pattern in SLOP_COMMENT_RULES:
            if pattern.search(body):
                self._emit(self.slop, "slop", rule, line)

    def _scan_code(self, line: int, code: str, *, added: bool) -> None:
        pending, self._pending_except = self._pending_except, None
        if self.is_test:
            return
        if pending is not None and code == "pass":
            self._emit(self.slop, "slop", "swallowed_error", pending)
        if not added:
            return
        if DEBUG_LEFTOVER_RE.search(code):
            self._emit(self.slop, "slop", "debug_leftover", line)
        broad = BROAD_EXCEPT_RE.match(code)
        if (broad and broad.group(1)) or EMPTY_CATCH_RE.search(code):
            self._emit(self.slop, "slop", "swallowed_error", line)
        elif broad:
            self._pending_except = line

    def _scan_new_side(self, line: int, text: str, *, added: bool) -> None:
        body = self._comment_body(text)
        if body is not None:
            if added:
                self._scan_comment(line, body)
            return
        if added and self.is_ui and not self.is_test and UI_SLOP_RE.search(text):
            self._emit(self.slop, "slop", "ui_slop", line)
        code = _mask_code(text, self.marker).strip()
        if not code:
            return
        if added and self.marker:
            self.code_lines += 1
        self._scan_code(line, code, added=added)

    def security(self, sign: str, content: str) -> None:
        if "\x00" in content:
            self.special_mode = True
            self.sec_reasons.append(f"binary content in {sign}{self.path}")
        if len(content) > MAX_SCAN_CHARS:
            self.sec_reasons.append(f"oversized diff line in {sign}{self.path}")
        sample = content[:MAX_SCAN_CHARS]
        if _matches_security_pattern(sample):
            self.sec_reasons.append(f"security pattern in {sign}{self.path}")
        if FILESYSTEM_RE.search(sample):
            self.touches_fs = True

    def added(self, line: int, content: str) -> None:
        self.lines_added += 1
        text = content[:MAX_SCAN_CHARS]
        self._scan_chaos("chaos", line, text)
        self._scan_new_side(line, text, added=True)

    def removed(self, line: int, content: str) -> None:
        self.lines_removed += 1
        self._scan_chaos("chaos_removed", line, content[:MAX_SCAN_CHARS])

    def context(self, line: int, content: str) -> None:
        self._scan_new_side(line, content[:MAX_SCAN_CHARS], added=False)

    def finish(self) -> None:
        """Add the aggregate comment-ratio signal, pointed at the file with the most added comments."""
        total = self.code_lines + self.comment_lines
        heavy = self.code_lines >= 20 and self.comment_lines / total >= 0.30
        if not (heavy or self.comment_lines >= 20):
            return
        path, (_, line) = max(self._comment_spots.items(), key=lambda item: item[1][0])
        self.slop.insert(0, {"kind": "slop", "path": path, "line": line, "rule": "high_comment_ratio"})
        del self.slop[MAX_SIGNALS:]


_SKIP_CONTEXT_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".tmp",
})


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-quoted patch paths (e.g. '"docs/adr/caf\\303\\251.md"') into UTF-8 str."""
    if not (len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"'):
        return raw
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    n = len(inner)
    esc_map = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt in esc_map:
                out.append(esc_map[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in "01234567" for c in inner[i + 1:i + 4]):
                out.append(int(inner[i + 1:i + 4], 8))
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _strip_ab_prefix(path: str, prefix: str) -> str:
    return path[len(prefix):] if path.startswith(prefix) else path


def _parse_diff_git_line(line: str) -> tuple[str, str] | None:
    if not line.startswith("diff --git "):
        return None
    rest = line[len("diff --git "):]
    if rest.startswith('"'):
        i = 1
        while i < len(rest):
            if rest[i] == "\\" and i + 1 < len(rest):
                i += 2
                continue
            if rest[i] == '"':
                break
            i += 1
        if i >= len(rest):
            return None
        first = _unquote_git_path(rest[:i + 1])
        tail = rest[i + 1:].lstrip(" ")
        second = _unquote_git_path(tail)
        return _strip_ab_prefix(first, "a/"), _strip_ab_prefix(second, "b/")
    if ' "b/' in rest:
        a_part, b_part = rest.split(' "b/', 1)
        return _strip_ab_prefix(a_part, "a/"), _strip_ab_prefix(_unquote_git_path('"b/' + b_part), "b/")
    m_git = DIFF_GIT_RE.match(line)
    if m_git:
        return m_git.group(1), m_git.group(2)
    return None


def _parse_header_path(line: str, marker: str, ab_prefix: str) -> str | None:
    if not line.startswith(marker):
        return None
    raw = line[len(marker):].split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    return _strip_ab_prefix(_unquote_git_path(raw), ab_prefix)


def _discover_repo_context(
    workspace: str,
    dirty_paths: set[str],
    *,
    fail_closed_untrusted: bool = False,
) -> list[dict]:
    """Discover executable/agent repo context files by path only (never reading contents)."""
    found: set[str] = set()
    if os.path.isdir(workspace):
        for root, dirs, files in os.walk(workspace, followlinks=False):
            rel_root = os.path.relpath(root, workspace).replace(os.sep, "/")
            if rel_root == ".":
                rel_root = ""
            dirs[:] = sorted(
                d for d in dirs
                if d not in _SKIP_CONTEXT_DIRS
                and not (PurePosixPath(rel_root).name.lower() == ".claude" and d.lower() == "worktrees")
            )
            for fname in files:
                rel = f"{rel_root}/{fname}" if rel_root else fname
                if _is_executable_agent_file(rel):
                    found.add(rel)

    for path in dirty_paths:
        if _is_executable_agent_file(path):
            found.add(path)

    return [
        {"path": path, "untrusted_in_diff": True if fail_closed_untrusted else (path in dirty_paths)}
        for path in sorted(found)
    ]


# Hooks, the fsmonitor command and submodule recursion can each run code a checkout or its config names.
HARDENED_GIT = (
    "git",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "submodule.recurse=false",
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
)


def hardened_git(
    workspace: str,
    args: list[str],
    *,
    timeout: float = 15,
    stdin: bytes | None = None,
    git_options: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [*HARDENED_GIT, *git_options, "-C", workspace, *args],
        capture_output=True,
        timeout=timeout,
        input=stdin,
        env=env,
    )


def resolve_merge_base(workspace: str, base: str | None) -> tuple[str | None, str | None]:
    if base and base.startswith("-"):
        return None, "invalid base ref (must not start with '-')"
    candidates = [base] if base else ["main", "master"]
    last_err = ""
    for ref in candidates:
        res = hardened_git(workspace, ["merge-base", "--end-of-options", "HEAD", ref])
        if res.returncode == 0:
            sha = res.stdout.decode("utf-8", errors="replace").strip()
            if sha:
                return sha, None
        last_err = res.stderr.decode("utf-8", errors="replace").strip() or f"merge-base failed for {ref}"
    return None, last_err


def _inspect_untracked(workspace: str, rel_paths: list[str], scan: _SignalScan) -> None:
    """Safely inspect untracked files via O_NOFOLLOW; fail closed on symlinks/binary/errors."""
    sec_reasons = scan.sec_reasons
    ws_real = os.path.realpath(workspace)

    def unreadable(reason: str) -> None:
        sec_reasons.append(reason)
        scan.special_mode = True

    for rel in rel_paths:
        parts = [p for p in rel.split("/") if p and p != "."]
        if not parts or ".." in parts:
            unreadable(f"invalid untracked path: {rel}")
            continue

        dir_fd = None
        try:
            dir_fd = os.open(ws_real, os.O_RDONLY | os.O_DIRECTORY)
            for part in parts[:-1]:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=dir_fd,
                )
                os.close(dir_fd)
                dir_fd = next_fd

            fd = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    unreadable(f"untracked non-regular file: {rel}")
                    continue
                if info.st_size > MAX_UNTRACKED_BYTES:
                    unreadable(f"untracked oversized file: {rel}")
                    continue
                data = handle.read(MAX_UNTRACKED_BYTES + 1)
                if len(data) > MAX_UNTRACKED_BYTES or b"\x00" in data:
                    unreadable(f"untracked binary or oversized file: {rel}")
                    continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    unreadable(f"untracked non-UTF-8 file: {rel}")
                    continue
        except OSError as exc:
            unreadable(f"untracked read error ({rel}): {exc}")
            continue
        finally:
            if dir_fd is not None:
                os.close(dir_fd)

        scan.start_file(rel)
        file_lines = _split_lf_lines(text)
        for lineno, line in enumerate(file_lines, start=1):
            scan.added(lineno, line)
            if len(line) > MAX_SCAN_CHARS:
                sec_reasons.append(f"oversized line in untracked {rel}")
        if any(_matches_security_pattern(line[:MAX_SCAN_CHARS]) for line in file_lines):
            sec_reasons.append(f"security pattern in untracked {rel}")
        if any(FILESYSTEM_RE.search(line[:MAX_SCAN_CHARS]) for line in file_lines):
            scan.touches_fs = True


def _scan_unified_diff(diff_text: str, scan: _SignalScan) -> None:
    """Parse hunk-scoped stats, line-numbered signals and fail-closed security signals from a unified diff."""
    old_rem = new_rem = 0
    old_lineno = new_lineno = 0

    for line in _split_lf_lines(diff_text):
        if old_rem > 0 or new_rem > 0:
            if line.startswith("\\"):
                continue
            content = line[1:]
            if line.startswith("+"):
                scan.security("+", content)
                scan.added(new_lineno, content)
                new_rem = max(0, new_rem - 1)
                new_lineno += 1
                continue
            if line.startswith("-"):
                scan.security("-", content)
                scan.removed(old_lineno, content)
                old_rem = max(0, old_rem - 1)
                old_lineno += 1
                continue
            scan.context(new_lineno, content)
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
            old_lineno += 1
            new_lineno += 1
            continue

        parsed_git = _parse_diff_git_line(line)
        if parsed_git:
            scan.paths.update(parsed_git)
            scan.start_file(parsed_git[1])
            continue

        if MODE_755_RE.match(line):
            scan.sec_reasons.append(f"executable mode change in {scan.path}")
            continue

        if SPECIAL_MODE_RE.match(line):
            scan.special_mode = True
            scan.sec_reasons.append(f"symlink or gitlink in diff: {scan.path}")
            continue

        if BINARY_DIFF_RE.match(line):
            scan.special_mode = True
            scan.sec_reasons.append(f"binary diff in {scan.path}")
            continue

        plus_path = _parse_header_path(line, "+++ ", "b/")
        if plus_path is not None:
            scan.paths.add(plus_path)
            if plus_path != scan.path:
                scan.start_file(plus_path)
            continue

        minus_path = _parse_header_path(line, "--- ", "a/")
        if minus_path is not None:
            scan.paths.add(minus_path)
            continue

        m_hunk = HUNK_HEADER_RE.match(line)
        if m_hunk:
            old_lineno, new_lineno = int(m_hunk.group(1)), int(m_hunk.group(3))
            old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
            new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1


def _select_diff_lenses(
    *,
    docs_only: bool,
    security_grep: bool,
    files_changed: int,
    lines_added: int,
    touches_filesystem: bool,
    lines_removed: int = 0,
    non_test_files_changed: int = 0,
    slop_signals: list[dict] | tuple = (),
    chaos_signals: list[dict] | tuple = (),
    min_code_lenses: int = 2,
) -> tuple[list[str], list[str]]:
    """(required, suggested) lenses: the one authority shared by panel-check, panel check and panel spawn."""
    if docs_only:
        wanted = {"grounder": True, "deslop": bool(slop_signals) or lines_added >= 60, "pentester": security_grep}
        required = [lens for lens, needed in wanted.items() if needed]
        return required, [] if wanted["deslop"] else ["deslop"]

    wanted = {
        "executor": True,
        "deslop": lines_added >= 40 or non_test_files_changed >= 2 or bool(slop_signals),
        "chaos": (
            lines_added + lines_removed >= 60 or non_test_files_changed >= 3
            or touches_filesystem or security_grep or bool(chaos_signals)
        ),
        "pentester": security_grep,
    }
    for lens in ("deslop", "chaos")[: 2 if min_code_lenses >= 3 else 1]:
        if sum(wanted.values()) < min_code_lenses:
            wanted[lens] = True
    required = [lens for lens, needed in wanted.items() if needed]
    suggested = [lens for lens in ("deslop", "chaos") if not wanted[lens]]
    if files_changed >= 3 or touches_filesystem:
        suggested.append("state")
    if files_changed >= 5:
        suggested.append("cartographer")
    if lines_added >= 150:
        suggested.append("simplifier")
    return required, suggested


def _git_text(workspace: str, args: list[str], failure: str, scan: _SignalScan) -> str | None:
    """Stdout of a git call, or None after recording why it failed."""
    res = hardened_git(workspace, args)
    if res.returncode == 0:
        return res.stdout.decode("utf-8", errors="replace")
    scan.sec_reasons.append(res.stderr.decode("utf-8", errors="replace").strip() or failure)
    return None


def _scan_workspace(ws: str, merge_base: str, scan: _SignalScan) -> tuple[list[str], list[str], bool]:
    """Scan committed tree-to-tree, working-tree, and untracked changes; returns (paths, untracked, ok)."""
    name_args = ["diff", "--no-ext-diff", "--no-color", "--no-renames", "--ignore-submodules=none", "--name-only", "-z"]
    diff_args = [
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
        "--text", "--submodule=short", "--ignore-submodules=none",
    ]
    names_committed = _git_text(ws, [*name_args, merge_base, "HEAD"], "git diff --name-only failed", scan)
    names_wt = _git_text(ws, [*name_args, "HEAD"], "git diff --name-only HEAD failed", scan)
    diff_committed = _git_text(ws, [*diff_args, merge_base, "HEAD"], "git diff failed", scan)
    diff_wt = _git_text(ws, [*diff_args, "HEAD"], "git diff HEAD failed", scan)
    others = _git_text(ws, ["ls-files", "-z", "--others", "--exclude-standard"], "git ls-files failed", scan)
    _scan_unified_diff(diff_committed or "", scan)
    _scan_unified_diff(diff_wt or "", scan)
    diff_paths = [p for raw in (names_committed, names_wt) for p in (raw or "").split("\x00") if p]
    untracked_paths = [p for p in (others or "").split("\x00") if p]
    _inspect_untracked(ws, untracked_paths, scan)
    complete = None not in (names_committed, names_wt, diff_committed, diff_wt, others)
    return sorted(set(diff_paths) | set(untracked_paths)), untracked_paths, complete


def check_diff(
    *,
    base: str | None = None,
    workspace: str = ".",
    diff_file: str | None = None,
    min_code_lenses: int = 2,
) -> dict:
    """Analyze a git diff (or diff file) + untracked files deterministically."""
    ws = os.path.abspath(workspace)
    scan = _SignalScan()
    merge_base: str | None = None
    untracked_paths: list[str] = []
    cleanliness_unknown = False

    if diff_file is not None:
        try:
            with open(diff_file, "r", encoding="utf-8", errors="replace") as handle:
                diff_text = handle.read()
        except OSError as exc:
            cleanliness_unknown = True
            scan.sec_reasons.append(f"cannot read diff file: {exc}")
            diff_text = ""
        _scan_unified_diff(diff_text, scan)
        changed_paths = sorted(scan.paths)
    else:
        merge_base, mb_err = resolve_merge_base(ws, base)
        if mb_err or not merge_base:
            cleanliness_unknown = True
            scan.sec_reasons.append(mb_err or "failed to resolve merge-base")
            changed_paths = []
        else:
            changed_paths, untracked_paths, complete = _scan_workspace(ws, merge_base, scan)
            cleanliness_unknown = not complete
    scan.finish()

    for path in changed_paths:
        if _is_executable_agent_file(path):
            scan.sec_reasons.append(f"executable agent/workflow file: {path}")
        if _matches_security_pattern(path):
            scan.sec_reasons.append(f"security pattern in path: {path}")

    sec_hit = bool(scan.sec_reasons)
    docs_only = (
        bool(changed_paths) and not scan.special_mode and all(_is_prose_file(p) for p in changed_paths)
    )
    files_changed = len(changed_paths)
    non_test_files_changed = sum(1 for p in changed_paths if not is_test_path(p))
    required_lenses, suggested_lenses = _select_diff_lenses(
        docs_only=docs_only,
        security_grep=sec_hit,
        files_changed=files_changed,
        lines_added=scan.lines_added,
        touches_filesystem=scan.touches_fs,
        lines_removed=scan.lines_removed,
        non_test_files_changed=non_test_files_changed,
        slop_signals=scan.slop,
        chaos_signals=scan.chaos,
        min_code_lenses=min_code_lenses,
    )

    repo_context = _discover_repo_context(
        ws, set(changed_paths), fail_closed_untrusted=cleanliness_unknown
    )

    return {
        "mode": "diff",
        "merge_base": merge_base,
        "files_changed": files_changed,
        "non_test_files_changed": non_test_files_changed,
        "lines_added": scan.lines_added,
        "lines_removed": scan.lines_removed,
        "added_code_lines": scan.code_lines,
        "added_comment_lines": scan.comment_lines,
        "changed_paths": changed_paths,
        "untracked_paths": untracked_paths,
        "docs_only": docs_only,
        "touches_filesystem": scan.touches_fs,
        "security_grep": sec_hit,
        "security_reasons": list(dict.fromkeys(scan.sec_reasons)),
        "slop_signals": scan.slop,
        "chaos_signals": scan.chaos,
        "min_code_lenses": min_code_lenses,
        "required_lenses": required_lenses,
        "suggested_lenses": suggested_lenses,
        "repo_context": repo_context,
    }


def check_plan(plan_path: str, *, workspace: str = ".") -> dict:
    """Analyze a plan markdown file deterministically."""
    ws = os.path.abspath(workspace)
    with open(plan_path, "rb") as handle:
        raw = handle.read()

    target = f"plan-{hashlib.sha256(raw).hexdigest()[:12]}"
    text = raw.decode("utf-8", errors="replace")

    sec_reasons: list[str] = []
    sec_hit = False
    for idx, line in enumerate(_split_lf_lines(text), start=1):
        if len(line) > MAX_SCAN_CHARS:
            sec_hit = True
            sec_reasons.append(f"oversized line at plan line {idx}")
        if _matches_security_pattern(line[:MAX_SCAN_CHARS]):
            sec_hit = True
            sec_reasons.append(f"security pattern at plan line {idx}")

    citations = [
        match.group(1)
        for match in BACKTICK_RE.finditer(text)
        if CITATION_RE.search(match.group(1))
    ]
    has_citations = bool(citations)

    required_lenses: list[str] = []
    if has_citations:
        required_lenses.append("grounder")
    required_lenses.extend(["architect", "skeptic"])
    if sec_hit:
        required_lenses.append("pentester")

    dirty_paths: set[str] = set()
    workspace_clean_known = False
    try:
        res = hardened_git(ws, ["status", "--porcelain=v1", "-uall", "-z"])
    except (OSError, subprocess.TimeoutExpired):
        res = None
    if res is not None and res.returncode == 0:
        workspace_clean_known = True
        entries = res.stdout.decode("utf-8", errors="replace").split("\x00")
        i = 0
        while i < len(entries):
            entry = entries[i]
            if len(entry) >= 4:
                status = entry[:2]
                path = entry[3:]
                dirty_paths.add(path)
                if "R" in status or "C" in status:
                    i += 1
                    if i < len(entries) and entries[i]:
                        dirty_paths.add(entries[i])
            i += 1

    repo_context = _discover_repo_context(
        ws, dirty_paths, fail_closed_untrusted=not workspace_clean_known
    )

    return {
        "mode": "plan",
        "target": target,
        "plan_path": plan_path,
        "has_citations": has_citations,
        "citations": sorted(set(citations)),
        "security_grep": sec_hit,
        "security_reasons": list(dict.fromkeys(sec_reasons)),
        "required_lenses": required_lenses,
        "suggested_lenses": ["contrarian"],
        "workspace_clean_known": workspace_clean_known,
        "repo_context": repo_context,
    }


def _signal_summary(label: str, signals: list[dict]) -> str:
    counts = Counter(sig["rule"] for sig in signals)
    spots = ", ".join(f"{safe_path(sig['path'])}:{sig['line']}" for sig in signals[:5])
    more = f" (+{len(signals) - 5} more)" if len(signals) > 5 else ""
    return f"{label}: {len(signals)} ({', '.join(f'{rule}={n}' for rule, n in counts.items())}) at {spots}{more}"


def _panel_check_usage_error(plan, diff_file, base, min_lenses) -> str | None:
    if base and base.startswith("-"):
        return "--base must be a git ref, not an option"
    if min_lenses < 1:
        return "--min-lenses must be at least 1"
    if plan and (diff_file or base):
        return "--plan cannot be combined with --base or --diff-file"
    return None


def _panel_check_heading(result: dict) -> list[str]:
    if result["mode"] == "plan":
        return [f"target: {result['target']}", f"citations: {len(result['citations'])}"]
    size = f"(+{result['lines_added']}/-{result['lines_removed']})"
    return [
        f"merge_base: {result['merge_base'] or '-'}",
        f"files_changed: {result['files_changed']} {size} docs_only={result['docs_only']}",
    ]


def _panel_check_lines(result: dict) -> list[str]:
    lines = _panel_check_heading(result)
    lines.append(f"security_grep: {result['security_grep']}")
    lines.append(f"required_lenses: {', '.join(result['required_lenses'])}")
    if result["suggested_lenses"]:
        lines.append(f"suggested_lenses: {', '.join(result['suggested_lenses'])}")
    if result["security_reasons"]:
        lines.append(f"security_reasons: {'; '.join(result['security_reasons'])}")
    lines += [_signal_summary(label, result[label]) for label in ("slop_signals", "chaos_signals") if result.get(label)]
    if result["repo_context"]:
        ctx_items = [f"{c['path']}{'*' if c['untrusted_in_diff'] else ''}" for c in result["repo_context"]]
        lines.append(f"repo_context: {', '.join(ctx_items)}")
    return lines


def cmd_panel_check(args) -> int:
    """CLI handler for `thebees panel-check` (no Redis required)."""
    plan = getattr(args, "plan", None)
    diff_file = getattr(args, "diff_file", None)
    base = getattr(args, "base", None)
    workspace = getattr(args, "workspace", ".") or "."
    min_lenses = getattr(args, "min_lenses", None)
    min_lenses = 2 if min_lenses is None else min_lenses

    problem = _panel_check_usage_error(plan, diff_file, base, min_lenses)
    if problem:
        print(f"thebees panel-check: {problem}", file=sys.stderr)
        return 2

    if plan:
        try:
            result = check_plan(plan, workspace=workspace)
        except OSError as exc:
            print(f"thebees panel-check: cannot read plan {plan!r}: {exc}", file=sys.stderr)
            return 2
    else:
        result = check_diff(base=base, workspace=workspace, diff_file=diff_file, min_code_lenses=min_lenses)

    print(json.dumps(result) if getattr(args, "json", False) else "\n".join(_panel_check_lines(result)))
    return 0
