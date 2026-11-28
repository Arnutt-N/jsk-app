"""Appointment booking: configuration, slot availability, and booking creation.

The slot engine is deliberately a pure function. Every genuinely tricky rule of
this feature is a boundary condition — a slot that would run past closing time,
a slot that started minutes ago, the last day inside the booking window, a public
holiday that day-of-week business hours cannot express — and keeping the engine
free of I/O means those can all be pinned down by fast tests. The only part that
touches the database is counting what is already booked.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from inspect import isawaitable
from typing import AbstractSet, Mapping, Optional, Sequence
from uuid import uuid4

from sqlalchemy import ColumnElement, DateTime, func, or_, select, text, type_coerce, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.booking import Booking, BookingStatus
from app.models.business_hours import FULL_DAY_CLOSE, BusinessHours
from app.services.business_hours_service import BANGKOK_TZ
from app.services.delivery_outcome import DeliveryOutcome


class BookingError(Exception):
    """Base class for booking failures the API layer maps to 4xx responses."""


class UnknownServiceTypeError(BookingError):
    """The requested service is not one an admin has opened for booking."""


class SlotUnavailableError(BookingError):
    """The requested date/time is not a bookable slot at all."""


class SlotFullError(BookingError):
    """The slot exists but has no remaining capacity."""


class DuplicateBookingError(BookingError):
    """This user already holds an active booking in this slot."""


class BookingNotCancellableError(BookingError):
    """Already cancelled/completed, or the appointment time has passed."""


# Statuses that still occupy a seat. A cancelled booking frees its place;
# a completed or no-show one is in the past and cannot be double-booked anyway.
ACTIVE_STATUSES = (BookingStatus.CONFIRMED,)


# The widest date window `/availability/range` will answer, in calendar days.
# One home for the cap so the endpoint guard and the LIFF app (which reads it
# back from `/options` as `max_range_days`) can never drift apart.
MAX_AVAILABILITY_RANGE_DAYS = 62
MAX_ADVANCE_BOOKING_DAYS = 62


class BookingWindowError(BookingError):
    """booking_date เกิน min(MAX_ADVANCE_BOOKING_DAYS, advance_days) หรือเป็นอดีต."""


def validate_booking_date(target: date, advance_days: int, today: date) -> int:
    """Hard cap of 62 days, tightened further by the per-service advance_days."""
    cap = min(MAX_ADVANCE_BOOKING_DAYS, advance_days)
    delta = (target - today).days
    if delta < 0 or delta > cap:
        raise BookingWindowError(cap)
    return cap


class ReminderUnit(str, Enum):
    """Unit for the admin-configurable advance-reminder lead time."""

    DAY = "DAY"
    HOUR = "HOUR"

    def to_timedelta(self, value: int) -> timedelta:
        return timedelta(days=value) if self is ReminderUnit.DAY else timedelta(hours=value)


@dataclass(frozen=True)
class BookingConfig:
    """Admin-editable settings shared between callers — never unfreeze."""

    enabled: bool
    service_types: Sequence[str]
    slot_minutes: int
    slot_capacity: int
    advance_days: int
    blackout_dates: frozenset
    reminder_enabled: bool
    reminder_lead_value: int
    reminder_lead_unit: ReminderUnit
    # Counter walk-ins bypass the public master switch (the counter works even
    # when online booking is closed), so they need their own kill switch.
    # Defaulted last so existing BookingConfig(...) call sites keep working.
    walkin_enabled: bool = True
    calendar_enabled: bool = True
    resend_enabled: bool = True
    assign_enabled: bool = False
    email_enabled: bool = False
    line_enabled: bool = False

    @property
    def reminder_lead(self) -> timedelta:
        return self.reminder_lead_unit.to_timedelta(self.reminder_lead_value)


@dataclass(frozen=True)
class SlotAvailability:
    """One bookable time slot and how much room is left in it."""

    start: time
    capacity: int
    booked: int

    @property
    def remaining(self) -> int:
        # Clamped: an admin can lower capacity after bookings already exist,
        # which would otherwise produce a negative "remaining".
        return max(0, self.capacity - self.booked)

    @property
    def is_full(self) -> bool:
        return self.remaining == 0


def local_now() -> datetime:
    """Current wall-clock time in the service's timezone, naive for comparison.

    Dropping the tzinfo keeps it directly comparable with the naive datetimes
    built from `booking_date` + `booking_time`, which are stored as local dates
    and times rather than instants.
    """
    return datetime.now(BANGKOK_TZ).replace(tzinfo=None)


def _parse_hhmm(value: str) -> time:
    """Business hours are stored as 'HH:MM' strings."""
    return time.fromisoformat(value)


def compute_slots(
    *,
    target_date: date,
    day_hours: Optional[BusinessHours],
    config: BookingConfig,
    booked_counts: Mapping[time, int],
    now_local: datetime,
    enforce_enabled: bool = True,
) -> list[SlotAvailability]:
    """Return the bookable slots for ``target_date``, with remaining capacity.

    ``day_hours`` is the business-hours row for that date's weekday (or None when
    none is configured). ``booked_counts`` maps a slot start time to the number
    of active bookings already held in it.

    The public master switch defaults to enforced here so a future caller that
    forgets the API-boundary gate still fails closed; the counter passes
    ``enforce_enabled=False`` for its deliberate bypass.
    """
    if enforce_enabled and not config.enabled:
        return []
    if day_hours is None or not day_hours.is_open:
        return []
    if target_date in config.blackout_dates:
        return []

    today = now_local.date()
    if target_date < today:
        return []
    if target_date > today + timedelta(days=config.advance_days):
        return []

    open_at = _parse_hhmm(day_hours.open_time)

    slots: list[SlotAvailability] = []
    cursor = datetime.combine(target_date, open_at)
    if day_hours.close_time == FULL_DAY_CLOSE:
        # datetime.time cannot hold 24:00; express "until midnight" as the next
        # day's 00:00 so the last slot of the day still fits entirely inside.
        closing = datetime.combine(target_date + timedelta(days=1), time(0, 0))
    else:
        closing = datetime.combine(target_date, _parse_hhmm(day_hours.close_time))
    step = timedelta(minutes=config.slot_minutes)

    # `cursor + step <= closing` rather than `cursor < closing`: a slot must fit
    # entirely inside opening hours, so a 16:30 start cannot exist when the slot
    # runs 45 minutes and the office closes at 17:00.
    while cursor + step <= closing:
        start = cursor.time()
        # On the current day, a slot whose start has passed is no longer bookable.
        if target_date > today or cursor > now_local:
            slots.append(
                SlotAvailability(
                    start=start,
                    capacity=config.slot_capacity,
                    booked=booked_counts.get(start, 0),
                )
            )
        cursor += step

    return slots


# --- booking creation -------------------------------------------------------


async def _acquire_booking_day_lock(db: AsyncSession, booking_date: date) -> None:
    """Serialise every booking write for one day.

    `pg_advisory_xact_lock` is used rather than row locks because the hazard is a
    *phantom* row: `SELECT ... FOR UPDATE` can only lock rows that already exist,
    so it cannot stop a concurrent INSERT from taking the same last seat. The
    lock is transaction-scoped and releases on commit or rollback.

    The day is the right granularity because two invariants need protecting and
    both are day-wide or narrower: per-slot capacity, and the per-day queue
    number sequence.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"booking:{booking_date.isoformat()}"},
    )


