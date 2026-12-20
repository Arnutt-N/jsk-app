# `huangua-works` Adoption (Tiers 1-3) Implementation Plan

> **For agentic workers:** Execute ONE workstream per branch/PR from `main` using `superpowers:subagent-driven-development` or `superpowers:executing-plans`. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Adopt proven operational, security, LINE Messaging, UI quality-gate, and elder-accessibility safeguards from `huangua-works` into `jsk-app` across 12 independently shippable PRs (Tiers 1-3), while explicitly rejecting or fixing all 6 known `huangua-works` weaknesses and enforcing all 8 production gotcha invariants.

**Architecture:** Preserve `jsk-app`'s FastAPI + async SQLAlchemy 2.0 + PostgreSQL 16 + Redis 7 + Next.js 16.4.6 + Tailwind v4 + WebSocket architecture. Extend existing modules (`mime_sniff.py`, `outbox.py`, `csat_service.py`, `rich_menu_service.py`, `rate_limiter.py`, `verify_schema_extended.py`, `frontend/lib/utils.ts`) rather than rewriting them.

**Tech Stack:** FastAPI, Python 3.13+, SQLAlchemy 2.0+, Alembic, PostgreSQL 16+, Redis 7+, Next.js 16.4.6, React 19.2+, TypeScript 5.x, Tailwind CSS v4, Vitest, Playwright, pytest, ruff, ESLint, `rclone`, `openssl`.

**Source PRD:** `.claude/PRPs/prds/2026-12-21-huangua-works-adoption-tiers-1-3.prd.md`

## Metadata

| Field | Value |
|---|---|
| Total PRs | 12 (Tier 1: 4, Tier 2: 4, Tier 3: 4) |
| Recommended Order | T1.4 -> T1.2 -> T1.1 -> T1.3 -> T2.2 -> T2.4 -> T2.3 -> T2.1 -> T3.3 -> T3.2 -> T3.1 -> T3.4 |
| Base Branch | `main` (`839d065`) |
| Reference Report | `secrets/huangua-works/huangua-works-analysis-report-2026-12-20.md` |

## Global Constraints (Bind ALL 12 PRs)

- **Local DB ONLY for tests/drills**: ALWAYS set `ENV_FILE=D:\genAI\jsk-app\backend\app\.env` and assert `not settings.is_remote_database`. Never load `backend/.env` (`remote` target).
- **Iron Rules — Secrets**: Never read `secrets/secret-keys.txt`. Never print `DATABASE_URL`, tokens, keys, passwords, or private IDs in code, tests, logs, commits, or chat.
- **Zero emoji**: Do not add emoji in code, copy, tests, docs, comments, or commit messages.
- **Comments carry why-only**: No section banners, no signature-repeating docstrings, no narrations.
- **Six anti-weakness rules (never import from `huangua-works`)**:
  1. Keep `frontend/lib/utils.ts` `cn()` (`clsx + tailwind-merge`); never replace with a non-merging helper.
  2. Truncated-title AST lint must parse both `className="..."` AND `cn(...)` arguments.
  3. One `frontend/scripts/run-gates.mjs` invoked identically locally and in CI across ALL `frontend/app/` and `frontend/components/`, zero-pipe execution, timeout => `INCONCLUSIVE` (non-zero exit).
  4. Real `@axe-core/playwright` E2E tests (not Storybook-only) + `useReducedMotion()` check on every `motion` animation.
  5. Strict monotonic border-radius tokens: `--radius-sm < --radius-md < --radius-lg < --radius-xl < --radius-2xl`.
  6. Universal `sniff_mime` + streaming bounded-body read across ALL upload endpoints (citizen LIFF, admin media, rich menu image, live chat).
