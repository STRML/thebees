# Routing, Spawning, Lenses & Preflight

> Generated: 2026-12-28 | Base commit: d3f940e | Token-lean codemap

Sources: `src/thebees/spawn.py`, `src/thebees/config.py`, `src/thebees/headroom.py`, `src/thebees/usage_live.py`, `src/thebees/local.py`, `src/thebees/lenses.py`, `src/thebees/panel.py`, `src/thebees/panel_cmd.py`, `src/thebees/mutate.py`, `src/thebees/rates.py`, `src/thebees/ratings.py`.

## Spawn & Restart Flow (`src/thebees/spawn.py`)

| Entry / Helper | Behavior |
|---|---|
| `spawn.py::run_spawn` | Refuses sandbox (exit 4) & duplicate pid (exit 3) -> `_resolve_spawn_options` -> `pick_and_join` -> `post_brief` -> `start_worker` (detached `python -m thebees ... worker`) |
| `spawn.py::_resolve_spawn_options` | Resolves `--lens`, `--blind`, `--ultra` (and room `ultra_mode`), defaults/promotes `--role` (`verifier-lite` -> `verifier` for `min_role == "verifier"`, plus `ULTRA_ROLE_PROMOTION`: `simple`->`worker`, `worker`->`deep`, `verifier-lite`->`verifier` when ultra), rejects writing roles with `--lens`, inherits `role`/`lens`/`lens_needs_tools`/`no_snapshot`/`blind`/`ultra` on manual respawn |
| `spawn.py::pick_and_join` | Prefetches quota scores OUTSIDE locks -> acquires `k_spawn_lock(room)` + ordered `k_pool_lock(pool)` (`spawn_locks`) -> `pick_seat` -> `_write_lens_file` -> `join_or_rejoin` |
| `spawn.py::join_or_rejoin` | Joins or updates member hash (preserving cursor on rejoin); persists `effort`, `spawn_base`, `spawn_coordinator`, `auto_seat`, `lens`, `lens_needs_tools`, `no_snapshot`, `blind` |
| `spawn.py::failover_pick_and_join` | Re-runs seat picking under locks with `preserve_stop=True` and stamps `failover_at` cooldown |
| `spawn.py::run_restart` | Refuses sandbox -> verifies member, pid file, `_verify_worker_pid` (with rolled-room support), `waiting` state (unless `--force`), seat & local-only validity -> SIGTERM + `_wait_for_exit` (15s default) -> `join_or_rejoin` (preserves `auto_seat` & `verified`) -> `launch_worker` with `THEBEES_HANDOFF_READY` -> `_wait_for_restart_confirm` |

## Seat Selection & Vendor Diversity (`src/thebees/config.py`)

- `config.py::load`: reads `$THEBEES_CONFIG` or `~/.config/thebees/config.yaml` (seats, models, roles, bands, penalties, local hours, headroom).
- `config.py::choose` / `choose_local`: filters seats by role band, `needs_tools` (`has_tools`), and blocks; honors ordered `lenses.<lens>.prefer` / `roles.<role>.prefer` seat/model priority lists (admitting preferred local seats even outside `local.roles`); ranks by `seat_rank` (headroom score, spread penalty, `vendor_dock` for cross-vendor diversity across `track_vendors`, `panel_vendors`, and `vendor_load`).
- `config.py::RESERVED`: the rank `seat_rank`/`model_rank` give a `"reserved"` seat or `seat:limit`. `candidates` skips it before it looks at block marks, so it never becomes `OVERDUE_THROTTLED` and `choose` cannot restore it as the sole candidate.
- `config.py::is_readonly_role` / `is_writer_member`: distinguishes verifiers (`writes: false`) from builders; `resolve_model` expands codex `*` wildcards; `band_model` keeps named non-default `agy` pool seats off the Gemini default.

## Headroom & Local Inference