async def _count_active_in_slot(
    db: AsyncSession, service_type: str, booking_date: date, booking_time: time
) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(Booking)
        .where(
            Booking.service_type == service_type,
            Booking.booking_date == booking_date,
            Booking.booking_time == booking_time,
            Booking.status.in_(ACTIVE_STATUSES),
        )
    )
    return int(result.scalar_one())


async def _has_active_booking(
    db: AsyncSession,
    user_id: int,
    service_type: str,
    booking_date: date,
    booking_time: time,
) -> bool:
    result = await db.execute(
        select(Booking.id)
        .where(
            Booking.user_id == user_id,
            Booking.service_type == service_type,
            Booking.booking_date == booking_date,
            Booking.booking_time == booking_time,
            Booking.status.in_(ACTIVE_STATUSES),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def _next_queue_number(db: AsyncSession, booking_date: date) -> str:
    """Allocate the next running number for the day, e.g. ``260819-001``.

    Counts every row for the date, cancellations included, so a number is never
    reused — a citizen may already be holding a printed slip bearing it.
    """
    result = await db.execute(
        select(func.count())
        .select_from(Booking)
        .where(Booking.booking_date == booking_date)
    )
    sequence = int(result.scalar_one()) + 1
    return f"{booking_date:%y%m%d}-{sequence:03d}"


async def create_booking(
    db: AsyncSession,
    *,
    user_id: int,
    service_type: str,
    booking_date: date,
    booking_time: time,
    contact_name: Optional[str],
    phone_number: Optional[str],
    note: Optional[str],
    email: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    config: BookingConfig,
    day_hours: Optional[BusinessHours],
    enforce_enabled: bool = True,
) -> Booking:
    """Create a CONFIRMED booking, or raise a `BookingError` subclass.

    The caller owns the transaction: this flushes but does not commit, so the
    advisory lock stays held until the caller commits the whole unit of work.
    """
    if service_type not in config.service_types:
        raise UnknownServiceTypeError(service_type)

    validate_booking_date(booking_date, config.advance_days, local_now().date())

    # Validate the requested time really is a bookable slot *before* touching the
    # database, so a malformed request never takes the day lock. Capacity is left
    # at zero here because the authoritative count happens under the lock below.
    available = compute_slots(
        target_date=booking_date,
        day_hours=day_hours,
        config=config,
        booked_counts={},
        now_local=local_now(),
        enforce_enabled=enforce_enabled,
    )
    if booking_time not in {slot.start for slot in available}:
        raise SlotUnavailableError(f"{booking_date} {booking_time}")

    await _acquire_booking_day_lock(db, booking_date)

    if await _has_active_booking(db, user_id, service_type, booking_date, booking_time):
        raise DuplicateBookingError(f"user {user_id} already booked {booking_date} {booking_time}")

    booked = await _count_active_in_slot(db, service_type, booking_date, booking_time)
    if booked >= config.slot_capacity:
        raise SlotFullError(f"{booking_date} {booking_time} is full")

    booking = Booking(
        user_id=user_id,
        service_type=service_type,
        booking_date=booking_date,
        booking_time=booking_time,
        contact_name=contact_name,
        phone_number=phone_number,
        note=note,
        email=email or None,
        idempotency_key=idempotency_key or None,
        status=BookingStatus.CONFIRMED,
        queue_number=await _next_queue_number(db, booking_date),
    )
    db.add(booking)
    await db.flush()
    return booking


# --- reads for the API layer ------------------------------------------------


async def load_day_hours(db: AsyncSession, weekday: int) -> Optional[BusinessHours]:
    """Business hours row for a weekday (0=Monday), or None if unconfigured."""
    result = await db.execute(
        select(BusinessHours).where(BusinessHours.day_of_week == weekday)
    )
    return result.scalar_one_or_none()


async def get_booked_counts(
    db: AsyncSession, service_type: str, booking_date: date
) -> dict:
    """Map slot start time -> number of seats already taken, for one day."""
    result = await db.execute(
        select(Booking.booking_time, func.count())
        .where(
            Booking.service_type == service_type,
            Booking.booking_date == booking_date,
            Booking.status.in_(ACTIVE_STATUSES),
        )
        .group_by(Booking.booking_time)
    )
    return {row[0]: int(row[1]) for row in result.all()}


async def get_availability(
    db: AsyncSession,
    *,
    service_type: str,
    target_date: date,
    config: BookingConfig,
    enforce_enabled: bool = True,
) -> list[SlotAvailability]:
    """Slots and remaining capacity for one service on one day."""
    if service_type not in config.service_types:
        raise UnknownServiceTypeError(service_type)

    day_hours = await load_day_hours(db, target_date.weekday())
    booked_counts = await get_booked_counts(db, service_type, target_date)
    return compute_slots(
        target_date=target_date,
        day_hours=day_hours,
        config=config,
        booked_counts=booked_counts,
        now_local=local_now(),
        enforce_enabled=enforce_enabled,
    )


@dataclass(frozen=True)
class DayAvailability:
    """One day's availability, summarised for the LIFF date strip.

    `is_open` means "the engine produces bookable slots for this day at all" —
    a day that is open but fully booked is therefore is_open=True with
    remaining=0, which is what the strip's disabled state keys on.
    """

    date: date
    slots: Sequence[SlotAvailability]

    @property
    def is_open(self) -> bool:
        return bool(self.slots)

    @property
    def remaining(self) -> int:
        return sum(slot.remaining for slot in self.slots)


async def get_availability_range(
    db: AsyncSession,
    *,
    service_type: str,
    start_date: date,
    end_date: date,
    config: BookingConfig,
) -> list[DayAvailability]:
    """Per-day availability across [start_date, end_date], ascending.

    Reuses the single-day engine per day, but batches the database work into
    exactly two queries regardless of window length: all business-hours rows,
    then active booking counts grouped by (date, time) for the whole window.
    """
    if service_type not in config.service_types:
        raise UnknownServiceTypeError(service_type)

    # ONE now for the whole loop: a fresh local_now() per day could straddle
    # midnight mid-iteration and flip "today" underneath the engine.
    now_local = local_now()

    hours_result = await db.execute(select(BusinessHours))
    day_hours_by_weekday: dict[int, BusinessHours] = {
        row.day_of_week: row for row in hours_result.scalars().all()
    }

    counts_result = await db.execute(
        select(Booking.booking_date, Booking.booking_time, func.count())
        .where(
            Booking.service_type == service_type,
            Booking.booking_date >= start_date,
            Booking.booking_date <= end_date,
            Booking.status.in_(ACTIVE_STATUSES),
        )
        .group_by(Booking.booking_date, Booking.booking_time)
    )
    booked_by_date: dict[date, dict[time, int]] = {}
    for booking_date, booking_time, count in counts_result.all():
        booked_by_date.setdefault(booking_date, {})[booking_time] = int(count)

    days: list[DayAvailability] = []
    cursor = start_date
    while cursor <= end_date:
        day_hours = day_hours_by_weekday.get(cursor.weekday())
        slots = compute_slots(
            target_date=cursor,
            day_hours=day_hours,
            config=config,
            booked_counts=booked_by_date.get(cursor, {}),
            now_local=now_local,
        )
        days.append(DayAvailability(date=cursor, slots=slots))
        cursor += timedelta(days=1)
    return days


async def list_user_bookings(
    db: AsyncSession, user_id: int, *, limit: int = 10, include_past: bool = False
) -> Sequence[Booking]:
    """A citizen's own bookings, soonest first.

    By default only CONFIRMED bookings that have not started yet are returned —
    the 'คิว' Flex reply and /liff/bookings/me both present this as "your
    upcoming appointments", and a past or cancelled row would mislead. Pass
    ``include_past=True`` to see the full history instead.
    """
    stmt = select(Booking).where(Booking.user_id == user_id)
    if not include_past:
        appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
        stmt = stmt.where(
            Booking.status == BookingStatus.CONFIRMED,
            appointment_at > local_now(),
        )
    stmt = stmt.order_by(Booking.booking_date, Booking.booking_time).limit(limit)
    result = await db.execute(stmt)
    return result.scalars().all()


async def cancel_booking(db: AsyncSession, booking: Booking) -> Booking:
    """Move a booking to CANCELLED, freeing its seat. Idempotent-ish guard."""
    if booking.status != BookingStatus.CONFIRMED:
        raise BookingNotCancellableError(f"booking {booking.id} is {booking.status}")

    appointment_at = datetime.combine(booking.booking_date, booking.booking_time)
    if appointment_at <= local_now():
        raise BookingNotCancellableError(f"booking {booking.id} is in the past")

    booking.status = BookingStatus.CANCELLED
    booking.cancelled_at = func.now()
    # Release any in-flight reminder lease, exactly like the staff path: a
    # worker that already passed its pre-send reload must not mail a cancelled
    # appointment (F09).
    booking.reminder_claimed_at = None
    await db.flush()
    return booking


async def update_booking_contact(
    db: AsyncSession,
    booking: Booking,
    *,
    contact_name: Optional[str],
    phone_number: Optional[str],
    note: Optional[str],
    email: Optional[str] = None,
    fields_set: AbstractSet[str],
) -> Booking:
    """Edit a citizen's contact fields on a still-editable booking.

    Same editable-window rule as cancel_booking: only CONFIRMED bookings whose
    appointment has not started can be changed. The caller owns the
    transaction — this flushes but does not commit.
    """
    if booking.status != BookingStatus.CONFIRMED:
        raise BookingNotCancellableError(f"booking {booking.id} is {booking.status}")

    appointment_at = datetime.combine(booking.booking_date, booking.booking_time)
    if appointment_at <= local_now():
        raise BookingNotCancellableError(f"booking {booking.id} is in the past")

    if contact_name is not None:
        booking.contact_name = contact_name
    if phone_number is not None:
        booking.phone_number = phone_number
    if "note" in fields_set:
        booking.note = note or None
    if "email" in fields_set:
        booking.email = email or None
    await db.flush()
    return booking


# --- advance reminders ------------------------------------------------------

# A reminder claim that has not been resolved within this window is assumed
# abandoned (worker crash) and becomes eligible for another worker to reclaim.
REMINDER_CLAIM_TTL_SECONDS = 300

# A definite failure is retried after this delay while the appointment is still
# upcoming. Bounded: the claim TTL, retry delay, and final time check all cap the
# number of automatic attempts before the appointment passes.
REMINDER_RETRY_DELAY_SECONDS = 60

# Staff double-tap protection for a confirmed send.
REMINDER_STAFF_COOLDOWN_SECONDS = 60


def _lease_is_stale() -> ColumnElement[bool]:
    """The SQL predicate for an absent or expired reminder lease."""
    return or_(
        Booking.reminder_claimed_at.is_(None),
        Booking.reminder_claimed_at
        < func.now()
        - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_CLAIM_TTL_SECONDS),
    )


def reminder_window(config: BookingConfig, now: datetime) -> tuple:
    """The (earliest, latest) appointment time that is due for a reminder now.

    Lower bound is `now`: an appointment already in the past must never trigger
    a reminder, however far behind the scheduler has fallen.
    """
    return now, now + config.reminder_lead


async def get_due_reminders(
    db: AsyncSession, *, window_start: datetime, window_end: datetime, limit: int = 100
) -> list[int]:
    """IDs of confirmed, unsent, unclaimed bookings due in the window.

    Discovery only needs the ids: the scheduler reloads each winning booking
    (with its user) after the claim. Selecting full rows plus an eager user here
    would be discarded work (F20).

    A definite failure is retried only after a short backoff so a temporary
    provider refusal does not stop reminders for the rest of the lease window.
    """
    # Postgres evaluates `date + time` as a timestamp; type_coerce tells
    # SQLAlchemy the result type without altering the emitted SQL.
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)

    result = await db.execute(
        select(Booking.id)
        .where(
            Booking.status == BookingStatus.CONFIRMED,
            Booking.reminder_sent_at.is_(None),
            or_(
                Booking.reminder_failed_at.is_(None),
                Booking.reminder_failed_at
                < func.now()
                - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_RETRY_DELAY_SECONDS),
            ),
            _lease_is_stale(),
            appointment_at > window_start,
            appointment_at <= window_end,
        )
        .order_by(Booking.booking_date, Booking.booking_time)
        .limit(limit)
    )
    return list(result.scalars().all())


