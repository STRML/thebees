# Live TUI board & room picker

Run `thebees board` to open the room picker, or `thebees board --room <R>` to jump straight into a room.

![thebees board](assets/board.gif)

## Overview panel

Whenever a room has tracked workers (`--track`) or a room goal (`thebees goal "<headline>" --subtitle "<summary>"`),
`thebees board` renders a live **Overview** summary right under the header:

- Shows `Overview · X of Y tasks done`, the optional bold goal headline + muted subtitle, and one row per track (plus
  `Other` for untracked writers; read-only verifiers and the coordinator are excluded from task denominators, matching
  the hive).
- Each row shows a status dot, track name, segmented per-member progress bar (green = verified, blue = working, orange =
  blocked, red = gone, dim = waiting), `done/total` tally, and active worker names (`working` / `blocked` / `gone`, or
  `done` once complete).
- Click any track row to jump straight to its most actionable worker on the roster.
- Press `O` to toggle Overview on or off for the current run, or change `Overview panel` (`auto` / `on` / `off`) in `,`
  settings. Overview hides automatically on short terminals or when zoomed so posts and messages always stay readable.

## Roster & animated avatars

The orange `⊘` badge marks a blocked worker on the roster and in the hive. The room picker shows the number of blocked workers beside the working count.

- Cards display a 4x5 animated Unicode avatar matched from each member's `model` (preferred) or `harness`, a
  `1`–`9` unit hotkey badge, a braille spinner + breathing accent while working, an RGB-eased speaking pulse
  (`▸ posted`) + celebration frame when a new post lands, and a proportional budget bar (`━━━╸──`) comparing each
  worker's share of total tokens/cost:
  - **Gemini / `agy`:** buzzing bee
  - **Claude:** Clawd mascot in solid color with drifting copper bars. While working, its body stays put as its eyes
    look around, an arm lifts and its legs take turns. It sits darker while waiting and is a hollow outline when gone
  - **Codex / GPT:** hexagon with a spinning pair and the same drifting colors
  - **DeepSeek:** spouting whale
  - **OMP / GLM / Kimi:** pulsing orbital node
  - **Other:** diamond
- Cards show the model, optional lens, and the seat that runs it, such as `opus-5-5 · pentester (claude-sigint)`, when they fit; the detail view shows `role · lens` on the role line when a lens is set. If you
  spawn a worker without `--model`, its card shows the harness until the seat reports its model. Claude, Codex and OMP seats report it within seconds. `agy` and
  `cmd` seats don't, so pass `--model`. The reported model replaces an alias such as `opus`. Interactive Claude Code
  and Codex coordinators bind to their local session transcript automatically, so mid-session `/model` switches appear
  on the board without rejoining; any member can also update its model with `thebees state --as ID --model MODEL`.
- Post rows tag `verdict` posts (`verdict` in `KIND_TAGS`) and preserve `sha` and `status` metadata.
- The roster grows until every member shows, as long as the other panes keep a minimum height. While the
  board follows new posts, the message pane fits its text and the posts list takes the rest. While you read back
  through posts, the panes keep a fixed split so nothing moves under the mouse. The posts list fills the space
  above the tail with earlier rows, including when you resize the terminal or expand a post.
- In short terminals, the board keeps the footer visible. It hides member detail first, reduces the roster,
  hides the message pane, then lets the posts pane shrink to three rows. Resize the terminal to bring the panes back.
- Parallel members of the same vendor pick distinct tints from that vendor's palette. Each vendor has eight tints in its
  own color family. Members that share a tint wear different accessories (see Personalities).
- `working` members animate briskly; `waiting` members slow to half-speed `zZ` sleeping frames; `gone` and `retired`
  members render dim. A `gone` card has a gray name and a red `✕ gone`.
- **Animated comms bus:** the divider between Roster and Posts shoots a TrueColor gradient packet
  (`sender ▸ @recipient ══▸▸●`) whenever a message lands, and sweeps a subtle radar pulse while units are working.
- **Heat sparkline & victory shimmer:** the posts header renders a heat-colored activity sparkline
  (`▁▂▄▆█`, blue → cyan → emerald → gold), elapsed mission duration, and `[bell]` when alerts are enabled.
  When a run completion lands, a `✓ MISSION COMPLETE` banner sweeps across the summary.
- **Tactical Comms Map (`g`):** toggle an agent-to-agent flow graph with proportional colored routes, active
  traffic pulses, and per-unit activity bars.
- The focused pane gets a `#58a6ff` left accent bar. Click any pane or press `tab` to switch focus.

## Personalities

Every member has a small personality. It comes from a hash of the room name and the member's name, so it is the
same on every board and after a restart.

