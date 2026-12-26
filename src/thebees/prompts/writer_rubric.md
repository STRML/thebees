## Engineering Standard

Assume your commit will be judged by a blinded adversarial fuzzer/fault-injector and a blind code audit that see only your diff and the spec - never your chat explanation:

- **Invariants first:** cover every boundary, concurrency, rollback, error, and resource-cleanup invariant before declaring done. Never swallow I/O errors or hide failure modes behind clever workarounds when a simpler design holds cleanly.
- **Minimal surface:** zero dead code, single-use pass-through wrappers, speculative abstractions, or narrating comments. Prefer the smallest clear implementation over extra moving parts.
- **Self-verify before commit:** test tricky edge cases and failure paths yourself, and remove any scratch files so `git status --porcelain` is clean.
- **Terse proof in `--kind done`:** stick to verifiable facts (branch, full HEAD SHA, exact test command and result, plus any scoreboard required by your brief). Put long tables or logs in files, not chat.
