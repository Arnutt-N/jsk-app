# C2 Booking Reminder Query Optimization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reduce per-booking SQL round-trips in the scheduled booking reminder pipeline from `9.01` (LINE-only) and `11.01` (Email+LINE) down to `7.01` SQL per booking, align `claim_reminder()` with PR #404's ORM sync guard, and add a partial index so `get_due_reminders()` uses an index scan in `(booking_date, booking_time)` order without a `Sort` step.

**Architecture:** Phase 1 modifies only `backend/app/services/booking_service.py` (no migration): add `synchronize_session=False` to `claim_reminder()`, add sargable `booking_date` bounds to `get_due_reminders()`, fold `Booking.user` via conditional `joinedload`, pass already-loaded channel summaries from `_run_claimed_channels()` into `_finalize_claimed_channels()` to skip the duplicate `selectinload`, and batch identical-flag `booking_reminder_channels` upserts via a multi-row PostgreSQL `INSERT ... ON CONFLICT DO UPDATE`. Phase 2 adds an additive partial index `ix_bookings_reminder_due_active` via Alembic migration `20261220_01_bk_rem_idx` while keeping `ix_bookings_reminder_due` intact.

**Tech Stack:** FastAPI, Python 3.13+, SQLAlchemy 2.0+ (async, asyncpg, PostgreSQL dialect), Alembic 1.13+, PostgreSQL 16+, pytest + pytest-asyncio, ruff.

**Source PRD:** `.claude/PRPs/prds/2026-12-20-c2-booking-reminder-queries.prd.md`

## Metadata

| Field | Value |
|---|---|
| Complexity | Medium (2 backend source files, 1 additive Alembic migration, 1 new test file) |
| Branch | `perf/c2-booking-reminder-queries` (from `main` `a1932df`) |
| Current migration head | `20261129_03_bk_rem` |
| New migration revision | `20261220_01_bk_rem_idx` |
| Existing tests that must pass unmodified | `test_booking_reminder.py`, `test_booking_reminder_lease.py`, `test_f03_f04_reminder_release.py`, `test_booking_model.py`, `test_booking_migration.py`, `test_booking_claim_token_type.py`, `test_admin_bookings_remind.py`, `test_admin_bookings_email.py`, `test_admin_bookings_line.py` |

## Global Constraints

- **Database target safety**: ALWAYS set `ENV_FILE=D:\genAI\jsk-app\backend\app\.env` and assert `not settings.is_remote_database` before running any local DB script, migration, or real-DB pytest. Never load `backend/.env` (`remote` target).
- **Iron Rules — Secrets**: Never print `DATABASE_URL`, tokens, credentials, or `.env` values in tests, scripts, logs, or replies.
- **Zero emoji**: Do not introduce emoji anywhere in code, tests, docs, comments, or commit messages.
- **Comments carry why-only**: Explain non-obvious constraints only; do not add section banners or restatements.
- **Preserve the DB-free network window**: Claim lease and channel snapshots must commit before outbound LINE/email calls. Do not remove `await db.commit()` after `claim_reminder()` in `backend/app/tasks/booking_reminder.py`.
- **Preserve existing signatures and names**:
  - Keep `_prepare_claimed_channels()` returning its existing 4-tuple `(booking, plans, pre_resolved, channel_sent_at)` (required by `test_f03_f04_reminder_release.py:529,565,610`).
  - Keep `_upsert_channel_row()` for single-row calls and mixed-flag fallback (required by `test_booking_reminder.py:160`).
  - Keep `ix_bookings_reminder_due` intact in `Booking.__table_args__` (required by `test_booking_model.py:117` and `test_booking_migration.py:92`).
  - Keep channel string literals lowercase (`CHANNEL_EMAIL = "email"`, `CHANNEL_LINE = "line"`).
  - Keep `constraint="uq_booking_reminder_channels_booking_channel"` on all channel upserts.
- **No frontend changes, no C3 changes, no changes to the open booking-reminder claim flake issue.**

## File Map

| Action | Path | Responsibility |
|---|---|---|
| Modify | `backend/app/services/booking_service.py` | Phase 1 query reductions (Tasks 1-4) |
| Modify | `backend/app/models/booking.py` | Declare `ix_bookings_reminder_due_active` alongside `ix_bookings_reminder_due` (Task 5) |
| Create | `backend/alembic/versions/20261220_01_booking_reminder_due_partial_idx.py` | Additive migration `20261220_01_bk_rem_idx` (Task 5) |
| Create | `backend/tests/test_booking_reminder_c2.py` | Unit + real-Postgres regression tests for Tasks 1-5 |
| Update | `.scratch/handoff-analysis-20261122-1948/issues/09-performance-baseline.md` | Record post-change C2 measurement outcome (Task 6) |

---

### Task 1: Align `claim_reminder()` sync option and add sargable date bounds in `get_due_reminders()`

**Files:**
- Modify: `backend/app/services/booking_service.py:688-711` (`get_due_reminders`)
- Modify: `backend/app/services/booking_service.py:777-803` (`claim_reminder`)
- Create: `backend/tests/test_booking_reminder_c2.py`

**Interfaces:**
- Consumes: `Booking`, `BookingStatus`, `REMINDER_RETRY_DELAY_SECONDS`, `_due_eligibility_filter`, `_lease_is_stale`, `local_now`.
- Produces: unchanged signatures for `get_due_reminders(db, *, window_start, window_end, limit=100) -> list[int]` and `claim_reminder(db, booking_id) -> Optional[datetime]`.

