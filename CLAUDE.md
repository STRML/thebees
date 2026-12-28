# thebees

## Codemaps

Before exploring or editing code, read `codemaps/architecture.md` first, then only the subsystem map matching your task. Refresh with `/update-codemaps` after structural changes.

## Commands

```bash
# Editable install with dev deps (fakeredis[lua])
pip install -e ".[dev]"

# Full suite (matches .github/workflows/ci.yml; requires local Redis)
THEBEES_TEST_REQUIRE_REDIS=1 THEBEES_TEST_URL=redis://127.0.0.1:6379/15 \
  PYTHONPATH=src:tests:. python -m unittest discover -s tests -v

# Targeted unit/TUI tests (no Redis required for non-E2E classes)
PYTHONPATH=src:tests:. python -m unittest tests/test_store.py tests/test_panel.py tests/test_board_picker.py -v
```

## Repo Rules

- **Keep skills, prompts, and docs in sync** in the same commit or PR - see `CONTRIBUTING.md` for the exact surface table (`skills/*/SKILL.md`, `src/thebees/prompts/worker.md`, `src/thebees/prompts/lenses/*.md`, `docs/*.md`, `examples/*`).
- **Editable install:** `thebees` on `PATH` points directly at this checkout (`pip install -e`). Never edit Python modules directly on `main` while live rooms are running — cut a git worktree under `.claude/worktrees/` so in-progress edits cannot break active swarms.
- **Package data:** `src/thebees/prompts/*.md` and `src/thebees/prompts/lenses/*.md` are bundled via `pyproject.toml`. Reinstall (or use editable install) after editing them or Python modules.
- **Redis member privacy:** Any internal metadata added to `thebees:member:<room>:<agent>` must be listed in `src/thebees/store.py::PRIVATE_FIELDS` so `thebees roster` and board views stay clean.
- **State paths & env:** Resolve room state files through `store.room_file()` (honoring `THEBEES_STATE_DIR` / `XDG_STATE_HOME`), Redis URL through `store.default_url()` (`THEBEES_REDIS_URL`), and prefix through `store.key_prefix()` (`THEBEES_KEY_PREFIX`).
- **macOS sandbox:** `thebees spawn`, `thebees restart`, `thebees panel spawn`, and `thebees panel reverify` exit `4` inside a Seatbelt sandbox because children inherit it and cannot drop it. Run them outside the sandbox.
- **Mutation test isolation:** `thebees mutate` sets `THEBEES_AGENT=mutate-<nonce>` and `SWARM_AGENT=mutate-<nonce>` in test subprocesses so mutated code cannot spawn workers; tests exercising coordinator-only paths must scrub both `THEBEES_AGENT` and `SWARM_AGENT` in `setUp`.
- **Polling JSONL logs in E2E tests:** Always read concurrently-appended fake-seat JSONL logs through `tests/e2e_isolation.py::read_complete_jsonl` (LF-only binary framing) instead of `splitlines()` so `wait_for(...)` pollers never flake on an unterminated trailing write; keep both `try` and `except ModuleNotFoundError` import branches in sync.
- **TUI safety:** Sanitize untrusted Redis text (`store.terminal_line` / `clean`) in all `board.py` render paths, and keep `PICKER_HINTS` / `ARCHIVE_PICKER_HINTS` slot parity.
- **Codemaps:** Refresh `codemaps/` whenever modules, CLI verbs, or Redis/worker invariants change.
