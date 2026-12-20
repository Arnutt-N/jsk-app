# PRD: C2 Booking Reminder Query Optimization

**Date:** 2026-12-20
**Status:** APPROVED (2026-12-20)
**Branch:** `perf/c2-booking-reminder-queries` (branched from `main` `a1932df`)
**Sources:**
- `.audit/perf-c2-20261220/perf-c2-current.json` (current `main` measurement, 2026-12-20)
- `.audit/perf-baseline-20261123/perf-baseline-20261123.md` (prior baseline, 2026-11-23)
- `.scratch/handoff-analysis-20261122-1948/issues/09-performance-baseline.md`
- `backend/app/services/booking_service.py` (lines 650-1437)
- `backend/app/tasks/booking_reminder.py` (lines 1-91)
- `backend/app/models/booking.py` (lines 29-139)

No secrets, credentials, connection strings, or personal data appear in this document.

---

## Problem Statement

### 1. Per-reminder SQL round-trips grew after per-channel durability shipped

On 2026-11-23, `booking_reminder._process_due_reminders` executed `6.03` SQL statements per reminded booking (`603` SQL for a 100-row batch; `303` SQL for 50 rows). After the 2026-11-29 per-channel reminder outcome model (`booking_reminder_channels`, migration `20261129_03_bk_rem`) shipped, a re-measurement on current `main` (`a1932df`) shows:

| Scenario | Backlog | Sent rows | Total SQL | SQL / sent row | Elapsed median (range) |
|---|---:|---:|---:|---:|---|
| 2026-11-23 baseline (pre-channel table) | 50 | 50 | 303 | 6.06 | 19.4 s (15.9-24.7 s) |
| 2026-11-23 baseline (pre-channel table) | 200 | 100 | 603 | 6.03 | 64.1 s (38.6-73.8 s) |
| 2026-12-20 `line_only` | 50 | 50 | 451 | 9.02 | 53.4 s (40.8-61.0 s) |
| 2026-12-20 `line_only` | 200 | 100 | 901 | 9.01 | 90.6 s (89.5-115.7 s) |
| 2026-12-20 `email_and_line` | 50 | 50 | 551 | 11.02 | 42.8 s (40.2-47.2 s) |
| 2026-12-20 `email_and_line` | 200 | 100 | 1,101 | 11.01 | 80.0 s (79.7-121.0 s) |

Conflict-seeded runs (`reminder_claimed_at = now()` on row 0):
- Backlog 50: `49` sent, `442` SQL (`1 + 9 * 49`), `40.8 s`.
- Backlog 200: `100` sent, `901` SQL (`1 + 9 * 100`), `102.5 s`.

Measurement caveats (recorded transparently):
- The probe used `NullPool` (opening a new DB connection on every transaction), so wall-clock times reflect Windows/local connection churn rather than pooled production throughput. Exact SQL statement counts and `EXPLAIN (ANALYZE, BUFFERS)` plans are the decision signal.
- In the 2026-12-20 probe JSON, `classify_sql` counted the `get_due_reminders` SELECT under `channels_select` because its `EXISTS (... FROM booking_reminder_channels ...)` subquery matched that substring; manual inspection of the 1-booking trace confirms the true per-statement breakdown below.
- The probe's verification check queried uppercase `'LINE'`/`'EMAIL'` while `booking_service.py:596-597` stores lowercase `'line'`/`'email'`, causing false-positive assertion entries in `errors`. `sent_rows`, `no_line_identity_count == 0`, and `channels_upsert` counts (`2 * sent_rows` for LINE-only; `4 * sent_rows` for Email+LINE) confirm both channels executed. The post-change probe must query lowercase values.

### 2. Exact per-booking SQL trace on `main` (`a1932df`)

From `traces.line_only` (10 SQL = 1 poll + 9 per booking) and `traces.email_and_line` (12 SQL = 1 poll + 11 per booking):

