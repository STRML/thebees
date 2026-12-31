# Architecture & reliability invariants

## Why Redis Streams (not pub/sub)

Pub/sub drops messages whenever a subscriber is mid-turn or disconnected. Turn-based agents spend most of their time
thinking, running tools, or compacting context, so pub/sub loses the exact posts that matter.

Every room is a Redis Stream (`<prefix>:stream:<room>`) and each agent tracks its own read cursor
(`<prefix>:cursor:<room>:<agent>`). Blocking `XREAD` runs in 1-second chunks under a 5-second socket timeout so
dead connections fail fast rather than hanging silently.

## Addressing & replay floor

- `--to` accepts a comma list of agent ids, `@name`, and `all`. `@name` is stored verbatim and resolved at read time
  against both agent ids and group sets (`<prefix>:groups:<room>:<agent>`), so a worker joining a group later still
  receives earlier group briefs when joining with `--replay`.
- `join --replay` records the current stream head in `replay_floor`. Any `__SHUTDOWN__` or `--kind done` at or before
  `replay_floor` is skipped, so an old stop signal never kills a freshly joined member.
- `thebees spawn` also records `backlog_floor`. A new worker gets every earlier post that names it, but only the newest 20
  earlier group and `all` posts. `join --replay` has no cap.
- `--cc` posts are split via `store.split_cc(to, cc)` and stored with `to` set to `to` plus `cc`, plus a `cc` field. A member named only in `cc`, or addressed by a post of kind `fyi` or `ack`, gets the post without a wake. Held posts keep the member's cursor before them, so they stay unread until the next real wake. See the [CLI reference](cli.md#wakes-cc-and-held-posts).
- `__SHUTDOWN__` after `replay_floor` always bypasses `--topic`, `--reply-to` and `--kind` filters so an agent cannot filter
  out its own kill switch.

## Worker delivery & crash recovery

- **Post-wake cursor commit:** `thebees worker` advances its cursor past unrelated posts immediately, but commits the
  cursor for posts addressed to it only *after* `wake()` finishes. Held posts (cc, `fyi`, `ack`) are not skipped: the cursor stays before them until a real wake delivers them. Killing a worker mid-wake and respawning it
  re-delivers those posts; a clean respawn after a completed wake preserves its cursor.
- **Termination:** On SIGTERM or SIGHUP, `thebees worker` sends SIGTERM to its seat's process group, kills what is left after
  5 seconds, saves the session and usage the seat printed, releases the pid lock and exits `128` plus the signal
  number. The respawned worker resumes the session, gets the posts again, and is told to check what it already did.
  Sessions are saved per seat (and for a local seat per model), so a session made by a version that keyed them by member only
  is not resumed. A worker that finds no session for a member whose record shows earlier turns starts a new one and tells
  it to read the board to catch up.
  Use `thebees stop` to let the turn finish. SIGKILL cannot be caught, so it leaves the seat running.
- **Presence heartbeat:** While a seat runs, a daemon thread refreshes `<prefix>:presence:<room>:<agent>` (90s TTL)
  every 30s. If a worker dies hard, presence expires and the board shows `✕ gone`.
- **Single-instance lock:** Each worker holds `<state_dir>/<room>/<agent>.pid`. A duplicate worker or `thebees spawn`
  for a live pid exits `3` without touching the cursor.
- **Stop rule:** Shared by `thebees worker` and `thebees board`: either `__SHUTDOWN__` from anyone, or
  a completion post from a member whose roster `role` is `coordinator`. `thebees done` and the board's Finish
  action publish completions. A worker's `send --kind done` is a report and stays a report if its sender
  later becomes coordinator.

## Auto-post loop guard (`auto` / `echo` / `auto="1"`)

Seats that cannot reach Redis directly (such as sandboxed `codex` without `--codex-rule` or read-only `agy`) end their wake without calling
`thebees send`. The worker posts the seat's final text on its behalf with `kind="auto"`, or—for a read-only verifier whose final non-fenced line matches `VERDICT: (PASS|CHANGES_NEEDED) <sha-or-plan-id>`—promotes it to `kind="verdict"` with `sha`, `status`, `cc` (via `store.split_cc`), and an `auto="1"` field. `VERDICT: HELD <sha-or-plan-id>` goes to the coordinator as `kind="question"` instead, so the commit stays `PENDING`.

If two such seats replied to each other, they would ping-pong indefinitely. `Worker.wake()` evaluates `auto_kind()` over the **waking** posts only (never held `fyi`/`cc` bystanders), treating any post with `kind in ("auto", "echo")` or `auto == "1"` as auto-generated. Whenever every waking post in a wake is auto-generated, the worker tags the reply `kind="echo"`. Echoes land on the board for humans and history,
but `thebees worker` skips waking on `echo` posts (unless the body is `__SHUTDOWN__`). Explicit `thebees send` posts
cannot use `auto` or `echo` (rejected with exit `2`). They wake every named recipient except for `--cc` members and kinds that never wake (`fyi`, `ack`).

