# CLI: thebees command

> Generated: 2026-12-28 | Base commit: d3f940e | Token-lean codemap

Entry: `thebees = thebees.cli:main` (`pyproject.toml`), `python -m thebees` (`src/thebees/__main__.py`).

## Entry & Dispatch (`src/thebees/cli.py`)

| Stage | Symbol | Behavior |
|---|---|---|
| Tail split | `cli.py::split_tail_command` | Splits `-- CMD ARGS...` at the first `--` for `headroom tee` and `mutate` (`split_tee_command` alias) |
| Parser | `cli.py::build_parser` | Shared global flags (`--url`, `--room`, `--json`) via `parents=[shared]`, `allow_abbrev=False` |
| Default verb | `cli.py::main` | No subcommand -> `board` on TTY, else `rooms` |
| Worker guard | `cli.py::_worker_scope_error` | When `THEBEES_AGENT` is set, enforces `--room`/`THEBEES_ROOM` and identity match on `codex_rule.py::VERBS` |
| Room follow | `cli.py::_follow_move` | Follows `store.py::moved_to` redirects except for `ROOM_SCOPED_ADMIN` (`archive`, `clear`, `prune`) |
| Redis dispatch | `cli.py::DISPATCH` | Connects Redis (exit `3` on failure) and calls `cmd_<verb>(r, args)` |

## Command Groups

| Group | Verbs | Handler / Module |
|---|---|---|
| Messaging | `send`, `done`, `stop`, `poll`, `wait`, `tail`, `history`, `watch`, `thread`, `search`, `notes`, `inbox`, `prune` | `cli.py::cmd_*` |
| Membership | `join`, `agents`, `roster`, `state`, `title`, `goal`, `ultra`, `verify`, `verdicts`, `usage` | `cli.py::cmd_*` + `session_model.py::sync_caller_session` |
| Rooms & logs | `rooms`, `room` (`roll`), `archive`, `unarchive`, `clear`, `logs`/`log`, `stats` | `cli.py::cmd_*` + `wakeups.py::count_room` |
| Spawning & lifecycle | `spawn`, `restart`, `worker` | `spawn.py::run_spawn`, `spawn.py::run_restart`, `worker.py::run_worker` |
| Review, panels, run & mutator | `panel-check`, `panel`, `lenses`, `verdicts`, `run`, `mutate` | `panel.py::cmd_panel_check`, `panel_cmd.py::cmd_panel`, `lenses.py::cmd_lenses`, `cli.py::cmd_verdicts`, `review_gate.py::mark_from_verdicts`, `run_cmd.py::cmd_run`, `mutate.py::cmd_mutate` |
| Isolated hillclimb | `climb` (`init`/`run`/`submit`/`eval`/`status`/`stop`/`gc`) | `climb_cmd.py::dispatch`, `climb.py`, `staging.py` |
| Coordinator mesh | `queens` (`join`/`status`/`who`/`rooms`/`send`/`tail`/`watch`/`mcp`/`leave`/`board`/`serve`) | `queens.py::cmd_queens`, `queens_mcp.py::QueensMCPServer`, `queens_discord.py::DiscordClient`, `queens_board.py::run_queens_board`, `queens_hub.py::run_server` (`QUEENS_DB_PATH` SQLite), `integrations/thebees-queens.ts` |
| Quotas & seats | `headroom` (`refresh`/`tee`/`detect`, `--pick`/`--scores`/`--cloud-only`/`--refresh`), `local`, `rates`, `ratings`, `unblock` | `headroom.py::run`, `local.py::cmd_local`, `cli.py::cmd_rates`, `ratings_fetch.py::run`, `cli.py::cmd_unblock` |
| TUI & setup | `board`, `view`, `office`, `doctor`, `gc`, `init`, `selfupdate`/`self-update` | `board.py::run_board`, `office_addon.py::run_office_command` (`apps/office/`), `cli.py::cmd_doctor`, `gc.py::run_gc`, `setup.py::run_init`, `selfupdate.py::run` |

## Direct-Dispatch Commands (bypass `DISPATCH`)