- [ ] **Step 1: Write failing tests in `backend/tests/test_booking_reminder_c2.py`**

```python
"""Regression tests for C2 booking reminder query optimizations."""
from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.models.booking import Booking, BookingReminderChannel, BookingStatus
from app.models.user import User, UserRole
from app.services import booking_notifications, booking_service
from app.services.booking_service import (
    CHANNEL_EMAIL,
    CHANNEL_LINE,
    BookingConfig,
    ChannelSendPlan,
    ReminderUnit,
)
from app.services.delivery_outcome import DeliveryOutcome
from app.services.user_identity_service import populate_surrogate


def _fresh_engine():
    assert not settings.is_remote_database, "Refusing to run against a remote database"
    return create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)


def _config(*, email_enabled: bool, line_enabled: bool) -> BookingConfig:
    return BookingConfig(
        enabled=True,
        service_types=("ปรึกษากฎหมาย",),
        slot_minutes=30,
        slot_capacity=3,
        advance_days=14,
        blackout_dates=frozenset(),
        reminder_enabled=True,
        reminder_lead_value=1,
        reminder_lead_unit=ReminderUnit.DAY,
        email_enabled=email_enabled,
        line_enabled=line_enabled,
    )


async def _seed_booking(
    Session,
    *,
    booking_date: date,
    booking_time: time,
    with_line: bool = True,
    email: str | None = "citizen@example.test",
):
    marker = uuid.uuid4().hex[:10]
    async with Session() as db:
        user = User(
            display_name=f"c2-{marker}",
            role=UserRole.USER,
            friend_status="ACTIVE",
            is_active=True,
        )
        if with_line:
            populate_surrogate(user, f"U{uuid.uuid4().hex}")
        db.add(user)
        await db.flush()
        booking = Booking(
            user_id=user.id,
            service_type="ปรึกษากฎหมาย",
            booking_date=booking_date,
            booking_time=booking_time,
            queue_number=f"C2-{marker}",
            status=BookingStatus.CONFIRMED,
            email=email,
            idempotency_key=f"C2-{marker}",
        )
        db.add(booking)
        await db.flush()
        ids = (booking.id, user.id)
        await db.commit()
    return ids


async def _cleanup(Session, booking_id: int, user_id: int) -> None:
    async with Session() as db:
        await db.execute(delete(Booking).where(Booking.id == booking_id))
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


@pytest.mark.asyncio
async def test_get_due_reminders_emits_sargable_date_bounds_across_midnight():
    captured_sql: list[str] = []

    class _FakeResult:
        def scalars(self):
            class _S:
                def all(self):
                    return []

            return _S()

    class _FakeDb:
        async def execute(self, stmt):
            captured_sql.append(str(stmt))
            return _FakeResult()

    window_start = datetime(2026, 12, 20, 23, 30)
    window_end = datetime(2026, 12, 21, 0, 30)
    await booking_service.get_due_reminders(
        _FakeDb(), window_start=window_start, window_end=window_end
    )
    sql = captured_sql[0]
    assert "bookings.booking_date >=" in sql
    assert "bookings.booking_date <=" in sql


@pytest.mark.asyncio
async def test_get_due_reminders_includes_midnight_boundary_rows():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    b1_id, u1_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(23, 45)
    )
    b2_id, u2_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 21), booking_time=time(0, 15)
    )
    try:
        async with Session() as db:
            due = await booking_service.get_due_reminders(
                db,
                window_start=datetime(2026, 12, 20, 23, 30),
                window_end=datetime(2026, 12, 21, 0, 30),
            )
            assert b1_id in due
            assert b2_id in due
    finally:
        await _cleanup(Session, b1_id, u1_id)
        await _cleanup(Session, b2_id, u2_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_claim_reminder_disables_orm_synchronize_session():
    captured_options: list[dict] = []

    class _FakeResult:
        def scalar_one_or_none(self):
            return None

    class _FakeDb:
        async def execute(self, stmt):
            captured_options.append(dict(stmt.get_execution_options()))
            return _FakeResult()

    await booking_service.claim_reminder(_FakeDb(), booking_id=1)
    assert captured_options[0].get("synchronize_session") is False
```

- [ ] **Step 2: Run Task 1 tests to verify they fail**

Run (from `D:\genAI\jsk-app\backend`, PowerShell):
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -v
```
Expected: `test_get_due_reminders_emits_sargable_date_bounds_across_midnight` FAIL (`assert "bookings.booking_date >=" in sql`), `test_claim_reminder_disables_orm_synchronize_session` FAIL (`AssertionError: assert None is False`).

- [ ] **Step 3: Apply minimal changes in `backend/app/services/booking_service.py`**

In `get_due_reminders` (lines 688-711), add the two sargable `Booking.booking_date` bounds right inside `.where(...)`:

```python
            _lease_is_stale(),
            Booking.booking_date >= window_start.date(),
            Booking.booking_date <= window_end.date(),
            appointment_at > window_start,
            appointment_at <= window_end,
```

In `claim_reminder` (lines 777-803), add `.execution_options(synchronize_session=False)` on the `update(Booking)` statement matching `claim_reminder_for_staff()`:

```python
        .values(reminder_claimed_at=func.now())
        .returning(Booking.reminder_claimed_at)
        # Keep RETURNING to one column; no session object needs syncing here.
        .execution_options(synchronize_session=False)