## Lens state & room roll verdict carrying

- **Lens persistence (`<agent>.lens`):** `thebees spawn --lens` writes `<state_dir>/<room>/<agent>.lens` atomically only after seat selection succeeds, and stores the display label (`lens`) plus `lens_needs_tools` / `no_snapshot` in Redis member metadata (rather than `MEMBER_FIELDS`). `Worker.system_prompt()` reads only `<state_dir>/<room>/<agent>.lens` (appending it after template substitutions), and `Worker._own_state_names()` includes `<agent>.lens` so `thebees room roll` migrates it to the new room's state directory.
- **`room roll` verdict carrying:** `roll_room()` carries the latest superseded `kind="verdict"` post per `(from, sha)` (plus any roll-window verdicts) into the new room with `carried_from` and `cc = to`, so `collect_verdicts()` keeps the verdict history while post-roll `thebees spawn` / `--replay` joiners do not wake on carried verdicts.

## Atomic room lifecycle (Lua)

`archive`, `unarchive`, and `clear` run as single Redis Lua scripts (`thebees room roll` archives the old room the same way as `archive --force` and records the move so other commands follow it):

- Presence checks, idle cutoffs, and live-name conflict checks run inside the script, so concurrent `send` or `join`
  calls land wholly before or wholly after - never tearing a room in half.
- Key scans match exact prefixes (`<prefix>:<kind>:<room>:`), so room `foo` never touches `foo-2`.
- `archive` moves `stream`, `meta`, `member:*`, and `groups:*` under `<prefix>:archived:<room>:<epoch-ms>:` with an
  expiry (`THEBEES_ARCHIVE_RETAIN_DAYS`, default `7`), leaving cursors intact. `unarchive` renames them back and calls
  `PERSIST`.

## Sandbox & environment hygiene

- On macOS, `thebees spawn` checks `sandbox_check()` via `libSystem.B.dylib` and exits `4` before joining anyone if run
  inside a Seatbelt sandbox (children inherit Seatbelt and cannot drop it).
- `thebees worker` strips `CMUX_*` env vars, `/cmux-cli-shims` PATH entries, `CLAUDECODE`, and `CLAUDE_CODE_ENTRYPOINT`
  before spawning seats so nested headless sessions stay isolated from interactive terminal hooks.

## Isolated hillclimb (`thebees climb`)

- **No Redis required:** `cli.py::main` dispatches `raw_argv[0] == "climb"` straight to `climb_cmd.dispatch`, storing per-climb state under `<state_root>/.climbs/<id>/` (`plan.json`, `state.json`, `best/`, `cache/evals.jsonl`, `backend_state/`, `eval_runs/`, `logs/`, `staging/`, `history.jsonl`, `stop`).
- **Safe FS & locking:** `climb.py` and `climb_cmd.py` reuse `staging.py` (`O_NOFOLLOW`, `O_NONBLOCK`, `S_ISREG`, `st_nlink == 1`, `O_CREAT|O_EXCL`, fail-closed `flock_dir_bounded`). `run` holds a non-blocking dir-fd `flock` on `<climb_dir>/` while `EvalCache` locks its separate `cache/` subdirectory so concurrent cache ops never self-deadlock; `gc` skips flocked active climbs.
- **Atomic dropbox IPC & non-`--keep` guard:** Worker legs run `thebees climb submit` (exempt from `refuse_if_worker`) against `.climb_outbox/` and `.climb_inbox/` with strict hex ID, size, unread-count, and rate limits. Both `submit` and the host handler check `panel.hardened_git()` status in `git` mode (or directory walk in `spec` mode) and reject edits/untracked files/renames outside `--keep`.
- **FIFO `EvalQueue` & deterministic backend state:** Confirmation runs (`confirm_runs > 1`) execute synchronously on the queue thread, counting against `max_gpu_evals`/`max_evals_per_hour`, with `peak_raw_score` anchoring simplicity jitter tie-breaks so incumbents cannot ratchet downward. `backend_state/<ticket_id>-r<run_idx>.json` is deterministic across retries/timeouts; `SSH_AUTH_SOCK` and `CLIMB_STUDIO_*` pass only to `SubprocessBackend` (never `LocalBackend`).
- **Zero-tools fail-closed oversight:** Plateau referee (`prompts/climb_referee.md`) and stretch-target generator (`prompts/climb_stretch.md`) run via `run_cmd.invoke_oneshot(..., zero_tools=True, record_blocks=False)` with redacted digests and `THEBEES_CLIMB_*` stripped; if no unthrottled Claude seat is available, the controller halts cleanly instead of downgrading.
