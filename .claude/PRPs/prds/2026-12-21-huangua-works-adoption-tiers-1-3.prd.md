# PRD: Adopt Proven Safeguards & UX Improvements from `huangua-works` (Tiers 1-3)

**Date:** 2026-12-21
**Status:** APPROVED (2026-12-21)
**Branch:** `docs/huangua-works-adoption-plan` (branched from `main` `839d065`)
**Source Report:** `secrets/huangua-works/huangua-works-analysis-report-2026-12-20.md` (read-only analysis; 0 secrets)

No secrets, credentials, connection strings, or private IDs appear in this document.

---

## Problem Statement

`jsk-app` already has a solid full-stack foundation (FastAPI, PostgreSQL 16, Redis 7, Next.js 16.4.6, Tailwind v4, WebSocket live chat, pseudonymized LINE identities, outbox delivery tracking, and DB-configurable permissions). However, the sibling production system `huangua-works` has hardened several operational, security, LINE Messaging, UI quality-gate, and elder-accessibility layers that `jsk-app` either lacks or only partially covers.

At the same time, `huangua-works` contains **six concrete weaknesses** and **eight production gotchas** documented in its analysis report. Adopting its strengths naively would import those flaws into `jsk-app`. This PRD defines a clean, 3-tier adoption roadmap (12 independently shippable PRs) that imports only verified strengths while explicitly blocking or fixing every known weakness at the design level.

---

## Existing `jsk-app` Baseline (Do NOT Rebuild)

The following capabilities already exist on `main` (`839d065`) and must be preserved and extended rather than duplicated:

- **Runtime stack**: FastAPI + async SQLAlchemy 2.0 + PostgreSQL 16 + Redis 7 + Next.js 16.4.6 + Tailwind CSS v4 + WebSocket live chat.
- **UI class merging**: `frontend/lib/utils.ts` (`cn()` using `clsx + tailwind-merge`).
- **Media & upload primitives**: `backend/app/utils/mime_sniff.py` (`sniff_mime`), `backend/app/api/v1/endpoints/media.py` (`check_private_token`, `MAX_UPLOAD_BYTES`).
- **LINE & notification services**: `backend/app/services/outbox.py`, `delivery_outcome.py`, `line_theme.py`, `flex_messages.py`, `telegram_service.py`, `handoff_service.py`, `sla_service.py`, `booking_notifications.py`, `rich_menu_service.py`, `csat_service.py`.
- **Core domain & security**: `backend/app/core/request_workflow.py`, `permissions.py`, `pseudonym_gate.py`, `date_windows.py`, `rate_limiter.py`, `http_rate_limit.py`.
- **Operational scripts**: `backend/scripts/verify_db.py`, `verify_schema_extended.py`, `verify_migration_revision.py`, `check_review_preflight.py`, `db_target.py`.

---

## Mandatory Anti-Regression Contract

### A. Six `huangua-works` Weaknesses Explicitly Excluded or Fixed on Port

No PR under this PRD may introduce any of the following defects from Section 6.2 of the source report:

1. **Non-merging `cn()`**: Keep `jsk-app`'s `frontend/lib/utils.ts` (`clsx + tailwind-merge`). Never overwrite or add a competing `cn()` helper.
2. **Truncated-title AST blind spot**: `huangua-works`'s AST lint only checks raw string `className="..."` and misses `cn('truncate', ...)`. `jsk-app`'s lint must inspect both raw string literals and arguments inside `cn(...)` calls.
3. **Partial-scope & split quality gates**: `huangua-works` scans only some admin folders and lets CI diverge from `run-gates.mjs`. `jsk-app`'s `frontend/scripts/run-gates.mjs` must scan ALL of `frontend/app/` and `frontend/components/`, execute zero-pipe (no shell pipe swallowing exit codes), mark timeouts as `INCONCLUSIVE` (non-zero exit), and serve as the single command invoked locally and in CI.
4. **Incomplete a11y & reduced-motion enforcement**: `huangua-works` only ran axe inside Storybook and left landing animations without `useReducedMotion()`. `jsk-app` must run `@axe-core/playwright` directly inside Playwright E2E specs and enforce `useReducedMotion()` on every `motion` component.
5. **Inverted border-radius token scale**: `huangua-works` set `--radius-xl` (24px) larger than `--radius-2xl` (16px). `jsk-app` must enforce strict monotonic ordering (`--radius-sm < --radius-md < --radius-lg < --radius-xl < --radius-2xl`) via an automated check.
6. **Admin media upload omitting magic-byte sniffing**: `huangua-works` checked `sniffImageMime` on citizen uploads but omitted it on admin media uploads. `jsk-app` must enforce `sniff_mime` + streaming bounded-body reads across **every** upload endpoint (citizen LIFF, admin media, rich menu image, live chat).