async def load_booking_for_reminder(
    db: AsyncSession, booking_id: int, token: Optional[datetime] = None
) -> Optional[Booking]:
    """Re-read one booking with its user eagerly loaded, for the reminder push.

    Passing `token` scopes the reload to the lease this worker won: if another
    worker reclaimed it, the row is not returned and no push may be made.
    """
    stmt = (
        select(Booking)
        .options(selectinload(Booking.user))
        .where(Booking.id == booking_id)
    )
    if token is not None:
        stmt = stmt.where(Booking.reminder_claimed_at == token)
    result = await db.execute(stmt.execution_options(populate_existing=True))
    return result.scalar_one_or_none()


async def verify_reminder_lease(
    db: AsyncSession, booking_id: int, token: datetime
) -> bool:
    """Confirm this worker still owns the lease."""
    result = await db.execute(
        select(Booking.id).where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
        )
    )
    owner = result.scalar_one_or_none()
    if isawaitable(owner):  # AsyncMock db in unit tests.
        owner = await owner
    return owner is not None


async def verify_reminder_sendable(
    db: AsyncSession, booking_id: int, token: datetime
) -> bool:
    """Final pre-send gate: this worker owns a still-confirmed future booking.

    Re-checks status and appointment time together with the token, because a
    cancellation can land between the caller's reload and the provider call
    (F09).
    """
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    result = await db.execute(
        select(Booking.id).where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
            Booking.status == BookingStatus.CONFIRMED,
            appointment_at > local_now(),
        )
    )
    owner = result.scalar_one_or_none()
    if isawaitable(owner):  # AsyncMock db in unit tests.
        owner = await owner
    return owner is not None