```

- [ ] **Step 4: Run Task 1 tests to verify they pass**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -v
```
Expected: 3 passed.

- [ ] **Step 5: Commit Task 1**

```bash
git add backend/app/services/booking_service.py backend/tests/test_booking_reminder_c2.py
git commit -m "perf(booking): bound due reminder scan dates and disable claim sync"
```

---

### Task 2: Replace `selectinload(Booking.user)` with conditional `joinedload(Booking.user)` in `_prepare_claimed_channels()`

**Files:**
- Modify: `backend/app/services/booking_service.py:33` (import `joinedload`)
- Modify: `backend/app/services/booking_service.py:869-907` (`_prepare_claimed_channels`)
- Test: `backend/tests/test_booking_reminder_c2.py`

**Interfaces:**
- Consumes: `joinedload` from `sqlalchemy.orm`.
- Produces: unchanged 4-tuple return from `_prepare_claimed_channels(...)`; `booking.user` is eagerly loaded via SQL JOIN only when `getattr(config, "line_enabled", False)` is True.

- [ ] **Step 1: Add failing tests to `backend/tests/test_booking_reminder_c2.py`**

```python
def _record_sql(engine):
    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.strip().lower().split()))

    event.listen(engine.sync_engine, "before_cursor_execute", _listener)
    return statements, lambda: event.remove(
        engine.sync_engine, "before_cursor_execute", _listener
    )


@pytest.mark.asyncio
async def test_prepare_claimed_channels_never_emits_separate_user_select():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with patch.object(booking_service, "local_now", return_value=now):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                stmts, detach = _record_sql(engine)
                try:
                    booking, plans, _, _ = await booking_service._prepare_claimed_channels(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=False, line_enabled=True),
                        initiated_by_staff=False,
                        confirm_uncertain=False,
                    )
                finally:
                    detach()
                await db.commit()

                assert booking is not None
                assert len(plans) == 1 and plans[0].channel == CHANNEL_LINE
                assert not any("from users" in s for s in stmts), stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_prepare_claimed_channels_skips_user_join_when_line_disabled():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with patch.object(booking_service, "local_now", return_value=now):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                stmts, detach = _record_sql(engine)
                try:
                    booking, plans, _, _ = await booking_service._prepare_claimed_channels(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=True, line_enabled=False),
                        initiated_by_staff=False,
                        confirm_uncertain=False,
                    )
                finally:
                    detach()
                await db.commit()

                assert booking is not None
                assert len(plans) == 1 and plans[0].channel == CHANNEL_EMAIL
                assert not any("users" in s for s in stmts), stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()
```

- [ ] **Step 2: Run Task 2 tests to verify they fail**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -k "user_" -v
```
Expected: both FAIL because `selectinload(Booking.user)` emits a separate `SELECT ... FROM users`.

- [ ] **Step 3: Apply minimal change in `backend/app/services/booking_service.py`**

Update line 33:
```python
from sqlalchemy.orm import joinedload, selectinload
```

In `_prepare_claimed_channels` (lines 892-907), build `load_options` conditionally:
```python
    load_options = [selectinload(Booking.reminder_channels)]
    if getattr(config, "line_enabled", False):
        load_options.append(joinedload(Booking.user))

    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    stmt = (
        select(Booking)
        .options(*load_options)
        .where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
            Booking.status == BookingStatus.CONFIRMED,
            appointment_at > local_now(),
        )
        .execution_options(populate_existing=True)
    )
```

- [ ] **Step 4: Run Task 2 tests to verify they pass**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -v
```
Expected: 5 passed.

- [ ] **Step 5: Commit Task 2**

```bash
git add backend/app/services/booking_service.py backend/tests/test_booking_reminder_c2.py
git commit -m "perf(booking): join user only when LINE reminder is enabled"
```

---

### Task 3: Skip redundant `selectinload(Booking.reminder_channels)` in `_finalize_claimed_channels()`

**Files:**
- Modify: `backend/app/services/booking_service.py:1131-1260` (`_finalize_claimed_channels`)
- Modify: `backend/app/services/booking_service.py:1340-1385` (`_run_claimed_channels`)
- Test: `backend/tests/test_booking_reminder_c2.py`

**Interfaces:**
- Consumes: `booking.reminder_channels` already loaded in `_prepare_claimed_channels` under the same active claim lease (`reminder_claimed_at == token`).
- Produces: `_finalize_claimed_channels(..., prior_channel_summaries: dict[str, tuple[str, datetime | None]] | None = None)`. When `prior_channel_summaries` is passed, `_finalize_claimed_channels` uses it for untouched channels instead of issuing `selectinload(Booking.reminder_channels)`. When `None` and both `CHANNEL_EMAIL` and `CHANNEL_LINE` are in `channel_outcomes`, `selectinload` is also skipped. When `None` and one channel is missing from `channel_outcomes`, `selectinload(Booking.reminder_channels)` still runs to preserve direct-caller backward compatibility.

- [ ] **Step 1: Add failing tests to `backend/tests/test_booking_reminder_c2.py`**

