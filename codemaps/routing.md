# Routing, Spawning, Lenses & Preflight

> Generated: 2026-12-08 | Base commit: 69d5906 | Token-lean codemap

Sources: `src/thebees/spawn.py`, `src/thebees/config.py`, `src/thebees/headroom.py`, `src/thebees/usage_live.py`, `src/thebees/local.py`, `src/thebees/lenses.py`, `src/thebees/panel.py`, `src/thebees/panel_cmd.py`, `src/thebees/mutate.py`, `src/thebees/rates.py`, `src/thebees/ratings.py`.

## Spawn & Restart Flow (`src/thebees/spawn.py`)

| Entry / Helper | Behavior |
|---|---|
| `spawn.py::run_spawn` | Refuses sandbox (exit 4) & duplicate pid (exit 3) -> `_resolve_spawn_options` -> `pick_and_join` -> `post_brief` -> `start_worker` (detached `python -m thebees ... worker`) |
| `spawn.py::_resolve_spawn_options` | Resolves `--lens`, `--ultra` (and room `ultra_mode`), defaults/promotes `--role` (`verifier-lite` -> `verifier` for `min_role == "verifier"`, plus `ULTRA_ROLE_PROMOTION`: `simple`->`worker`, `worker`->`deep`, `verifier-lite`->`verifier` when ultra), rejects writing roles with `--lens`, inherits `role`/`lens`/`lens_needs_tools`/`no_snapshot`/`ultra` on manual respawn |
| `spawn.py::pick_and_join` | Prefetches quota scores OUTSIDE locks -> acquires `k_spawn_lock(room)` + ordered `k_pool_lock(pool)` (`spawn_locks`) -> `pick_seat` -> `_write_lens_file` -> `join_or_rejoin` |
| `spawn.py::join_or_rejoin` | Joins or updates member hash (preserving cursor on rejoin); persists `effort`, `spawn_base`, `spawn_coordinator`, `auto_seat`, `lens`, `lens_needs_tools`, `no_snapshot` |
| `spawn.py::failover_pick_and_join` | Re-runs seat picking under locks with `preserve_stop=True` and stamps `failover_at` cooldown |
| `spawn.py::run_restart` | Refuses sandbox -> verifies member, pid file, `_verify_worker_pid` (with rolled-room support), `waiting` state (unless `--force`), seat & local-only validity -> SIGTERM + `_wait_for_exit` (15s default) -> `join_or_rejoin` (preserves `auto_seat` & `verified`) -> `launch_worker` with `THEBEES_HANDOFF_READY` -> `_wait_for_restart_confirm` |

## Seat Selection & Vendor Diversity (`src/thebees/config.py`)

- `config.py::load`: reads `$THEBEES_CONFIG` or `~/.config/thebees/config.yaml` (seats, models, roles, bands, penalties, local hours, headroom).
- `config.py::choose` / `choose_local`: filters seats by role band, `needs_tools` (`has_tools`), and blocks; honors ordered `lenses.<lens>.prefer` / `roles.<role>.prefer` seat/model priority lists (admitting preferred local seats even outside `local.roles`); ranks by `seat_rank` (headroom score, spread penalty, `vendor_dock` for cross-vendor diversity across `track_vendors`, `panel_vendors`, and `vendor_load`).
- `config.py::RESERVED`: the rank `seat_rank`/`model_rank` give a `"reserved"` seat or `seat:limit`. `candidates` skips it before it looks at block marks, so it never becomes `OVERDUE_THROTTLED` and `choose` cannot restore it as the sole candidate.
- `config.py::is_readonly_role` / `is_writer_member`: distinguishes verifiers (`writes: false`) from builders; `resolve_model` expands codex `*` wildcards.

## Headroom & Local Inference