| Step | Statement | LINE-only | Email + LINE | Redundant? |
|---|---|---:|---:|---|
| Poll | `SELECT bookings.id ...` (`get_due_reminders`) | 1 (once/pass) | 1 (once/pass) | Uses `Seq Scan` + `Sort` |
| Claim | `UPDATE bookings SET reminder_claimed_at=now() ... RETURNING reminder_claimed_at` | 1 | 1 | Intentional (missing `synchronize_session=False`) |
| Prepare | `SELECT bookings ... WHERE id = $1 AND reminder_claimed_at = $2 ...` | 1 | 1 | Intentional (fresh state + cancellation check) |
| Prepare | `SELECT users ... WHERE users.id IN ($1)` (`selectinload(Booking.user)`) | 1 | 1 | **Yes** (many-to-one FK; fold via `joinedload`; unnecessary when `line_enabled=False`) |
| Prepare | `SELECT booking_reminder_channels ... WHERE booking_id IN ($1)` | 1 | 1 | Intentional (reads prior snapshots/attempt IDs) |
| Prepare | `INSERT INTO booking_reminder_channels ... ON CONFLICT DO UPDATE` | 1 | 2 | **Partial** (2 rows share identical conflict-update flags; batch into 1 statement) |
| Finalize | `SELECT bookings ... FOR KEY SHARE` | 1 | 1 | Intentional (token-scoped lease lock after network wait) |
| Finalize | `SELECT booking_reminder_channels ...` (`selectinload`) | 1 | 1 | **Yes** (already loaded in prepare under the same lease, or both channels are in `channel_outcomes`) |
| Finalize | `INSERT INTO booking_reminder_channels ... ON CONFLICT DO UPDATE` | 1 | 2 | **Partial** (batch into 1 statement when both channels share identical conflict-update flags) |
| Finalize | `UPDATE bookings SET reminder_claimed_at=NULL, ...` | 1 | 1 | Intentional (releases lease + updates scalars) |
| **Total / booking** | | **9** | **11** | **Target: 7 / 7** |

### 3. `get_due_reminders` cannot use `ix_bookings_reminder_due`

`EXPLAIN (ANALYZE, BUFFERS)` on 210 rows (200 due):

- `get_due_reminders`: `Seq Scan on bookings` + `Sort Method: quicksort Memory: 32kB` (`Execution Time: 0.693 ms`, `Buffers: shared hit=21`).
- `claim_reminder`: `Index Scan using ix_bookings_id` (`0.560 ms`).
- `_prepare_claimed_channels`: `Index Scan using ix_bookings_id` (`0.077 ms`).
- `_finalize_claimed_channels`: `LockRows` -> `Index Scan using ix_bookings_id` (`0.174 ms`).

`ix_bookings_reminder_due` is on `(status, reminder_sent_at, booking_date)` and cannot satisfy the `OR (reminder_sent_at IS NULL, reminder_line_outcome = 'UNKNOWN' AND ...)` predicate in `_due_eligibility_filter()` or the non-sargable `(booking_date + booking_time)` range expression without explicit `booking_date` bounds. While `0.693 ms` is negligible on 210 rows, the scan grows linearly with historical `bookings` rows.

### 4. `claim_reminder` lacks the PR #404 ORM sync guard

PR #404 added `.execution_options(synchronize_session=False)` to `claim_reminder_for_staff()` because the ORM bulk-update synchronization strategy can append primary-key columns to `RETURNING`. The sibling `claim_reminder()` (`booking_service.py:777-803`) does not yet carry that option.

---

## Solution

Deliver the optimization in two clean, independently verifiable phases:

### Phase 1 — Zero-migration query reduction (`backend/app/services/booking_service.py`)

1. **Align `claim_reminder()` with PR #404**: add `.execution_options(synchronize_session=False)`.
2. **Add sargable date bounds in `get_due_reminders()`**: add `Booking.booking_date >= window_start.date()` and `Booking.booking_date <= window_end.date()`. Since `booking_time` is in `[00:00:00, 23:59:59.999999]`, any row with `window_start < booking_date + booking_time <= window_end` necessarily satisfies `window_start.date() <= booking_date <= window_end.date()`. Midnight-crossing windows remain exact.
3. **Replace `selectinload(Booking.user)` with `joinedload(Booking.user)` in `_prepare_claimed_channels`**: attach `joinedload(Booking.user)` only when `getattr(config, "line_enabled", False)` is True. Saves **1 SQL/booking** in all scenarios and eliminates loading `users` altogether on email-only runs.
4. **Eliminate redundant `selectinload(Booking.reminder_channels)` in `_finalize_claimed_channels`**:
   - Add an optional keyword parameter `prior_channel_summaries: dict[str, tuple[str, datetime | None]] | None = None` to `_finalize_claimed_channels` (default `None` preserves full backward compatibility for direct callers/unit tests).
   - `_run_claimed_channels` snapshots `{ch.channel: (ch.outcome, ch.delivered_at) for ch in (booking.reminder_channels or [])}` from the booking already loaded in `_prepare_claimed_channels` under the same active claim lease, and passes it into `_finalize_claimed_channels`.
   - Load `selectinload(Booking.reminder_channels)` in `_finalize_claimed_channels` only when `prior_channel_summaries is None` and not both `CHANNEL_EMAIL` and `CHANNEL_LINE` are present in `channel_outcomes`.
   - Saves **1 SQL/booking** in all scenarios.
