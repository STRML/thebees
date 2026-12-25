# Board: Textual TUI & Hive Roster

> Generated: 2026-12-22 | Base commit: e23ddfb | Token-lean codemap

Sources: `src/thebees/board.py`, `src/thebees/hive.py`, `src/thebees/personality.py`, `src/thebees/pixels.py`, `src/thebees/settings.py`.

## Apps & Screens (`src/thebees/board.py`)

| Symbol | Role |
|---|---|
| `board.py::run_board` / `browse` | CLI entry; runs `ThebeesApp` inside `saved_tab_title()` so picker <-> board transitions keep one alternate screen |
| `board.py::ThebeesApp` | Single-app host (`open_room`, `show_picker`, `step_room`, `show_room_switcher`, `mark_seen`, `on_event` pending-key intercept) |
| `board.py::PickerScreen` / `RoomPicker` | Tabbed room list (`Live` / `Archived`), live preview pane, `/` filter, unread `+N` & working pills, double-`a` force-archive (`pending_archive`), `x then y` clear/delete (`pending`), idle sweep on open |
| `board.py::BoardScreen` / `ThebeesBoard` | Live or read-only archived room view: roster (cards or hive), posts table, full message pane, worker log peek (`l`), comms graph (`g`), compose (`m`), thread isolation (`t`), search (`/`), `s then y` stop, `d then y` done |
| `board.py::RoomSwitchModal` | `r` modal on a board to filter and jump between live rooms without returning to picker |
| `board.py::HelpModal` / `SettingsModal` | `?` keybinding overlay (`PICKER_HELP`, `BOARD_HELP`, `ARCHIVE_BOARD_HELP`) and `,` preferences (`settings.py::Settings`) |

## State & Data Fetching

- `board.py::Post`, `Snapshot`, `BoardState`: immutable snapshot + UI cursor/filter/zoom/pending state for one room.
- `board.py::fetch` -> `fetch_meta_header` (`title`, `ultra_mode`, `goal`, `goal_subtitle`), `fetch_members`, `fetch_entries`, `store.py::latest_verdict_by_verifier`: runs on worker threads (`run_worker(..., thread=True)`) and posts updates via `call_from_thread`. `header_text` shows `★ ULTRA COOK` when `state.ultra` is set.
- `board.py::fetch_preview`: loads selected room's compact roster + tail posts for `PickerScreen`.
- `board.py::read_log_tail` / `log_rows`: tails `<state_dir>/<room>/<agent>.log` (`LOG_TAIL_LINES=200`, `LOG_TAIL_BYTES=128 KiB`), auto-selecting a working/non-coordinator worker on `l`, refreshing on animation ticks, and borrowing rows on short terminals so `l` always opens.

## Rendering & Visuals

| Area | Symbols | Notes |
|---|---|---|
| Pure views | `board.py::overview_view`, `roster_view`, `posts_view`, `detail_view`, `message_view`, `log_view`, `graph_view`, `preview_view`, `header_text`, `ultra_banner`, `mission_banner` | Sanitize untrusted Redis text via `store.py::terminal_line` / `clean`; `overview_view` + `OverviewPanel` (`O` toggle) render `Overview · X of Y tasks done`, room `goal`/`goal_subtitle`, and per-track segmented progress bars (excluding coordinator & `hive.READONLY_ROLES`, click row to jump to actionable worker); surface unpriced token counts explicitly alongside USD cost; `.ultra-cook` CSS class and molten overdrive styling when `state.ultra` is active |
| Hive roster | `src/thebees/hive.py` (`HIVE_*`, honeycomb layout & half-block pixel canvas) | Groups members by `track`, renders lens badges, verdict icons, working/blocked/gone states; `ultra=True` adds molten honeycomb cells, rising embers, Super-Saiyan flame auras, chef toques, and blazing queen crown |
| Avatars & habits | `src/thebees/personality.py`, `src/thebees/pixels.py` | Deterministic per-(room, agent) colors, eyes/arms animation, and traits |
| Board prefs | `src/thebees/settings.py::Settings`, `default_path` | Persists view mode (`cards`/`hive`), alert bell, message pane visibility, and overview panel (`auto`/`on`/`off`) separately from `config.yaml` |

## Prompt & Input Invariants

- `BoardScreen.handle_pending_key` intercepts keys in `ThebeesApp.on_event` BEFORE bindings so any non-`y` key cancels `s then y` / `d then y`.
- `PickerScreen.on_key` cancels `pending` and `pending_archive` for any key not in `PICKER_KEYS`; `"up"`/`"down"` are intentionally excluded from `PICKER_KEYS` so arrow keys cancel even at list boundaries, and `on_data_table_row_highlighted` cancels on mouse selection change.
- `PickerScreen.apply` keeps `pending_archive` armed across background refreshes and row reorders while the target room remains in `filtered_rows("live")`, and clears it if the room disappears.
- Hidden `PickerScreen` under an open `BoardScreen` pauses polling and radar animation (`self.showing`), resuming immediately on `show_picker()`.