async def claim_reminder_for_staff(
    db: AsyncSession, booking_id: int
) -> Optional[datetime]:
    """Take the same active-attempt lease as the scheduler, for staff resend.

    Returns the lease token only when the booking is confirmed, upcoming, and no
    active lease is held. An existing reminder marker does not block a manual
    resend, but a currently running attempt does.
    """
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    result = await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.status == BookingStatus.CONFIRMED,
            _lease_is_stale(),
            appointment_at > local_now(),
            or_(
                Booking.reminder_sent_at.is_(None),
                Booking.reminder_sent_at
                < func.now()
                - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_STAFF_COOLDOWN_SECONDS),
            ),
        )
        .values(
            reminder_claimed_at=func.now(),
            reminder_failed_at=None,
            # Reuse a pending attempt's id so a provider retry dedupes; a fresh
            # attempt after a recorded outcome gets a new id (F10).
            reminder_attempt_id=func.coalesce(Booking.reminder_attempt_id, str(uuid4())),
        )
        .returning(Booking.reminder_claimed_at)
    )
    token = result.scalar_one_or_none()
    if isawaitable(token):  # AsyncMock db in unit tests.
        token = await token
    return token


async def claim_reminder(db: AsyncSession, booking_id: int) -> Optional[datetime]:
    """Take a short-lived reminder lease; return its token for the winner only.

    The conditional UPDATE — not the surrounding transaction or any row lock —
    is what makes the reminder single-delivery across the two uvicorn workers.
    It also re-checks status and future time at claim, closing the window where
    a booking was cancelled after the due query selected it. A lost race, a
    cancellation, or an appointment already past returns None.
    """
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    result = await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.reminder_sent_at.is_(None),
            or_(
                Booking.reminder_failed_at.is_(None),
                Booking.reminder_failed_at
                < func.now()
                - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_RETRY_DELAY_SECONDS),
            ),
            _lease_is_stale(),
            appointment_at > local_now(),
        )
        .values(
            reminder_claimed_at=func.now(),
            reminder_attempt_id=func.coalesce(Booking.reminder_attempt_id, str(uuid4())),
        )
        .returning(Booking.reminder_claimed_at)
    )
    return result.scalar_one_or_none()


