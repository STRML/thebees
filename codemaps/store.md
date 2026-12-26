# Store: Redis Streams Rooms & State

> Generated: 2026-12-22 | Base commit: e23ddfb | Token-lean codemap

Source: `src/thebees/store.py` (with `src/thebees/wakeups.py` for wake modeling).

## Key Schema (`prefix = THEBEES_KEY_PREFIX or "thebees"`)

| Builder | Redis Type | Purpose |
|---|---|---|
| `store.py::k_stream(room)` | Stream | Ordered room posts (`from`, `to`, `cc`, `body`, `kind`, `topic`, `reply_to`, `sha`, `status`, `carried_from`, `origin_id`, `origin_hops`, `auto`) |
| `store.py::k_cursor(room, agent)` | String | Last examined stream ID for `agent` |
| `store.py::k_presence(room, agent)` | String (TTL `PRESENCE_TTL` = 90s) | Liveness heartbeat; expired presence marks non-retired members `gone` |
| `store.py::k_member(room, agent)` | Hash | Member metadata (`role`, `track`, `harness`, `model`, `effort`, `workspace`, `state`, `doing`, `lens`, `verified`, usage counters, plus `PRIVATE_FIELDS`) |
| `store.py::k_groups(room, agent)` | Set | Group names matching `@group` recipients |
| `store.py::k_meta(room)` | Hash | Room `title`, `goal`, `goal_subtitle`, `local_mode`, `ultra_mode`, `panel_state:<track>` JSON declarations, rollover metadata |
| `store.py::k_notes(room, agent)` | Hash | Persistent scratchpad (`body`, `at`, capped at `NOTES_MAX_BYTES` = 16 KiB) |
| `store.py::k_moved(room)` | String (TTL) | Redirect pointer set by `roll_room` (`old -> new`) |
| `store.py::k_spawn_lock(room)` / `k_pool_lock(pool)` | Lock | Distributed spawn & local-pool slot serialization |
| `store.py::archive_*` | Parallel keys | Archived copies under `archive_prefix` keyed by `<room>:<epoch-ms>` (`ARCHIVE_ID_RE`) |

## Member Privacy & State Constants

- `store.py::PRIVATE_FIELDS`: stripped from `list_roster` / board display (`replay_floor`, `backlog_floor`, `auto_seat`, `failover_at`, `lens_needs_tools`, `no_snapshot`, `blind`, `spawn_base`, `spawn_coordinator`, `worker_pid`, `ultra`, `SESSION_FIELDS`).
- `store.py::FAILURE_FIELDS`: `failure_id`, `failure_at`, `failure_kind`, `failure_reason` (written atomically via `RECORD_FAILURE` Lua).
- `store.py::SHUTDOWN = "__SHUTDOWN__"`; completion is `kind="done"` from coordinator (not `done_report=1`).

## Core Operations

| Area | Symbols (`src/thebees/store.py`) | Contract |
|---|---|---|
| Config & IDs | `default_url`, `env_room`, `resolve_room`, `sanitize_room`, `state_root`, `legacy_state_root`, `account_state_root`, `account_state_roots`, `worker_agent_env`, `room_file`, `ident`, `archive_id` | `REPO_ROOM = "."` resolves to git common dir basename; worker state is one isolated root per Redis prefix (`$XDG_STATE_HOME/thebees` for `thebees`, `$XDG_STATE_HOME/swarm` for `swarm`, `$XDG_STATE_HOME/thebees-prefixes/<lowercased-prefix>-<sha256[:12]>` otherwise) unless `$THEBEES_STATE_DIR` overrides it; `legacy_state_root` exposes the pre-migration `<xdg>/swarm` root for legacy `swarm` and pre-fix `thebees` workers; account-wide state writes to `account_state_root` and reads across `account_state_roots` |
| Delivery | `addressed_to`, `split_cc`, `wakes`, `deliverable`, `read_cursor_batch`, `read_from_cursor`, `commit_cursor` | `cc` recipients stay in `to` for delivery but do not trigger wakes; `blind=1` withholds group/`all` chatter except stop signals (also enforced in `roll_room` carryover, `member_context`, and CLI chatter verbs); `commit_cursor` returns `False` if room rolled |
| Verdicts | `supersede_verdicts`, `_verdict_order`, `_scan_verdicts`, `collect_verdicts`, `latest_verdict_by_verifier`, `parse_panel_states` | Bidirectional SHA prefix match (exact for `plan-*`); fail-closed quorum over all non-retired read-only verifiers + declared `panel_state:*` expected lenses (`<missing:lens>` / `<corrupt:panel_state>` `PENDING`; declared `head_sha` enforced when `sha is None`) |
| Membership | `join_member`, `touch_presence`, `shown_state`, `roster_entry`, `list_roster`, `list_archived_roster` | `replay=True` with `backlog=SPAWN_BACKLOG` (20) sets `backlog_floor` so broadcasts are capped while direct `@agent` posts replay |
| Archiving | `archive_room` (`_LUA_ARCHIVE`), `unarchive_room` (`_LUA_UNARCHIVE`), `delete_archive`, `clear_room` (`_LUA_CLEAR`), `sweep_idle` | Lua scripts check present members unless `force=True`; `sweep_idle` also checks `has_worker_process` (`*.pid`) |
| Room Rollover | `roll_room`, `moved_to`, `_open_successor`, `_carry_latest_verdicts`, `_carry_pending_posts`, `_held_verdict`, `get_goal`, `set_goal` | Creates `new` + cursors + copies `title`/`goal`/`goal_subtitle`/`local_mode`/`ultra_mode`/`panel_state:*` before redirect; carries latest verdicts with `origin_id`/`origin_hops` and `cc=to` (held, non-waking) plus unread/roll-window posts |
| Stalls | `room_state_counts`, `stall_members`, `failed_state`, `stalled_room`, `claim_stall_alert` | Flags rooms with no working members and an unaddressed crash/block older than `DEFAULT_STALL_MINUTES` (15) |
| Analytics | `wakeups.py::count_room`, `wakeups.py::count_seat`, `wakeups.py::seats_from_roster` | Reconstructs turn wakes, held posts, and ack ratios from stream history |