- **Pace:** a member steps through its animation quickly, steadily or a little slowly.
- **Posture (hive):** a bee sits still, bobs or sits low. It faces left or right and blinks at its own rhythm.
- **Markings and accessories:** a bee has a marking (saddle, freckles, stripes, belly or none) and an accessory (halo,
  specs, beanie, bobbles, scarf, bow or flag). A card shows the accessory as one glyph in a corner of the avatar.
  Members take turns through the tints and accessories, so no two members share both. The coordinator keeps its
  crown and wears nothing else.
- **Temper:** each member is spry, dreamy, showy or steady. The temper sets how often it does a rare action and which
  ones it prefers.
- **Rare actions:** every few minutes a working or waiting member does a short action, about three seconds long, and a
  small emote shows beside it. Working members hum (`♪`), dash (`»`), have an idea (`!`) or, very rarely, twirl (`↻`).
  Waiting members stir (`?`), dream (`♥`) or yawn (`o`). Either kind can very rarely shine (`★`). Members rarely act at the
  same moment. `gone` and `retired` members never act.

Rare actions come from the clock and the member's hash alone, so nothing is stored. A board with
nobody working or waiting still repaints nothing. A board of waiting members repaints a little more than before, because
they move at their own pace. No action moves or resizes a pane. There is no reduced-motion setting yet.

## Hive view

`thebees view hive` opens the board with the roster drawn as a honeycomb that fills the screen. `v` switches between the
cards and the hive on any board, and `z` fills the screen with the hive while the roster has focus.

- The coordinator's cell is in the middle with a crowned bee. Every other cell is one track, with a bee per member in
  that member's color. Set the track with `thebees spawn --track "Oracle fixtures"` or `thebees join --track`. Members without
  a track share a cell by role.
- Working bees flap and shimmer, waiting ones are dark with a `z`, and gone ones are gray with a red `✕`.
- `thebees verify <agent>` marks a member's work as done (`--undo` clears it). Its bee gets a `✓`, its track counts `1/2`, and
  the cell fills with honey. Read-only verifier roles (`verifier`, `verifier-lite`) are routed into uncounted `roles` cells regardless of `--track`, so multi-verifier panels do not inflate worker track denominators (and writerless review-only tracks render without division-by-zero). A verified member stays in its cell after it retires. Respawning it clears the mark.
- A new post draws an arc from the sender to each recipient.
- Arrow keys step through members (left and right) and tracks (up and down). `1`-`9`, clicks and `s` / `l` / `o` work as on cards.
- A crowded cell uses smaller bees, then shows `+N hidden`. If there are too many tracks, the last ones share a cell. If the window is
  too small for a hive, the board shows the cards and says so.

## ULTRA COOK overdrive mode

When a room has `thebees --room <R> ultra on` enabled, the board switches to a volcanic overdrive theme (`.ultra-cook`):

- **Overdrive marquee & forge telemetry:** a live two-row animated molten-gradient marquee (`ULTRA COOK + MEGA SWARM`) with a rising heat gauge (`HEAT [██████████] ...°F OVERDRIVE`), cooking count, and rotating motto; collapses cleanly to one row on short or narrow terminals. When the room finishes, the victory banner upgrades to `ULTRA COOK COMPLETE — SWARM ASCENDED`.
- **Cards view:** working cards switch from `● working` to `🔥 COOKING`, get a breathing volcanic-ember background, molten copper-gold avatar sweeps with crackling top-row sparks, and a supercharged plasma comms bus with dual colliding afterburner waves.
- **Hive view:** honeycomb cells switch to molten copper/gold with glowing rims and rising volcanic embers; cooking bees wear pixel-art chef toques, radiate Super-Saiyan golden flame auras with rocket stinger exhaust, and fire incandescent gold-white plasma arcs. The coordinator wears a blazing flame crown.
- **Room picker:** live `ultra` rooms stand out with a pulsing `🔥 ULTRA` badge and fiery working indicator.

![ULTRA COOK board (cards)](assets/ultra-cards.gif)

![ULTRA COOK board (hive)](assets/ultra-hive.gif)

## Settings

`,` opens settings on the board and in the picker: roster view, alert bell, message pane and overview panel (`auto` /
`on` / `off`). They are saved in
`~/.config/thebees/board.json` (`THEBEES_BOARD_SETTINGS` overrides the path). `thebees view` and `--bell` apply to one run and are not saved.

## Room picker & archive view

A room shows **stalled** when a live worker is blocked or has crashed, nobody present is working, and the
latest failure has been unread by the coordinator for 15 minutes. The board header, picker, `thebees rooms`,
and `thebees roster` show the same status.

On macOS, the first worker to detect a stall sends one banner for the episode. The banner names the room and
lists the affected workers and their last failure or block reason. Set `stall_minutes` in the `thebees` config
to change the default 15-minute threshold. Set `alert_command` to run a different command. Write it as a list
of arguments, such as `[/path/to/stall-notifier]`. `thebees` passes the alert text on standard input and in
`THEBEES_ALERT_TEXT`, and gives the command 10 seconds to finish. Without an alert command, other platforms show
the status in the CLI and board.