| Module | Symbols | Purpose |
|---|---|---|
| `src/thebees/headroom.py` | `scores`, `readings`, `judge`, `read_claude`, `read_codex`, `read_agy`, `parse_agy_quota`, `_agy_quota_reading`, `refresh_clouds`, `run_tee`, `detect` | Computes projected unused % at reset per seat pool (`judge` order: no data, reserve, limit, floor, score); caches Claude status-line JSON (`tee`), Codex rollout logs, and `agy usage --json` (skipping disabled/null quota buckets, aborting on auth errors, falling back to `-p /usage` / `-p /quota` only when unsupported, cleaning fallback conversations) |
| `src/thebees/headroom.py` | `envelope`, `account_rows`, `meter_key`, `reserve_of`, `limit_reserves_of`, `WINDOW_KEYS`, `SCHEMA` | The `schema: 1` JSON of `thebees headroom --json` (`best`, `vendors`, `accounts`, `seats`), drawn by `apps/headroom-mac`. `meter_key` groups seats by account (agy ids are `agy:default:`/`agy:cmd-<hash>:`/`agy:pool-<pool>:` + meter pool, never the command's words), `reserve_of` / `limit_reserves_of` apply the account's largest `reserve_pct` / per-limit `limit_reserve_pct`, and `propagate_reserved` holds every seat on an account once one is reserved (in `readings` and `scores`). `interactive_command` shows only the login, never launcher flags or variables. Golden file: `tests/fixtures/headroom-readings.json` |
| `src/thebees/usage_live.py` | `run_bounded`, `run_bounded_stdout`, `run_bounded_streams`, `_run_bounded_pipes`, `agy_probe_env`, `ask_agy_acp_usage`, `parse_agy_acp_usage_text`, `archive_agy_conversation`, `clean_agy_conversation` | Invokes Claude `/usage`, Codex app-server, and `agy acp --stdio` `/usage` via unbuffered `selectors` bounded-pipe runners (with abort predicates, post-exit read deadlines, and temp-dir env isolation); deletes newly created ephemeral `agy` probe sessions via `agy conversations clean --yes`, and archives `agy` worker sessions via `ConversationService/UpdateConversation` with clean fallback (opt-out: `THEBEES_KEEP_AGY_CONVERSATIONS=1`). Meters lead their own sessions and register in `LIVE_PROCS`; `headroom.py::meters_stop_on_signal` kills them when the main thread gets SIGTERM/SIGINT/SIGHUP |
| `src/thebees/local.py` | `status`, `pool_usage`, `get_mode`, `only_violation`, `pick_only`, `probe_stats_all`, `parse_router_stats`, `run_stats_key_command`, `ROUTER_STATS_PATHS`, `cmd_local` | Probes local OpenAI-compatible servers & authenticated `mlx-router` stats (`/stats.json`, `/router.json`, `stats_key_command`) with 5m load-ratio scaling for headroom scoring, tracks shared pool slots across rooms, enforces room modes (`prefer`/`only`/`off`) |
| `src/thebees/rates.py`, `ratings.py`, `ratings_fetch.py` | `rates`, ratings loader/fetcher | Token pricing & Artificial Analysis quality index for band ranking |

## Verifier Lenses & Deterministic Preflight

| Module | Symbols | Purpose |
|---|---|---|
| `src/thebees/lenses.py` | `resolve_lens`, `list_lenses`, `cmd_lenses`, `Lens`, `LensError` | Loads 12 bundled (`prompts/lenses/*.md`, including `contrarian`, `deslop` & `chaos`), user (`$THEBEES_LENSES_DIR` / `~/.config/thebees/lenses`), or explicit-path lenses; parses frontmatter (`needs_tools`, `min_role`, `label`) via symlink-safe fd reads |
| `src/thebees/panel.py` | `check_diff`, `check_plan`, `cmd_panel_check`, `_select_diff_lenses`, `hardened_git`, `UI_SLOP_RE` | Deterministic diff/plan preflight: merge-base diff + untracked files, tracked `120000`/`160000` symlink/gitlink fail-closed check, closed-vocab `slop_signals`/`chaos_signals`/`ui_slop`, signal+size gated lens selection (`min_code_lenses=2`; plan mode suggests `contrarian`) |
| `src/thebees/panel_cmd.py` | `cmd_panel`, `add_arguments`, `cleanup_room_panel_worktrees`, `_stop_panel_verifiers`, `ROUND_ROOM_RE`, `RETHINK_CHECKPOINT_ROUNDS`, `_quarantine_backup_dir`, `_purge_expired_quarantine` | One-command gauntlet (`check`/`spawn`/`reverify`/`clean`): blocks fresh `-rN` rooms, enforces round 4/8 `/rethink` checkpoints (`--after-rethink`), immutable per-SHA detached worktrees with two-hop symlink escape checks, delayed `.pruning-quarantine` removal (purged on TTL by `gc.py`), roll-safe `panel_state:<track>`, unified delta retargeting, multi-repo `--all-repos` / `thebees done` cleanup, `--force` live-verifier stop, injection-safe briefs |
| `src/thebees/mutate.py` | `run_mutations`, `cmd_mutate`, `extract_candidates`, `OPERATOR_RE`, `ALLOWED_OPERATORS` | Zero-LLM diff-scoped mutator: `.py` `tokenize`+`ast.parse` & masked non-Python extraction, `O_NOFOLLOW` `ls-files` staging with clean-tree TOCTOU binding, pristine per-run scratch copies, per-file canary provenance, `killpg` timeout containment |