async def finalize_reminder(
    db: AsyncSession,
    booking_id: int,
    token: datetime,
    outcome: DeliveryOutcome = DeliveryOutcome.SENT,
) -> bool:
    """Mark a claimed reminder delivered, only if this worker still owns the lease.

    `token` is the value returned by the winning `claim_reminder`. Matching it in
    the WHERE clause means a stale worker whose lease expired and was reclaimed
    cannot confirm delivery for the newer owner.
    """
    result = await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
            Booking.reminder_sent_at.is_(None),
        )
        .values(
            reminder_sent_at=func.now(),
            reminder_failed_at=func.now() if outcome is DeliveryOutcome.UNKNOWN else None,
            reminder_claimed_at=None,
            reminder_attempt_id=None,
        )
    )
    return result.rowcount == 1


async def clear_reminder_claim(
    db: AsyncSession, booking_id: int, token: datetime
) -> None:
    """Release a lease when the booking is no longer due."""
    await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
        )
        .values(reminder_claimed_at=None, reminder_attempt_id=None)
    )


async def fail_reminder(
    db: AsyncSession, booking_id: int, token: datetime
) -> None:
    """Stop automatic retries after a definite provider refusal."""
    await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
            Booking.reminder_sent_at.is_(None),
        )
        .values(
            reminder_failed_at=func.now(),
            reminder_claimed_at=None,
            reminder_attempt_id=None,
        )
    )


async def clear_reminder_outcome(
    db: AsyncSession, booking_id: int, token: datetime, *, outcome: DeliveryOutcome
) -> bool:
    """Resolve a staff lease using the existing reminder markers.

    Accepted delivery sets only the sent marker. Unknown delivery sets both:
    the sent marker keeps it out of automatic resend, the failure marker tells
    the UI the result was not confirmed. A definite failure records only the
    failure marker; it never clears an earlier confirmed delivery, so a refused
    retry cannot make the scheduler re-send to someone already reminded (F05).
    """
    now = func.now()
    if outcome is DeliveryOutcome.SENT:
        values = {"reminder_sent_at": now, "reminder_failed_at": None}
    elif outcome is DeliveryOutcome.UNKNOWN:
        values = {"reminder_sent_at": now, "reminder_failed_at": now}
    else:
        values = {"reminder_failed_at": now}
    result = await db.execute(
        update(Booking)
        .where(Booking.id == booking_id, Booking.reminder_claimed_at == token)
        .values(**values, reminder_claimed_at=None, reminder_attempt_id=None)
    )
    return result.rowcount == 1