Handled in `cli.py::main` before Redis connect: `climb` (dispatched before `build_parser()`), `headroom tee`, `ratings`, `lenses`, `panel-check`, `panel`, `queens`, `mutate`, `rates`, `doctor`, `gc`, `unblock`, `logs`/`log`, `init`, `selfupdate`, `headroom`, `run`, `spawn`, `restart`, `worker`, `board`, `view`. `spawn.py::refuse_if_worker` blocks `spawn`/`restart`/`panel` (except `panel check`)/`queens` write actions (`join`/`status`/`send`/`leave`/`serve`)/`mutate`/`gc`/`stop`/`done`/`climb` (`init`/`run`/`eval`/`status`/`stop`/`gc`, NOT `submit`) with exit `2` when `THEBEES_AGENT` is set.

## Key CLI Contracts & Exit Codes

- `headroom --json`: the `schema: 1` envelope (`headroom.py::envelope`). `--cloud-only` skips Redis and local probes; `--refresh` reads live through `refresh_clouds` and prints the same envelope, while `headroom refresh --json` keeps its own per-seat shape. Both flags exit `2` with `tee`/`detect`/`refresh`/`--pick`. `config_path` is the resolved config file, and `accounts[].refresh_failed` marks a failed live read behind cached windows. SIGTERM kills the running meters and exits `143`. An unreadable config is one `thebees config:` line on stderr and exit `1`.
- `poll` / `wait`: `0` delivered, `10` none/timeout (`store.py::RC_NONE`), `11` shutdown (`store.py::RC_SHUTDOWN`).
- `verdicts`: `0` all expected non-retired verifiers `PASS`, `1` any `CHANGES_NEEDED`, `10` pending/`GONE`/empty. On live `0` pass for a 40-hex commit SHA (outside `THEBEES_AGENT`), `review_gate.mark_from_verdicts` writes `${REVIEW_GATE_MARKER_DIR:-/tmp/claude/pr-review-markers}/<sha>`.
- `run`: one-shot headroom-routed CLI run without Redis; supports `--role`, `--lens`, `--readonly`, `--dry-run`, `--mark-gate-sha`, `--json`. Exits with the child's code (`124` on timeout, `2` on validation error or tracked-file modification during gated read-only review).
- `climb`: no Redis required; `run` accepts `--harness`/`--no-local` and exits `3` if another controller holds `<climb_dir>`'s dir-fd `flock`; `submit` resolves `THEBEES_CLIMB_WS` or walks up to `.climb_outbox/`, exits `2` on non-`--keep` edits/renames (`edit_outside_keep`), `1` on `timeout`/`error`, `0` on structured queue/eval replies; `init`/`eval` exit `0` on `ok`, `1` on non-`ok` eval, `2` on validation error.
- `spawn`: `3` already running, `4` inside macOS Seatbelt sandbox, `5` local-only refusal (`local.py::EXIT_REFUSED`), `2` validation error.
- `restart`: `4` inside macOS sandbox, `3` Redis unreachable, `1` non-`waiting` (without `--force`), wrong/stale PID, SIGTERM exit timeout, or unconfirmed respawn.
- `send`: caps `--body-file` at `cli.py::MAX_BODY_BYTES` (1 MiB), rejects symlinks escaping cwd and reserved worker kinds (`done`, `verdict` rules).
- `selfupdate`: `detect_install` resolves mode; `run` fast-forwards and rebuilds.
- `init`: `setup.run_init` writes config, links skills, installs Codex rules, or wires `--queens-hooks` (`setup.install_queens_hooks`: Claude Code, Antigravity, OMP).
- `queens`: `join` persists `rooms`/`cursors` in `queens.json`; `tail --unread`/`--hook` atomically drains unread peer posts (exit `10` empty, fail-open in hooks); `watch --unread`/`--first`/`--notify` streams multi-room SSE; `mcp` serves stdio JSON-RPC + opt-in `claude/channel` live push.
- Alias: legacy config only. Installed only by `init` and a successful `selfupdate` (in process, after the rebuild); `--check` skips it. Marked shims repair atomically and target the running CLI.
