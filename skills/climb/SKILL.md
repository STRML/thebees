---
name: thebees-climb
description: >-
  Run autonomous, Redis-free, amnesia-isolated metric hillclimbing with `thebees climb`.
  Use whenever optimizing an objective score behind a hard correctness gate — improving tok/s
  or latency in `mlx-serve`, `sushi`, Metal/Zig/CUDA kernels, calibrating quantization specs
  (`kld-calib`, `sashimi`, `spec.json`), or climbing compiler/SQL/bundle/memory size,
  hyperparameters, prompts/evals, or test-suite speed — across parallel isolated legs with
  confirmation runs, jitter-anchored simplicity tie-breaks, content-hash eval caching, and a
  zero-tool Claude referee/stretch controller.
---

# Hillclimbing (`thebees climb`)

`thebees climb` runs iterative optimization legs against a single FIFO eval queue with **strict artifact-only amnesia**:
no Redis room, no prose handoffs, and no history fed to workers beyond the current incumbent `--keep` files, the goal,
lane/tier, and a one-line stretch target. A `zero_tools=True` Claude seat acts as the referee/stretch controller (and
fails closed if no Claude seat is available).

State lives under `<state_root>/.climbs/<id>/` (`plan.json`, `state.json`, `best/`, `cache/evals.jsonl`,
`backend_state/`, `eval_runs/`, `logs/`, `staging/`, `history.jsonl`, `stop`) protected by a fail-closed dir-fd `flock`.

## When to use `thebees climb` vs `thebees`

- Use **`thebees climb`** when one numeric metric (`tok/s`, `ms`, `KLD`, throughput) plus a hard pass/fail correctness gate
  decides every candidate, and you want fresh workers exploring in parallel without anchoring on past prose.
- Use **`thebees`** (Redis room + worktrees + cold diff panel) for multi-track feature work, architecture changes, bug
  fixes, or PR reviews.

### Other strong fits

| Target | Mode & `--keep` | Score / gate pattern |
|---|---|---|
| Compilers, parsers, serializers, SQL | `--mode git`, hot module(s) | `--min` latency/allocs or `--max` throughput behind differential/property tests; `complexity` strips bloat within `--jitter-floor` |
| Binary size, JS bundle, RSS / VRAM | `--mode git`, source/build files | `--min` stripped bytes or peak memory with full test suite + `--heldout` green |
| Hyperparameters, solver & server flags | `--mode spec`, `config.json` / `flags.json` | `--min`/`--max` on benchmark or backtest; `--heldout` guards overfitting |
| Prompts, skills & evals | `--mode spec`, `prompt.md` / `SKILL.md` | `--max` eval score with `--confirm-runs 3 --confirm-agg median` to absorb sampling noise |
| Test-suite speed / LOC reduction | `--mode git`, target subsystem/tests | `--min` wall-clock or LOC with 100% pass rate (and mutation/coverage gate) |
| Remote / slow hardware queues | `git` or `spec` + `--backend-cmd` | `--fingerprint-cmd` invalidates cache on driver/hardware changes; `THEBEES_BACKEND_STATE` re-attaches cleanly |

## Command surface

```bash
# Initialize plan, stage best/, fingerprint backend, and run baseline eval (fails if unconfirmed)
thebees climb init --id ID --goal "TEXT" --keep PATH [--keep PATH ...] \
  --eval ARG [--eval ARG ...]   # or --eval-json '["python3","eval.py"]' (never shell=True) \
  --min | --max \
  [--mode git|spec] [--base-ref REF] \
  [--backend-cmd ARG... | --backend-cmd-json '[...]'] \
  [--fingerprint-cmd ARG... | --fingerprint-cmd-json '[...]'] \
  [--heldout ARG... | --heldout-json '[...]'] \
  [--unit UNIT] [--jitter-floor F] \
  [--confirm-runs N] [--confirm-agg median|worst] \
  [--lane TOK ...] [--max-legs N] [--max-gpu-evals N] \
  [--max-wall-minutes M] [--max-evals-per-hour N] [--max-queued N] \
  [--infra-error-limit N] [--eval-timeout S] \
  [--leg-max-submissions N] [--leg-quiet-timeout S] [--leg-hard-timeout S] \
  [--context-delta-tokens N] [--plateau-threshold 0..100] \
  [--build-cache disabled|per-slot] [--workspace DIR]

# Run 1..K parallel legs (K >= 3 adds a lane=any, bold wildcard slot; bold and post-stall legs inject an anti-anchoring stance)
thebees climb run --id ID [--workers K] [--harness SEAT] [--no-local] [--json]

# Worker-side submission (exempt from refuse_if_worker; atomic .climb_outbox/.climb_inbox IPC)
thebees climb submit [PATH] [--wait] [--timeout S]

# Re-evaluate best/ (or run heldout) outside the loop
thebees climb eval --id ID [--heldout] [--json]

# Inspect, halt, and clean inactive staging/eval dirs
thebees climb status --id ID [--json] [--watch] [--interval S]
thebees climb stop --id ID
thebees climb gc [--id ID] [--dry-run] [--json]
```