### B. Eight Production Gotchas Preserved as Non-Negotiable Invariants

From Section 6.1 of the source report:

1. **ES256 LIFF verification**: Always verify LIFF ID tokens via LINE's `POST /oauth2/v2.1/verify` API, never with a local HS256 secret check.
2. **No duplicate Push on ambiguous Reply**: When a LINE Reply Token returns HTTP 400 on retry (`ambiguous`), never fall back to Push (round 1 may already have delivered).
3. **Zero external I/O inside DB transactions**: Commit leases/state before calling LINE, Telegram, Discord, or S3/object storage.
4. **Schema-scoped Postgres backups**: Always invoke `pg_dump --schema=public` over session pooler port `5432` (never transaction pooler port `6543`) to avoid cloud-internal tables breaking restore.
5. **No cookie mutation inside Next.js 16 Server Components**: Clear/refresh session cookies only inside Route Handlers (or FastAPI backend endpoints).
6. **`agentRules: false` in `frontend/next.config.js`**: Prevent Next.js 16.4+ tooling from silently mutating `AGENTS.md`.
7. **`NOTIFY-01` delivery honesty**: Never record a multi-channel notification as "sent" when every channel was skipped; at least one channel must confirm real delivery.
8. **No unawaited fire-and-forget drops on critical notifications**: Critical notifications must either be awaited within the request budget or persisted to a durable outbox before returning.

---

## Solution Scope: 3 Tiers, 12 Independently Shippable PRs

Each workstream lands on its own branch (`feat/...` or `chore/...`) from `main` via `AGENTS.md` workflow, never bundled into a single large PR.

### Tier 1 — High-ROI Guardrails & Operational Safety (4 PRs)

| ID | Workstream | Primary Value | Key Deliverables |
|---|---|---|---|
| **T1.1** | UI Quality Gates & Zero-Pipe Runner | Stops contrast, emoji, hardcode, native `<select>`, truncated-label, a11y, and motion regressions before merge | `frontend/scripts/run-gates.mjs`, `frontend/lib/design/contrast-pairs.ts` + Vitest check, `lint_hardcodes.py`, `check_no_emoji.py`, `lint_native_select.py`, `cn()`-aware `lint_truncated_title_ast.mjs`, `probe-tailwind.mjs`, monotonic radius check, `@axe-core/playwright` E2E check, `useReducedMotion()` check, single CI job invocation |
| **T1.2** | Production Preflight & Schema Health | Catches misconfigured envs, reused secrets, partial optional integrations, and invalid DB indexes before deploy | `backend/scripts/verify_env.py` (placeholder/short/reused-key/partial-optional checks), `indisvalid` index & bad-constraint audit in `backend/scripts/verify_schema_extended.py`, `optional: true` non-blocking health probe contract |
| **T1.3** | Zero-Cost Encrypted Backup & Restore Drill | Guarantees recoverable AES-256 offsite backups on Google Drive with zero monthly cost | `scripts/backup.sh`, `scripts/backup-gdrive.ps1`, `docs/BACKUP.md` (`pg_dump --schema=public` port `5432`, AES-256-CBC via `WSLENV`, `.sha256`, `rclone`, `finally` plaintext cleanup, verified local restore drill) |
| **T1.4** | Universal Upload Hardening & Media Leak Test | Closes header-spoofed size DoS, magic-byte bypass, and accidental private URL/token leaks | `backend/app/utils/bounded_upload.py` streaming size guard, uniform `sniff_mime` + bounded read on ALL upload endpoints (LIFF, admin media, rich menu, live chat), static `backend/tests/test_media_read_leak.py` |

### Tier 2 — LINE & Notification Hardening (4 PRs)