```python
@pytest.mark.asyncio
async def test_execute_scheduled_reminder_skips_channel_select_in_finalize():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with (
            patch.object(booking_service, "local_now", return_value=now),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
        ):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None

                stmts, detach = _record_sql(engine)
                try:
                    res = await booking_service.execute_scheduled_reminder(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=False, line_enabled=True),
                    )
                finally:
                    detach()

                assert res.overall_outcome is DeliveryOutcome.SENT
                channel_selects = [
                    s
                    for s in stmts
                    if s.startswith("select") and "from booking_reminder_channels" in s
                ]
                assert len(channel_selects) == 1, stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_preserves_other_channel_when_summaries_omitted():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    prior_time = datetime(2026, 12, 20, 8, 0, tzinfo=booking_service.timezone.utc)
    try:
        async with Session() as db:
            db.add(
                BookingReminderChannel(
                    booking_id=booking_id,
                    channel=CHANNEL_EMAIL,
                    outcome="SENT",
                    delivered_at=prior_time,
                )
            )
            await db.commit()

            token = await booking_service.claim_reminder(db, booking_id)
            await db.commit()
            assert token is not None

            plans = [
                ChannelSendPlan(
                    channel=CHANNEL_LINE,
                    recipient="U1",
                    payload={"alt_text": "t", "contents": {}},
                    attempt_id="k1",
                )
            ]
            won, _, _ = await booking_service._finalize_claimed_channels(
                db,
                booking_id=booking_id,
                token=token,
                plans=plans,
                fresh_results={CHANNEL_LINE: (DeliveryOutcome.SENT, None)},
                pre_resolved={},
                prior_sent_at={},
                prior_booking_sent_at=prior_time,
            )
            assert won is True
            await db.commit()

            row = (
                await db.execute(
                    select(
                        Booking.reminder_email_outcome,
                        Booking.reminder_email_sent_at,
                        Booking.reminder_line_outcome,
                    ).where(Booking.id == booking_id)
                )
            ).one()
            assert row.reminder_email_outcome == "SENT"
            assert row.reminder_email_sent_at == prior_time
            assert row.reminder_line_outcome == "SENT"
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()
```

