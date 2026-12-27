# thebees Office (Optional 3D Addon)

A walkable, first-person 3D Severance-style office floor wired straight into your live `thebees` Redis rooms, worker transcripts, and Headroom quotas — with zero new required dependencies in core `thebees`.

## What's inside

- **Live department bays:** Every active `thebees` room becomes a glass-walled department bay along the central fluorescent hallway, complete with a giant back-wall showcase screen (room goal, KPIs, verdict quorum, live message ticker) and molten overdrive lighting when `ultra` mode is on.
- **Stylized office employees:** Each worker sits at a cubicle with deterministic appearance and `thebees` personality accessories (`specs`, `beanie`, `scarf`, `halo`, `bow`, golden `crown` for coordinators, chef toque in `ultra` mode), live streaming `<canvas>` monitors reading `<state_dir>/<room>/<agent>.log`, and animated posture (`working`, `waiting`/slacking on phone, `blocked` with red partition beacon, `retired` banker's box).
- **Nervous boss glance:** Walk up behind any cubicle and the employee swivels their head to stare nervously up at you. Catch a `waiting` worker scrolling their phone and they panic-snap back to typing.
- **Inspect & micromanage (`E`):** Opens the `FEED ONLINE` overlay (`A`/`D` cycles live terminal, posts/reports, and notes) with a direct `@worker` directive bar plus explicit **Nudge**, **Restart**, **Toggle Ultra**, and confirmed **Stop Worker** buttons.
- **Throw hands (`Left-Click` / `F`):** Alternating first-person slap/bonk with chair spin, shocked reaction, flying sticky notes, and procedural Web Audio SFX. Safe by default (visual comedy only); opt in via the checkbox inside Inspect if you also want slaps to send a real `@worker` nudge to Redis.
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
| `E` | Inspect worker monitor, Headroom TV, or pour coffee |
| `F` / `Left-Click` | Throw hands at nearby slacking worker |
| `1`–`9` / `0` | Jump straight to Bay 01–09 / Break Room |
| `Tab` | Toggle overhead 2D floor minimap |
| `M` | Mute / unmute procedural office SFX |
| `Esc` | Close overlay or release mouse cursor |

## Security

- Binds to `127.0.0.1` by default.
- All `POST /api/action` mutations require a per-process CSRF token (`X-Office-Token`) injected into `index.html`.
- Archived rooms are strictly read-only, and `THEBEES_AGENT` workers are refused from launching `thebees office`.