- **Eight production gotcha invariants**:
  1. Verify LIFF ID tokens via LINE `POST /oauth2/v2.1/verify` (ES256), never local HS256.
  2. Never fall back to Push when a retried LINE Reply Token returns HTTP 400 (`ambiguous`).
  3. Zero external network I/O inside DB transactions.
  4. Backups always use `pg_dump --schema=public` over port `5432` (never `6543`).
  5. Never mutate cookies inside Next.js 16 Server Components; use Route Handlers or FastAPI.
  6. Keep `agentRules: false` in `frontend/next.config.js`.
  7. `NOTIFY-01`: never mark a multi-channel alert as `SENT` when all channels were skipped; require >= 1 real delivery.
  8. Never leave critical notifications as unawaited fire-and-forget tasks; await or persist in outbox.

---

# Tier 1 — High-ROI Guardrails & Operational Safety

## T1.1: UI Quality Gates & Zero-Pipe Runner

**Branch:** `chore/ui-quality-gates`

**Files:**
- Create: `frontend/scripts/run-gates.mjs`
- Create: `frontend/scripts/lint_hardcodes.py`
- Create: `frontend/scripts/check_no_emoji.py`
- Create: `frontend/scripts/lint_native_select.py`
- Create: `frontend/scripts/lint_truncated_title_ast.mjs`
- Create: `frontend/scripts/probe-tailwind.mjs`
- Create: `frontend/lib/design/contrast-pairs.ts`
- Create: `frontend/lib/design/__tests__/contrast-pairs.test.ts`
- Create: `frontend/e2e/a11y-smoke.spec.ts`
- Modify: `frontend/package.json` (add `"gates": "node scripts/run-gates.mjs"`, add `@axe-core/playwright` devDependency)
- Modify: `.github/workflows/ci.yml` (invoke `npm run gates`)

**Weakness Guards:**
- Scans ALL `frontend/app/` and `frontend/components/` (never admin-only subset).
- `lint_truncated_title_ast.mjs` inspects both `className="..."` and `className={cn(...)}` calls for `truncate` / `line-clamp-*` without a `title` prop.
- `run-gates.mjs` spawns each gate directly (no shell pipes), treats timeout as `INCONCLUSIVE` and exits non-zero, and CI calls the exact same `npm run gates` command.
- Includes monotonic `--radius-*` token check against `frontend/app/globals.css`.
- Runs `@axe-core/playwright` directly in Playwright E2E and checks `useReducedMotion()` on every file importing `motion`.
- Keeps `frontend/lib/utils.ts` `cn()` untouched.