- [ ] **Step 2: Run Task 3 tests to verify they fail**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -k "finalize or skips_channel_select" -v
```
Expected: `test_execute_scheduled_reminder_skips_channel_select_in_finalize` FAIL (`assert 2 == 1`).

- [ ] **Step 3: Apply minimal changes in `backend/app/services/booking_service.py`**

Update `_finalize_claimed_channels` signature and lock query (lines 1131-1155):

```python
async def _finalize_claimed_channels(
    db: AsyncSession,
    *,
    booking_id: int,
    token: datetime,
    plans: list[ChannelSendPlan],
    fresh_results: dict[str, tuple[DeliveryOutcome, str | None]],
    pre_resolved: dict[str, tuple[DeliveryOutcome, str | None]],
    prior_sent_at: dict[str, datetime | None],
    prior_booking_sent_at: datetime | None,
    prior_channel_summaries: dict[str, tuple[str, datetime | None]] | None = None,
) -> tuple[bool, DeliveryOutcome, dict[str, DeliveryOutcome]]:
    """Persist per-channel results and update Booking summary scalars under the lease."""
    now = _utc_now()
    touched_channels = set(pre_resolved) | set(fresh_results)
    need_channel_reload = prior_channel_summaries is None and not (
        CHANNEL_EMAIL in touched_channels and CHANNEL_LINE in touched_channels
    )
    lock_stmt = (
        select(Booking)
        .where(Booking.id == booking_id, Booking.reminder_claimed_at == token)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if need_channel_reload:
        lock_stmt = lock_stmt.options(selectinload(Booking.reminder_channels))
    locked_row = (await db.execute(lock_stmt)).scalar_one_or_none()
    if locked_row is None:
        return False, DeliveryOutcome.NOT_SENT, {}
```

Replace lines 1239-1258 (`existing_map` projection) with:

```python
    if prior_channel_summaries is not None:
        fallback_summaries = prior_channel_summaries
    elif need_channel_reload:
        fallback_summaries = {
            ch.channel: (ch.outcome, ch.delivered_at)
            for ch in (locked_row.reminder_channels or [])
        }
    else:
        fallback_summaries = {}

    email_outcome_str = (
        _outcome_label(channel_outcomes[CHANNEL_EMAIL])
        if CHANNEL_EMAIL in channel_outcomes
        else (fallback_summaries[CHANNEL_EMAIL][0] if CHANNEL_EMAIL in fallback_summaries else None)
    )
    line_outcome_str = (
        _outcome_label(channel_outcomes[CHANNEL_LINE])
        if CHANNEL_LINE in channel_outcomes
        else (fallback_summaries[CHANNEL_LINE][0] if CHANNEL_LINE in fallback_summaries else None)
    )
    email_sent_at = prior_sent_at.get(
        CHANNEL_EMAIL,
        fallback_summaries[CHANNEL_EMAIL][1] if CHANNEL_EMAIL in fallback_summaries else None,
    )
    line_sent_at = prior_sent_at.get(
        CHANNEL_LINE,
        fallback_summaries[CHANNEL_LINE][1] if CHANNEL_LINE in fallback_summaries else None,
    )
```

In `_run_claimed_channels` (lines 1347-1380), capture `prior_channel_summaries` from `booking.reminder_channels` before committing (so untouched channels keep their exact state even if `expire_on_commit=True` in any caller) and pass it into `_finalize_claimed_channels`:

```python
    prior_booking_sent_at = booking.reminder_sent_at
    prior_channel_summaries = {
        ch.channel: (ch.outcome, ch.delivered_at)
        for ch in (booking.reminder_channels or [])
    }
    # Commit snapshot & claim lease cleanly before network calls so zero DB TX stays open.
    await db.commit()
```

and pass `prior_channel_summaries=prior_channel_summaries` in the call to `_finalize_claimed_channels(...)`.

- [ ] **Step 4: Run Task 3 tests to verify they pass**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -v
```
Expected: 7 passed.

- [ ] **Step 5: Commit Task 3**

```bash
git add backend/app/services/booking_service.py backend/tests/test_booking_reminder_c2.py
git commit -m "perf(booking): reuse loaded channel summaries during reminder finalize"
```

---

### Task 4: Batch identical-flag channel upserts via `_upsert_channel_rows()`

**Files:**
- Modify: `backend/app/services/booking_service.py:815-868` (add `_build_channel_insert_values` and `_upsert_channel_rows`, keep `_upsert_channel_row`)
- Modify: `backend/app/services/booking_service.py:915-1130` (`_prepare_claimed_channels`: collect upsert specs and flush once via `_flush_channel_upserts`)
- Modify: `backend/app/services/booking_service.py:1155-1205` (`_finalize_claimed_channels`: collect upsert specs and flush once via `_flush_channel_upserts`)
- Test: `backend/tests/test_booking_reminder_c2.py`

**Interfaces:**
- Consumes: `pg_insert(BookingReminderChannel)` with `constraint="uq_booking_reminder_channels_booking_channel"`.
- Produces:
  - `_build_channel_insert_values(*, booking_id, channel, outcome, attempt_id=None, first_submitted_at=None, recipient_encrypted=None, payload_snapshot=None, delivered_at=None, last_attempted_at=None, last_error=None) -> dict[str, Any]`
  - `async def _upsert_channel_rows(db: AsyncSession, rows: Sequence[dict[str, Any]], *, update_delivered_at: bool, update_snapshot_fields: bool, update_last_attempted_at: bool) -> None`
  - `async def _flush_channel_upserts(db: AsyncSession, pending: Sequence[dict[str, Any]]) -> None` — groups rows by `(update_snapshot_fields, update_delivered_at, last_attempted_at is not None)`; executes `_upsert_channel_rows` when a group has `>= 2` rows, and `_upsert_channel_row` when a group has `1` row (preserving single-row mocks such as `test_booking_reminder.py:160`).

- [ ] **Step 1: Add failing tests to `backend/tests/test_booking_reminder_c2.py`**

```python
@pytest.mark.asyncio
async def test_email_and_line_reminder_batches_channel_upserts_to_seven_sql():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with (
            patch.object(booking_service, "local_now", return_value=now),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
        ):
            async with Session() as db:
                stmts, detach = _record_sql(engine)
                try:
                    token = await booking_service.claim_reminder(db, booking_id)
                    await db.commit()
                    assert token is not None
                    res = await booking_service.execute_scheduled_reminder(
                        db,
                        booking_id=booking_id,
                        token=token,
                        config=_config(email_enabled=True, line_enabled=True),
                    )
                finally:
                    detach()

                assert res.overall_outcome is DeliveryOutcome.SENT
                upserts = [
                    s
                    for s in stmts
                    if s.startswith("insert into booking_reminder_channels")
                ]
                assert len(upserts) == 2, stmts
                assert len(stmts) == 7, stmts
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mixed_finalize_outcomes_keep_distinct_channel_semantics():
    engine = _fresh_engine()
    Session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime(2026, 12, 20, 9, 0)
    booking_id, user_id = await _seed_booking(
        Session, booking_date=date(2026, 12, 20), booking_time=time(12, 0)
    )
    try:
        with (
            patch.object(booking_service, "local_now", return_value=now),
            patch.object(
                booking_notifications,
                "send_email_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.SENT, None)),
            ),
            patch.object(
                booking_notifications,
                "send_line_channel",
                new=AsyncMock(return_value=(DeliveryOutcome.UNKNOWN, "timeout")),
            ),
        ):
            async with Session() as db:
                token = await booking_service.claim_reminder(db, booking_id)
                await db.commit()
                assert token is not None
                res = await booking_service.execute_scheduled_reminder(
                    db,
                    booking_id=booking_id,
                    token=token,
                    config=_config(email_enabled=True, line_enabled=True),
                )
                assert res.channel_outcomes == {
                    CHANNEL_EMAIL: DeliveryOutcome.SENT,
                    CHANNEL_LINE: DeliveryOutcome.UNKNOWN,
                }
                rows = (
                    await db.execute(
                        select(BookingReminderChannel).where(
                            BookingReminderChannel.booking_id == booking_id
                        )
                    )
                ).scalars().all()
                by_ch = {r.channel: r for r in rows}
                assert by_ch[CHANNEL_EMAIL].outcome == "SENT"
                assert by_ch[CHANNEL_EMAIL].delivered_at is not None
                assert by_ch[CHANNEL_EMAIL].attempt_id is None
                assert by_ch[CHANNEL_LINE].outcome == "UNKNOWN"
                assert by_ch[CHANNEL_LINE].delivered_at is None
                assert by_ch[CHANNEL_LINE].attempt_id is not None
                assert by_ch[CHANNEL_LINE].last_error == "timeout"
    finally:
        await _cleanup(Session, booking_id, user_id)
        await engine.dispose()
```

- [ ] **Step 2: Run Task 4 tests to verify they fail**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -k "batches_channel_upserts or mixed_finalize" -v
```
Expected: `test_email_and_line_reminder_batches_channel_upserts_to_seven_sql` FAIL (`assert 4 == 2`).

- [ ] **Step 3: Implement `_build_channel_insert_values`, `_upsert_channel_rows`, `_flush_channel_upserts` in `backend/app/services/booking_service.py`**

Replace `_upsert_channel_row` (lines 815-867) with:

```python
def _build_channel_insert_values(
    *,
    booking_id: int,
    channel: str,
    outcome: str,
    attempt_id: str | None = None,
    first_submitted_at: datetime | None = None,
    recipient_encrypted: str | None = None,
    payload_snapshot: dict[str, Any] | None = None,
    delivered_at: datetime | None = None,
    last_attempted_at: datetime | None = None,
    last_error: str | None = None,
) -> dict[str, Any]:
    return {
        "booking_id": booking_id,
        "channel": channel,
        "outcome": outcome,
        "attempt_id": attempt_id,
        "first_submitted_at": first_submitted_at,
        "recipient_encrypted": recipient_encrypted,
        "payload_snapshot": payload_snapshot,
        "delivered_at": delivered_at,
        "last_attempted_at": last_attempted_at,
        "last_error": last_error[:255] if last_error else None,
    }


async def _upsert_channel_row(
    db: AsyncSession,
    *,
    booking_id: int,
    channel: str,
    outcome: str,
    attempt_id: str | None = None,
    first_submitted_at: datetime | None = None,
    recipient_encrypted: str | None = None,
    payload_snapshot: dict[str, Any] | None = None,
    delivered_at: datetime | None = None,
    last_attempted_at: datetime | None = None,
    last_error: str | None = None,
    update_delivered_at: bool = False,
    update_snapshot_fields: bool = False,
) -> None:
    insert_values = _build_channel_insert_values(
        booking_id=booking_id,
        channel=channel,
        outcome=outcome,
        attempt_id=attempt_id,
        first_submitted_at=first_submitted_at,
        recipient_encrypted=recipient_encrypted,
        payload_snapshot=payload_snapshot,
        delivered_at=delivered_at,
        last_attempted_at=last_attempted_at,
        last_error=last_error,
    )
    update_set: dict[str, Any] = {
        "outcome": outcome,
        "last_error": last_error[:255] if last_error else None,
        "updated_at": func.now(),
    }
    if last_attempted_at is not None:
        update_set["last_attempted_at"] = last_attempted_at
    if update_delivered_at:
        update_set["delivered_at"] = delivered_at
    if update_snapshot_fields:
        update_set["attempt_id"] = attempt_id
        update_set["first_submitted_at"] = first_submitted_at
        update_set["recipient_encrypted"] = recipient_encrypted
        update_set["payload_snapshot"] = payload_snapshot

    stmt = pg_insert(BookingReminderChannel).values(**insert_values)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_booking_reminder_channels_booking_channel",
        set_=update_set,
    )
    await db.execute(stmt)


