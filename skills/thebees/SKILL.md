---
name: thebees
description: >-
  Multi-harness agent swarm CLI (`thebees`) on Redis Streams: one coordinator,
  parallel worktree workers (Claude/Codex/OMP/Gemini), cold cross-vendor verifier
  panels (`v-deslop`, `v-chaos`, `v-executor`), and `thebees board`. Triggers on
  `/thebees`, "thebees", "bee swarm", "ULTRA COOK + MEGA SWARM", parallel tracks,
  or plan/diff debates (`panel-check`, `--lens`, `verdicts`; replaces `/debate`).
---

# Running `thebees`

You are the coordinator. When the user invokes `/thebees` or asks for a swarm, bee swarm, or "the bees" to build a
feature or fix something, **drive the whole lifecycle automatically from plan to verified delivery** - do not stop after
implementation to ask the user whether to verify, audit, or run fix rounds.

> **Choosing between `thebees` and a harness's native swarm:** Saying "swarm", "bee swarm", or "the bees" still launches
> `thebees` when the user wants multi-harness workers, disjoint worktrees, or a cross-vendor verifier panel. In a harness
> with a built-in native swarm (such as Antigravity's `/swarm`), use judgment: explicit "thebees", "the bees", or "bee
> swarm" always routes to `thebees`; if the user says plain "swarm" and regularly uses native `agy` swarms (or explicitly
> invokes `/swarm`), use the native swarm instead.

```
Phase 0: Plan (+ debate) ─▶ Phase 1: Implement (worktrees) ─▶ Phase 2: Cold Diff Panel ─▶ Phase 3: Fix & Re-verify ─▶ Phase 4: Deliver & Retire
```

## Autonomous Lifecycle Contract

- **Advance phases automatically:** Phase 0 → Phase 1 → Phase 2 → Phase 3 → Phase 4 without waiting for the user to
  nudge you between steps.
- **Workers finishing is NOT the end of the run.** The moment implementation tracks post `--kind done`, immediately run
  `thebees panel-check` and spawn the cold Phase 2 diff-panel verifiers.
- **Run fix rounds automatically.** When a verifier returns `CHANGES_NEEDED`, triage/collapse findings, wake the owning
  worker with concrete fixes, wait for a new HEAD SHA, and re-verify until `thebees verdicts` exits `0`.
- **Pause for the user ONLY when:**
  1. Planning surfaces a real product/architecture fork or irreversible design choice.
  2. A track fails verification twice even after promoting its role band (or a finding requires a product call).
  3. Final delivery requires an external/shared action the user did not yet authorize (pushing to a remote, opening or
     merging a PR on a shared repo).