## Evaluator contract (`schema: 1`)

`--eval` (or `--backend-cmd`) runs as an argv list with an allowlisted env (`PATH`, `HOME`, `LANG`, `TMPDIR`, cache homes,
plus `THEBEES_CANDIDATE_DIR`, `THEBEES_BASE_REF`, `THEBEES_EVAL_RESULT`, `THEBEES_TICKET_ID`, `THEBEES_BACKEND_STATE`,
`THEBEES_CANCEL_FILE`). `THEBEES_REDIS_URL`, `SWARM_REDIS_URL`, `THEBEES_CLIMB_*`, and `SSH_AUTH_SOCK` are stripped
from local evals (`SubprocessBackend` passes `SSH_AUTH_SOCK` and `CLIMB_STUDIO_*` so remote queue adapters can authenticate).

Write strict JSON to `$THEBEES_EVAL_RESULT` and exit `0` (even for `invalid_candidate` gate failures):

```json
{
  "schema": 1,
  "status": "ok",
  "pass": true,
  "score": 142.8,
  "complexity": 180,
  "metrics": {"decode_tps": 142.8, "max_abs_err": 0.0004},
  "detail": "gate ok; median of 3 decode runs",
  "gate_failures": []
}
```

- `status`: `"ok" | "invalid_candidate" | "infra_error" | "timeout"`.
- `complexity`: non-negative **`int`** (used for simplicity tie-breaks within `jitter_floor`).
- Only `"ok"` and `"invalid_candidate"` are cached; `"infra_error"` and `"timeout"` are never cached.
- `peak_raw_score` anchors jitter-floor simplicity tie-breaks so smaller candidates cannot ratchet quality downward.
- Require `max_gpu_evals >= confirm_runs` so the baseline is confirmed before legs launch.

## Recipes

### 1. Improving `tok/s` / latency in `mlx-serve` or `sushi` (`--mode git`)

Use git mode for Metal/Zig/CUDA kernels, dispatch paths, or engine code. Enforce correctness/parity inside `--eval`
**before** measuring throughput, and keep `--heldout` separate so workers cannot overfit one prompt/shape.

```bash
thebees climb init \
  --id mlx-decode-tps \
  --mode git \
  --workspace /path/to/mlx-serve \
  --goal "Maximize single-stream decode tok/s without numeric regression" \
  --keep src/kernels/decode.metal \
  --keep src/decode_dispatch.zig \
  --eval-json '["python3", "/path/to/eval_decode.py"]' \
  --heldout-json '["python3", "/path/to/eval_decode.py", "--heldout"]' \
  --fingerprint-cmd-json '["python3", "/path/to/hw_fingerprint.py"]' \
  --max --unit tok/s \
  --confirm-runs 3 --confirm-agg median \
  --jitter-floor 0.8 \
  --lane tiling --lane occupancy --lane fusion --lane memory \
  --build-cache per-slot \
  --max-legs 12 --max-gpu-evals 60

thebees climb run --id mlx-decode-tps --workers 3
```

Notes for `mlx-serve` / `sushi` speed climbs:
- **Hard gate first:** run unit/parity/output-hash checks before timing and emit `status: "invalid_candidate"` on failure
  (exit `0` so it caches and does not trip the `infra_error` circuit breaker).
- **Serialize GPU access:** keep `--eval` behind your GPU lock or remote queue adapter; `--workers K` parallelizes
  worker exploration while the FIFO eval queue runs one hardware eval at a time.
- **Keep builds isolated:** `--build-cache per-slot` sets a per-slot `CARGO_TARGET_DIR` and skips shared `sccache` /
  `build_cache.env` dirs; use `--build-cache disabled` for non-Cargo or fully clean builds.
- **Fingerprint the runtime:** include model/pack hash, compiler/toolchain version, and target GPU/host in
  `--fingerprint-cmd` so changing hardware or packs invalidates `cache/evals.jsonl` automatically.
- **Respect host safety rules:** obey your repo's memory ceiling, chunk limits, and borrow rules inside `--eval` /
  `--backend-cmd`.

### Pairing with `insight` (Apple Silicon / Metal / Sushi)

Before launching a Metal / `sushi` / `mlx-serve` climb, pair `thebees climb` with `insight` (`~/.agents/skills/insight/SKILL.md`) so workers never hillclimb the wrong subsystem or chase shader micro-tweaks on a DRAM-saturated or CPU-stalled run:

1. **Pick `--keep` and `--lane` from `insight` first (before `climb init`):**
   Capture a baseline `SUSHI_TIMELINE_TRACE=/tmp/base.jsonl` (`SUSHI_TIMELINE_DISPATCH=relaxed` for concurrent Metal 4 DAGs, or `=1` for serialized per-kernel timestamps) and run:
   ```bash
   insight stream /tmp/base.jsonl --last-burst --model dsv41-exl3 --peak-bw-gbs 800
   insight kernels /tmp/base.jsonl --last-burst --phase decode --model dsv41-exl3 --sort headroom --top 15
   insight spec --trace /tmp/base.jsonl --last-burst --model dsv41-exl3 --peak-bw-gbs 800
   ```
   - `>=70%` peak DRAM BW → skip shader micro-tweaks; climb algorithmic/spec/batching levers (`insight spec` what-if table) or fusion cuts that drop bytes moved.
   - GPU Busy `>=90%` & `<70%` peak BW → put the top `--sort headroom` kernels into `--keep`, and inspect them with `insight air --trace /tmp/base.jsonl --manifest <metallib.manifest.json> --top 10` to choose real `--lane` axes (tiling, occupancy, register pressure, bank conflicts, dispatch fusion).
   - CPU Stalled / GPU Idle `>5%` → run `insight cpu /tmp/base.jsonl --last-burst --binary <bin>` and put the hot Rust/Zig dispatch/collective path in `--keep` instead of `.metal` files.
2. **Feed compiler-exact AIR & trace diffs into the climb:**
   - Inside `--eval`, emit `insight stream --format json` / `insight kernels --sort headroom --format json` numbers into `metrics` (`gpu_busy_pct`, `eff_bw_gbs`, `top_headroom_kernel`, `top_headroom_ms`) and compare promoted incumbents with `insight diff /tmp/base.jsonl /tmp/best.jsonl --last-burst --phase decode`.
   - Workers editing `.metal` kernels can self-gate register/shuffle/bank-conflict regressions offline before submitting via `insight air --compare base.metal cand.metal --kernel <name> --fc ...`, or verify micro-kernels with `insight pick base.metal cand.metal --kernel <name> --counters`.
   - For thermally-locked single-box A/B verification of promoted winners, wrap the heldout check in `insight bench run-arm` + `insight bench compare --max-drift 25 --require-sha`.

### 2. Quantization spec calibration (`--mode spec`, e.g. `kld-calib` / `sashimi`)

Use spec mode when tuning standalone data files (like `spec.json`) against an immutable pack/teacher on an APFS clone:

```bash
thebees climb init \
  --id sushi-kld-spec \
  --mode spec \
  --workspace /path/to/spec-clone \
  --goal "Minimize forward-only KLD against the lossless teacher" \
  --keep spec.json \
  --eval-json '["python3", "/path/to/eval_kld.py"]' \
  --backend-cmd-json '["env", "CLIMB_STUDIO_BOX=studio2", "CLIMB_STUDIO_REMOTE_RUN_CMD=/path/to/remote_kld.sh", "/path/to/thebees/examples/climb-studio-adapter.sh"]' \
  --fingerprint-cmd-json '["python3", "/path/to/pack_fingerprint.py"]' \
  --min --unit KLD \
  --confirm-runs 1 \
  --jitter-floor 0.0005 \
  --lane expert_scales --lane attn_temp --lane per_layer \
  --max-legs 16 --max-gpu-evals 80 \
  --eval-timeout 3900

thebees climb run --id sushi-kld-spec --workers 3
```

Remote queue adapter contract (`examples/climb-studio-adapter.sh`):
- Keep `--eval-timeout` above `CLIMB_STUDIO_DEADLINE_S` so the adapter can emit a clean timeout/re-attach state.
- `THEBEES_BACKEND_STATE` persists only while a queued job's fate is unknown, so reruns re-attach instead of double-queuing.
- `best/` is updated strictly on the eval thread after promotion, so late evals completing past a leg exit still promote.

## Operations & troubleshooting

- **Monitor:** `thebees climb status --id ID --watch` (exits automatically once the climb stops running).
- **Stop cleanly:** `thebees climb stop --id ID` (touches `stop`, cleared automatically when `run` exits; `SIGINT`/`SIGTERM`
  cancels active `LocalBackend` eval process groups without tripping `circuit_open`).
- **Clean up:** `thebees climb gc --id ID [--dry-run]` removes orphaned `staging/` and `eval_runs/` dirs from inactive climbs.
- **`claude_unavailable_for_zero_tools`:** at least one unblocked Claude seat must be available in `headroom` for the
  zero-tools referee/stretch gates. Check `thebees headroom`.
- **`circuit_open`:** `infra_error_limit` consecutive `infra_error` outcomes (including confirmation runs) halted the climb.
  Inspect `history.jsonl` and fix the evaluator/environment before starting a new climb or resetting.
- **`edit_outside_keep`:** workers cannot modify files outside `--keep`, move `HEAD` in git mode, alter `.git`, or plant
  symlinked `.climb_outbox`/`.climb_inbox` dirs.