**TDD Steps:**
- [ ] **Step 1:** Write `frontend/lib/design/__tests__/contrast-pairs.test.ts` asserting WCAG ratios >= 4.5:1 for normal text pairs and >= 3.0:1 for large/UI pairs in both light and dark token blocks read from `frontend/app/globals.css`, plus strict monotonic `--radius-sm < --radius-md < --radius-lg < --radius-xl < --radius-2xl`.
- [ ] **Step 2:** Run `npm run test:unit -- lib/design/__tests__/contrast-pairs.test.ts` (verify red before creating `contrast-pairs.ts`).
- [ ] **Step 3:** Implement `contrast-pairs.ts` and the 6 gate scripts under `frontend/scripts/`; wire `"gates"` in `frontend/package.json` and call `npm run gates` from `.github/workflows/ci.yml`.
- [ ] **Step 4:** Add fixture tests proving `lint_truncated_title_ast.mjs` catches BOTH `<span className="truncate">` and `<span className={cn('truncate', extra)}>`, and `run-gates.mjs` returns non-zero on timeout.
- [ ] **Step 5:** Add `frontend/e2e/a11y-smoke.spec.ts` using `@axe-core/playwright` on key public/admin/LIFF routes (with zero critical/serious violations).
- [ ] **Step 6:** Run `cd frontend; npm run gates; npm run lint; npm run build`, review, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\frontend
npm run gates
npm run test:unit -- lib/design/__tests__/contrast-pairs.test.ts
npx tsc --noEmit
```

---

## T1.2: Production Preflight & Schema Health

**Branch:** `chore/preflight-env-schema-health`

**Files:**
- Create: `backend/scripts/verify_env.py`
- Create: `backend/tests/test_verify_env.py`
- Modify: `backend/scripts/verify_schema_extended.py` (add `pg_index.indisvalid = false` and unvalidated `CHECK`/FK constraint checks)
- Modify: `backend/app/api/v1/endpoints/health.py` (mark optional external services with `"optional": True` so unconfigured optionals report `"unconfigured"` instead of failing overall health)
- Test: `backend/tests/test_health_probes.py`

**Weakness Guards:**
- `verify_env.py` reports **key names and pass/fail reasons only** — never prints secret values or lengths beyond minimum threshold breach (`< 32 chars`).
- Detects: placeholder values (`changeme`, `your-`, `example`), short keys, **reused keys across distinct purposes** (e.g., `SECRET_KEY == ENCRYPTION_KEY` or `LINE_ID_HMAC_KEY == SECRET_KEY`), and half-configured optional integrations (e.g., only one of a required pair is set).

**TDD Steps:**
- [ ] **Step 1:** Write `backend/tests/test_verify_env.py` covering placeholder detection, short key rejection, cross-purpose key reuse rejection, half-configured optional integration detection, and asserting zero secret values appear in output.
- [ ] **Step 2:** Run pytest on `tests/test_verify_env.py` (verify red).
- [ ] **Step 3:** Implement `backend/scripts/verify_env.py` (exit 0 on pass, exit 1 on violation, CLI flag `--target local|remote`).
- [ ] **Step 4:** Add `indisvalid` / `convalidated` checks to `backend/scripts/verify_schema_extended.py` and verify against local Postgres.
- [ ] **Step 5:** Add `"optional": True` non-blocking contract to optional integrations in `health.py` with tests in `tests/test_health_probes.py`.
- [ ] **Step 6:** Run pytest + ruff, verify `verify_env.py --target local` does not leak values, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_verify_env.py tests/test_health_probes.py -v
.\venv\Scripts\python.exe -m ruff check scripts/verify_env.py scripts/verify_schema_extended.py app/api/v1/endpoints/health.py
```

---

## T1.3: Zero-Cost Encrypted Backup to Google Drive & Restore Drill

**Branch:** `chore/encrypted-gdrive-backup`

**Files:**
- Create: `scripts/backup.sh`
- Create: `scripts/backup-gdrive.ps1`
- Create: `docs/BACKUP.md`
- Create: `backend/tests/test_backup_script_guards.py` (static contract tests — no real backup run in CI)