async def _upsert_channel_rows(
    db: AsyncSession,
    rows: Sequence[dict[str, Any]],
    *,
    update_delivered_at: bool,
    update_snapshot_fields: bool,
    update_last_attempted_at: bool,
) -> None:
    stmt = pg_insert(BookingReminderChannel).values(list(rows))
    update_set: dict[str, Any] = {
        "outcome": stmt.excluded.outcome,
        "last_error": stmt.excluded.last_error,
        "updated_at": func.now(),
    }
    if update_last_attempted_at:
        update_set["last_attempted_at"] = stmt.excluded.last_attempted_at
    if update_delivered_at:
        update_set["delivered_at"] = stmt.excluded.delivered_at
    if update_snapshot_fields:
        update_set["attempt_id"] = stmt.excluded.attempt_id
        update_set["first_submitted_at"] = stmt.excluded.first_submitted_at
        update_set["recipient_encrypted"] = stmt.excluded.recipient_encrypted
        update_set["payload_snapshot"] = stmt.excluded.payload_snapshot
    stmt = stmt.on_conflict_do_update(
        constraint="uq_booking_reminder_channels_booking_channel",
        set_=update_set,
    )
    await db.execute(stmt)


async def _flush_channel_upserts(
    db: AsyncSession, pending: Sequence[dict[str, Any]]
) -> None:
    groups: dict[tuple[bool, bool, bool], list[dict[str, Any]]] = {}
    for spec in pending:
        key = (
            bool(spec.get("update_snapshot_fields", False)),
            bool(spec.get("update_delivered_at", False)),
            spec.get("last_attempted_at") is not None,
        )
        groups.setdefault(key, []).append(spec)

    for (update_snapshot, update_delivered, update_attempted), specs in groups.items():
        if len(specs) == 1:
            await _upsert_channel_row(db, **specs[0])
            continue
        rows = [
            _build_channel_insert_values(
                **{
                    k: v
                    for k, v in spec.items()
                    if k not in ("update_snapshot_fields", "update_delivered_at")
                }
            )
            for spec in specs
        ]
        await _upsert_channel_rows(
            db,
            rows,
            update_delivered_at=update_delivered,
            update_snapshot_fields=update_snapshot,
            update_last_attempted_at=update_attempted,
        )
