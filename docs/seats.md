# Seats, role bands & quota routing

Copy [examples/config.yaml](../examples/config.yaml) to `~/.config/thebees/config.yaml` (or point `THEBEES_CONFIG` at it).
Without a config file, built-in default seats (`claude`, `codex`, `omp`, `agy`, `cmd`) apply and `--harness` selects
one directly.

## Harness adapters

| Seat `kind` | First wake | Subsequent wakes | Notes |
|---|---|---|---|
| `claude` | `<launcher> -p --output-format stream-json --verbose --session-id <uuid>` | `--resume <uuid>` | `launcher` can point at multiple accounts (`[env, CLAUDE_CONFIG_DIR=..., claude]`). For read-only roles (`verifier`, `verifier-lite`, or `writes: false` — even without `config.yaml`), strips `Edit`, `Write`, and `Bash(gh:*)` from `--allowedTools` and appends `--disallowedTools Edit Write Bash(gh:*)` |
| `codex` | `<launcher> exec --json -s workspace-write` | `exec resume <thread>` | The launcher defaults to `codex`. The worker auto-posts the final answer when the sandbox blocks Redis. With user approval, `thebees init --codex-rule` allows `send`, `poll`, `state`, `tail`, `roster`, `wait`, `search`, and `notes` outside the sandbox without review. [Codex setup](setup.md#codex) |
| `omp` | `omp -p --mode json --session-dir <dir>` | `-c` in the same dir | Parses `turn_end` usage and USD cost. Takes a `launcher`, such as `[omp, --profile, local]`. **Caution:** `omp` seats are unsandboxed and should not be used for untrusted external PRs |
| `agy` | `agy --sandbox --mode plan --disable-slash-commands --output-format json --model MODEL --print=<prompt + snapshot>` (60 KB snapshot cap; 120 KB argv cap) | Fresh snapshot each wake (no `--resume`) | Read-only (`writes: false` by default, `tools: false` unless `tools: true` or `writes: true`): `--mode plan` denies file/command tools and `--sandbox` blocks workspace writes at the OS sandbox layer; worker posts `response` (or promotes trailing `VERDICT:` lines to `kind="verdict"`). Pass `--no-snapshot` to `thebees spawn` to skip the snapshot on plan reviews. With `writes: true`, runs `--dangerously-skip-permissions` and resumes with `--resume` |
| `cmd` | Any executable (`command:` or `THEBEES_SEAT_CMD`), prompt on stdin | Same | Optional JSON usage lines on stdout |

Claude reports cost, and Codex and agy report tokens, as a running total for the session. `thebees worker` saves the last total
in `<state_dir>/<room>/<agent>.usage` and records only the difference. When a `cmd` seat prints several `total_cost_usd` lines in one turn, the last one counts.

If a resumed session fails with a missing-session error, `thebees worker` drops the stale session file and retries fresh
with a note giving the seat a `thebees tail --room ROOM -n 20` command.

## Default roles and models

[examples/config.yaml](../examples/config.yaml) ships these bands, with each model at its vendor's API-default effort, which is
also how ratings are read. Never use `xhigh` or `max` unless you mean to pay for it. `thebees init` writes the cheapest subset
that lets any one detected harness fill the `worker`, `deep`, `verifier` and `verifier-lite` bands (Claude and Codex also fill `simple`).

| Role | Band | Models, by index |
|---|---|---|
| `simple` | 24 to 40 | `claude-haiku-5-5` 30 (claude, medium), `gpt-*-terra` 38 (codex, medium) |
| `worker` | 41 to 55 | `gemini-helium-high` 51 (agy, read only), `claude-sonnet-5-6` 54 (claude, medium), `gpt-*-sol` 55 (codex, medium) |
| `deep` | 56 to 62 | `gemini-4-neon-high` 58 (agy, read only), `claude-opus-5-6` 60 (claude, medium), `gpt-*-astra` 61 (codex, medium) |
| `verifier` | 56 to 62, read only allowed | the `deep` models |
| `verifier-lite` | 48 to 55, read only allowed | `gemini-helium-high` 51 (agy, read only), `claude-sonnet-5-6` 54, `gpt-*-sol` 55 |

Use `verifier-lite` for routine PR verification and `verifier` for money, security, concurrency or a disputed finding. A
Claude-only, Codex-only, or agy-only install fills `verifier-lite` with Sonnet, Sol, or `gemini-helium-high` (51), while
`gemini-4-neon-high` sits at 58 in `deep` and `verifier`.

The `index` values are placeholders that fit the bands. Replace them with the ratings you trust. Opus sits in the
`deep` and `verifier` bands so a Claude-only install can fill them. Name every role you spawn, and every role in `local.roles`,
under `roles:`. A role with no band cannot pick a seat.

## Automatic seat selection

When `thebees spawn` runs without `--harness`:

1. **Role band filter, capability check & explicit preferences:** `roles.<role>: {min, max, writes, prefer}` selects models whose numeric `index` lies inside `[min, max]`.
   Roles with `writes: true` (the default) skip read-only seats (`writes: false`). Even without `config.yaml`, `verifier` and `verifier-lite` are always treated as read-only (`is_readonly_role`). A model entry may also list `roles: [verifier, ...]` to restrict automatic picks to those roles; unknown role names are a config error, and explicit `--harness` or `--model` ignores it.
   Optional `prefer: [seat_or_model, ...]` on `roles.<role>` or on a top-level `lenses.<lens>` entry (e.g. `lenses: {deslop: {prefer: [omp-studio]}}`) prioritizes matching seats or models before normal headroom ranking (explicit `--harness` or `--model` ignores `prefer`):
   - **Priority order & fallback:** lens entries take precedence over role entries. Within healthy (`METERED`) candidates, earlier `prefer` matches win — including over `verifier_vendor_penalty` and `panel_vendor_penalty` — and fall back automatically when down, full, throttled, blocked or `FAILED`.
   - **Local admission:** naming a local seat (or a role-allowed model it serves) in `prefer` admits only that local seat/model for that lens or role even outside `local.roles` / `local.below`, falling back to cloud when down or full.
   - **Band waiver:** naming a specific model in `prefer` waives the role's `[min, max]` band for that model (still honoring `writes`, `tools`, `roles`, blocks and throttling); naming a seat keeps its normal band.
   Seats also carry a `tools: true|false` capability (optional boolean override on the seat config; defaults to `False` for read-only `agy` with `writes: false`, `True` otherwise). When `--lens` requires `needs_tools`, tool-less seats are excluded across cloud, local, and `headroom` selection (and explicit `--harness` on a tool-less seat exits `2`).
2. **Quota headroom:** If `picker` is configured, `thebees spawn` runs it (20s timeout) and reads the last JSON line. With no
   `picker` and a `headroom:` section, `thebees` computes the scores itself (see [Built-in headroom](#built-in-headroom)). The
   picker prints, for example:
   ```json
   {"claude": 16.2, "codex": 4.0, "agy": null}
   ```
   A seat with `null` competes at `unknown_score` (default `0`), as a seat the picker cannot score counts as neutral. A seat
   whose meter failed (`"failed"`) is the one lower tier: eligible, but behind every other seat, so no number a penalty or a
   weight produces can lift it over one. The higher score wins, after the [Pareto dock](#ratings); `"throttled"` excludes
   the seat, and `"reserved"` excludes it even when it is the only one left. Ties go to the higher model `index`. Every score that reaches a pick, the picker's included, must be a finite
   number that is not `true` or `false`, `"throttled"`, `"reserved"`, `"failed"` or `null`. Anything else counts as `"failed"`, with one line
   on stderr naming the seat. A picker that times out, exits non-zero or prints something other than a JSON object as its last
   line fails the spawn.
3. **Pool spread penalty:** Cached quota readings do not move between rapid spawns. Under a per-room Redis lock
   (`thebees:lock:spawn:<room>`), each live non-retired member in the room docks its seat's `pool` by `spread_penalty`
   (default `10`). Seats sharing one subscription set the same `pool` name so they share the penalty. Respawning a dead
   member does not count its own previous seat against itself.
4. **Vendor diversity:** Each candidate's vendor comes from its model name (`claude-*` is `anthropic`, `gpt-*` is `openai`,
   `gemini-*` is `google`), else the seat's `kind`; local seats (`local: true`) are their own vendor (`local`).
   - **Cross-vendor verification (`verifier_vendor_penalty`, default `15`):** when a read-only role (`writes: false`) is
     spawned with `--track T`, each candidate whose vendor wrote on track `T` in this room (any worker member on that track,
     live or retired) loses `verifier_vendor_penalty` points. It is a dock, not an exclusion: headroom remains the primary
     signal, so a much healthier seat still wins when the headroom gap exceeds the dock.
   - **Cross-verifier panel spread (`panel_vendor_penalty`, default `15`):** when a read-only role is spawned, each candidate
     whose vendor already has live non-retired read-only verifiers on the same track (`(member.track or "") == (track or "")`)
     loses `panel_vendor_penalty` points per peer verifier using the same anti-double-dock pool math as `spread_penalty`
     (`penalty * other_pool + max(0.0, penalty - spread) * same_pool`, with `same_pool = 0` for local seats).
   - **Mixed workers (`vendor_penalty`, default `5`):** when a writing role is spawned, each candidate loses `vendor_penalty`
     points per live working member of its vendor in the room. Applied after `spread_penalty`, same-vendor seats sharing one
     pool are not docked twice for the same member.
   - **Tier order & turning it off:** seats with non-negative headroom (`METERED`, `score >= 0`) always outrank over-pace
     seats (`OVERPACE`, `score < 0`), which outrank `FAILED` and `OVERDUE`. Vendor docks never move a candidate across tiers
     (so diversity never pulls an over-pace seat ahead of a seat with positive headroom) and never push cloud headroom below
     `local.below`. Member vendors are read in the existing room load scan, never as an extra read under a lock. Set
     `verifier_vendor_penalty: 0`, `panel_vendor_penalty: 0`, and `vendor_penalty: 0` to turn vendor diversity off.

## Built-in headroom

Add a `headroom:` section (a bare `headroom:` with no keys counts) and `thebees` scores each seat without an external script. A configured `picker` still wins.
The `headroom` skill (linked as `thebees-headroom` by `thebees init --link-skills`) walks you through the setup.

```yaml
headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 10}
seats:
  claude: {kind: claude}                      # meter: claude, from the kind
  claude-work:
    kind: claude
    launcher: [env, CLAUDE_CONFIG_DIR=/path/to/.claude-work, claude]
    weight: 0.5                               # a shared plan: choose it last
    reserve_pct: 80                           # keep 80% of its week for your own use
  omp: {kind: omp, meter: claude, account: claude-work}
  tool: {kind: cmd, meter: {command: [my-quota-script, --seat, tool]}}
models:
  - {model: claude-fable-5-2, index: 60, seats: [claude, claude-work], limit: fable}
```

A seat scores the share of its long window that would go unused at reset at a usual pace: `free% - daily_pct * days
left`. A seat that is ahead of pace scores low or below zero. A window with under `floor_pct` free makes the seat
`throttled`. Windows shorter than a day only gate. A seat that has no data, such as a meter nobody set up, scores `null`. A meter that failed, timed out or printed junk scores
`"failed"` with a note. Spawn scores a `null` seat at `unknown_score` and puts a `"failed"` seat behind all the others, so a failed seat stays eligible but
picks last, and it never sets the cost line for the others. A `weight` scales a positive score down and a negative one further down.

`reserve_pct` on a seat, a number from 0 to below 100, keeps that percent of its long window out of reach of spawns:

- At or under the reserve the seat scores `"reserved"`. This is checked before the reached limit and the floor. A `"throttled"`
  seat with an overdue block mark can still be tried when it is the last one left. A `"reserved"` seat never is.
- Above it the seat scores only the spendable part: `(free% - reserve_pct) - daily_pct * (100 - reserve_pct) / 100 * days left`.
- Every seat that reads the same account keeps the largest `reserve_pct` any of them sets. Once one of them reads the reserve as
  reached, all of them score `"reserved"`, even one whose own cache is older and shows more left.
- A `reserve_pct` at or under `floor_pct` does nothing, and named limits (`limit: fable`) are scored without it.
- It needs a built-in meter with a window of a day or longer. A `picker` or a command meter opts in by printing `"reserved"` for
  a seat, and a `picker` also for a `seat:limit`. An explicit `--harness` is not a pick, so it still starts the seat.

A model entry may name a per-model limit with `limit:` (such as `{model: claude-fable-5-2, limit: fable}`). When the seat reports
that named limit (emitted as `seat:limit` in `--scores`), that model uses the tighter of the seat score and the named limit score,
so a Fable limit near zero throttles only Fable while leaving other models on the same Claude account usable.

| Meter | Reads | Needs |
|---|---|---|
| `claude` | The newer of the status line JSON (`session`) and a saved live read (`live`) from `<launcher> -p /usage --setting-sources '' --strict-mcp-config` (zero tokens, no model turn), refreshed when older than `refresh_minutes`. Uses `account:`, `CLAUDE_CONFIG_DIR` in `launcher`, or a `claude-*` launcher name. Also reads Fable's own weekly limit | `claude` on PATH (and optionally `thebees headroom tee` in the status line for in-session updates) |
| `codex` | The newer by timestamp of the newest `rate_limits` across `$CODEX_HOME/sessions` rollouts (`session`) and a saved live read (`live`) from `<launcher> app-server` (`account/rateLimits/read`, zero tokens), refreshed when older than `refresh_minutes`. An out-of-credits or `ordinaryUsageAllowed: false` reading throttles the seat, and a later reading recovers it. A reached limit is judged only by the windows of the reading that reports it. A named limit (`primary` or `secondary`) stands until its own window has rolled, and with no usable window of its own it stands until a newer reading clears it. Windows borrowed from an older reading only draw the bars | Nothing |
| `agy` | `agy usage --json` (falling back to `-p /usage --output-format json` / `-p /quota`), cached for five minutes per command, so seats that run different agys never share a reading. `meter: {agy: "Claude and GPT models"}` reads another pool | Nothing |
| `{command: [...]}` | The last line the command prints: a JSON number, `null`, `"throttled"` or `"reserved"` | A command that exits 0 |

Live readings are refreshed when the newest reading is older than `headroom.refresh_minutes` (default `10`; `0` turns live
reads off for Claude, Codex, and agy, including explicit refreshes). A newer status line or rollout always wins over an older live read, while keeping any
named model limits (such as Fable) from the live cache; when a model entry names such a limit, the live file's own age counts too so
Fable does not go stale while the status line stays fresh. Saved live reads live under `<state dir>/.headroom/`, written atomically
with mode `0600` and shared by every process on the machine. A non-blocking per-account lock ensures only one process refreshes at a
time; concurrent callers keep using the cached reading. A failed live read keeps the old reading, records a note, and is not tried
again for 60 seconds. Each live read is bounded to 8 seconds and 256 KB of stdout inside the 12 second `METER_DEADLINE`, kills its
process group and removes its scratch folder on exit, overflow or timeout, never runs for a local seat, and never runs under a spawn
lock.

Each seat uses the meter of its kind unless `meter:` says otherwise. `omp` and `cmd` seats have none by default. A local
seat ignores `meter` and scores by free slots. A reset that has passed reads as a fresh window and is marked `rolled`.
A value a meter reports that cannot be read is a failed meter: a reset or percent that is not a finite number, a reset far
past or far ahead, a window that is not a table, and for agy a percent that is not a number or a reset that is not a time. A
window of no sensible length, or one with no used percent, is no data. A reset that is missing or null, or that agy prints as
1970, is a window that has not started. A score that is not finite after the weight is applied, such as `1e308` with `weight: 2`, is a failed meter. Meters
are read together under one 12 second deadline, and a meter that is late is a failed one: its process group is killed and its
scratch folder removed before the read returns, so it leaves nothing behind. The same happens when `thebees headroom` is stopped by
SIGTERM (exit `143`), SIGINT or SIGHUP, and no failure is remembered. A hung agy holds up only seats that run the
same agy command. A meter command gets no stdin. A failed `agy` quota probe or meter command is remembered for two minutes and not run again in that time.

Spawn reads the scores before it takes any lock, and runs only the meters of seats that serve a model in the role's band and may take its work, so a read-only seat is not read
for a role that writes. A slow meter or picker never holds a lock. That holds in every room mode except local-only, where the picker never
runs. If a room's mode changes while a spawn waits, so that it needs scores it did not read, the spawn leaves the locks and
reads them first. Load and free slots are still read under the locks. `weight` must be a finite number above 0, and
`unknown_score` and `spread_penalty` must be finite, with `spread_penalty` not negative.

### JSON for the Headroom app

`thebees headroom --json` prints one object. The Headroom menu bar app draws its `accounts`, and scripts can keep reading `seats`.

| Flag | Effect |
|---|---|
| `--cloud-only` | Leaves out local seats. Nothing connects to Redis or probes a local server |
| `--refresh` | Reads every cloud seat live first, with the locks of `thebees headroom refresh`, then prints the same object |

Both flags shape the report only. With `tee`, `detect`, `refresh` or `--pick` they exit `2`.

| Key | Holds |
|---|---|
| `schema` | `1`. It changes only when a key is removed, renamed or changes type |
| `now` | The epoch second every age and countdown is measured from |
| `config_path` | The absolute path of the config file in effect, whether or not it exists |
| `configured` | `true` when `config_path` exists on disk, `false` when running on built-in defaults |
| `daily_pct`, `floor_pct`, `refresh_minutes` | The `headroom:` settings in effect |
| `best` | The `id` of the account with the highest score that is ready and not blocked, or `null` |
| `vendors` | `[{vendor, account_id}]`: the account that stands for each vendor. That is its best ready account, else its least used, else its first |
| `accounts` | One row per metered cloud account, vendors together. A failed meter keeps its row, and a seat with no meter has none |
| `seats` | Each seat's reading as before, plus its `account_id` and `resets_at` on every window and limit |

Seats that read the same account share a row: `seats` names them, and `seat_scores` has each one's `score`, `state`, `reason`,
`weight`, `reserve_pct` and `blocked`. A row's `score` is a number, or `null` unless its `state` is `ok`:

| `state` | `reason` |
|---|---|
| `ok` | `null` |
| `throttled` | `reserve`, `limit` or `floor` |
| `failed` | `meter_failed` |
| `unknown` | `no_data` |

`blocked` is separate from `state`: every seat on the account has a block mark that is not overdue. `busy` means another process
holds the refresh lock, so the row shows the cached reading. `refresh_failed` means the last live read of one of the seats failed. The
row can still be `ok` on its cached windows, and `note` says what failed. `reading_at` is the unclipped epoch timestamp of the reading
(`null` when there is none), alongside `age_s` (clipped at `>= 0`). `note` is for people to read.

`command` opens the account by hand, or is `null` when there is no command to show. It names only the login:
`CLAUDE_CONFIG_DIR=~/.claude-work claude`, `CODEX_HOME=~/.codex-work codex`, a bare `claude-*` wrapper, or a one-word agy command. The
default login prints as `env -u CLAUDE_CONFIG_DIR claude` or `env -u CODEX_HOME codex`, so it opens even where the terminal exports
another one. Other variables and flags of a launcher are left out, since they may hold a credential.

The `id` is the meter and the login behind it: `claude:<account>`, `codex:<CODEX_HOME>` with the home directory as `~`,
or `command:<seat>`. An agy id ends in the meter's pool, such as `Gemini Models`, and starts with one of these:

| `id` | When |
|---|---|
| `agy:default:<meter pool>` | The command is a bare `agy` |
| `agy:cmd-<hash>:<meter pool>` | Any other command, as the first 12 hex digits of its SHA-1, so the words never appear |
| `agy:pool-<hash>:<meter pool>` | Seats that share a `pool:` run different commands, hashed to 12 hex digits |
| `agy:invalid-<hash>:<meter pool>` | A malformed `command` config on an agy seat, hashed to 12 hex digits |

A `command` on an agy seat must be a non-empty list of strings.

### Commands

| Command | Shows |
|---|---|
| `thebees headroom` | A table of every seat: kind, meter, score, age, source (`session` or `live`), windows (including Fable's weekly limit) and notes. `--json` prints the same data |
| `thebees headroom --scores` | One JSON object of seat scores (plus `seat:limit` for named model limits), in the format a `picker` prints |
| `thebees headroom --pick ROLE [--room R] [--track T] [--lens L]` | The seat a spawn would take for the role now, from the same scores (a configured `picker` included). With `--room` or `--track`, uses that room's load, local mode and vendor diversity (`verifier_vendor_penalty`, `panel_vendor_penalty`, `vendor_penalty`) just as `spawn` does; with `--lens`, applies lens role validation/promotion and `needs_tools` filtering; without them, picks with no room load and no room mode |
| `thebees headroom refresh [--if-older MINUTES]` | Refreshes every cloud seat's live cache (for a timer or worker to call; `--if-older` skips fresher readings). Exits `0` with one line per seat (`--json` for JSON) |
| `thebees headroom detect [--json]` | Harnesses on PATH, Claude config directory names, whether Codex has a model catalog, and which usual local servers answer |
| `thebees headroom tee [--account NAME] -- CMD...` | Saves a status line's JSON, then runs `CMD` |

`detect` only reads and does not follow redirects. It asks `/v1/models` on 127.0.0.1 at ports 1234 (LM Studio), 11434 (Ollama), 8080 (llama.cpp),
11234 (mlx-serve) and 8012 and 8000 (oMLX), together, with one-second timeouts, and lists the model ids it gets.

### Feeding the claude meter

Claude Code writes the plan's rate limits into the JSON it sends to your status line command, and runs that command
with `/bin/sh -c`. `tee` runs what it is given without a shell, so wrap the whole command as shell text: put it inside
`sh -c '...'`, and write each single quote in it as `'\''`.

```json
"statusLine": {"type": "command", "command": "thebees headroom tee -- sh -c '<your status line command>'"}
```

Without the `sh -c`, an environment prefix (`NO_COLOR=1 cship`), a compound command (`a; b`) or `input=$(cat)` would run
in the wrong place. A command with no shell syntax, such as `cship`, can go after `--` as it is.

`tee` saves only the `rate_limits` of that JSON, readable by you alone, to `<state dir>/.headroom/claude/<account>.json`.
Then it runs your command with the same stdin and passes its output and exit code through. A stop signal (`SIGTERM`,
`SIGINT` or `SIGHUP`) that reaches `tee` is passed to your command. The account is `--account`, else the name of
`CLAUDE_CONFIG_DIR`, with any leading dot dropped, so `.claude-work` is `claude-work`. A seat's `account:` is read the same way. A command that is missing exits `127` with no output. A cache that cannot be written, or input that
is not JSON, never changes what your status line prints.

## Recover a blocked seat

Cloud seats can enter **blocked** when a structured error reports exhausted credits, an authentication failure,
or a disabled plan. Local seats report these errors as ordinary crashes.

When a cloud seat enters **blocked**, the worker posts the reason to its coordinator. An explicit `pool`
groups cloud seats using the same billing account. A missing or null `pool` uses the seat name. Cloud seats
with the same resulting pool name share their billing mark. Use different pool names for different accounts. Authentication marks apply
to one seat, and plan marks apply to one model on that seat. The worker keeps pending posts until work resumes.

To clear a block after restoring the account, run `thebees unblock SEAT`, where `SEAT` is the name in your
config. This clears the seat's authentication and model marks and its billing pool mark. `thebees doctor` and
`thebees headroom` show the reason for each mark.

When a retry is due and work is queued, one worker at a time can try the pending posts with its configured
model in its existing workspace. A fatal result keeps the posts queued and doubles the delay up to the cap.
Any other result clears older matching marks and advances the cursor as usual. An idle worker waits for work
while the mark ages out. When a mark is overdue by more than its delay, automatic selection considers that
seat after unmarked seats, including seats whose meters failed.

For a Codex billing block, the worker first asks the seat's app server whether the account allows ordinary
usage. The check uses the seat's launcher and credentials and takes up to eight seconds. If the account
confirms depletion, the worker delays the queued turn. If the account confirms access or cannot give a
definitive answer, the worker tries the queued turn. Codex billing retries start after five minutes and cap
at 15 minutes. Other blocks start after 15 minutes and cap at two hours. Set `THEBEES_BLOCK_PROBE_SECS` to
override the initial delay. If the worker cannot save a mark, it waits locally before trying again.
When an account check or a successful turn clears a Codex billing mark, a depletion reading from before
that recovery no longer throttles the seat.

### Optional failover (`failover: true`)

Automatic failover is off by default (`failover: false`). Set `failover: true` at the top level of `config.yaml` to move a
blocked worker to another seat in the same role band automatically:

- When a worker enters **blocked** on a mark that is not overdue, and it was spawned by role (without `--harness` and without
  `--model`), it runs the same automatic pick `thebees spawn` makes (role band, headroom, block marks, vendor diversity docks,
  and the room's local mode) for its role and track, with scores prefetched outside every lock.
- If the pick chooses a different seat, `thebees` respawns the member on that seat under the same id, workspace, role, groups,
  track and `THEBEES_BASE`, re-sends its newest brief (if already behind its cursor) while keeping its unread mail, drops any
  old session on the new seat so it starts fresh with the catch-up note (brief and recent own posts), and posts one line to
  the coordinator: `<id> moved from <old-seat> to <new-seat>: <reason>`.
- The old worker exits cleanly only after the replacement worker has taken over the pid lock and started; if the respawn
  fails, the old worker rolls back, posts why, and stays blocked. `thebees roster`, the board, and stall detection immediately
  show the new seat and no longer count the member as blocked.
- **No ping-pong and pinned seats:** If the pick is the same seat or no seat qualifies, the worker stays blocked as usual. A
  member fails over at most once per hour; a second block within the hour stays blocked. Local-only rooms pick only local
  seats; a cloud worker that cannot move retires under the local-only rule. Members spawned with `--harness` or `--model` never fail over.

## Worker wake and session settings

A few top-level settings in `config.yaml` trim redundant token spend across long-lived workers:

- **`cold_minutes` (default `60`) and `cold_context_tokens` (default `150000`):** When a cloud worker has been idle longer than `cold_minutes` (past the 1-hour prompt cache lifetime) and the largest single model call of its last turn exceeded `cold_context_tokens`, its next wake starts a fresh session instead of paying a cold cache rewrite. The fresh prompt includes the catch-up note with the reason, the member's newest brief from the room (bounded at 20,000 characters, or a one-line note when no brief was found in the scan), its last few posts, its `thebees notes`, the `thebees search` and `thebees thread` commands for looking further back, the path of the old Claude transcript or omp session directory when it is on disk, and the new mail; workspace files on disk are untouched, and the old session and context record are kept until a fresh turn succeeds and yields its session (so a failed or interrupted rotation retries fresh with the same prefix). Peak single-call context is read from Claude `stream-json` assistant usage and `omp` `turn_end` usage; `codex` and `agy` report only cumulative totals, so their sessions are left alone. A worker that moves seats, or whose session cannot be resumed, gets the same notes and search commands. While a session's last turn is over `cold_context_tokens`, each wake asks it to update its notes before the turn ends. Setting either value to `0` turns cold rotation off, and that reminder with it. Blocked retries (outside an active cold rotation), cut-off turns being resumed, and local seats keep their session.
- **`compact_tokens` (default `400000`), `idle_compact_tokens` (default `120000`), and `idle_compact_seconds` (default `3600`; `0` disables any setting):** Bounds active session context across cloud harnesses (`omp`: `--config` overlay setting `compaction.thresholdTokens` and `modelThresholdsEnabled: false`; `claude`: `--autocompact <tokens>` when `>= 100000` and not already in `claude_flags`; `codex`: `-c model_auto_compact_token_limit=<tokens>`). Idle compaction is `thebees`'s, not omp's: the overlay sets `compaction.idleEnabled: false`, because a headless `omp -p` turn is alive only while it works or waits on its own background jobs, so omp's timer fired mid-turn. Instead, when an `omp` worker wakes after `idle_compact_seconds` with no turn running since its last one ended, and that turn's largest model call exceeded `idle_compact_tokens`, `thebees` runs `/compact` on the session before resuming it. omp prints no usage for a compaction, so each turn `thebees` reads the compaction `model_usage` entries omp journals in the session file, adds the ones it has not counted yet to that turn's usage, and records which it counted in the member's Redis hash in the same write. Google and Anthropic prompt caches last about an hour, so the default waits until the cache is gone anyway. Local seats (`local: true`) skip these so smaller local context windows keep their own compaction limits.
- **`coalesce_seconds` (default `3`, `0` turns it off):** After the first post arrives for an idle worker, it drains entries up to the stream head (capped at 100 posts and 200 KB per wake: over the cap, the wake keeps the newest brief and direct posts newest first up to the cap, adds a one-line omission summary pointing at `thebees tail` / `thebees inbox`, and advances the cursor to the head; under the cap nothing changes) and waits until `coalesce_seconds` pass with no new mail for it, capped at 10 seconds in total, before starting one wake. A `stop`, a coordinator `done`, or a `local only` switch ends the wait immediately; `thebees wait` is not affected.
- **`worker_idle_hours` (default `8`, `0` turns it off; env override `THEBEES_WORKER_IDLE_SECS`):** Automatically retires and exits a worker after `worker_idle_hours` with no active wake (including workers stuck `blocked` on failing retries). The inactivity clock survives in-place code/config reloads (`os.execv`), clears the worker's presence key and `.pid` lock on retirement without posting to the room stream, and lets idle-room auto-archiving (`THEBEES_ARCHIVE_IDLE_HOURS`) reclaim abandoned rooms.
- **`thebees send --doing TEXT`:** Updates the sender's `doing` status on the roster in the same call as posting, avoiding a separate `thebees state` turn. Refuses senders that are not members of the room (creating no hash), does not change `state`, and keeps all `send` refusals as they are.

### Held posts and verdicts

- **Held posts:** A post that does not wake a worker (`--cc`, kind `fyi` or `ack`) stays unread and arrives with the worker's next real wake. The wake prompt lists the waking posts first, then a section "Also for you, no reply needed (cc, fyi and ack posts held since your last wake)". When one wake holds several verdicts from the same sender on the same SHA, it shows only the newest. See [Wakes, cc and held posts](cli.md#wakes-cc-and-held-posts).
- **Addressing rule in the worker prompt:** Every worker is told to keep `--to` to members who must act, use `--cc` for members who only need to know, and send acknowledgments and status notes as `--kind fyi`.
- **Verifier rule:** A worker whose roster role is `verifier` is told to post verdicts only, and to output `NO_REPLY` instead of acks or progress notes. A verdict is `thebees send --kind verdict --sha COMMIT --status PASS|CHANGES_NEEDED`. It goes `--to` whoever acts (the branch owner on `CHANGES_NEEDED`, whoever merges on `PASS`) and `--cc` whoever only tracks it. It may not be `PASS` while a suite that the brief requires, or that covers the changed code, failed or was blocked when the verifier ran it. A suite that fails the same way on the merge base, with the environment ruled out, is named in the verdict and does not block it. If the environment blocked the suite, the verifier asks the coordinator with `--kind question` and holds its verdict, so the commit stays `PENDING`. A verifier that replies on stdout ends with `VERDICT: HELD COMMIT`, and its worker posts that reply to the coordinator as a `question`.

### Running workers pick up changes

A worker checks every 30 seconds between turns whether `thebees`'s source or the config file changed on disk. When one did, and a
fresh interpreter can import `thebees` and load the config, the worker restarts itself in place: same process id, member id,
session and cursor, so it keeps its place in the room. It never restarts during a turn. When the new version does not load,
the worker keeps running the version it started with and tells its coordinator once. It also follows a room that was moved with [`thebees room roll`](cli.md#rolling-a-room), switching to the new room between waits. Workers started before this release
need one restart by hand (`thebees spawn --as ID` again).

## Effort

`effort` on a model entry, or `spawn --effort`, reaches the seat as follows. Without it, the harness uses its own default.

| Seat | Passed as |
|---|---|
| `claude` | `--effort` |
| `codex` | `-c model_reasoning_effort=` |
| `omp` | `--thinking` |
| `agy` | Not passed (ignored on both read-only and writable seats; its model ids carry the effort, as in `gemini-4-neon-xhigh`) |
| `cmd` | Not passed (`cmd` also ignores `--model`) |

A benchmark score belongs to one effort level, so give each model entry the `index` of the effort it runs at.

## Model rates

`thebees rates` lists the API list prices of common models and the date they were checked. To add or correct a price, put it in
the config in USD per million tokens:

```yaml
rates:
  gpt-6.2-sol: {input: 2, cached: 0.1, output: 10}
```

If the full model name has no price, `thebees` drops the provider prefix (`provider/`) and the effort suffix (`-high`) and looks again.

| Seat | Cost on the board |
|---|---|
| Reports its own cost (Claude, OMP) | That cost |
| Reports only tokens (Codex, agy) | Price of its model times its tokens, marked `~` |
| Local, or no known price | None |

Estimates run slightly low, because cache writes count as plain input. Turns recorded before this version aren't priced.

## Ratings

`thebees` ships no benchmark numbers, because publishers such as Artificial Analysis restrict redistribution. Keep the ones you may
use in `~/.config/thebees/ratings.json` (`THEBEES_RATINGS` overrides the path):

```json
{
  "source": "Name and version of the index",
  "as_of": "2026-01-02",
  "models": {"some-model": {"high": {"index": 50, "task_usd": 1.25}}}
}
```

Each rating belongs to one model at one effort. `task_usd` is optional: what the benchmark paid per task, in USD.

`thebees rates` then shows the rating and the cost per task, marks models that a cheaper one equals or beats, and
marks an `index` in your config that differs from the rating at that entry's effort. Your config's `index` still decides the role
bands.

`thebees spawn` strongly prefers the Pareto line. A candidate is off the line if another one that could take the work now costs less
per task and is rated at least as high, or at most `pareto_margin` points lower (default 5). Being off it costs `pareto_weight` points of headroom (default 30) for each doubling of cost over that
other candidate, so one that costs five times as much needs 70 more points to win. A throttled seat can't set the line, live members still spread
the work through `spread_penalty`, and an unrated candidate takes the largest dock. `pareto_weight: 0` leaves cost as the last tie-breaker only.
A model entry may also set `cost_scale` (a finite number from `0` to `1e9` inclusive, e.g. `cost_scale: 0.333` for a temporary 3× usage promotion) to scale its `task_usd` for both Pareto docking and `thebees rates` without editing `ratings.json` (it does not scale board token cost estimates or local seats).

To fill the file from [Artificial Analysis](https://artificialanalysis.ai/), create a free API key there and run `thebees ratings fetch`.
It reads the key from `AA_API_KEY`, or from a command in your config:

```yaml
ratings_key_command: [security, find-generic-password, -s, artificial-analysis, -w]   # macOS Keychain
```

A fetch replaces the models it returns and keeps any others you wrote. If it fails, the file stays as it was. The data is for your own
use: don't commit or publish the file.

A model id that ends in its effort, such as `some-model-high`, uses that effort. An entry without an effort has no rating. If the file is
broken, `thebees rates` stops with the reason, and a spawn warns and picks without it.

## Newest models

In a codex model, `*` stands for the version. `gpt-*-sol` runs the newest `gpt-<version>-sol` in the catalog that Codex
keeps at `~/.codex/models_cache.json`. `thebees spawn` reads the catalog each time, so a new release needs no edit, and a
respawn can move to a newer version. If Codex uses another home, set `CODEX_HOME` where you run `thebees spawn`. The `*`
also works in `spawn --harness <codex seat> --model`.

Claude seats accept the CLI's own aliases, such as `opus` and `sonnet`. When a family gets a new version, check its
`index`, because the score in the config doesn't change with it.

Pass `--harness` to bypass the picker. Without `--model`, `thebees` then runs the lowest-scored model in the role's band that
the seat serves (preferring entries whose `roles:` allow the role, and falling back to any in-band model on that seat when none match), with that entry's `effort` on `claude`, `codex` and `omp` seats (`agy` and `cmd` ignore `effort`, and `cmd`
ignores `model` too). Passing `--model` skips the band entry and its `effort`; pass `--effort` explicitly if you want one. If
the band holds no model for the seat (or the role has no band), the harness uses its own default; a band with non-numeric
`min` or `max` is a config error. Respawning with `--harness` re-applies the band's model unless `--model` is given.

## Local seats

A seat with `local: true` runs on hardware you own, through an inference server such as mlx-serve, mtplx, oMLX,
llama.cpp, LM Studio or Ollama. Local seats are headroom that costs no quota. Use them for simple tracks.

```yaml
seats:
  omp-local:
    kind: omp
    local: true
    profile: local          # thebees passes --profile local; every provider in it must be local
    pool: gpu-box
    capacity: 16
    probe: "http://gpu-box.local:8080/health"
  claude-local:
    kind: claude
    local: true
    endpoint: "http://gpu-box.local:8080"   # thebees points the claude binary here itself
models:
  - {model: gpu-box/deepseek-v4, index: 48, seats: [omp-local]}
local:
  roles: [simple]
  hours: ["18:00-09:00"]
  days: [sat, sun]
  below: 20
```

Any seat kind except `agy` can be local. A local `claude`, `codex` or `omp` seat says where its server is, and `thebees`
points the harness there itself:

| Kind | Declare | `thebees` does |
|---|---|---|
| `claude` | `endpoint: URL` (http or https) | Removes every `ANTHROPIC_*`, `CLAUDE_CODE_*`, `OPENAI_*` and `CODEX_*` variable the worker inherited. Runs claude with a private, empty `CLAUDE_CONFIG_DIR`, a dummy key, and the endpoint in a `--settings` env block passed last. The same block switches off the Bedrock, Vertex, Foundry and other provider selectors and the harness's own telemetry, update checks and non-essential traffic |
| `codex` | `endpoint: URL` (http or https) | Removes the same variables. Runs codex with a private `CODEX_HOME` holding an empty config and a dummy API-key login, and puts `-c openai_base_url`, `-c model_provider="openai"`, `-c chatgpt_base_url`, `-c analytics.enabled=false`, the three `otel` exporters set to `"none"` and `--disable plugins` before `exec` |
| `omp` | `profile: NAME` | Adds `--profile NAME`, and removes the provider keys, endpoint variables and model overrides omp reads (the list omp 19.0.1 ships, in `src/thebees/omp_providers.py`, plus the AWS, Azure, Google, Gemini and Foundry prefixes). Every model the seat serves must be named `<provider>/<model>` with both parts present, and the provider cannot be one of the cloud providers omp ships, such as `anthropic`, `openai`, `google`, `amazon-bedrock` or `azure`. A provider your profile defines, such as `gpu-box`, or a runtime omp runs here, such as `ollama`, is fine |
| `cmd` | nothing | Nothing. A `cmd` seat is your own command and your own word |

`thebees`'s own flags (`--model`, `--effort`, the session flags, and for claude the `--settings` block) come after yours, so a
flag in `claude_flags`, `THEBEES_CLAUDE_FLAGS` or a launcher cannot override them. That only holds if nothing ends option
parsing first, so a bare `--` in `claude_flags`, `THEBEES_CLAUDE_FLAGS`, a seat's `launcher` or an agy seat's `command` is refused
at load and again at run. A `--settings` in `claude_flags` is merged with `thebees`'s block, and `thebees`'s `env` wins. A
`--settings` file is read only when a local claude seat exists, from the working directory, as the worker reads it; a
JSON value is always checked.

The config load refuses an `endpoint` that holds whitespace, a control character, a quote or a backslash inside, that is not
http or https, that names no host or has a port that is not a number, or whose host is a cloud vendor's (anthropic.com,
claude.ai, openai.com, chatgpt.com, amazonaws.com, googleapis.com, azure.com and their subdomains). Whitespace around the
URL is stripped. The host is compared as a URL parser reads it: lower case, without a trailing dot, with percent escapes
decoded, full-width letters and ideographic dots mapped, and without userinfo or port.

An inherited `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` stays, and `thebees` adds the endpoint's host to `NO_PROXY` and
`no_proxy`, so the seat's own traffic goes straight to your server and nothing else is exempt.

What was measured: `tests/test_isolate_real.py` runs the real claude 2.1.333 and codex 0.172.0 as local seats. The endpoint
serves a valid turn, so each harness finishes its first wake and a resume. Every inherited variable, config file and project
settings file points at a decoy server, every proxy variable points at a logging proxy, no `NO_PROXY` is set, and all keys
are dummies. The endpoint received every request, with the dummy key. The decoy and the proxy received none. The same runs
without the isolation reached the proxy 19 times for claude (including `api.anthropic.com:443`, and requests carrying the
key from the config file) and 9 times for codex (including `chatgpt.com:443` and `github.com:443`). Before
`-c analytics.enabled=false`, codex also contacted `ab.chatgpt.com:443` once per turn. Run the test with
`THEBEES_REAL_BINARIES=1`; it also checks `omp_providers.py` against the installed omp.

What `thebees` does not enforce: what the agent does inside a turn. A shell command it runs, an MCP server named in the
project's `.mcp.json`, a project hook, or a subagent or an auxiliary model role (smol, slow, plan) an omp profile starts on
a cloud model can all reach the network. A local claude seat runs with an empty user config directory, so it does not see
your `permissions.allow` rules, user hooks, user MCP servers or memory files, and it may ask for a permission your own
sessions already have. A reviewer measured a local omp seat's traffic: on a turn omp contacts model catalogs and registries (`registry.npmjs.org`, `catalog.stencil.so` and others), and it honors inherited proxy variables for its own endpoint. `thebees` prevents neither. A `launcher` script of your own is your word too. Keep the project's tools local if you need the whole
turn local.

`endpoint` and `profile` are only for local seats of those kinds. The config load refuses a local seat that lacks them, and the
error names the seat and the fix.

`launcher` is optional on these seats. It must be exactly one word with no spaces: the path of your own wrapper script, or
the harness binary. It cannot be a shell or a program that runs another command, such as `env`, `nohup`, `caffeinate`,
`sh` or `bash`, because `thebees` cannot check what those run. A wrapper script of your own is your word: `thebees` cannot see
inside it, so keep it from calling the cloud. A cloud seat's `launcher` is unchanged and may have several words, such as
`[env, CLAUDE_CONFIG_DIR=..., claude]`.

| Seat key | Meaning |
|---|---|
| `pool` | Seats that share one machine name the same pool. Defaults to the seat name |
| `capacity` | Live workers the pool allows across all rooms. Default `1`. Seats in one pool must agree |
| `probe` | An http or https URL. A 2xx answer within `probe_timeout` seconds (default `2`) means up. Redirects are not followed. If its path ends in `/stats.json` or `/router.json`, live `mlx-router` load and queue stats are read from the same response. Without one the seat counts as up |
| `stats_url` | Optional http or https URL for an `mlx-router` `/stats.json` or `/router.json` endpoint (local seats only, same `probe_timeout` deadline, no redirects). When idle, the seat keeps its full score; inflight requests, admission waiters, 5-minute Studio load (`load_5m.load_ratio` / `os_load_5m_per_core` / `gpu_5m_pct`), degraded groups, or active holds/drains lower or exclude the score so traffic spills to cloud seats. If only `stats_url` fails or exceeds 1 MB, the seat keeps its slot score with a note |
| `stats_key_command` | Optional non-empty list of strings (local seats only) whose stdout supplies the `Authorization: Bearer` token for `stats_url` (or a `/stats.json` / `/router.json` `probe`). Fails soft on error without leaking output |
| `probe_timeout` | Optional finite number of seconds above `0` and at most `30` before `probe` and `stats_url` time out (default `2`; useful over Tailscale or slower links, bounded well below spawn lock TTL). Local seats only |

A local seat scores `100 * free / capacity`. A seat that is full or whose probe fails is excluded. `thebees` computes this
itself, so a `picker` does not need to know local seats, and `spread_penalty` does not apply to them. Presence counts:
a worker holds its slot from `thebees spawn` until it retires or its presence expires.

A free local seat scores up to 100, so it wins the roles in `local.roles` until its pool is nearly full, because cloud headroom
rarely scores that high. `local.hours`, `local.days` and `local.below` are what limit that. `local.below` compares against the
cloud seats' headroom before the cost dock that the ratings add.

A local model may sit below the role band. For local seats the band minimum is waived and the maximum still applies.
`writes: false` is still honored.

### Room modes

Each room has a mode, stored with its meta. `thebees --room R local [prefer|only|off]` sets it. Without an argument the
command prints the mode, each local seat with its used and free slots, and the probe result. Add `--json` for scripts.

| Mode | Spawn without `--harness` | Explicit `--harness` |
|---|---|---|
| unset | Local seats compete only for `local.roles`, inside `local.hours` or `local.days`, or outside them when no cloud seat scores above `local.below` | Used as given, but a local seat must be up and free |
| `prefer` | Any role takes the best local seat that is up and free. With none, `thebees` picks a cloud seat as usual and says so on stderr | Used as given, but a local seat must be up and free |
| `only` | Only local seats. The picker never runs | Must be a local seat that is up and free, with a `--model` the config lists for it |

A spawn that cannot take a room or pool lock within 50 seconds exits `1` and joins nobody. A named local seat that is full or down also exits `5` in any mode. In an `only` room, `thebees spawn` exits `5` before it joins anyone or posts a brief when no local seat qualifies. A
missing or unlisted `--model` is refused too, because a harness default could be a cloud model. The message names the
pool and its counts, or the allowed models. A spawn with `--role coordinator` follows the same rules, since every spawn
starts a worker. Your own open coordinator session is not a spawn and is not affected.

`thebees worker` checks the mode at startup and while waiting to retry a blocked cloud seat. When the worker
finds its seat is disallowed, it posts the reason and retires with exit `5`. The `local only` command lists
cloud workers that are still running and prints the `thebees stop` command for each.

With `local.below` and neither hours nor days, every time counts as outside the window, so local seats join only
when the cloud runs low. A cloud seat with no score counts at `unknown_score` (default `0`), so without a `picker` or a meter, `below` admits local
seats at any hour unless `unknown_score` is above it.

`local.hours` are local wall clock times. A range may cross midnight, so `18:00-09:00` covers the night. The start is
inclusive and the end is not. `local.days` count all day, in addition to the hours. A malformed value stops the config
load with the key named. A mode in Redis that this version does not know counts as `only`.

Archiving a room keeps its mode, `thebees unarchive` restores it and `thebees clear` drops it.

A worker keeps the session it resumes in `<state dir>/<room>/<agent>.<seat>.session`, and an omp worker keeps its sessions in
`<agent>.<seat>.omp/`. For a local seat the name also carries a short hash of the model. A conversation made on another seat,
or for a local seat on another model, is in a different file, so it is never looked at, and a member respawned on a local seat
cannot resume an old cloud conversation. `omp` is also given `--model` when it resumes.

### What `thebees` does not control

`thebees` enforces the seat and the model it starts. It cannot see what a harness does inside a turn. An `omp` seat may
start its own subagents on a cloud model from its profile's role map. Give a local seat a dedicated profile whose
providers are all local, such as `omp --profile local`, and check that profile's role map. The same holds for any harness
with its own model routing.
