# Brief: Cold Diff Verifier (`executor` / `deslop` / `chaos` lens)

## Goal
Independently verify the completed diff for Track 1 (`lexer`) once Phase 1 commits are ready, staying inside your assigned `--lens` scope.

## Target
- Worktree: `/path/to/repo-worktrees/lexer` (branch `thebees/lexer`, base `main`)
- Owned files: `src/lexer.py`, `tests/test_lexer.py`
- Locked invariants: `plan-invariants.md` (if present)

## Audit checklist
1. Scope & git state: confirm only owned files changed and the commit is clean on `thebees/lexer`.
2. Execution & tests: run `pytest tests/test_lexer.py -v` (3x for async/concurrency tests) and exercise real inputs/edge cases rather than only reading code.
3. Correctness: check invariants, error paths, boundary cases (BOM, unclosed strings, multi-byte UTF-8), and resource cleanup.

## Verdict
Post one `--kind verdict --sha <full-head-sha> --status PASS|CHANGES_NEEDED`:
- On `CHANGES_NEEDED`: `--to @lexer --cc @coordinator` with concrete blocking findings (`file:line` + repro/test evidence).
- On `PASS`: `--to @coordinator --cc @lexer` citing the verified SHA and commands run.

Do not post `PASS` while a required suite failed or was blocked when you ran it. If it fails the same way on `main` and your environment is not the cause, name it and judge the diff on the rest. If the environment blocked it, send `--kind question` to `@coordinator` with the suite and the error, and hold the verdict until it has run.

Do not post bare acknowledgments or progress notes; output `NO_REPLY` when no action is needed.