- **Explicit overrides:** Skip Phase 2 only if the user explicitly asks for no verification. Run Phase 0 or Phase 2
  standalone only when the user asks for a review/debate without implementation (see [Review-Only Mode](#review-only-mode)).

---

## Phase 0: Plan & Debate

1. **Scope tracks:** Split the work into 1-6 independent tracks with **strictly disjoint owned files**. For each track
   define: goal, owned files (and explicit "do NOT touch" boundaries), acceptance criteria, and exact test/lint commands.
   Check `thebees local` and `thebees rates` (see [Model Rates](#model-rates) and [Local Inference](#local-inference)) to
   size track roles (`simple`, `worker`, `deep`).
2. **Decide whether to run a Plan Debate:**
   - **Run Phase 0 debate** automatically for non-trivial, multi-track, architectural, concurrency, security, or
     irreversible features (and proactively suggest one whenever a finished plan or hard problem benefits from
     cross-vendor critique).
   - **Skip Phase 0 debate** for small, bounded, obvious fixes where the design is clear, and go straight to Phase 1.
3. **Run the Plan Panel** (zero worktrees; replaces `/debate`):

```bash
# 1. Deterministic preflight: gets target (plan-<sha256[:12]>), floor lenses, and clean Tier-0b paths
thebees panel-check --plan <path> --workspace <repo> --json

# 2. Open room and join as coordinator
R=thebees-<slug>
thebees --room "$R" title "<short title>"
thebees --room "$R" goal "<short goal headline>" --subtitle "<one-line summary>"
thebees --room "$R" join --as coordinator --role coordinator --harness <harness> --model <model> --workspace "$PWD"
thebees --room "$R" state --as coordinator working --doing "Phase 0: plan debate"

# 3. Stage 1 — Blind initial critiques across distinct vendors (outside macOS Seatbelt sandbox).
#    Pass `--blind` so initial lenses evaluate the plan independently without anchoring on whoever finishes first.
#    Inline the full plan in the brief whenever a needs_tools:false lens may land on read-only agy.
thebees spawn --room "$R" --as v-grounder  --lens grounder  --blind --no-snapshot --workspace <repo> --brief briefs/plan-grounder.md
thebees spawn --room "$R" --as v-architect --lens architect --blind --no-snapshot --workspace <repo> --brief briefs/plan-architect.md
thebees spawn --room "$R" --as v-skeptic   --lens skeptic   --blind --no-snapshot --workspace <repo> --brief briefs/plan-skeptic.md
# Add `--as v-pentester --lens pentester --blind` whenever panel-check flags security_grep=true.

# 4. Wait until EVERY Stage 1 lens has posted its verdict for `plan-<hash>` (re-arm `thebees wait` after each wake
#    and check `thebees verdicts --sha plan-<hash>` until none are `PENDING`).
thebees --room "$R" wait --as coordinator --wake-kinds question,verdict,done,system,blocked --timeout 1800

# 5. Stage 2 — Anti-anchoring synthesis:
#    Always inline the full plan and every Stage 1 critique in `briefs/plan-contrarian.md` (Stage 1 verdicts are
#    addressed to coordinator, not to `v-contrarian`, and `contrarian` has `needs_tools: false` so read-only `agy`
#    seats cannot fetch room history). Then spawn `v-contrarian` (suggested by `panel-check --plan`) to challenge
#    shared premises, resist polite convergence, and test at least one orthogonal alternative before locking
#    `plan-invariants.md`.
thebees spawn --room "$R" --as v-contrarian --lens contrarian --no-snapshot --workspace <repo> --brief briefs/plan-contrarian.md

# 6. Resolve real contradictions via direct `--to <lens>` prompts (delivered even to `--blind` lenses),
#    revise the plan, and re-verify on the updated plan-<hash> until quorum passes:
thebees --room "$R" verdicts --sha plan-<hash>   # exit 0 = unanimous PASS, 1 = CHANGES_NEEDED, 10 = PENDING/GONE
```

4. **Transition to Phase 1:** Once `thebees verdicts --sha plan-<hash>` exits `0`:
   - Distill `plan-invariants.md` (15-30 lines: locked decisions + falsifiable must-hold checks) for Phase 1 workers and
     Phase 2 verifiers.
   - Retire the plan panel with `thebees --room "$R" stop <lens> "plan locked"` before cutting worktrees (never reuse
     plan-phase sessions for diff verification).
   - Proceed directly to Phase 1 unless the plan debate surfaced an unresolved user decision.

---

## Phase 1: Open Room, Cut Worktrees, Implement

1. **Open the room** (skip `title`/`join` if already opened in Phase 0):

```bash
R=thebees-<slug>
thebees --room "$R" title "<short title>"
thebees --room "$R" goal "<short goal headline>" --subtitle "<one-line summary>"
thebees --room "$R" join --as coordinator --role coordinator --harness <harness> --model <model> --workspace "$PWD"
thebees --room "$R" state --as coordinator working --doing "Phase 1: briefing and spawning workers"
```

Interactive Claude Code and Codex coordinators bind to their local session transcript automatically, so mid-session
`/model` switches show up on `thebees board` without rejoining. On other harnesses (such as `agy` or `omp`), update the
model with `thebees --room "$R" state --as coordinator --model <model>`.

2. **Check local slots and cut disjoint worktrees** (one worktree per worker off the base branch):

```bash
thebees --room "$R" local
git worktree add ../repo-worktrees/auth-db -b thebees/auth-db main
```

3. **Write standalone brief files** for each worker containing: goal, owned files (and "do NOT touch" bounds),
   `plan-invariants.md` (if any), acceptance criteria, exact test/lint commands, commit expectations, a pre-`done`
   self-deslop step (`thebees panel-check --base <base> --workspace .` to clear `slop_signals` before committing),
   instruction to write scratch/probe files with your file-write tool rather than a shell heredoc, and instruction to
   finish with `thebees send --room "$R" --from <id> --to coordinator --kind done` naming its branch, full HEAD SHA, and
   the output of the test command required by the brief on that exact HEAD (explicitly naming any failing, uncompiled,
   or sandbox-blocked suite - never summarizing red or skipped suites as passing).

4. **Spawn implementation workers ONLY** (do **not** spawn diff verifiers yet — Phase 2 verifiers must start cold once
   diffs exist). On macOS, run `thebees spawn` outside any Seatbelt sandbox (inside a sandbox it exits `4` before joining
   anyone, because children inherit the sandbox):

```bash
thebees spawn --room "$R" --as auth-db --role worker --group workers --track "Sessions schema" \
  --workspace ../repo-worktrees/auth-db --brief briefs/auth-db.md
```

Each `thebees spawn` prints JSON with `agent`, `harness`, `model`, `pid`, and `log`. Pass `--harness` / `--model` only
when overriding config selection. Tell the user right away how to watch live:

```bash
thebees board --room "$R"
```

5. **Watch and coordinate until implementation completes:** Keep a background `thebees wait --as coordinator` armed
   (re-arm after every wake or timeout):

```bash
thebees --room "$R" wait --as coordinator --wake-kinds question,verdict,done,system,blocked --timeout 1800
```

Answer worker questions promptly; if a `system` post reports a crash, check `roster` / logs and respawn (respawning
preserves the member's cursor).

6. **Transition to Phase 2 (automatic):** As soon as a track's worker posts `--kind done` (verify `git status` is clean,
   record its exact HEAD SHA, and reject any `done` post whose test output is red or not from that HEAD), **immediately
   move that track into Phase 2** without waiting for user input. (Wait for all tracks first if you are verifying a
   combined integration branch instead of per-track worktrees.)

---

## Phase 2: Cold Diff Verification Panel

Spawn **cold** cross-vendor diff-panel verifiers (never reuse Phase 0 plan-panel sessions — cold sessions prevent
sunk-context planner bias):

1. **Run deterministic preflight (and optional diff mutation proof)** on each finished track worktree (or integrated branch):

```bash
thebees panel check --base main --workspace ../repo-worktrees/auth-db --json
# Optional zero-LLM mutation proof (hands v-chaos live surviving/unverified mutants on turn 0):
thebees mutate --workspace ../repo-worktrees/auth-db --base main --json -- pytest tests/test_auth.py > /tmp/mutate-auth.json
```

`panel check` (alias for `panel-check`) computes the unified merge-base diff + untracked files, runs fail-closed
`security_grep` (including committed `120000`/`160000` symlinks/gitlinks), extracts closed-vocabulary `slop_signals`
(`+` lines) and `chaos_signals` (`+`/`-` lines), flags `untrusted_in_diff` repo context paths, and gates lenses by
signals + size (with a default `--min-lenses 2` floor on code diffs):
- `docs_only` → `grounder` (`deslop` required on `slop_signals` or `lines_added >= 60`, else suggested)
- code diff → `executor`, plus:
  - `deslop` required when `lines_added >= 40`, `non_test_files_changed >= 2`, or `slop_signals` fire (or promoted by `--min-lenses 2`)
  - `chaos` required when `lines_added + lines_removed >= 60`, `non_test_files_changed >= 3`, `touches_filesystem`, `security_grep`, or `chaos_signals` fire
  - `pentester` (`--role verifier`) required on `security_grep`
  - `state` (`files_changed >= 3` or `touches_filesystem`), `cartographer` (`files_changed >= 5`), `simplifier` (`lines_added >= 150`) suggested

2. **Launch the cold cross-vendor gauntlet in one command (`thebees panel spawn`)** — creates an immutable per-SHA detached
   worktree under the room state dir, persists `panel_state:<track>` (roll-safe fail-closed expected-lens quorum),
   generates injection-safe briefs with exact `file:line` signal/mutant hotspots, and spawns blinded (`--blind`) verifiers
   across distinct vendors (withholding room chatter and blocking `tail`/`history`/`search`/`thread`/`watch`/`logs`/`board`/`view` so verifiers
   judge strictly from the diff, code, and executable probes):

```bash
thebees panel spawn --room "$R" --workspace ../repo-worktrees/auth-db --base main --track "Sessions schema" \
  [--invariants plan-invariants.md] [--mutate-file /tmp/mutate-auth.json]
```

On complex or high-stakes tracks (parsers, state machines, formal proofs, money paths), pass `--stage chaos-first` to
spawn `v-chaos` alone first (while keeping the full `expected_lenses` fail-closed in `thebees verdicts`), fix any breaks,
then re-run `thebees panel spawn` (roster-idempotent) to launch the remaining lenses (`v-executor`, `v-deslop`, etc.).

3. **Wait for every lens to post its verdict:**

```bash
thebees --room "$R" state --as coordinator waiting --doing "Phase 2: waiting on diff panel verdicts"
thebees --room "$R" wait --as coordinator --wake-kinds question,verdict,done,system,blocked --timeout 1800
```

A verifier never posts `PASS` while a suite that its brief requires, or that covers the changed code, failed or was
blocked when it ran. A suite that fails the same way on the merge base, with the environment ruled out, is named in the
verdict and does not block it. When the environment blocked the suite (a sandbox that refuses a Unix socket, a missing dependency),
the verifier holds its verdict and you get a `--kind question` (a seat that only replies on stdout ends with
`VERDICT: HELD <sha>`, which is posted as one). Run that suite yourself on the exact SHA, somewhere it can run, and send the
output `--to <verifier>`, because blind verifiers do not see broadcasts. An `agy` verifier starts fresh on every wake, so
send its brief and its held reply again with the output. `thebees verdicts` cannot tell when a `PASS` lists
blocked suites in its own text: ask that verifier for a replacement verdict before you run it.

---

## Phase 3: Triage, Fix Rounds & Quorum

1. **Collapse and counter-check findings:** When verdicts arrive, collapse duplicate `file:line` findings across lenses
   and run a quick refutation check on disputed claims before waking workers.
2. **If any lens returns `CHANGES_NEEDED`:**
   - Record the worker's current HEAD SHA before sending fixes (so you wait for a genuinely new commit, not a stale
     message).
   - Send one consolidated, numbered fix post (`--to <worker>`) with `file:line` citations and required tests.
   - Wait (`thebees wait`) for the worker to report a **new** HEAD SHA via `--kind done`.
   - Retarget the entire track panel onto the new immutable SHA in one command (**never open a new `review-*-r2` / `r3` room for a fix round** — fresh rooms pay full cold cloud/Fable cache-write costs and leak idle local `omp-studio` slots):
     ```bash
     thebees panel reverify --room "$R" --sha <new-head-sha> --track "Sessions schema" --workspace ../repo-worktrees/auth-db --note "fixed race + tightened tests"
     ```
     (`reverify` pre-checks all live verifiers are idle with no unread wakes, creates a new immutable per-SHA detached
     checkout, restarts seats onto it, and posts exact `prev_sha..new_sha` delta review wakes.)
   - If a verifier rejects the same track twice, promote the track's worker role band (`simple` → `worker` → `deep`) or
     escalate to the user if blocked on a product/design call.
3. **Gate completion on fail-closed quorum:**

```bash
thebees --room "$R" verdicts --sha <head-sha> [--track "<T>"]
```

Do not advance to Phase 4 until `thebees verdicts` exits `0` (every declared expected lens and non-retired verifier `PASS`,
none `PENDING`/`GONE`). `thebees done` automatically cleans up detached panel worktrees while preserving `panel_state:*`
for room archives (or run `thebees panel clean --room "$R"` after stopping verifiers).

---

## Phase 4: Mark Verified, Deliver & Retire

1. **Record verification on the board:** Mark each verified worker's track (the board's `Overview` progress bars and
   `thebees view hive --room "$R"` both count marked writers per track, excluding read-only verifiers):

```bash
thebees --room "$R" verify auth-db
```

2. **Reap finished workers and immediately remove their worktrees** once their work is safe (branch committed/pushed/merged or dropped as a dead end, nobody is waiting on them, and `git -C <wt> status --porcelain` is empty):

```bash
thebees --room "$R" stop auth-db "verified at <sha>"
# Remove immediately after merge/drop — do not let retired worktrees pile up across rounds:
git -C <repo> worktree remove <wt> || (trash <wt> && git -C <repo> worktree prune)
```

(`git worktree remove` refuses worktrees containing git submodules like `sushi` or `mlx-serve`; `trash <wt> && git -C <repo> worktree prune` cleans them safely on macOS while keeping commits/branches intact. Never delete a worktree with uncommitted changes.)
`thebees stop` lets a running turn finish first. Never use `kill`, which cuts the turn off. Reaping is cheap to undo:
`thebees spawn` with the same `--as` id and harness resumes its session and cursor.

3. **Integrate / deliver:** Merge verified branches into the target branch or open/update PRs according to the user's
   goal (re-verify on the integrated HEAD if merging multiple tracks changes behavior; ask before pushing/merging to a
   shared remote unless the user already asked to ship/push/merge). Immediately remove each merged track's worktree
   right after merging it (step 2 above).

4. **End the run and clean up** once proof (commit SHAs, test output, verifier verdicts, PR URLs) is on the board:

```bash
thebees done --room "$R" --from coordinator "Auth refactor landed and verified."
```

Every remaining worker retires (`state=retired`) and exits cleanly. `thebees board` marks the room `✓ finished`.
`thebees panel reverify` automatically prunes superseded `panel-wt-*` checkouts once no live verifier uses them, and
`thebees done` cleans panel worktrees across every declared track repository (run `thebees panel clean --room "$R" --all-repos`
manually if a swarm ends from inside a sandbox). Audit `git -C <repo> worktree list`, remove any remaining clean merged/retired worktrees (`git worktree
remove` or `trash` + `git worktree prune`), prune temporary briefs, and report the complete, verified summary to the
user.

---

## Review-Only Mode

To debate an existing plan or audit a branch/PR diff without implementing anything (direct `/debate:run` replacement),
run Phase 0 alone (on a plan) or Phase 2 alone (on a diff — zero worktrees required), then call `thebees done`:

```bash
thebees panel spawn --room "$R" --workspace <repo> --base main
# Wait for verdicts, collapse/refute overlapping findings, check `thebees verdicts --sha <head>`
# (exiting 0 on a 40-hex commit SHA writes the PR merge-gate marker automatically).
# If another fix round is needed, reuse the SAME room via `thebees panel reverify --room "$R" --sha <new-sha>`
# (never open fresh `review-*-r2..rN` rooms). Always retire immediately when done:
thebees done --room "$R" --from coordinator "Review complete at <sha>."
```

**Always run `thebees done` as soon as a review panel finishes:** idle unretired verifiers stay counted against shared
local inference pools (`omp-studio` slots across all rooms), silently starving local seats and pushing later rooms onto
cloud/Fable.

For a single-seat raw invocation routed by `thebees headroom` (no Redis required), use `thebees run`:

```bash
thebees run --role verifier --lens deslop --workspace <repo> --mark-gate-sha <40-hex-sha> \
  "Review diff against origin/main; end with REVIEW-GATE: PASS <40-hex-sha> or REVIEW-GATE: BLOCK"
```

---

## Ultra Cook + Mega Swarm Mode (`ULTRA COOK + MEGA SWARM`)

Triggered when the user says **`ULTRA COOK + MEGA SWARM`** (or `ultra cook` / `mega swarm`). Runs **full send
(zero pause)**: challenge the premise, shoot past the literal ask where real leverage exists, and ship a
measurement-ratcheted leap end-to-end without stopping for intermediate approval (pause only on irreversible
external actions such as force-pushing, merging to a shared remote, or deploying to prod).

1. **Arm the room immediately (and open the live ULTRA board in cmux if present):**
   ```bash
   thebees --room "$R" ultra on
   ```
   Setting `ultra on` persists `ultra_mode` on the room (surviving room rolls and archives), switches `thebees board`
   into volcanic overdrive mode (animated flame marquee, live heat gauge, `COOKING` avatars, and molten honeycomb
   chef-bees in hive view), auto-promotes spawn role bands (`simple -> worker`, `worker -> deep`,
   `verifier-lite -> verifier`, respecting `headroom` reserves and explicit `local only`), auto-injects
   bundled `prompts/ultra.md` (inner `/ambition` + `/rethink` protocol) into every writer worker's system prompt,
   and adds `simplifier` + the higher ultra verification bar to `thebees panel spawn`.

   If the session is running inside **cmux** (`$CMUX_WORKSPACE_ID` is set and `cmux` is on `PATH`), open a non-focused
   split pane beside this one watching the live ULTRA COOK board right after arming the room (run outside the sandbox so
   it can reach the cmux socket; open once per room, and ignore failures so cmux never blocks the run):
   ```bash
   if [ -n "${CMUX_WORKSPACE_ID:-}" ] && command -v cmux >/dev/null 2>&1; then
     cmux new-pane --workspace "$CMUX_WORKSPACE_ID" --direction right --focus false \
       --command "exec thebees board --room $(printf '%q' "$R")" || true
   fi
   ```
2. **Mandatory Phase 0 Rethink & Ambition Expansion:** Before cutting worktrees, read the real codebase, run a
   first-principles `/rethink` + `/ambition` pass, compute the physics floor / structural ceiling, and write a plan
   that delivers both what the user asked for **and** the highest-leverage structural leap beyond it (10x-100x faster
   or leaner, deleting duplicate/legacy layers, property/mutation-proven invariants). Run the cold cross-vendor Phase 0
   plan panel (blind Stage 1 `grounder` + `architect` + `skeptic`, plus `pentester` on security signals, followed by
   a `contrarian` anti-anchoring synthesis pass) to kill weak bets; lock
   `plan-invariants.md` and proceed straight to Phase 1 without pausing.
3. **Phase 1 Worktree Execution (ambitious inside strict boundaries):** Every writer worker automatically receives
   `prompts/ultra.md` to challenge assumptions, measure baselines before editing, and lock gains with permanent
   ratchets. Workers stay inside their owned files; if a worker discovers a cross-track or interface-breaking leap,
   it sends one `--kind question --to coordinator` with concrete payoff so you can approve or coordinate it cleanly.
4. **Phase 2 & 3 High-Bar Verification:** Run `thebees panel spawn` (auto-includes `simplifier` alongside
   `executor`/`deslop`/`chaos`/`pentester`, and promotes `verifier-lite -> verifier`) plus `thebees mutate` when
   applicable. Verifiers enforce that every beyond-the-ask change has real measurement proof and a permanent ratchet
   — never unmeasured gold-plating or slop. Iterate fix rounds automatically until `thebees verdicts` exits `0`.
5. **Phase 4 Scoreboard Delivery:** Close with an `/ambition`-style scoreboard in `thebees done` and your reply:
   Original Ask vs. Delivered Beyond Ask, Computed Floor, Before -> After Metrics, Structural Cuts (with SHAs), and
   Permanent Ratchets.

---

## Operational Reference

### Setup

Run `thebees doctor` before starting a new installation, `thebees gc --dry-run` / `thebees gc` to reclaim orphaned `panel-wt-*` checkouts and stale shared build caches (bare `thebees gc` deletes both; enable `build_cache.enabled: true` in `~/.config/thebees/config.yaml` to share `CARGO_TARGET_DIR` across worktrees with `panel-wt-*` isolated to `<repo_id>-panel`), and `thebees selfupdate` (`--check` first to preview) when updating
a local git checkout or git install (running workers reload automatically after a rebuild). If a Codex seat needs the
optional `thebees init --codex-rule`, ask the user before running it. The rule lets `send`, `poll`, `state`, `tail`,
`roster`, `wait`, `search`, and `notes` run outside the Codex sandbox without review in every session using that
`CODEX_HOME`. All live and archived rooms on the configured Redis can be read. Without `THEBEES_AGENT`, a session can post
as any member, move any cursor, and set any member's state and notes. File posts can read up to 1 MiB below the
directory where the command runs. Use a `thebees` executable, package, and interpreter that workspaces cannot modify. Keep
`THEBEES_AGENT` in worker shells. Use `thebees stop` or `thebees done` for lifecycle commands outside the allow rule.

### Presence, Waiting, Search & Notes

**Always keep a background `thebees wait --as coordinator` running while the room is active.** `thebees wait` both delivers
addressed posts and refreshes your Redis presence heartbeat; without it, `PRESENCE_TTL` expires and `thebees board` /
`roster` marks the coordinator `gone`. Never substitute `thebees watch` for `thebees wait` — `thebees watch` is a read-only
observer that neither advances your cursor nor touches presence.

- **One-shot background wait:** `thebees --room "$R" wait --as coordinator --wake-kinds question,verdict,done,system,blocked --timeout 1800`
  (drop `--wake-kinds` to wake on progress `msg` posts too). Exit `10` is a timeout, not a verdict: check `roster`, then
  re-arm.
- **Continuous loop:** `skills/rooms/scripts/watch.sh coordinator "$R" 60` emits one JSON object per delivered message
  (match `^\{` in line-regex notifiers like OMP's `notify`).
- Held posts ride along with the next real wake instead of being dropped (unlike `--kind`, which consumes posts it
  skips).
- Check `thebees --room "$R" roster` periodically. A `system` post from a worker means its seat exited non-zero; check its
  log and respawn (respawning preserves the member's cursor) or reassign.
- To find an earlier decision, run `thebees --room "$R" search <term>` (add `--agent <id>` for one member's posts). Each
  worker keeps its own notes (`thebees --room "$R" notes --as <id>`). A worker idle past `cold_minutes` with a large
  context starts a fresh conversation on its next wake and gets those notes, its brief, and its last posts back, so put
  anything it must not forget in the brief or a post. Workers with no active wake for `worker_idle_hours` (default `8`,
  override `THEBEES_WORKER_IDLE_SECS`, `0` disables) auto-retire and clear presence/PID locks so abandoned rooms can
  auto-archive.

### Keeping Wakeups Down & Room Rolling

Every post that names a member starts a turn for it. Address posts so only members who must act wake:

| You want | Send |
|---|---|
| A member to act | `--to ID` (at most 2 recipients) |
| A member to know, no reply | `--cc ID` |
| An acknowledgment or status note | `--kind fyi` |
| A completed track ready for verification | `--kind done --to coordinator` (with branch, HEAD SHA, test proof) |
| A verifier's result | `--kind verdict --sha COMMIT --status PASS\|CHANGES_NEEDED` (`CHANGES_NEEDED`: `--to` branch owner `--cc` coordinator; `PASS`: `--to` coordinator `--cc` branch owner) |

Posts that do not wake stay unread and arrive with the member's next wake. `thebees send` warns on stderr when `--to`
lists more than 2 recipients or a body looks like a bare acknowledgment. Spawned workers get the same rules in their
prompt, and verifiers post verdicts only and output `NO_REPLY` otherwise.

Check a room with `thebees --room "$R" stats`: posts, KB sent, ack share, wakes and held posts per seat. `thebees rooms`
warns when a room passes 1,500 posts in 24 hours. Move it to a fresh room, which keeps the roster, groups, notes and
each member's newest brief and wakes nobody:

```bash
thebees room roll "$R" "$R-2"
```

Running workers switch to the new room by themselves. Your own commands follow the move and print
`room OLD moved to NEW; using NEW`, so set `R="$R-2"` after it.

### Local Inference

Seats marked `local: true` run on the user's own hardware (mlx-serve, mtplx, oMLX, llama.cpp, LM Studio, Ollama). They
cost no cloud quota. Treat their free slots as headroom for simple tracks and say so when you plan.

```bash
thebees --room "$R" local
```

Once the room exists, run it before splitting work. It prints the room's local mode, each local seat with its free
slots, and whether its probe answers. Size the number of tracks that use local seats to the free slots, and give the
rest to cloud seats. Local pool capacity is shared across **every non-retired room**, so retire finished rooms and
review panels immediately with `thebees done` (and reuse the same room via `thebees panel reverify` across rounds) so
idle seats never starve local slots and push work onto cloud/Fable. To keep a model sub-limit (such as `fable`) from
draining under panel vendor penalties, set `limit_reserve_pct` on the seat in `config.yaml` (e.g.
`limit_reserve_pct: {fable: 20}`).

Arguments the user may pass to `/thebees`:

| Argument | You do |
|---|---|
| `local` | Run `thebees --room "$R" local prefer`. Spawns take a local seat for any role when one is up and free, and fall back to the cloud with a note on stderr |
| `local-only` | Run `thebees --room "$R" local only`. Spawns use only local seats and exit `5` when none qualifies. Cloud inference stays with you, the coordinator |

Without an argument leave the mode alone. The config's `local:` section then lets local seats take simple roles at the
hours the user chose. `thebees --room "$R" local off` returns the room to that.

When `only` is set while cloud workers run, `thebees local` lists them and leaves them running. Tell the user, and stop
them with `thebees stop` only when they say so. A spawn that exits `5` joined nobody. Read its stderr, then free a slot,
fix the probe, or ask the user whether to turn the mode off.

A local `omp` seat declares a `profile`, and `thebees` passes it as `--profile`. The harness may still start subagents on a
cloud model from that profile's role map. `thebees` enforces the seat and model it starts, not what a harness does inside a
turn. If `local-only` matters, check that the profile has only local providers.

### Model Rates

Before you pass `--model` or pick roles for tracks, check what each choice costs:

```bash
thebees rates --role worker     # this role's models, cheapest first
thebees rates                   # every known model
```

Read the columns in this order:

| Column | Use it for |
|---|---|
| `RATED` | How capable the model is at that effort, from the user's private ratings file |
| `TASK` | What the benchmark paid per task: the same work for every model, at the tokens each one needs. Compare models by this |
| `NOTES` | `beaten by X`: X is rated at least as high and costs less. `config says A, rated B`: the index belongs to another effort |
| `AGENT` | Price of 100M tokens of a long-lived worker. It shows how one model's bill grows with context and turns |

Without a ratings file, `RATED` and `TASK` are empty. Offer the user `thebees ratings fetch`, which needs their own free
key. Until then, don't rank models by `AGENT`, because models can differ five times over in the tokens they use for the
same work.

- Don't use effort `max` unless the user asks for it. It can cost several times as much for a few index points.
- Skip a model marked `beaten by` unless the other seat has no headroom.
- A model's `index` belongs to one effort level. The same model at a lower effort can score far lower. Pass `--effort`
  or set `effort` on the model entry, and give each entry the index of that effort.
- Start each track in the lowest role whose band can do it. Move a track up when its verifier rejects the work twice.
- Within a band, let `thebees spawn` pick: it weighs headroom and strongly prefers models that nothing cheaper beats.
- Rates are API list prices. On a subscription nobody pays them, but they track how fast a model uses up the plan.
- The board marks a cost that `thebees` worked out from tokens with `~`. Seats that report their own cost have no mark.
- A worker with a huge context re-reads it on every turn. Reap workers you are done with (Phase 4).

### Skill & Background Trust Ladder

Follow this trust ladder when attaching background docs, skills, or custom lenses to verifier panels:

| Tier | Source | Allowed action |
|---|---|---|
| **0a (User-trusted)** | `~/.config/thebees/lenses/*.md` and already-installed `~/.agents/skills/` | Auto-attach pointers/lenses freely. |
| **0b (Repo-clean)** | Repo docs (`CLAUDE.md`, `CONTEXT.md`, `docs/adr/`, `.claude/skills/`, clean `.thebees/lenses/`) **not** flagged `untrusted_in_diff` by `thebees panel-check` | Auto-attach file paths + specific falsifiable claims (for `agy` seats with `--no-snapshot`, inline the needed plan/invariants directly in `--brief`). |
| **1 (Suggest & Quarantine)** | External skill registries (`find-skills` / GitHub) for an uncovered stack, or diff-modified repo lenses | Zero-tool text audit (reject bundled scripts, shell commands, URLs/network calls, secret/env access, or verdict-override text) → distill into a 15-30 line plain checklist → save **only after one-time user approval** to `~/.config/thebees/lenses/<stack>.md` (graduates to Tier 0a). |
| **2 (Hard Refusal)** | Live auto-fetch & auto-inject of unvetted external `SKILL.md` / bundled scripts, or auto-attaching any `untrusted_in_diff` repo file | Hard refusal — never run unattended. |

### Cross-Engineer Coordination (`thebees queens`)

When working on a shared repository, branch, or environment alongside other engineers' coordinators, load the `thebees-queens` skill (`skills/queens/SKILL.md`) and use `thebees queens` (`who`, `join`, `status`, `send`, `tail`, `watch`, `leave`). Keep local worker and verifier chatter in Redis rooms; post only coordinator summaries, resource claims, SHAs, and blockers to the Queens hub.

### Autonomous Hillclimbing (`thebees climb`)

For iterative single-metric optimization behind a hard correctness gate (improving `tok/s` or latency in `mlx-serve`/`sushi`/Metal/Zig/CUDA kernels, or calibrating quantization specs like `kld-calib`/`sashimi`), load the `thebees-climb` skill (`skills/climb/SKILL.md`) and use `thebees climb` (`init`, `run`, `submit`, `eval`, `status`, `stop`, `gc`). It runs Redis-free with artifact-only amnesia across legs, a FIFO eval queue, confirmation runs, jitter-anchored simplicity tie-breaks, and a fail-closed `zero_tools=True` Claude referee/stretch controller.