| ID | Workstream | Primary Value | Key Deliverables |
|---|---|---|---|
| **T2.1** | Multi-Channel Staff Alerts & Per-Channel Settlement | Adds optional staff LINE OA + Discord channels beside Telegram with zero duplicate alerts on partial failure | Optional `staff_line_oa` and `discord` notifiers, per-channel outcome tracking so retries resend only failed channels, `NOTIFY-01` rule (>=1 real delivered channel required for SENT) |
| **T2.2** | LINE Reply Error Classification & Duplicate-Push Guard | Eliminates duplicate LINE messages after transient 400 retry failures and keeps DB connections free during API calls | Explicit classifier (`auth_failed` 401/403, `expired` first-400, `ambiguous` retry-400 -> never Push, `5xx` retry with backoff), external-I/O-outside-TX audit, `X-Line-Retry-Key` coverage |
| **T2.3** | LIFF, CSAT & Rich Menu Operational Polish | Prevents ES256/redirect loops, stale CSAT votes, biased rating buttons, and disappearing rich menus | Audit ES256 LIFF verification path, `LiffStateRedirect` safe redirect guard blocking `//` and `\`, CSAT `roundRef` closed-round binding + neutral star button styling (`csat_service.py`), Rich Menu create-and-set-default-before-delete swap order |
| **T2.4** | Rate-Limit Policy Registry & Atomic Redis Window | Guarantees auth fails closed while citizen intake fails open when Redis is down; reduces NAT collisions | `backend/app/core/rate_limit_policies.py` (`fail_closed` for auth/login/password-reset, `fail_open` for public/LIFF read+submit) with policy enforcement tests, atomic Redis `ZADD` + `ZRANK` sliding window |

### Tier 3 — Citizen/Elder UX & Operations Enhancements (4 PRs)

| ID | Workstream | Primary Value | Key Deliverables |
|---|---|---|---|
| **T3.1** | Zero-SMTP Staff Password Recovery | Enables local-office password recovery when staff do not monitor institutional email | Phase A: SUPER_ADMIN single-use 15-min QR token (SHA-256 stored, atomically burned); Phase B: optional 1:1 LINE binding intercepting recovery tokens before chat-history persistence |
| **T3.2** | Dashboard Stats Accuracy & Accessible Charts | Ensures honest Bangkok calendar-day trend reporting and screen-reader chart parity | Audit/enforce Bangkok calendar-day continuity without `.slice(-30)`, honest missing-day notice instead of zero-filling, `sr-only` data tables on dashboard charts |
| **T3.3** | Elder-Friendly UI Components & Live-Chat Note Isolation | Prevents LIFF back-button breaks, double-submit closes, overwritten internal notes, and Next.js doc mutations | `ErrorSummary` focusing invalid fields without mutating URL `#` hash, `ConfirmDialog` close-lock while pending, verify `adminNote` edits do not broadcast over WebSocket to overwrite drafts, `agentRules: false` in `frontend/next.config.js` |
| **T3.4** | Bot 5-Min Pre-Intake Photo Buffer, Single-Field Edit & `/admin/design` Inspector | Reduces citizen friction when sending photos before starting intake and gives live contrast auditing | 5-minute TTL pre-intake photo buffer + summary single-field jump-back edit in bot intake flow, live rendered `/admin/design` contrast inspector reusing `contrast-pairs.ts` |

---

## Non-Goals

- Replacing FastAPI, WebSocket live chat, or SQLAlchemy/Alembic with Next.js Serverless / SSE / Drizzle.
- Rebuilding features `jsk-app` already provides (`cn()`, `pseudonym_gate`, `permissions`, `request_workflow`, `date_windows`).
- Using real production secrets or reading `secrets/secret-keys.txt` during planning, development, or testing.
- Changing existing UI copy away from Thai or introducing emoji anywhere.
- Shipping all 12 workstreams in a single combined PR.

---

## Acceptance Criteria

- **Per-PR**: All relevant pytest/vitest/playwright suites pass, `ruff` / `eslint` / `tsc` pass with 0 new errors, zero secrets, zero emoji, comments strictly why-only, independent review passes, CI/E2E/Encoding/CD green on `main`.
- **Anti-Regression**: All 6 excluded weaknesses and 8 gotcha invariants verified explicitly in each relevant PR's tests and review checklist.
- **Tier 1 Exit**: Local and CI invoke the exact same `run-gates.mjs`; `verify_env.py` and `verify_schema_extended.py` run cleanly against local test targets; encrypted backup restore drill passes on local Postgres with table/index count parity; all upload routes enforce `sniff_mime` + streaming size cap with `test_media_read_leak.py` green.
- **Tier 2 Exit**: Partial notification failures retry only failed channels and never report `SENT` with 0 deliveries; ambiguous retry 400 never triggers Push; CSAT binds `roundRef` and uses neutral star styling; rate-limit Redis-outage behavior matches the policy registry in tests.
- **Tier 3 Exit**: Zero-SMTP QR recovery token burns atomically after 1 use and expires at 15 min; charts expose `sr-only` tables and flag missing days honestly; `ErrorSummary` never mutates `#` hash; `adminNote` updates leave active operator drafts intact; pre-intake photos expire cleanly after 5 minutes.
