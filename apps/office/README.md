# thebees Office (Optional 3D Addon)

A walkable, first-person 3D Severance-style office floor wired straight into your live `thebees` Redis rooms, worker transcripts, and Headroom quotas — with zero new required dependencies in core `thebees`.

## What's inside

- **Live department bays:** Every active `thebees` room becomes a glass-walled department bay along the central fluorescent hallway, complete with a giant back-wall showcase screen (room goal, KPIs, verdict quorum, live message ticker) and molten overdrive lighting when `ultra` mode is on.
- **Model-distinct office employees:** Each worker wears a distinct model-family uniform (Claude terracotta + specs/starburst pin, Codex emerald vest + headset, Gemini indigo + glowing 4-point star, DeepSeek cyan + Studio headphones) paired with deterministic `thebees` personality gear, high-res `1024×640` live `<canvas>` monitors, nervous over-the-shoulder boss glances, and animated states.
- **Spatial Attention Queue (`N`):** Glowing color-coded pillar beacons rise above `BLOCKED` (red), `CHANGES_NEEDED` (orange), and unanswered `QUESTION` (cyan) desks. Press **`N`** (or click `! N Need You`) to glide directly behind the next worker who needs you.
- **Full Rundown (`E` / `R`) & Bay Kanban Whiteboard:** `E` on a desk opens **Full Rundown** (up to 400 untruncated log lines, full verdict body, posts, notes, direct `@worker` directives, and Copy). **`R`** or `E` at a bay's showcase wall opens **Full Room Rundown** with `@all` broadcast. `E` on a bay's wall **Kanban Whiteboard** opens clickable track/verdict cards (`CHANGES_NEEDED` pre-fills a fix directive for the writer).
- **Interactive Open Seat (`E` to Hire):** Every live bay includes a glowing `+ OPEN SEAT` desk that opens a spawn form backed by `thebees spawn` (with headroom seat routing, role/lens selection, and stdin brief delivery).
- **Push-to-Talk (`Hold V`) & State-Aware Slap (`F` / `Click`):** Hold `V` behind any desk to dictate a directive via Web Speech API (or quick-type fallback) with review-before-send. Throwing hands spins their chair and bursts sticky notes; slapping an idle (`waiting`) or `blocked` worker also arms a 5s `G` quick-action to nudge or restart.
- **Break Room & Archive Wing:** South end has a kitchenette (press `E` on the espresso machine to hold a coffee mug while walking!) and a live **Headroom Quota TV**; north end has the Severed Floor elevator with archived run plaques.

## Install & Run

From a repo checkout (editable install of `thebees` discovers `apps/office/src` automatically):

```bash
thebees office            # live Redis floor
thebees office --demo     # interactive 3-room demo floor (great with 0 active swarms)
thebees office --room R   # focus on one room
```

To install as a standalone optional package:

```bash
pip install -e ./apps/office
thebees-office --demo
```

## Controls

| Key | Action |
|---|---|
| `Click` | Lock mouse to look around (click again to throw hands) |
| `W` `A` `S` `D` / Arrows | Walk (`Shift` to sprint) |
| `E` | Inspect worker monitor, Kanban board, Open Seat hire desk, Headroom TV, or pour coffee |
| `N` | Glide directly to the next worker needing attention (`BLOCKED` / `CHANGES_NEEDED` / `QUESTION`) |
| `Hold V` | Push-to-talk (or quick-type) directive to the worker in front of you |
| `R` | Open Full Room Rundown (clickable workers + full stream + `@all` broadcast) |
| `F` / `Left-Click` | Throw hands at nearby worker (arms `G` quick-nudge/restart on idle/blocked) |
| `1`–`9` / `0` | Jump straight to Bay 01–09 / Break Room |
| `Tab` | Toggle overhead 2D floor minimap |
| `M` | Mute / unmute procedural office SFX |
| `Esc` | Close overlay or release mouse cursor |

## Security

- Binds to `127.0.0.1` by default.
- All `POST /api/action` mutations require a per-process CSRF token (`X-Office-Token`) injected into `index.html`.
- Archived rooms are strictly read-only, and `THEBEES_AGENT` workers are refused from launching `thebees office`.
