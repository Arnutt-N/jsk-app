<!-- GENERATED — do not hand-edit. Regenerate: node .agents/scripts/gen-handoff-views.cjs -->
# Handoff Board (generated)

> **Last generated**: 2026-12-20 23:18 (from newest checkpoint)
> 363 active handoffs, 12 platforms, 0 queued directed handoff(s).

> Regenerate after any handoff: `node .agents/scripts/gen-handoff-views.cjs`

## Agent Status

| Platform | Status | Last active | Queued | Last task | Summary |
|----------|--------|-------------|--------|-----------|---------|
| antigravity | AVAILABLE | 2026-12-20 23:18 | 0 | Shipped C2 booking reminder query optimization (PR #410, squash cb1a285) and deleted 2 stale local branches; prod migrat | `project-log-md/antigravity/session-summary-20261220-2318.md` |
| claude_code | AVAILABLE | 2026-12-20 20:01 | 0 | State refresh only. PR #408 merged the previous handoff, so main moved from 423bad8 to 0f3b808 with CI, E2E, Encoding an | `project-log-md/claude_code/session-summary-20261220-2001.md` |
| cline | AVAILABLE | 2026-09-27 20:08 | 0 | Merged PR 236 codebase-review-fix batch F1-F7: SQL-like escaping pagination bounds broadcast fan-out dedup LINE-ID log m | `project-log-md/cline/session-summary-20260927-2008.md` |
| codex | AVAILABLE | 2026-11-25 14:59 | 0 | Codex read-only review of PR 355 and morning release: N01-N14 plus F01-F16, with ordered fixes and measurement checks | `project-log-md/codex/session-summary-20261125-1459.md` |
| gemini_cli | AVAILABLE | 2026-04-03 12:00 | 0 | Redesigned the login page to align with the new landing page aesthetic (glassmorphism, shared backgrounds, brand mark).  | — |
| kilo_code | AVAILABLE | 2026-09-13 18:22 | 0 | Feature-line audit map: PRD + 19-task PRP plan (4 Critical + ~30 High fixes across 19 features); plan revised to clear d | `project-log-md/kilo_code/session-summary-20260913-1822.md` |
| kimi_code | AVAILABLE | 2026-10-25 13:55 | 0 | Merged PR #299: admin UI polish batch (reply-objects SKN->JSK rename+migration, canned badge removal, rich-menu shared S | `project-log-md/kimi_code/session-summary-20261025-1355.md` |
| muse_code | AVAILABLE | 2026-10-11 15:10 | 0 | Merged PR #248 (act-on-8 fixes + 6 review findings) via guarded squash d5dbef9 after independent PASS+NOTES verdict; del | `project-log-md/muse_code/session-summary-20261011-1510.md` |
| open_code | AVAILABLE | 2026-08-25 07:39 | 0 | LIFF smoke-test plan for PR #202 drafted+reviewed (.scratch/liff-smoke-pr202/smoke-test-plan.md, REV1: 5 findings fixed) | `project-log-md/open_code/session-summary-20260825-0739.md` |
| pi | AVAILABLE | 2026-10-27 12:25 | 0 | Codebase review: Task 22 backend ruff gate done, PR #301 draft CI green; 29 tasks remain starting with Phase 0 CI tasks | `project-log-md/pi/session-summary-20261027-1225.md` |
| qoder | AVAILABLE | 2026-08-29 23:21 | 0 | Merged PR #206 + #207 to main (8ddbda3, beaff04) — resolved #206 generated-state conflicts (kept both 21:58/22:44 record | `project-log-md/qoder/session-summary-20260829-2321.md` |
| zcode | AVAILABLE | 2026-09-06 22:56 | 0 | codebase-review-fix on PR #228 CLOSED via PR #229 (squash e63ee9f, CI 4/4, CD success): review found 0 Critical/High; 3  | `project-log-md/zcode/session-summary-20260906-2256.md` |

## Handoff Queue

_Queue empty — no pending directed handoffs._

## Needs attention

_None — no blocked checkpoints._

## Recent Activity

| When | From → To | Task | Checkpoint |
|------|-----------|------|------------|
| 2026-12-20 23:18 | antigravity → all | Shipped C2 booking reminder query optimization (PR #410, squash cb1a285) and deleted 2 stale local branches; prod migration 20261220_01_bk_r | `handover-antigravity-20261220-2318.json` |
| 2026-12-20 20:01 | claude_code → all | State refresh only. PR #408 merged the previous handoff, so main moved from 423bad8 to 0f3b808 with CI, E2E, Encoding and CD all green. No a | `handover-claude_code-20261220-2001.json` |
| 2026-12-09 19:38 | claude_code → all | Attempted to force both CI-only concurrency flakes (50 and 30 parametrized attempts in a throwaway PR) and reconciled the issue tracker: 13  | `handover-claude_code-20261209-1938.json` |
| 2026-12-09 15:44 | claude_code → all | Investigated the intermittent staff-resend 500 (claim token arriving as an int), recorded it as a tracked issue with the CI evidence, and me | `handover-claude_code-20261209-1544.json` |
| 2026-12-09 04:10 | claude_code → all | Closed the last two LINE audit items as merged PRs #401 (quick-reply icon in the preview) and #402 (Flex renderer now reads aspectRatio, box | `handover-claude_code-20261209-0410.json` |
| 2026-12-08 17:05 | claude_code → all | Closed the three carried-over items from the 2026-11-30 LINE audit as three merged PRs: JSK brand palette across LINE Flex bubbles and admin | `handover-claude_code-20261208-1705.json` |
| 2026-11-30 07:38 | antigravity → all | Completed read-only audit of LINE reply messages (Flex, Carousel, Text, TextV2, Emoji, QuickReply) vs JSK App web Design System and LINE Mes | `handover-antigravity-20261130-0738.json` |
| 2026-11-30 03:30 | antigravity → all | Merged PRs #389-#392 (20261129 review fixes) and PR #394 (underscore revision fix for verify_migration_revision.py); verified prod DB at 202 | `handover-antigravity-20261130-0330.json` |
| 2026-11-29 13:03 | claude_code → all | Closed all 25 findings from project-log-md/codex/jskapp-codebase-review-20261128.md across 4 merged PRs (#384 3d134a0, #385 4c1e174, #386 cb | `handover-claude_code-20261129-1303.json` |
| 2026-11-28 17:57 | claude_code → all | Completed the full codex review backlog: N10, N06/N07, N04/N05/N13/N14, F01-F16 plus deferred follow-ups (F02/F03/F06 test gaps closed). 28  | `handover-claude_code-20261128-1757.json` |