| Module | Symbols | Purpose |
|---|---|---|
| `src/thebees/headroom.py` | `scores`, `readings`, `judge`, `read_claude`, `read_codex`, `read_agy`, `parse_agy_quota`, `refresh_clouds`, `run_tee`, `detect` | Computes projected unused % at reset per seat pool (`judge` order: no data, reserve, limit, floor, score); caches Claude status-line JSON (`tee`), Codex rollout logs, and `agy usage --json` (with `-p /usage` / `-p /quota` fallbacks, cleaning fallback conversations) |
| `src/thebees/headroom.py` | `envelope`, `account_rows`, `meter_key`, `reserve_of`, `WINDOW_KEYS`, `SCHEMA` | The `schema: 1` JSON of `thebees headroom --json` (`best`, `vendors`, `accounts`, `seats`), drawn by `apps/headroom-mac`. `meter_key` groups seats by account (agy ids are `agy:default:`/`agy:cmd-<hash>:`/`agy:pool-<pool>:` + meter pool, never the command's words), `reserve_of` gives each the account's largest `reserve_pct`, and `propagate_reserved` holds every seat on an account once one is reserved (in `readings` and `scores`). `interactive_command` shows only the login, never launcher flags or variables Golden file: `tests/fixtures/headroom-readings.json` |
| `src/thebees/usage_live.py` | Live usage probes (`ask_agy_acp_usage`, `parse_agy_acp_usage_text`, `archive_agy_conversation`, `clean_agy_conversation`) | Invokes Claude `/usage`, Codex app-server, and `agy acp --stdio` `/usage` (live session context fill + cumulative tokens with no model call; deletes newly created ephemeral `agy` probe sessions via `agy conversations clean --yes`, and archives `agy` worker sessions via `ConversationService/UpdateConversation` with clean fallback; opt-out via `THEBEES_KEEP_AGY_CONVERSATIONS=1`). Meters lead their own sessions and register in `LIVE_PROCS`; `headroom.py::meters_stop_on_signal` kills them when the main thread gets SIGTERM/SIGINT/SIGHUP |
| `src/thebees/local.py` | `status`, `pool_usage`, `get_mode`, `only_violation`, `pick_only`, `cmd_local` | Probes local OpenAI-compatible servers (with per-seat `probe_timeout`, default 2s), tracks shared pool slots across rooms, enforces room modes (`prefer`/`only`/`off`) |
| `src/thebees/rates.py`, `ratings.py`, `ratings_fetch.py` | `rates`, ratings loader/fetcher | Token pricing & Artificial Analysis quality index for band ranking |

## Verifier Lenses & Deterministic Preflight

| Module | Symbols | Purpose |
|---|---|---|
| `src/thebees/lenses.py` | `resolve_lens`, `list_lenses`, `cmd_lenses`, `Lens`, `LensError` | Loads 11 bundled (`prompts/lenses/*.md`, including `deslop` & `chaos`), user (`$THEBEES_LENSES_DIR` / `~/.config/thebees/lenses`), or explicit-path lenses; parses frontmatter (`needs_tools`, `min_role`, `label`) via symlink-safe fd reads |
| `src/thebees/panel.py` | `check_diff`, `check_plan`, `cmd_panel_check`, `_select_diff_lenses`, `hardened_git` | Deterministic diff/plan preflight: merge-base diff + untracked files, tracked `120000`/`160000` symlink/gitlink fail-closed check, closed-vocab `slop_signals`/`chaos_signals`, signal+size gated lens selection (`min_code_lenses=2`) |
| `src/thebees/panel_cmd.py` | `cmd_panel`, `add_arguments`, `cleanup_room_panel_worktrees` | One-command gauntlet (`check`/`spawn`/`reverify`/`clean`): immutable per-SHA detached worktrees with two-hop symlink escape checks, roll-safe `panel_state:<track>`, unified pre-checked retargeting with auto-pruning of unused superseded worktrees, multi-repo `--all-repos` / `thebees done` cleanup, injection-safe briefs |
| `src/thebees/mutate.py` | `run_mutations`, `cmd_mutate`, `extract_candidates`, `OPERATOR_RE`, `ALLOWED_OPERATORS` | Zero-LLM diff-scoped mutator: `.py` `tokenize`+`ast.parse` & masked non-Python extraction, `O_NOFOLLOW` `ls-files` staging with clean-tree TOCTOU binding, pristine per-run scratch copies, per-file canary provenance, `killpg` timeout containment |
