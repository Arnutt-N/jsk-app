# Todo — LINE brand colors, auth lock pin, LINE API gaps

Playbook: bug-fix (three units), lead-owned with delegated implementation.
Throughput checkpoint: 3 independent workstreams, disjoint files, separate worktrees (D:/jsk-color, D:/jsk-auth, D:/jsk-line). No shared mutable state: each branch touches different files.

## Unit 1 — JSK Brand Blue on LINE Flex → PR #397 (CI green)

- [x] Read worker.md + brief (lead)
- [x] Delegate: backend theme module; 16 sites replaced
- [x] Delegate: frontend preview constant; 6 sites replaced
- [x] Tests assert brand colors, no #1DB446 / #aaaaaa / #17c950
- [x] Verify: pytest flex suite 12 passed, vitest 8 passed, tsc exit 0
- [x] Lead review diff; dropped unused BRAND_ACCENT, replaced guessed contrast with measured
- [x] CI fix: ruff I001 import block (a48dfb3)

## Unit 2 — Password reset lock order → PR #398 (tests only)

- [x] Confirm finding #10 cycle is closed by PR #391 (account-first lock, plain SELECT takes no lock)
- [x] Pin the invariant with 2 regression tests
- [x] Mutation proof: removing for_update=True fails the test
- [x] Verify: pytest 8 passed, ruff clean

## Unit 3 — LINE Messaging API gaps → PR #399

- [x] TextMessageV2 keeps substitution (fail-first proven)
- [x] Imagemap `{base_url}/{width}` route with width allowlist (fail-first proven)
- [x] Remove hardcoded Mon-Fri 08:00-17:00 line (fail-first proven)
- [x] Verify: 14 new tests pass, 41 adjacent tests pass, ruff clean

## Notes

- All three subagents died mid-run on an upstream API 503 (opencode.ai DNS). Lead finished the work.
- Local full-suite run on the color branch: 188 failed / 1606 passed — all failures are
  "Failed: PostgreSQL..." from the missing local DB, not this change. CI Backend Pytest passes.
