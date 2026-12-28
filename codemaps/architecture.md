# Architecture: thebees

> Generated: 2026-12-28 | Base commit: d3f940e | Token-lean codemap

Redis Streams, verifier panels, and Textual UI (`Python >=3.10`; CLI entry `src/thebees/cli.py::main`).

## Commands

| Purpose | Command |
|---|---|
| Run CLI / TUI | `thebees [--room R] <verb>` (`thebees` on TTY opens `board`) |
| Unit tests (no Redis) | `PYTHONPATH=src:tests:. python -m unittest tests/test_store.py tests/test_panel.py tests/test_worker_lenses.py` |
| Board tests | `PYTHONPATH=src:tests:. python -m unittest tests/test_board_picker.py tests/test_board.py` |
| E2E (Redis) | `THEBEES_TEST_REQUIRE_REDIS=1 python -m pytest -n auto` |
| Editable install | `pip install -e ".[dev]"` |

## Where to Edit

| Task / Symptom | Start Here (`file::Symbol`) | Subsystem Map |
|---|---|---|
| CLI verbs and flags | `src/thebees/cli.py::build_parser`, `DISPATCH`, `main` | `cli.md` |
| Spawn, restart, locks | `src/thebees/spawn.py::run_spawn`, `run_restart`, `pick_and_join` | `routing.md` |
| Posts and room lifecycle | `src/thebees/store.py::deliverable`, `collect_verdicts`, `roll_room`, `archive_room` | `store.md` |
| One-shot raw run & PR gate | `src/thebees/run_cmd.py::cmd_run`, `invoke_oneshot`, `src/thebees/review_gate.py::mark_from_verdicts`, `write_marker` | `cli.md` |
| Isolated hillclimb & staging | `src/thebees/climb_cmd.py::dispatch`, `ClimbController`, `src/thebees/climb.py::Plan`, `EvalQueue`, `EvalCache`, `DropboxServer`, `src/thebees/staging.py` | `cli.md` |
| Live worker transcripts | `src/thebees/transcript.py::TranscriptTailer`, `format_event`, `board.py::log_view` | `worker.md` |
| Worker loop and failover | `src/thebees/worker.py::Worker.loop`, `launcher`, `attempt_failover` | `worker.md` |
| Fatal seats and cooldowns | `src/thebees/blocks.py::classify`, `record`, `find` | `worker.md` |
| Headroom and seat choice | `src/thebees/headroom.py::scores`, `run_tee`, `src/thebees/local.py::pick_only`, `config.py::choose` | `routing.md` |
| Headroom macOS app | `apps/headroom-mac/Sources/HeadroomCore/HeadroomModel.swift`, `ThebeesClient.swift`, `SpeedModels.swift` | `routing.md` |
| Lenses, panels, mutations | `src/thebees/lenses.py::resolve_lens`, `panel.py::check_diff`, `panel_cmd.py::cmd_panel`, `mutate.py::run_mutations` | `routing.md` |
| Queens coordinator mesh | `src/thebees/queens.py::cmd_queens`, `Client`, `frame`, `src/thebees/queens_mcp.py::QueensMCPServer`, `src/thebees/queens_discord.py::DiscordClient`, `src/thebees/queens_board.py::QueensApp`, `src/thebees/queens_hub.py::create_app`, `src/thebees/integrations/thebees-queens.ts` | `cli.md` |
| TUI picker and board | `src/thebees/board.py::ThebeesApp`, `PickerScreen`, `BoardScreen`, `src/thebees/hive.py` | `board.md` |
| Optional 3D office addon | `src/thebees/office_addon.py::run_office_command`, `apps/office/src/thebees_office/server.py::run_office`, `state.py::build_live_snapshot` | `cli.md` |
| Init & self-update | `src/thebees/setup.py::run_init`, `src/thebees/selfupdate.py::run`, `src/thebees/swarm_alias.py::install_swarm_alias` | `cli.md` |
| GC, build cache, Codex rule | `src/thebees/gc.py::run_gc`, `src/thebees/build_cache.py::env_for_workspace`, `src/thebees/codex_rule.py` | `cli.md` |

## Codemaps Index

| File | Size | Read when... |
|---|---|---|
| `codemaps/cli.md` | 49 lines / 6.4 KB | CLI verbs, flags, worker scope, `init`, `selfupdate`, `climb`, `queens` |
| `codemaps/store.md` | 39 lines / 5.0 KB | Redis keys, streams, cursors, verdicts, room lifecycle |
| `codemaps/worker.md` | 45 lines / 5.2 KB | Worker loops, launcher, failover, transcripts, session sync |
| `codemaps/routing.md` | 42 lines / 7.5 KB | Spawn, seats, headroom, vendors, lenses, panels |
| `codemaps/board.md` | 39 lines / 4.4 KB | TUI screens, picker, preview, hive |

## System Flow

```
CLI ──► store ──► Redis streams, cursors, members, locks, archives
 │
 ├──► panel-check / lenses (offline preflight)
 ├──► spawn / restart ──► config + headroom + local seat selection
 │     └──► worker.py::Worker (one process per member)
 │           ├──► Redis wake stream ──► seat CLI
 │           ├──► blocks ──► failover selection
 │           └──► verifier verdict posts
 └──► board / view ──► store + worker logs
```

## Invariants & Seams

- **Sandbox:** `spawn.py::refuse_if_sandboxed` exits `4` in macOS Seatbelt.
- **Worker lock:** `worker.py::Worker.lock` owns `<state>/<room>/<agent>.pid`; `THEBEES_HANDOFF_READY` gates restart.
- **Verifier quorum:** `store.py::collect_verdicts` requires every active read-only verifier at the declared `head_sha`.
- **Room roll:** `store.py::roll_room` carries verdict history without waking joiners.
- **Worker identity:** `cli.py::_worker_scope_error` scopes writes to `THEBEES_AGENT` and its room.
- Config evidence only triggers aliases. Installed only by `init` and a successful `selfupdate`. Marked shims repair atomically and target the running CLI.
- **Private fields:** `store.py::PRIVATE_FIELDS` strips internal metadata from rosters and board views.
- **Climb isolation:** `climb_cmd.py` locks `<state_root>/.climbs/<id>/` via `staging.flock_dir_bounded`, isolates `EvalCache` in `cache/`, persists deterministic `backend_state/<ticket_id>-r<run_idx>.json`, forwards `SSH_AUTH_SOCK`/`CLIMB_STUDIO_*` only to `SubprocessBackend`, and fails closed if Claude is unavailable for `zero_tools=True` referee/stretch.