```

In `_prepare_claimed_channels`:
- Initialize `pending_upserts: list[dict[str, Any]] = []` beside `plans`.
- Replace each `await _upsert_channel_row(db, ...)` with `pending_upserts.append(dict(...))` (using the exact same keyword arguments as before).
- Right before `return booking, plans, pre_resolved, channel_sent_at`, call `await _flush_channel_upserts(db, pending_upserts)` (if `pending_upserts` is non-empty).

In `_finalize_claimed_channels`:
- Initialize `pending_upserts: list[dict[str, Any]] = []` before the `for ch, (outcome, err) in fresh_results.items():` loop.
- Replace each `await _upsert_channel_row(db, ...)` inside the loop with `pending_upserts.append(dict(...))`.
- Right after the loop, call `if pending_upserts: await _flush_channel_upserts(db, pending_upserts)`.

- [ ] **Step 4: Run Task 4 tests to verify they pass**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -v
```
Expected: 9 passed (`len(upserts) == 2` and `len(stmts) == 7` for Email+LINE).

- [ ] **Step 5: Commit Task 4**

```bash
git add backend/app/services/booking_service.py backend/tests/test_booking_reminder_c2.py
git commit -m "perf(booking): batch identical-flag reminder channel upserts"
```

---

### Task 5: Add partial index `ix_bookings_reminder_due_active` + Alembic migration `20261220_01_bk_rem_idx`

**Files:**
- Modify: `backend/app/models/booking.py:18,98-107` (import `text` and add `ix_bookings_reminder_due_active` to `__table_args__`)
- Create: `backend/alembic/versions/20261220_01_booking_reminder_due_partial_idx.py`
- Test: `backend/tests/test_booking_reminder_c2.py`

**Interfaces:**
- Consumes: Alembic revision head `20261129_03_bk_rem`.
- Produces: partial index `ix_bookings_reminder_due_active` on `bookings (booking_date, booking_time)` `WHERE status = 'CONFIRMED' AND (reminder_sent_at IS NULL OR reminder_line_outcome = 'UNKNOWN')`, and single Alembic head `20261220_01_bk_rem_idx`.

- [ ] **Step 1: Add failing metadata & migration tests to `backend/tests/test_booking_reminder_c2.py`**

```python
def test_partial_due_active_index_matches_migration_spec():
    import importlib.util
    from pathlib import Path

    idx = next(
        (i for i in Booking.__table__.indexes if i.name == "ix_bookings_reminder_due_active"),
        None,
    )
    assert idx is not None
    assert [c.name for c in idx.columns] == ["booking_date", "booking_time"]
    assert idx.unique is False

    # Existing index must stay intact for test_booking_model.py and alembic parity.
    assert any(i.name == "ix_bookings_reminder_due" for i in Booking.__table__.indexes)

    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "20261220_01_booking_reminder_due_partial_idx.py"
    )
    spec = importlib.util.spec_from_file_location("_bk_rem_idx_mig", mig_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "20261220_01_bk_rem_idx"
    assert module.down_revision == "20261129_03_bk_rem"
```

- [ ] **Step 2: Run test to verify it fails**

Run:
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py -k "partial_due_active" -v
```
Expected: FAIL (`assert idx is not None`).

- [ ] **Step 3: Update `backend/app/models/booking.py` and create migration**

In `backend/app/models/booking.py`, add `text` to the `from sqlalchemy import (...)` list, and inside `Booking.__table_args__` keep `ix_bookings_reminder_due` and append:

```python
        Index(
            "ix_bookings_reminder_due_active",
            "booking_date",
            "booking_time",
            postgresql_where=text(
                "status = 'CONFIRMED' AND (reminder_sent_at IS NULL OR reminder_line_outcome = 'UNKNOWN')"
            ),
        ),
```

Create `backend/alembic/versions/20261220_01_booking_reminder_due_partial_idx.py`:

```python
"""add partial index ix_bookings_reminder_due_active for reminder polling

Revision ID: 20261220_01_bk_rem_idx
Revises: 20261129_03_bk_rem
Create Date: 2026-12-20

Supplements ix_bookings_reminder_due with a partial index ordered by
(booking_date, booking_time) covering only active reminder candidates so
get_due_reminders skips completed/cancelled/already-sent historical rows.
"""
from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "20261220_01_bk_rem_idx"
down_revision: Union[str, Sequence[str], None] = "20261129_03_bk_rem"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

IX_REMINDER_DUE_ACTIVE = "ix_bookings_reminder_due_active"
PARTIAL_PREDICATE = (
    "status = 'CONFIRMED' AND "
    "(reminder_sent_at IS NULL OR reminder_line_outcome = 'UNKNOWN')"
)


def upgrade() -> None:
    op.create_index(
        IX_REMINDER_DUE_ACTIVE,
        "bookings",
        ["booking_date", "booking_time"],
        unique=False,
        postgresql_where=sa.text(PARTIAL_PREDICATE),
    )


def downgrade() -> None:
    op.drop_index(IX_REMINDER_DUE_ACTIVE, table_name="bookings")