5. **Batch multi-row channel upserts via `_upsert_channel_rows`**:
   - Extract `_build_channel_insert_values(...)` shared by `_upsert_channel_row` and a new `_upsert_channel_rows`.
   - When a phase (`_prepare_claimed_channels` or `_finalize_claimed_channels`) has 2 or more channel rows to upsert with identical conflict-update flags (`update_snapshot_fields` and `update_delivered_at`), emit one multi-row PostgreSQL `INSERT ... VALUES (...), (...) ON CONFLICT ON CONSTRAINT uq_booking_reminder_channels_booking_channel DO UPDATE SET ... = excluded....`.
   - Keep `_upsert_channel_row` for single-row calls and mixed-flag pairs (for example, email `SENT` + line `UNKNOWN` in finalize), preserving both exact per-channel semantics and existing unit tests that patch `_upsert_channel_row` (such as `backend/tests/test_booking_reminder.py:160`).
   - Saves **2 SQL/booking** for Email+LINE happy path (1 in prepare, 1 in finalize).

### Phase 2 — Additive partial index for `get_due_reminders`

- Keep existing `ix_bookings_reminder_due` intact (enforced by `backend/tests/test_booking_model.py:117` and `backend/tests/test_booking_migration.py:92`).
- Add partial index `ix_bookings_reminder_due_active` on `bookings (booking_date, booking_time)` with predicate:
  `WHERE status = 'CONFIRMED' AND (reminder_sent_at IS NULL OR reminder_line_outcome = 'UNKNOWN')`
- Declare the index explicitly in `Booking.__table_args__` (`backend/app/models/booking.py`) and add Alembic revision `20261220_01_bk_rem_idx` (`down_revision = "20261129_03_bk_rem"`).
- Note: the partial predicate is a strict superset of `_due_eligibility_filter()`, so PostgreSQL can satisfy `get_due_reminders` directly via index scan in `(booking_date, booking_time)` order without a `Sort` step, even as historical `COMPLETED`/`CANCELLED`/`SENT` rows accumulate.

---

## Non-Goals & Preserved Safety Invariants

- Do **not** remove or weaken the DB-free network window: the claim lease and channel snapshots must commit before outbound LINE/email network calls.
- Do **not** remove `await db.commit()` after `claim_reminder()` in `booking_reminder._process_due_reminders` (preserves `test_the_claim_is_committed_before_the_push` and per-iteration isolation).
- Do **not** weaken token-scoped CAS guards, `populate_existing=True` cancellation re-reads, or `with_for_update(key_share=True)` in `_finalize_claimed_channels`.
- Do **not** drop or rename `ix_bookings_reminder_due`.
- Do **not** change `booking_reminder_channels` schema, `channel` string literals (`"email"`, `"line"`), or `DeliveryOutcome` aggregation rules.
- Do **not** touch C3 (broadcast scheduler), the open booking-reminder claim flake issue, or frontend code.

---

## Target Metrics & Acceptance Criteria

| Metric | Current `main` (`a1932df`) | Target after Phase 1+2 | Change |
|---|---:|---:|---:|
| `line_only` SQL / booking (100-row batch) | 9.01 (901 total) | 7.01 (701 total) | -22.2% |
| `email_and_line` SQL / booking (100-row batch) | 11.01 (1,101 total) | 7.01 (701 total) | -36.4% |
| `SELECT ... FROM users` per booking | 1 | 0 | -100% |
| `SELECT ... FROM booking_reminder_channels` in finalize | 1 | 0 | -100% |
| `INSERT INTO booking_reminder_channels` (Email+LINE both SENT) | 4 / booking | 2 / booking | -50% |
| `get_due_reminders` plan on 5,000+ historical rows + 200 due | `Seq Scan` + `Sort` | `Index Scan using ix_bookings_reminder_due_active` (no `Sort`) | O(due) instead of O(table) |

Acceptance checks:
1. All existing booking, reminder, lease, F03/F04, model, migration, and claim-token tests pass unmodified.
2. New tests in `backend/tests/test_booking_reminder_c2.py` verify SQL counts, midnight boundary correctness, email-only join skip, finalize backward compatibility when `prior_channel_summaries=None`, batch upsert equivalence and mixed-flag fallback, and partial index/migration agreement.
3. Alembic revision graph has exactly one head (`20261220_01_bk_rem_idx`), `verify_migration_revision.py` accepts it, and local `upgrade -> downgrade -> upgrade` succeeds.
4. Post-change C2 probe (with lowercase `'line'`/`'email'` assertions and fixed `get_due_reminders` classifier) reports `errors == []`, `leftover_rows == 0` across all tables, target SQL counts, and `Index Scan` without `Sort` on the historical fixture.
5. `ruff` passes cleanly on changed backend files; `no-comments` review and independent code review pass before opening a PR.