![Room picker](assets/picker.png)

When opened with no `--room`, the picker sweeps rooms idle longer than `THEBEES_ARCHIVE_IDLE_HOURS` (default `6`,
set `0` to disable) that have zero present members, then opens a tabbed view with **Live** (`1`) and
**Archived** (`2`) tabs inside a single Textual app (zero terminal flash when entering or leaving rooms).

- **Tab title:** the terminal tab reads `🐝 <room>`, `🐝 <room> (archived)` or `🐝 thebees` in the picker, and gets its
  old title back on exit if the terminal supports saving titles.
- Highlight a live or archived room to see its roster and recent posts below the table. Each post shows a header and
  up to three wrapped body lines. The newest post is at the bottom. The preview grows with the terminal and hides
  below 22 rows. The roster fits on up to two lines and uses `+N` for members outside that space.
- Live rooms show a working/present count and a `+N` badge for posts added since your last visit.
- **`/` live filter:** press `/` to filter rooms by name or title (`enter` locks the filter, `esc` clears it).
- In **Live** (`1`): `a` archives (when members are present, press `a` a second time to force-archive; `esc` or any
  other key cancels) and `x` then `y` clears (refuses when members are present and prints the exact
  `thebees clear --force` command).
- In **Archived** (`2`): `enter` opens the archived room on a read-only board (messages, roster, usage, and any
  worker logs still on disk), `u` restores it to live, and `x` then `y` deletes the archive permanently.
- Press `?` anywhere (picker or board) for the full keybinding and CLI quick-reference overlay.

### Switch rooms from a board

Press `[` or `]` to open the previous or next room in the picker's live order. Press `r` to search live rooms by
name or title. The list marks your current room and shows presence, unread posts, and last activity. Use the
arrow keys to select a room, `enter` to open it, or `esc` to close the list.

You can use `r` from an archive to return to a live room. The bracket keys apply to live boards.

## Keybindings & mouse

Click any tab, roster card, or post row to select it directly, and use the mouse wheel to scroll roster, posts,
or messages.

| Key | In board | In room picker |
|---|---|---|
| `1`–`9` | Jump directly to active roster unit `#1`–`#9` (switches live log peek too) | `1` Live tab · `2` Archived tab |
| `← → ↑ ↓` / `h j k` | 2D grid navigation in roster, move in posts, or scroll message | Move selection (`↑↓` / `j k`) |
| `tab` | Cycle pane (`roster` / `posts` / `message`) | Toggle Live / Archived tab |
| `/` then `n` / `N` | Search posts with inline highlights (`n`/`N` jumps matches) | `/` filters rooms by name or title |
| `esc` | Close compose / search / log / zoom / thread / filter, or return to picker | Clear search / cancel prompt |
| `m` | Open inline compose bar (`tab` toggles `@selected`/`all`; `@who` or `/to` overrides recipient; `enter` posts as `operator`) | - |
| `l` | Toggle live log peek for selected member (`esc` or `l` closes) | - |
| `g` | Toggle tactical comms map (agent-to-agent flow graph; `esc` or `g` closes) | - |
| `s` then `y` | Stop selected worker (`__SHUTDOWN__` + stop sentinel) | - |
| `d` then `y` | Finish run (same event as `thebees done`). Any other key cancels. | - |
| `c` | Copy selected post body (or selected member's workspace path) to clipboard | - |
| `t` | Isolate `reply_to` thread for selected post (`t` or `esc` clears) | - |
| `a` | Toggle terminal alert bell (rings on questions, crashes, and done) | Archive selected live room (press `a` twice to force when members are present) |
| `enter` | Hide/show full message pane | Open board (read-only for archived rooms) |
| `space` | Expand/collapse selected post inline | - |
| `p` | Cycle sender filter (`esc` clears) | - |
| `f` | Toggle live follow (moving down past the last post turns it back on) | - |
| `z` | Zoom the message pane, or the hive when the roster has focus (`esc` restores) | - |
| `v` | Switch the roster between cards and the hive | Switch tab |
| `O` | Toggle the track Overview panel (`auto` / `on` / `off` in `,` settings) | - |
| `,` | Settings | Settings |
| `o` | Open selected member's `workspace` directory | - |
| `b` | Return immediately to room picker (or Archived tab for archived rooms) | - |
| `u` | - | Restore (unarchive) selected archived room |
| `x` then `y` | - | Permanently clear live room or delete archive (`esc` or any other key cancels) |
| `[ / ]` | Previous / next live room | - |
| `r` | Open the live room switcher | Refresh room lists |
| `?` | Open/close help overlay | Open/close help overlay |
| `q` | Quit | Quit |