```

- [ ] **Step 4: Run local migration drill (`upgrade -> downgrade -> upgrade`) and verify**

Run (from `D:\genAI\jsk-app\backend`):
```powershell
D:\genAI\jsk-app\backend\venv\Scripts\python.exe scripts/db_target.py alembic --target local upgrade head
D:\genAI\jsk-app\backend\venv\Scripts\python.exe scripts/db_target.py alembic --target local current | D:\genAI\jsk-app\backend\venv\Scripts\python.exe scripts/verify_migration_revision.py 20261220_01_bk_rem_idx
D:\genAI\jsk-app\backend\venv\Scripts\python.exe scripts/db_target.py alembic --target local downgrade -1
D:\genAI\jsk-app\backend\venv\Scripts\python.exe scripts/db_target.py alembic --target local upgrade head
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder_c2.py tests/test_booking_model.py tests/test_booking_migration.py -v
```
Expected: revision confirmed as `20261220_01_bk_rem_idx`, downgrade/re-upgrade exit 0, all tests pass (including single-head check in `test_booking_migration.py`).

- [ ] **Step 5: Commit Task 5**

```bash
git add backend/app/models/booking.py backend/alembic/versions/20261220_01_booking_reminder_due_partial_idx.py backend/tests/test_booking_reminder_c2.py
git commit -m "perf(booking): add partial index for active due reminders"
```

---

### Task 6: Full Verification, Post-Change C2 Measurement & Code Review

**Files:**
- Modify: `.audit/perf-c2-20261220/probe_c2_current.py` (fix lowercase `'line'`/`'email'` assertions, fix `get_due_reminders` classifier so `EXISTS (... FROM booking_reminder_channels ...)` is counted under `bookings_select`, add 5,000-row historical `EXPLAIN (ANALYZE, BUFFERS)` check; save output to `.audit/perf-c2-20261220/perf-c2-after.json`)
- Modify: `.scratch/handoff-analysis-20261122-1948/issues/09-performance-baseline.md` (record C2 post-change measured outcome)

- [ ] **Step 1: Run all booking/reminder/migration pytest suites**

Run (from `D:\genAI\jsk-app\backend`):
```powershell
$env:ENV_FILE="D:\genAI\jsk-app\backend\app\.env"; D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m pytest tests/test_booking_reminder.py tests/test_booking_reminder_lease.py tests/test_f03_f04_reminder_release.py tests/test_booking_model.py tests/test_booking_migration.py tests/test_booking_claim_token_type.py tests/test_admin_bookings_remind.py tests/test_admin_bookings_email.py tests/test_admin_bookings_line.py tests/test_booking_reminder_c2.py tests/test_verify_migration_revision.py -v
```
Expected: all pass, 0 failures.

- [ ] **Step 2: Run ruff on modified/created backend files**

Run (from `D:\genAI\jsk-app\backend`):
```powershell
D:\genAI\jsk-app\backend\venv\Scripts\python.exe -m ruff check app/services/booking_service.py app/models/booking.py alembic/versions/20261220_01_booking_reminder_due_partial_idx.py tests/test_booking_reminder_c2.py
```
Expected: exit 0, 0 errors.

- [ ] **Step 3: Re-run C2 probe against post-change code (including 5,000 historical rows for `EXPLAIN ANALYZE`)**

Verify in `perf-c2-after.json`:
- `errors == []`
- `leftover_rows == {"bookings": 0, "booking_reminder_channels": 0, "users": 0}`
- `line_only` 100-row batch: `total_sql == 701` (`7.01` SQL/row)
- `email_and_line` 100-row batch: `total_sql == 701` (`7.01` SQL/row)
- `users_select == 0`
- `get_due_reminders` plan on 5,000 historical `COMPLETED`/`SENT` rows + 200 due rows shows `Index Scan using ix_bookings_reminder_due_active` (no `Sort`)

- [ ] **Step 4: Update `.scratch/handoff-analysis-20261122-1948/issues/09-performance-baseline.md`**

Record exact before/after numbers (SQL counts, `EXPLAIN ANALYZE` plan, commit hashes, caveats). Note `.scratch/` may be gitignored; do not force-add gitignored files.

- [ ] **Step 5: Run `no-comments` review and independent code review**

Verify zero restatement comments, no leaked secrets, no emoji, and clean `git diff main...HEAD`. Then commit any review fixes, push `perf/c2-booking-reminder-queries`, open PR, wait for CI + E2E + Encoding + CD green, and follow project merge rules.

---

## Self-Review Checklist

1. **Spec coverage**:
   - `claim_reminder` `synchronize_session=False` -> Task 1
   - `get_due_reminders` sargable date bounds -> Task 1
   - `joinedload(Booking.user)` conditional on `line_enabled` -> Task 2
   - Eliminate duplicate `selectinload(Booking.reminder_channels)` in finalize with backward compatibility -> Task 3
   - Batch identical-flag channel upserts keeping `_upsert_channel_row` -> Task 4
   - Additive partial index `ix_bookings_reminder_due_active` keeping `ix_bookings_reminder_due` -> Task 5
   - Re-measure C2 + lowercase probe fix + 5,000-row historical `EXPLAIN ANALYZE` + ruff + review -> Task 6
2. **Placeholders**: None. All code snippets, names, assertions, and commands are concrete.
3. **Type & name consistency**:
   - `_build_channel_insert_values`, `_upsert_channel_rows`, `_flush_channel_upserts`, `prior_channel_summaries`, `ix_bookings_reminder_due_active`, `20261220_01_bk_rem_idx`, `20261129_03_bk_rem` match identically across PRD and Plan.
   - `CHANNEL_EMAIL = "email"` and `CHANNEL_LINE = "line"` match `booking_service.py:596-597`.
   - `uq_booking_reminder_channels_booking_channel` matches `booking.py:132`.