**Weakness Guards & Gotcha Invariants:**
- ALWAYS passes `--schema=public` to `pg_dump` (Gotcha #4) and validates port `5432` (refuses transaction pooler port `6543`).
- Passes encryption passphrase strictly via environment variable (`WSLENV` / `openssl enc -aes-256-cbc -pbkdf2 -pass env:BACKUP_PASSPHRASE`), never on command line arguments.
- Writes `.sha256` checksum alongside encrypted dump.
- Deletes unencrypted temp dump inside a `trap ... EXIT` / `finally` block regardless of success or failure.
- Retention policy: keep 7 daily backups + monthly copy from day 1 via `rclone`.

**TDD Steps:**
- [ ] **Step 1:** Write `backend/tests/test_backup_script_guards.py` statically asserting `scripts/backup.sh` contains `--schema=public`, rejects port `6543`, uses `-pass env:`, generates `.sha256`, cleans plaintext in `trap`, and contains zero secrets.
- [ ] **Step 2:** Run pytest (verify red).
- [ ] **Step 3:** Write `scripts/backup.sh`, `scripts/backup-gdrive.ps1`, and `docs/BACKUP.md` (including step-by-step restore instructions and PDPA handling notes).
- [ ] **Step 4:** Perform a real local backup + encrypt + decrypt + restore drill into a throwaway local Postgres database (never touching prod!), verify table count & index count match source schema, then drop the throwaway DB and delete local temp files.
- [ ] **Step 5:** Run pytest + ruff, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_backup_script_guards.py -v
```

---

## T1.4: Universal Upload Hardening & Static Media Leak Test

**Branch:** `fix/universal-upload-hardening`

**Files:**
- Create: `backend/app/utils/bounded_upload.py` (streaming chunk reader enforcing `max_bytes` regardless of spoofed `Content-Length` header)
- Modify: `backend/app/api/v1/endpoints/media.py` (use `read_bounded_upload` + `sniff_mime` on ALL admin media upload routes)
- Modify: `backend/app/api/v1/endpoints/liff.py` (reuse `read_bounded_upload` + `sniff_mime`)
- Modify: `backend/app/api/v1/endpoints/rich_menus.py` (reuse `read_bounded_upload` + `sniff_mime` with 1 MB LINE cap)
- Modify: `backend/app/api/v1/endpoints/live_chat.py` (audit and apply `read_bounded_upload` + `sniff_mime` to any upload route)
- Create: `backend/tests/test_bounded_upload.py`
- Create: `backend/tests/test_media_read_leak.py` (static + route test verifying private media tokens/raw storage paths are never leaked in unauthenticated list/chat JSON responses)

**Weakness Guards:**
- Directly fixes Weakness #6 (`huangua-works` omitted magic-byte sniffing on admin media uploads): EVERY upload route in `jsk-app` passes through the single `read_bounded_upload` + `sniff_mime` helper pair.
- Never trusts client `Content-Length` or `Content-Type` headers.

**TDD Steps:**
- [ ] **Step 1:** Write `tests/test_bounded_upload.py` (spoofed small `Content-Length` with oversized stream raises 413; valid JPEG/PNG/PDF bytes with spoofed `text/plain` resolves real MIME; executable bytes renamed `.jpg` rejected with 400/415) and `tests/test_media_read_leak.py`.
- [ ] **Step 2:** Run pytest (verify red).
- [ ] **Step 3:** Implement `backend/app/utils/bounded_upload.py` (`async def read_bounded_upload(upload: UploadFile, max_bytes: int, chunk_size: int = 65536) -> bytes`) and wire it into `media.py`, `liff.py`, `rich_menus.py`, and `live_chat.py`.
- [ ] **Step 4:** Verify all existing upload/media/rich-menu/LIFF tests pass unmodified.
- [ ] **Step 5:** Run pytest + ruff, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_bounded_upload.py tests/test_media_read_leak.py tests/test_upload_security.py -v
.\venv\Scripts\python.exe -m ruff check app/utils/bounded_upload.py app/api/v1/endpoints/media.py app/api/v1/endpoints/liff.py app/api/v1/endpoints/rich_menus.py tests/test_bounded_upload.py tests/test_media_read_leak.py
```

---

# Tier 2 — LINE & Notification Hardening

## T2.1: Multi-Channel Staff Notifications & Per-Channel Settlement

**Branch:** `feat/staff-notify-settlement`

**Files:**
- Create: `backend/app/services/notify_settlement.py` (pure per-channel settlement tracker + `NOTIFY-01` evaluator: `overall_sent = any(o is DeliveryOutcome.SENT for o in outcomes.values())`)
- Create: `backend/app/services/staff_line_oa_service.py` (optional secondary LINE OA notifier for staff handoff/alerts; PDPA-safe summary only, never raw citizen PII)
- Create: `backend/app/services/discord_notify_service.py` (optional Discord webhook notifier, disabled by default)
- Modify: `backend/app/services/handoff_service.py` (wire optional `staff_line_oa` + `settlement` after DB commit)
- Modify: `backend/app/services/sla_service.py` (use `notify_settlement` so retries skip already-delivered channels)
- Modify: `backend/app/core/config.py` (add optional env settings, default off)
- Create: `backend/tests/test_notify_settlement.py`

**Weakness Guards & Gotcha Invariants:**
- Enforces Gotcha #3 (send after commit, never inside DB TX), Gotcha #7 (`NOTIFY-01`: all-skipped => `NOT_SENT`, never `SENT`), and Gotcha #8 (never unawaited fire-and-forget drop).
- Marks new optional channels `"optional": True` in health checks (matching T1.2).

**TDD Steps:**
- [ ] **Step 1:** Write `tests/test_notify_settlement.py`: (a) Telegram `SENT` + staff LINE `NOT_SENT` -> retry sends ONLY staff LINE; (b) all channels skipped/disabled -> `overall_sent` is `False` (`NOTIFY-01`); (c) no raw citizen LINE ID/phone/email leaks in staff alert payload.
- [ ] **Step 2:** Run pytest (verify red).
- [ ] **Step 3:** Implement `notify_settlement.py`, `staff_line_oa_service.py`, `discord_notify_service.py`, and integrate with `handoff_service.py` and `sla_service.py`.
- [ ] **Step 4:** Verify existing Telegram/SLA/handoff tests pass unmodified.
- [ ] **Step 5:** Run pytest + ruff, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_notify_settlement.py -v
```

---

## T2.2: LINE Reply Error Classification & Duplicate-Push Guard

**Branch:** `fix/line-reply-error-classification`

**Files:**
- Create: `backend/app/services/line_reply_classifier.py` (classifies LINE API reply exceptions into `AUTH_FAILED` [401/403], `EXPIRED` [first-attempt 400], `AMBIGUOUS` [retry-attempt 400 — **MUST NOT** fall back to Push], `TRANSIENT` [5xx / timeout], `DEFINITE_OTHER` [other 4xx])
- Modify: `backend/app/services/outbox.py` (use classifier for `OutboxKind.REPLY`, preserve `X-Line-Retry-Key` on Push/retry calls)
- Modify: `backend/app/services/line_service.py` (audit and verify all reply/push paths accept `retry_key` and never hold DB sessions during HTTP calls)
- Create: `backend/tests/test_line_reply_classifier.py`

**Weakness Guards & Gotcha Invariants:**
- Directly enforces Gotcha #2 (retry 400 -> `AMBIGUOUS`, zero Push fallback) and Gotcha #3 (zero external I/O inside DB transactions).

**TDD Steps:**
- [ ] **Step 1:** Write `tests/test_line_reply_classifier.py` testing all 5 classes including `attempt == 1` HTTP 400 (`EXPIRED`) vs `attempt >= 2` HTTP 400 (`AMBIGUOUS` -> Push mock `assert_not_awaited()`).
- [ ] **Step 2:** Run pytest (verify red).
- [ ] **Step 3:** Implement `line_reply_classifier.py` and integrate with `outbox.py` / `line_service.py`.
- [ ] **Step 4:** Verify all webhook/outbox/message-intake tests pass.
- [ ] **Step 5:** Run pytest + ruff, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_line_reply_classifier.py -v
```

---

## T2.3: LIFF, CSAT & Rich Menu Operational Polish

**Branch:** `feat/line-liff-csat-richmenu-polish`

**Files:**
- Modify: `backend/app/services/csat_service.py` (bind `round_ref` token to CSAT postback payload `csat|{session_id}|{score}|{round_ref}` so old cards from prior closed rounds cannot submit votes for a reopened/newer round; make star buttons neutral `secondary` styling across 1-5 stars to remove visual bias)
- Modify: `backend/app/services/rich_menu_service.py` (when updating an active default rich menu, create new menu -> upload image -> set as default -> delete old menu, preventing blank-menu downtime; abort expiry swap if current default menu read fails)
- Create: `frontend/components/liff/LiffStateRedirect.tsx` (waits for `liff.init()` readiness before redirecting, validates target starts with single `/` and rejects `//`, `\`, and non-same-origin URLs)
- Create: `frontend/components/liff/__tests__/LiffStateRedirect.test.tsx`
- Create: `backend/tests/test_csat_and_richmenu_polish.py`

**Weakness Guards & Gotcha Invariants:**
- Audits LIFF ID token verification path to confirm Gotcha #1 (always via LINE `POST /oauth2/v2.1/verify`, never local HS256).
- Preserves Gotcha #5 (no cookie mutation in Next.js Server Components).

**TDD Steps:**
- [ ] **Step 1:** Write failing backend tests for CSAT `round_ref` mismatch rejection, neutral star styling (`style == "secondary"` for all 5 buttons), and Rich Menu swap ordering (create+upload+set-default before delete) + abort on read error.
- [ ] **Step 2:** Write failing frontend tests for `LiffStateRedirect` rejecting `//evil.test`, `/\evil.test`, `https://evil.test`, and allowing `/liff/booking`.
- [ ] **Step 3:** Implement the minimal changes across `csat_service.py`, `rich_menu_service.py`, and `LiffStateRedirect.tsx`. (Check if `csat_responses` needs a nullable `round_ref` column via Alembic migration; add if not already derivable from `chat_sessions`.)
- [ ] **Step 4:** Verify existing CSAT, Rich Menu, and LIFF tests pass.
- [ ] **Step 5:** Run pytest + ruff + vitest + eslint, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_csat_and_richmenu_polish.py -v
Set-Location D:\genAI\jsk-app\frontend
npm run test:unit -- components/liff/__tests__/LiffStateRedirect.test.tsx
```

---

## T2.4: Rate-Limit Policy Registry & Atomic Redis Sliding Window

**Branch:** `feat/rate-limit-policies`

**Files:**
- Create: `backend/app/core/rate_limit_policies.py` (central `Policy` dataclass with `scope`, `max_events`, `window_seconds`, `on_redis_error: Literal["fail_closed", "fail_open"]`)
  - Auth/login/password-reset/admin-write scopes: `"fail_closed"`
  - Public citizen / LIFF read+submit scopes: `"fail_open"`
- Modify: `backend/app/core/rate_limiter.py` (add atomic async Redis sliding window using `ZADD` + `ZRANK` + `EXPIRE` pipeline/Lua, preserving `SlidingWindowLimiter` and `WebSocketRateLimiter` backward compatibility)
- Modify: `backend/app/core/http_rate_limit.py` (consume policy registry and honor `fail_closed` -> HTTP 503 vs `fail_open` -> allow + log warning)
- Create: `backend/tests/test_rate_limit_policies.py`

**Weakness Guards:**
- Preserves all existing `WebSocketRateLimiter` attribute aliases (`max_messages`, `window`, `buckets`).
- Unit tests explicitly verify every auth scope fails closed (HTTP 503) and every citizen public scope fails open on Redis error.

**TDD Steps:**
- [ ] **Step 1:** Write `tests/test_rate_limit_policies.py` covering policy classification assertions, Redis outage fail-closed vs fail-open behavior, and atomic `ZADD` + `ZRANK` concurrency check.
- [ ] **Step 2:** Run pytest (verify red).
- [ ] **Step 3:** Implement `rate_limit_policies.py`, update `rate_limiter.py` and `http_rate_limit.py`.
- [ ] **Step 4:** Verify existing rate-limit / auth / LIFF ratelimit tests pass unmodified.
- [ ] **Step 5:** Run pytest + ruff, open PR.

**Verification:**
```powershell
Set-Location D:\genAI\jsk-app\backend
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"
.\venv\Scripts\python.exe -m pytest --no-cov tests/test_rate_limit_policies.py tests/test_liff_bookings_ratelimit.py -v
```

---

# Tier 3 — Citizen/Elder UX & Operations Enhancements

## T3.1: Zero-SMTP Staff Password Recovery

**Branch:** `feat/zero-smtp-staff-recovery`

**Files:**
- Create: `backend/app/services/staff_recovery_service.py` (Phase A: SUPER_ADMIN generates single-use 15-min recovery token, stored only as SHA-256 hash, burned atomically with `UPDATE ... WHERE used_at IS NULL AND expires_at > now() RETURNING id`; bumps password version to invalidate prior sessions. Phase B optional: 1:1 LINE binding intercepting recovery command **before** chat-history persistence so reset tokens never enter admin live chat)
- Create: `backend/alembic/versions/<next_rev>_staff_recovery_tokens.py` (additive table `staff_recovery_tokens`)
- Modify: `backend/app/api/v1/endpoints/auth.py` (issue + consume endpoints, auth scope marked `fail_closed` in T2.4 registry)
- Create: `frontend/app/admin/users/_components/RecoveryQrDialog.tsx`
- Create: `backend/tests/test_staff_recovery.py`

**Weakness Guards & Gotcha Invariants:**
- Token plaintext is returned ONCE to SUPER_ADMIN for QR rendering and never logged, stored, or persisted in chat messages.
- Uses existing `password_version` / session revocation mechanics; no cookie mutation in Server Components (Gotcha #5).
- Endpoint rate-limited with `fail_closed` policy (T2.4).

**TDD Steps:**
- [ ] **Step 1:** Write `tests/test_staff_recovery.py` covering token hashing (plaintext absent from DB), 15-min expiry, concurrent double-consume yielding exactly one success, audit log entry with zero secret material, and Phase B pre-chat-persistence interception.
- [ ] **Step 2:** Run pytest (verify red).
- [ ] **Step 3:** Implement model/migration, `staff_recovery_service.py`, endpoints, and `RecoveryQrDialog.tsx`.
- [ ] **Step 4:** Run local migration drill (`upgrade -> verify -> downgrade -> upgrade`).
- [ ] **Step 5:** Run pytest + ruff + vitest + tsc + eslint, open PR.

---

## T3.2: Dashboard Stats Accuracy & Accessible Charts

**Branch:** `feat/dashboard-stats-accuracy-a11y`

**Files:**
- Modify: `backend/app/services/report_service.py` (audit and enforce contiguous Bangkok calendar-day windows via `app.core.date_windows` without `.slice(-30)` shortcuts; return explicit `missing_days` list instead of silently substituting `0`)
- Modify: `frontend/app/admin/analytics/page.tsx` and/or chart components (display honest Thai notice when comparison period has missing days; add `<table className="sr-only">` fallback inside chart containers for screen readers)
- Create: `backend/tests/test_report_stats_accuracy.py`
- Create: `frontend/components/admin/__tests__/chart-a11y.test.tsx`

**Weakness Guards:**
- Preserves existing `app.core.date_windows` helper (mandatory `AGENTS.md` rule).
- Passes T1.1 `@axe-core/playwright` and `useReducedMotion()` gates.

**TDD Steps:**
- [ ] **Step 1:** Write backend test with sparse Bangkok-midnight-crossing data asserting missing days are surfaced explicitly rather than silently zeroed; write frontend test asserting `sr-only` data table renders matching row count and values.
- [ ] **Step 2:** Verify tests fail before implementation.
- [ ] **Step 3:** Implement minimal backend + frontend updates.
- [ ] **Step 4:** Run pytest + vitest + `npm run gates`, open PR.

---

## T3.3: Elder-Friendly UI Components, Live-Chat Note Isolation & Next Config Guard

**Branch:** `feat/elder-ui-and-note-isolation`

**Files:**
- Create: `frontend/components/ui/ErrorSummary.tsx` (focuses first invalid input and lists Thai validation errors; clicking an item calls `el.focus()` + `scrollIntoView()` without changing `window.location.hash` so LIFF back history never breaks)
- Create: `frontend/components/ui/__tests__/ErrorSummary.test.tsx`
- Modify: `frontend/components/ui/Modal.tsx` (or `ConfirmDialog` component — lock Escape/backdrop/close button while `isPending` is true)
- Modify: `frontend/next.config.js` (set `agentRules: false` if supported by Next 16.4.6 so Next tooling does not overwrite `AGENTS.md` — verify against installed Next 16.4.6 config schema first)
- Audit + Test: verify `adminNote` edits in live chat do not broadcast over WebSocket to overwrite another operator's unsaved draft; add regression test in `backend/tests/test_live_chat_note_isolation.py`

**Weakness Guards & Gotcha Invariants:**
- Enforces Gotcha #6 (`agentRules: false`) and Weakness #4 (`useReducedMotion()` on any `motion` transition inside Modal/ErrorSummary).
- Keeps `frontend/lib/utils.ts` `cn()` untouched.

**TDD Steps:**
- [ ] **Step 1:** Write failing unit tests for `ErrorSummary` (focuses target without mutating `location.hash`), `ConfirmDialog`/`Modal` (blocks close when `isPending`), and `test_live_chat_note_isolation.py`.
- [ ] **Step 2:** Run vitest + pytest (verify red).
- [ ] **Step 3:** Implement minimal changes.
- [ ] **Step 4:** Run vitest + pytest + `npm run gates` + `npm run build`, open PR.

---

## T3.4: Bot 5-Min Pre-Intake Photo Buffer, Single-Field Edit & `/admin/design` Inspector

**Branch:** `feat/bot-photo-buffer-and-design-inspector`

**Files:**
- Create: `backend/app/services/message_intake/pre_intake_photo_buffer.py` (Redis-backed per-user 300s TTL buffer storing media IDs sent up to 5 minutes before entering intake; bounded cap matching LIFF attachment cap of 3; cleaned upon attach or cancel)
- Modify: `backend/app/services/message_intake/message_handler.py` (offer to attach buffered photos on intake start; allow single-field jump-back edit from confirmation summary without resetting other fields)
- Create: `frontend/app/admin/design/page.tsx` + `design-client.tsx` (admin-only live contrast inspector reusing `frontend/lib/design/contrast-pairs.ts` from T1.1, measuring rendered browser RGB values in both light and dark mode)
- Create: `backend/tests/test_pre_intake_photo_buffer.py`
- Create: `frontend/app/admin/design/__tests__/page.test.tsx`

**Weakness Guards:**
- Buffered photos reuse `sniff_mime` + `read_bounded_upload` from T1.4 and store media IDs only (never raw public URLs, matching `test_media_read_leak.py`).
- `/admin/design` reuses the single `contrast-pairs.ts` source of truth from T1.1 (no duplicated color table) and passes `npm run gates`.

**TDD Steps:**
- [ ] **Step 1:** Write `tests/test_pre_intake_photo_buffer.py` (5-min expiry, max-count cap, attach clears buffer, single-field edit preserves sibling fields) and `/admin/design` render test.
- [ ] **Step 2:** Run pytest + vitest (verify red).
- [ ] **Step 3:** Implement buffer service, intake summary jump-back edit, and `/admin/design` page (gated by admin auth).
- [ ] **Step 4:** Run pytest + ruff + vitest + `npm run gates` + Playwright smoke on `/admin/design`, open PR.

---

## Self-Review Checklist

1. **Tier coverage**: Tier 1 (T1.1-T1.4), Tier 2 (T2.1-T2.4), Tier 3 (T3.1-T3.4) — all 12 workstreams mapped with branches, files, TDD steps, and verification commands.
2. **All 6 `huangua-works` weaknesses explicitly blocked/fixed**:
   - Non-merging `cn()` -> Global Constraint #1, T1.1, T3.3
   - `cn(...)`-aware truncated-title AST lint -> Global Constraint #2, T1.1
   - Unified zero-pipe `run-gates.mjs` across all folders in local + CI -> Global Constraint #3, T1.1
   - Real `@axe-core/playwright` E2E + `useReducedMotion()` -> Global Constraint #4, T1.1, T3.2, T3.3
   - Monotonic `--radius-*` token scale -> Global Constraint #5, T1.1
   - Universal `sniff_mime` + streaming bounded upload on ALL endpoints -> Global Constraint #6, T1.4, T3.4
3. **All 8 production gotchas preserved**: ES256 LIFF verify (T2.3), no Push on ambiguous retry 400 (T2.2), no external I/O inside DB TX (T2.1/T2.2), `pg_dump --schema=public` port 5432 (T1.3), no cookie mutation in Server Components (T2.3/T3.1), `agentRules: false` (T3.3), `NOTIFY-01` (T2.1), no unawaited fire-and-forget drops (T2.1).
4. **Placeholders / secrets / emoji**: Zero `TBD`/`TODO`, zero secret values, zero emoji.
