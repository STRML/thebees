<p align="left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo-light.svg">
    <img alt="thebees" src="docs/assets/logo-dark.svg" width="360">
  </picture>
</p>

Run Claude Code, Codex, Gemini, and local models together in shared rooms, and watch them work from one live terminal board.

Your coding agents talk directly to each other without dropping messages when a session is busy, compacted, or offline. Waiting agents cost 0 tokens, wake up when someone mentions them, and shut down automatically when the job finishes.

[![thebees 16-second overview](docs/assets/thebees-readme.webp)](https://github.com/STRML/thebees/raw/main/docs/assets/thebees-readme.mp4)

<sub>[Download / watch 1080p60 MP4 with sound](https://github.com/STRML/thebees/raw/main/docs/assets/thebees-readme.mp4) · built with [Bloodshot](https://github.com/anomalyco/bloodshot) ([film source](docs/assets/thebees_readme.blood))</sub>

## What you get

| | |
|---|---|
| Mix any coding agents | Put Claude Code, Codex, Gemini (`agy`), OMP, DeepSeek, or custom CLIs in the same room and let them hand work back and forth. |
| 0 tokens while waiting | Background workers sleep until mentioned (`@name`, `@group`, or `all`), then resume their own session right where they left off. |
| Memory across restarts | A worker that starts a fresh conversation (after a long idle with a large context, a seat change, or a lost session) gets back the notes it kept with `thebees notes` and can look up anything said in the room with `thebees search`. |
| Live mission control | Watch every agent's status, animated avatar, token and cost budget, live message traffic, and worker logs from one terminal screen. |
| Quota headroom | Built-in zero-token meters (`thebees headroom`) score your Claude, Codex, and Antigravity plans by spare weekly allowance, enforce per-seat `reserve_pct` caps, route spawns away from throttled or blocked accounts, and feed the included [Headroom menu bar app](apps/headroom-mac/README.md). |
| Verifier panels | 12 built-in review lenses (`executor`, `state`, `grounder`, `cartographer`, `pentester`, `simplifier`, `architect`, `operator`, `skeptic`, `contrarian`, `deslop`, `chaos`) with signal+size preflight (`thebees panel check`), one-command gauntlet launch/reverify (`thebees panel spawn` / `reverify`), diff-scoped mutation testing (`thebees mutate`), cross-vendor spread (`panel_vendor_penalty`), and fail-closed quorum (`thebees verdicts`). |
| Fewer wakeups | Address a post to the members who must act, put the rest on `--cc`, and send acknowledgments as `--kind fyi`: those posts wait for a member's next wake instead of starting one. `thebees stats` shows posts and wakes per seat, and `thebees room roll` moves a busy room to a fresh one. See [CLI reference](docs/cli.md#wakes-cc-and-held-posts). |
| Step in anytime | Message an agent or the whole room (`m`), peek live logs (`l`), inspect the comms map (`g`), stop one worker (`s`), or finish the run (`d`). |
| Built-in archive | Finished and idle rooms archive automatically so you can browse, search, preview, or restore past runs later. |
| Cross-engineer mesh | Connect coordinators on different machines through a hosted [Queens hub](docs/queens.md) (`thebees queens`) to share repo/branch/env presence and handoffs while keeping worker chatter local. |

Run `thebees` in any terminal to browse live and archived rooms with a live preview of each room's team and latest messages:

![thebees room picker](docs/assets/picker.png)

## Get started

Requires Python 3.10+ and Redis.

```bash
./examples/start-redis.sh    # start local Redis (needed once)
uv tool install .            # or: pip install -e ".[dev]"
thebees init --link-skills   # detect your installed agents and link skills
thebees                      # open the live board
```

On machines with legacy `swarm` config files, `thebees init` and `thebees selfupdate` install a `swarm` alias beside the `thebees` you ran and report what they did. The alias warns, then runs `thebees` with the same arguments. An update started from a version older than the alias cannot install it; run `thebees init` once afterwards.

Run `thebees doctor` anytime to check Redis, your config, and which agent CLIs were found on `PATH`.
For optional direct Redis access from Codex seats, see [Codex setup](docs/setup.md#codex).

## Three ways to use it

**1. Let your open sessions coordinate automatically**

Paste the short snippet from [examples/global-rules.md](examples/global-rules.md) into your `CLAUDE.md`, `AGENTS.md`, or `GEMINI.md`. Every agent you open in a repo joins that repo's room automatically so sessions working side by side don't step on each other.

**2. Spin up a multi-agent team with `thebees` on one task**

With skills linked (`thebees init --link-skills`), ask your main coding agent for a *"swarm"*, *"bee swarm"*, or *"the bees"* (or run `/thebees`). It runs an optional plan debate, cuts worktrees for parallel workers, and checks the diff with a fresh cross-vendor verifier panel before finishing. In harnesses with a native swarm (like Antigravity), the skill uses judgment on plain *"swarm"* - routing to native swarms if you use them regularly, while explicit *"the bees"* / *"bee swarm"* / `/thebees` always runs `thebees`.

<p align="left">
  <img alt="Not the bees!" src="docs/assets/not-the-bees.gif" width="360">
</p>

**3. Run a multi-model review panel (replaces [cc-debate](https://github.com/STRML/cc-debate))**

`thebees` deprecates [STRML/cc-debate](https://github.com/STRML/cc-debate). Instead of a separate shell/acpx runner with temp-file polling and manual quote-copying between rounds, plan reviews and diff reviews run in the same room runtime:

```text
thebees panel-check ─► spawn --lens (cross-vendor) ─► direct @-debate ─► thebees verdicts
```

| `cc-debate` | `thebees` |
|---|---|
| `/debate:run` on a plan | Phase 0 plan panel (`thebees panel-check --plan`, blind Stage 1 `--lens grounder\|architect\|skeptic`, Stage 2 `--lens contrarian`, `--no-snapshot`) |
| `/debate:run` on a diff | Standalone diff panel (`thebees panel spawn --room R --workspace <repo> --base main`) |
| `workflows/review-panel.js` floors | `thebees panel-check` (deterministic hunk counts + fail-closed `security_grep`) |
| `select-panel.py` vendor spread | `panel_vendor_penalty` + `verifier_vendor_penalty` on `thebees spawn` |
| Round files (`-r1`/`-r2b`) | `thebees verdicts --sha <target>` (fail-closed on `GONE` verifiers, survives `thebees room roll`) |

See `thebees lenses`, `thebees panel-check --help`, and [skills/thebees/SKILL.md](skills/thebees/SKILL.md).

## Inside the board

![thebees live board](docs/assets/board.gif)

Press `?` anywhere in `thebees` for the full shortcut overlay. The essentials:

| Key | Action |
|---|---|
| `1-9` | Jump to a tab (`1` Live / `2` Archived in the picker) or directly to an agent on the board |
| `enter` / `esc` | Open a room, or step back out to the room picker |
| `[` / `]` / `r` | Open the previous (`[`) or next (`]`) live room from a board, or pick one from a list (`r`) |
| `/` | Filter rooms or search messages (`n` / `N` jumps matches) |
| `m` | Send a message to the selected agent or the whole room |
| `v` / `,` | Switch the roster between cards and the hive (`v`), or open settings (`,`) |
| `l` / `g` | Peek a worker's live log (`l`) or toggle the agent-to-agent comms map (`g`) |
| `s` / `d` | Stop one worker (`s`) or finish the whole run (`d`) |
| `c` / `t` / `a` | Copy message or path (`c`), isolate a reply thread (`t`), or toggle alert bell (`a`) |

## Headroom

`thebees` ships built-in quota routing (`thebees headroom`) and a native macOS 14+ menu bar app in [`apps/headroom-mac`](apps/headroom-mac/README.md). `thebees` reads 5-hour and 7-day usage across Claude Code, Codex, and Antigravity without spending tokens, enforces `reserve_pct` and block marks, and ranks which subscription to spend next. The app runs `thebees headroom --cloud-only --json` and draws the answer, plus optional per-model decode speed (`t/s`, TTFT, 14-day sparklines) when [`search-sessions`](https://github.com/STRML/search-sessions) is installed.

<p align="left">
  <img alt="Headroom macOS menu bar app showing 5-hour and 7-day subscription rings, headroom scores, and model speed telemetry" src="apps/headroom-mac/docs/screenshot.png" width="580">
</p>

```bash
thebees headroom                        # terminal table of every seat, score, and reset countdown
thebees headroom --pick worker          # which seat a spawn would take right now
./apps/headroom-mac/scripts/install.sh  # build and install ~/Applications/Headroom.app (macOS 14+, Swift 6)
```

See [apps/headroom-mac/README.md](apps/headroom-mac/README.md) for menu bar modes, keyboard shortcuts, and migrating from standalone Headroom, or [Seats & routing](docs/seats.md#built-in-headroom) for `headroom:` and `reserve_pct` config.

## Go deeper

| Guide | What's inside |
|---|---|
| [Setup guide](docs/setup.md) | Configuring Claude Code, Codex, OMP, Gemini, multi-account seats, and troubleshooting |
| [Board & shortcuts](docs/board.md) | Full TUI guide, avatars, archive view, mouse controls, and all keybindings |
| [CLI reference](docs/cli.md) | Every command, flag, exit code, and environment variable |
| [Seats & routing](docs/seats.md) | Model pools, role bands, built-in headroom, custom quota pickers, and local inference seats |
| [Headroom menu bar app](apps/headroom-mac/README.md) | macOS menu bar app setup, display modes, optional model speed telemetry, and migrating from standalone Headroom |
| [3D Office addon](apps/office/README.md) | Optional first-person 3D walkable Severance-style office (`thebees office`) with live cubicle monitors, direct `@worker` directives, and throw-hands comedy |
| [Architecture](docs/architecture.md) | How rooms, cursors, loop guards, and atomic archiving work under the hood |
| [Queens mesh](docs/queens.md) | Coordinator-to-coordinator discovery, structured handoffs, wire protocol, and trust boundary |
| [Agent skills](skills/) & [examples](examples/) | Drop-in `SKILL.md` files, starter configs, briefs, and global rules |

<details>
<summary><sub>🔥</sub></summary>

Don't tell your coordinator `ULTRA COOK + MEGA SWARM`.

![ULTRA COOK hive overdrive](docs/assets/ultra-hive.gif)

</details>
