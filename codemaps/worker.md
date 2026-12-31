# Worker: Headless Member Runtime

> Generated: 2026-12-28 | Base commit: d3f940e | Token-lean codemap

Sources: `src/thebees/worker.py`, `src/thebees/transcript.py`, `src/thebees/blocks.py`, `src/thebees/isolate.py`, `src/thebees/session_model.py`, `src/thebees/omp_providers.py`.

## Lifecycle (`worker.py::run_worker` -> `Worker.run`)

```
run_worker(args) -> install SIGTERM/SIGHUP exit_on_signal -> Worker(args, cfg)
  Worker.run():
    lock()               -> atomic <state_dir>/<room>/<agent>.pid (exit 3 if running; honors THEBEES_HANDOFF_FROM)
    record_spawn_flags() -> persist harness/model/effort/workspace in Redis member hash
    refuse_if_not_local()
    signal_handoff_ready() -> writes PID to THEBEES_HANDOFF_READY (used by failover & thebees restart)
    loop():
      reload_due()       -> if code/config changed & loads_cleanly() -> os.execv in place
      current_blocks()   -> wait_blocked() / attempt_failover() / retry_blocked()
      ready_state()      -> wait_ready() -> WakeCollector coalesces waking posts
      wake_safely()      -> heartbeat thread + invoke seat CLI -> record_usage() -> auto-post/verdict promotion
    finally: stop_quota_refresh(), join alert_thread, unlock()
```

## Key Components

| Area | Symbols | Behavior |
|---|---|---|
| Live transcripts | `transcript.py::TranscriptTailer`, `format_event`, `Worker.watch_model` | Streams prefixed Claude/Codex/OMP/agy tool calls, text, errors, and turn headers to `<state_dir>/<room>/<agent>.log` in real time while the seat runs |
| Wake batching | `worker.py::WakeCollector` (`add_many`, `finish`), `Worker.coalesce`, `filter_stale_panel_reviews` | Bounds wake batches (`WAKE_MAX_POSTS=100`, `WAKE_MAX_BYTES=200 KiB`), preserves brief & stop signals, skips carried posts already handled, drops superseded or checkout-mismatched `panel-review:<sha>` wakes |
| Seat launchers | `worker.py::claude_seat`, `codex_seat`, `omp_seat`, `agy_seat`, `cmd_seat`, `launcher`, `Worker.clean_agy_conversation`, `Worker.cleanup_agy_session` | Builds per-harness CLI argv, resume flags, read-only lockdown (Claude `--disallowedTools` / `agy --sandbox --mode plan`), and workspace snapshots (`workspace_snapshot`, skipped with `--no-snapshot`); hides `agy` worker conversations immediately after read-only turns and on rotation/drop/retirement for writable workers by archiving via `ConversationService/UpdateConversation` (`archived: true`, `tags: ["thebees"]`, keeping transcripts on disk) with fallback to `agy conversations clean --yes` (opt-out: `THEBEES_KEEP_AGY_CONVERSATIONS=1`) |
| Prompts & lenses | `worker.py::default_worker_prompt`, `default_writer_rubric`, `default_ultra_prompt`, `Worker._is_blind`, `Worker.system_prompt` | Loads `prompts/worker.md` (switching inbox/search guidance when `blind=1`) + appends `prompts/writer_rubric.md` for non-readonly writers + appends `prompts/ultra.md` (or `ULTRA_VERIFIER_GUIDE` for readonly verifiers) when `ultra` is active + appends `<state_dir>/<room>/<agent>.lens` if present |
| Verdict promotion | `worker.py::auto_kind`, `Worker.wake` | Promotes trailing `VERDICT:` lines from read-only seats to `kind="verdict"` with parsed `sha`/`status`; `HELD` becomes a `question` to the coordinator |
| State migration | `worker.py::Worker.follow_move`, `Worker._migrate_state_dir`, `Worker._own_state_names` | Moves `<agent>.{log,usage,lens,session,context,cold,...}` and pid file when `thebees room roll` redirects the room |
| Cold rotation | `worker.py::Worker.cold_rotation_reason`, `mark_cold_rotating`, `catch_up_note` | Rotates long/stale sessions (`cold_minutes`, `cold_context_tokens`) and injects catch-up summary |
| Idle compaction | `worker.py::Worker.idle_compact_due`, `compact_idle_session`, `write_omp_compact_config` | Disables omp's in-process idle timer (`idleEnabled: false` in `--config` overlay) and runs `/compact` before resume after `idle_compact_seconds` idle above `idle_compact_tokens`; compaction spend comes from omp's session-journal `model_usage` entries (`omp_compaction_calls`); `record_turn` adds the uncounted ones and records their `file:id` in the private member field `omp_compactions_counted` in the same pipeline |
| Inactivity expiry | `worker.py::Worker.idle_remaining`, `idle_expired`, `retire_idle`, `touch_activity` | Auto-retires idle or persistently blocked workers after `worker_idle_hours` (default `8`, override `THEBEES_WORKER_IDLE_SECS`, `0` disables), preserves `last_activity_at` across `os.execv` reload via `THEBEES_IDLE_SINCE`, and clears presence + `.pid` without posting to the room stream |
| Blocks & failover | `blocks.py::classify`, `blocks.py::find`, `blocks.py::record`, `Worker.attempt_failover` | Persists fatal seat errors (rate limit, auth, credits); auto-picked seats fail over via `spawn.py::failover_pick_and_join` with `THEBEES_HANDOFF_FROM`/`THEBEES_HANDOFF_READY` |
| Isolation | `isolate.py` | Filters env vars & config paths for local Claude/Codex seats; `omp_providers.py` maps provider env keys |
| Session model sync | `session_model.py::detect_caller_session`, `sync_caller_session`, `transcript_model` | Detects active Claude/Codex caller session via ancestor PIDs & reverse-reads transcript tail to keep roster model current |

## Invariants

- Workers never re-join; `thebees spawn` joins and sets `backlog_floor`, `Worker` only updates state/presence/flags.
- `THEBEES_AGENT` is exported to child seat shells so `cli.py::_worker_scope_error` prevents identity spoofing.
- `exit_on_signal` converts `SIGTERM`/`SIGHUP` to `SystemExit(128 + sig)` so `finally` kills child process groups (`signal_group`) and unlinks `<agent>.pid`.
- On-disk auto-reload (`reload_due`) probes `loads_cleanly(harness)` in a subprocess before `os.execv`; broken edits keep the old process running and alert coordinator.
