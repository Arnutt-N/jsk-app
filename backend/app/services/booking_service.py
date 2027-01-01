"""Appointment booking: configuration, slot availability, and booking creation.

The slot engine is deliberately a pure function. Every genuinely tricky rule of
this feature is a boundary condition — a slot that would run past closing time,
a slot that started minutes ago, the last day inside the booking window, a public
holiday that day-of-week business hours cannot express — and keeping the engine
free of I/O means those can all be pinned down by fast tests. The only part that
touches the database is counting what is already booked.
"""
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from inspect import isawaitable
from typing import AbstractSet, Any, Mapping, Optional, Sequence
from uuid import uuid4

from sqlalchemy import (
    ColumnElement,
    DateTime,
    and_,
    exists,
    func,
    or_,
    select,
    text,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.models.booking import Booking, BookingReminderChannel, BookingStatus
from app.models.business_hours import FULL_DAY_CLOSE, BusinessHours
from app.services.business_hours_service import BANGKOK_TZ
from app.services.delivery_outcome import DeliveryOutcome, aggregate_outcomes

logger = logging.getLogger(__name__)


class BookingError(Exception):
    """Base class for booking failures the API layer maps to 4xx responses."""


class UnknownServiceTypeError(BookingError):
    """The topic type, or the detail under it, is not open for booking."""


class SlotUnavailableError(BookingError):
    """The requested date/time is not a bookable slot at all."""


class SlotFullError(BookingError):
    """The slot exists but has no remaining capacity."""


class DuplicateBookingError(BookingError):
    """This user already holds an active booking in this slot."""


class TooManyBookingsError(BookingError):
    """This user already holds ``MAX_UPCOMING_BOOKINGS``."""


class BookingNotCancellableError(BookingError):
    """Already cancelled/completed, or the appointment time has passed."""


class UncertainReminderRetryExpiredError(BookingError):
    """Previous LINE reminder outcome is UNKNOWN past the 23h55m safe retry window."""


class ReminderUnavailableError(BookingError):
    """Booking is missing, cancelled, or past its appointment time after claim."""


class ReminderLeaseLostError(BookingError):
    """Reminder claim lease was lost or cancelled while delivery was in flight."""

class ReminderClaimTokenError(BookingError):
    """The claim UPDATE returned something other than the lease timestamp.

    Kept as an explicit failure: passing the wrong value onward produced an
    invalid SQL cast (`timestamp with time zone = integer`) far from the cause.
    """


# Statuses that still occupy a seat. A cancelled booking frees its place;
# a completed or no-show one is in the past and cannot be double-booked anyway.
ACTIVE_STATUSES = (BookingStatus.CONFIRMED,)


# The widest date window `/availability/range` will answer, in calendar days.
# One home for the cap so the endpoint guard and the LIFF app (which reads it
# back from `/options` as `max_range_days`) can never drift apart.
MAX_AVAILABILITY_RANGE_DAYS = 62
MAX_ADVANCE_BOOKING_DAYS = 62

# How many upcoming appointments one citizen may hold, from the chat and LIFF together.
MAX_UPCOMING_BOOKINGS = 3


class BookingWindowError(BookingError):
    """booking_date เกิน min(MAX_ADVANCE_BOOKING_DAYS, advance_days) หรือเป็นอดีต."""


def advance_cap(advance_days: int) -> int:
    """How many days ahead can really be booked."""
    return min(MAX_ADVANCE_BOOKING_DAYS, advance_days)


def validate_booking_date(target: date, advance_days: int, today: date) -> int:
    """Hard cap of 62 days, tightened further by the per-service advance_days."""
    cap = advance_cap(advance_days)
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
    # Names from the shared topic list, minus the ones closed for booking.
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
    closed_service_types: Sequence[str] = ()
    # The details offered under each open type.
    service_topics: Mapping[str, Sequence[str]] = field(default_factory=dict)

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


async def _acquire_xact_lock(db: AsyncSession, key: str) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})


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
    await _acquire_xact_lock(db, f"booking:{booking_date.isoformat()}")


async def _acquire_citizen_lock(db: AsyncSession, user_id: int) -> None:
    """Serialise one citizen's bookings, which the day lock does not when the days differ.

    Always taken before the day lock, so two bookings can never wait on each other.
    """
    await _acquire_xact_lock(db, f"booking-citizen:{user_id}")


def _is_upcoming() -> ColumnElement[bool]:
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    return and_(Booking.status == BookingStatus.CONFIRMED, appointment_at > local_now())


async def has_reached_booking_limit(db: AsyncSession, user_id: int) -> bool:
    query = select(func.count()).select_from(Booking).where(Booking.user_id == user_id, _is_upcoming())
    return (await db.execute(query)).scalar_one() >= MAX_UPCOMING_BOOKINGS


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


async def find_by_idempotency_key(db: AsyncSession, idempotency_key: str) -> Optional[Booking]:
    result = await db.execute(select(Booking).where(Booking.idempotency_key == idempotency_key))
    return result.scalar_one_or_none()


async def find_saved_attempt(db: AsyncSession, user_id: int, idempotency_key: str) -> Optional[Booking]:
    """The booking already saved under this key. The caller checks whose it is.

    Takes the citizen lock first, so a try that is still running is saved or
    gone by the time this looks.
    """
    await _acquire_citizen_lock(db, user_id)
    return await find_by_idempotency_key(db, idempotency_key)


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
    service_topic: Optional[str] = None,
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
    if service_topic and service_topic not in config.service_topics.get(service_type, ()):
        raise UnknownServiceTypeError(f"{service_type} / {service_topic}")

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

    await _acquire_citizen_lock(db, user_id)

    # These read only this citizen's rows, so nobody else has to wait for them.
    if await _has_active_booking(db, user_id, service_type, booking_date, booking_time):
        raise DuplicateBookingError(f"user {user_id} already booked {booking_date} {booking_time}")

    if await has_reached_booking_limit(db, user_id):
        raise TooManyBookingsError(f"user {user_id} already holds {MAX_UPCOMING_BOOKINGS} bookings")

    await _acquire_booking_day_lock(db, booking_date)

    booked = await _count_active_in_slot(db, service_type, booking_date, booking_time)
    if booked >= config.slot_capacity:
        raise SlotFullError(f"{booking_date} {booking_time} is full")

    booking = Booking(
        user_id=user_id,
        service_type=service_type,
        service_topic=service_topic or None,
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
        stmt = stmt.where(_is_upcoming())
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

REMINDER_CLAIM_TTL_SECONDS = 300
REMINDER_RETRY_DELAY_SECONDS = 60
REMINDER_STAFF_COOLDOWN_SECONDS = 60
LINE_RETRY_KEY_MAX_AGE_SECONDS = 23 * 3600 + 55 * 60

CHANNEL_EMAIL = "email"
CHANNEL_LINE = "line"


@dataclass(frozen=True)
class ChannelSendPlan:
    channel: str
    recipient: str
    payload: dict[str, Any]
    attempt_id: str | None


@dataclass(frozen=True)
class ReminderExecutionResult:
    overall_outcome: DeliveryOutcome
    channel_outcomes: dict[str, DeliveryOutcome]
    channels_attempted: tuple[str, ...]
    booking_id: int
    lost_lease: bool = False
    not_sendable: bool = False
    skipped: bool = False


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _outcome_label(outcome: DeliveryOutcome) -> str:
    if outcome in (DeliveryOutcome.SENT, DeliveryOutcome.CONFIRMED):
        return "SENT"
    if outcome in (DeliveryOutcome.UNKNOWN, DeliveryOutcome.TEMPORARY_FAILURE):
        return "UNKNOWN"
    return "NOT_SENT"


def _label_to_outcome(label: str | None) -> DeliveryOutcome | None:
    if label == "SENT":
        return DeliveryOutcome.SENT
    if label == "UNKNOWN":
        return DeliveryOutcome.UNKNOWN
    if label == "NOT_SENT":
        return DeliveryOutcome.NOT_SENT
    return None


def _encrypt_target(raw: str) -> str:
    from app.services.credential_service import credential_service

    return credential_service.encrypt_line_id(raw)


def _decrypt_target(token: str) -> str:
    from app.services.credential_service import credential_service

    return credential_service.decrypt_line_id(token)


def _lease_is_stale() -> ColumnElement[bool]:
    """The SQL predicate for an absent or expired reminder lease."""
    return or_(
        Booking.reminder_claimed_at.is_(None),
        Booking.reminder_claimed_at
        < func.now()
        - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_CLAIM_TTL_SECONDS),
    )


def _due_eligibility_filter() -> ColumnElement[bool]:
    line_key_expired = exists(
        select(BookingReminderChannel.id).where(
            BookingReminderChannel.booking_id == Booking.id,
            BookingReminderChannel.channel == CHANNEL_LINE,
            BookingReminderChannel.outcome == "UNKNOWN",
            BookingReminderChannel.first_submitted_at.is_not(None),
            BookingReminderChannel.first_submitted_at
            <= func.now()
            - func.make_interval(0, 0, 0, 0, 0, 0, LINE_RETRY_KEY_MAX_AGE_SECONDS),
        )
    )
    return or_(
        Booking.reminder_sent_at.is_(None),
        and_(Booking.reminder_line_outcome == "UNKNOWN", ~line_key_expired),
    )


def reminder_window(config: BookingConfig, now: datetime) -> tuple:
    """Return the (earliest, latest) appointment time due for an advance reminder."""
    return now, now + config.reminder_lead


async def get_due_reminders(
    db: AsyncSession, *, window_start: datetime, window_end: datetime, limit: int = 100
) -> list[int]:
    """IDs of confirmed, unclaimed bookings due for first delivery or retry."""
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)

    result = await db.execute(
        select(Booking.id)
        .where(
            Booking.status == BookingStatus.CONFIRMED,
            _due_eligibility_filter(),
            or_(
                Booking.reminder_failed_at.is_(None),
                Booking.reminder_failed_at
                < func.now()
                - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_RETRY_DELAY_SECONDS),
            ),
            _lease_is_stale(),
            Booking.booking_date >= window_start.date(),
            Booking.booking_date <= window_end.date(),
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
    """Re-read one booking with its user and channel states eagerly loaded."""
    stmt = (
        select(Booking)
        .options(
            selectinload(Booking.user),
            selectinload(Booking.reminder_channels),
        )
        .where(Booking.id == booking_id)
    )
    if token is not None:
        stmt = stmt.where(Booking.reminder_claimed_at == token)
    result = await db.execute(stmt.execution_options(populate_existing=True))
    return result.scalar_one_or_none()


async def claim_reminder_for_staff(
    db: AsyncSession, booking_id: int
) -> Optional[datetime]:
    """Take the active-attempt lease for staff resend, enforcing SENT/UNKNOWN cooldown."""
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    cooldown_cutoff = func.now() - func.make_interval(
        0, 0, 0, 0, 0, 0, REMINDER_STAFF_COOLDOWN_SECONDS
    )
    cooldown_ok = or_(
        Booking.reminder_latest_outcome == "NOT_SENT",
        (Booking.reminder_latest_outcome.is_(None) & Booking.reminder_sent_at.is_(None)),
        func.coalesce(Booking.reminder_latest_at, Booking.reminder_sent_at) < cooldown_cutoff,
    )
    result = await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.status == BookingStatus.CONFIRMED,
            _lease_is_stale(),
            appointment_at > local_now(),
            cooldown_ok,
        )
        .values(
            reminder_claimed_at=func.now(),
            reminder_failed_at=None,
        )
        .returning(Booking.reminder_claimed_at)
        # The ORM sync strategy can add primary-key columns to RETURNING; no
        # session object needs syncing here, so keep the result to one column.
        .execution_options(synchronize_session=False)
    )
    token = result.scalar_one_or_none()
    if isawaitable(token):
        token = await token
    if token is not None and not isinstance(token, datetime):
        logger.error(
            "Reminder claim returned %s instead of a datetime (value=%r)",
            type(token).__name__,
            token,
        )
        raise ReminderClaimTokenError(
            f"reminder claim returned {type(token).__name__}, expected datetime"
        )
    return token


async def claim_reminder(db: AsyncSession, booking_id: int) -> Optional[datetime]:
    """Take a short-lived reminder lease; return its token for the winning worker."""
    appointment_at = type_coerce(Booking.booking_date + Booking.booking_time, DateTime)
    result = await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.status == BookingStatus.CONFIRMED,
            _due_eligibility_filter(),
            or_(
                Booking.reminder_failed_at.is_(None),
                Booking.reminder_failed_at
                < func.now()
                - func.make_interval(0, 0, 0, 0, 0, 0, REMINDER_RETRY_DELAY_SECONDS),
            ),
            _lease_is_stale(),
            appointment_at > local_now(),
        )
        .values(reminder_claimed_at=func.now())
        .returning(Booking.reminder_claimed_at)
        # Keep RETURNING to one column; no session object needs syncing here.
        .execution_options(synchronize_session=False)
    )
    token = result.scalar_one_or_none()
    if isawaitable(token):
        token = await token
    return token


async def clear_reminder_claim(
    db: AsyncSession, booking_id: int, token: datetime
) -> None:
    """Release an active claim lease when the booking is no longer due."""
    await db.execute(
        update(Booking)
        .where(
            Booking.id == booking_id,
            Booking.reminder_claimed_at == token,
        )
        .values(reminder_claimed_at=None)
    )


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


async def _prepare_claimed_channels(
    db: AsyncSession,
    *,
    booking_id: int,
    token: datetime,
    config: BookingConfig,
    initiated_by_staff: bool,
    confirm_uncertain: bool,
) -> tuple[
    Optional[Booking],
    list[ChannelSendPlan],
    dict[str, tuple[DeliveryOutcome, str | None]],
    dict[str, datetime | None],
]:
    """Verify claim/eligibility in one query, freeze snapshots, and prepare outbound plans."""
    from app.services.booking_email import build_reminder_email
    from app.services.booking_notifications import (
        build_line_reminder_snapshot,
        resolve_line_push_target,
    )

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
    booking = (await db.execute(stmt)).scalar_one_or_none()
    if booking is None:
        await clear_reminder_claim(db, booking_id, token)
        return None, [], {}, {}

    now = _utc_now()
    existing_by_channel = {ch.channel: ch for ch in (booking.reminder_channels or [])}
    plans: list[ChannelSendPlan] = []
    pending_upserts: list[dict[str, Any]] = []
    pre_resolved: dict[str, tuple[DeliveryOutcome, str | None]] = {}
    channel_sent_at: dict[str, datetime | None] = {}

    if getattr(config, "email_enabled", False):
        existing_email = existing_by_channel.get(CHANNEL_EMAIL)
        if existing_email is not None and existing_email.outcome == "SENT":
            pre_resolved[CHANNEL_EMAIL] = (DeliveryOutcome.SENT, None)
            channel_sent_at[CHANNEL_EMAIL] = existing_email.delivered_at
        elif existing_email is not None and existing_email.outcome == "UNKNOWN":
            if not initiated_by_staff:
                pre_resolved[CHANNEL_EMAIL] = (
                    DeliveryOutcome.UNKNOWN,
                    "email_outcome_unknown",
                )
            elif not confirm_uncertain:
                await clear_reminder_claim(db, booking_id, token)
                raise UncertainReminderRetryExpiredError(
                    f"Prior email reminder outcome for booking {booking_id} is uncertain"
                )
            else:
                target_email = booking.email or (
                    _decrypt_target(existing_email.recipient_encrypted)
                    if existing_email.recipient_encrypted
                    else None
                )
                if not target_email:
                    pre_resolved[CHANNEL_EMAIL] = (
                        DeliveryOutcome.UNKNOWN,
                        "email_outcome_unknown",
                    )
                else:
                    subject, body = build_reminder_email(booking)
                    payload = {"subject": subject, "body": body}
                    enc_email = _encrypt_target(target_email)
                    pending_upserts.append(
                        dict(
                            booking_id=booking_id,
                            channel=CHANNEL_EMAIL,
                            outcome="UNKNOWN",
                            attempt_id=None,
                            first_submitted_at=now,
                            recipient_encrypted=enc_email,
                            payload_snapshot=payload,
                            last_attempted_at=now,
                            update_snapshot_fields=True,
                        )
                    )
                    plans.append(
                        ChannelSendPlan(
                            channel=CHANNEL_EMAIL,
                            recipient=target_email,
                            payload=payload,
                            attempt_id=None,
                        )
                    )
        elif booking.email:
            subject, body = build_reminder_email(booking)
            payload = {"subject": subject, "body": body}
            enc_email = _encrypt_target(booking.email)
            pending_upserts.append(
                dict(
                    booking_id=booking_id,
                    channel=CHANNEL_EMAIL,
                    outcome="UNKNOWN",
                    attempt_id=None,
                    first_submitted_at=now,
                    recipient_encrypted=enc_email,
                    payload_snapshot=payload,
                    last_attempted_at=now,
                    update_snapshot_fields=True,
                )
            )
            plans.append(
                ChannelSendPlan(
                    channel=CHANNEL_EMAIL,
                    recipient=booking.email,
                    payload=payload,
                    attempt_id=None,
                )
            )

    if getattr(config, "line_enabled", False):
        existing_line = existing_by_channel.get(CHANNEL_LINE)
        if existing_line is not None and existing_line.outcome == "SENT":
            pre_resolved[CHANNEL_LINE] = (DeliveryOutcome.SENT, None)
            channel_sent_at[CHANNEL_LINE] = existing_line.delivered_at
        elif (
            existing_line is not None
            and existing_line.outcome == "UNKNOWN"
            and existing_line.attempt_id
        ):
            submitted_at = existing_line.first_submitted_at
            expired = (
                submitted_at is not None
                and (now - submitted_at).total_seconds() >= LINE_RETRY_KEY_MAX_AGE_SECONDS
            )
            if expired and not confirm_uncertain:
                await clear_reminder_claim(db, booking_id, token)
                raise UncertainReminderRetryExpiredError(
                    f"LINE retry key for booking {booking_id} expired after 23h55m"
                )
            if expired:
                raw_line_id = await resolve_line_push_target(db, booking.user)
                if not raw_line_id and existing_line.recipient_encrypted:
                    raw_line_id = _decrypt_target(existing_line.recipient_encrypted)
                if not raw_line_id:
                    pending_upserts.append(
                        dict(
                            booking_id=booking_id,
                            channel=CHANNEL_LINE,
                            outcome="NOT_SENT",
                            last_attempted_at=now,
                            last_error="no_line_identity",
                            update_snapshot_fields=True,
                        )
                    )
                    pre_resolved[CHANNEL_LINE] = (DeliveryOutcome.NOT_SENT, "no_line_identity")
                else:
                    new_attempt = str(uuid4())
                    payload = build_line_reminder_snapshot(booking)
                    enc_line = _encrypt_target(raw_line_id)
                    pending_upserts.append(
                        dict(
                            booking_id=booking_id,
                            channel=CHANNEL_LINE,
                            outcome="UNKNOWN",
                            attempt_id=new_attempt,
                            first_submitted_at=now,
                            recipient_encrypted=enc_line,
                            payload_snapshot=payload,
                            last_attempted_at=now,
                            update_snapshot_fields=True,
                        )
                    )
                    plans.append(
                        ChannelSendPlan(
                            channel=CHANNEL_LINE,
                            recipient=raw_line_id,
                            payload=payload,
                            attempt_id=new_attempt,
                        )
                    )
            else:
                frozen_line = (
                    _decrypt_target(existing_line.recipient_encrypted)
                    if existing_line.recipient_encrypted
                    else await resolve_line_push_target(db, booking.user)
                )
                frozen_payload = (
                    dict(existing_line.payload_snapshot)
                    if isinstance(existing_line.payload_snapshot, dict)
                    else build_line_reminder_snapshot(booking)
                )
                if not frozen_line:
                    pending_upserts.append(
                        dict(
                            booking_id=booking_id,
                            channel=CHANNEL_LINE,
                            outcome="NOT_SENT",
                            last_attempted_at=now,
                            last_error="no_line_identity",
                            update_snapshot_fields=True,
                        )
                    )
                    pre_resolved[CHANNEL_LINE] = (DeliveryOutcome.NOT_SENT, "no_line_identity")
                else:
                    pending_upserts.append(
                        dict(
                            booking_id=booking_id,
                            channel=CHANNEL_LINE,
                            outcome="UNKNOWN",
                            last_attempted_at=now,
                            update_snapshot_fields=False,
                        )
                    )
                    plans.append(
                        ChannelSendPlan(
                            channel=CHANNEL_LINE,
                            recipient=frozen_line,
                            payload=frozen_payload,
                            attempt_id=existing_line.attempt_id,
                        )
                    )
        else:
            raw_line_id = await resolve_line_push_target(db, booking.user)
            if not raw_line_id:
                pending_upserts.append(
                    dict(
                        booking_id=booking_id,
                        channel=CHANNEL_LINE,
                        outcome="NOT_SENT",
                        last_attempted_at=now,
                        last_error="no_line_identity",
                        update_snapshot_fields=True,
                    )
                )
                pre_resolved[CHANNEL_LINE] = (DeliveryOutcome.NOT_SENT, "no_line_identity")
            else:
                new_attempt = str(uuid4())
                payload = build_line_reminder_snapshot(booking)
                enc_line = _encrypt_target(raw_line_id)
                pending_upserts.append(
                    dict(
                        booking_id=booking_id,
                        channel=CHANNEL_LINE,
                        outcome="UNKNOWN",
                        attempt_id=new_attempt,
                        first_submitted_at=now,
                        recipient_encrypted=enc_line,
                        payload_snapshot=payload,
                        last_attempted_at=now,
                        update_snapshot_fields=True,
                    )
                )
                plans.append(
                    ChannelSendPlan(
                        channel=CHANNEL_LINE,
                        recipient=raw_line_id,
                        payload=payload,
                        attempt_id=new_attempt,
                    )
                )

    if pending_upserts:
        await _flush_channel_upserts(db, pending_upserts)

    return booking, plans, pre_resolved, channel_sent_at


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

    plan_by_ch = {plan.channel: plan for plan in plans}
    pending_upserts: list[dict[str, Any]] = []
    for ch, (outcome, err) in fresh_results.items():
        plan = plan_by_ch[ch]
        label = _outcome_label(outcome)
        if outcome is DeliveryOutcome.SENT:
            pending_upserts.append(
                dict(
                    booking_id=booking_id,
                    channel=ch,
                    outcome="SENT",
                    attempt_id=None,
                    first_submitted_at=plan_by_ch[ch].attempt_id and now or None,
                    recipient_encrypted=_encrypt_target(plan.recipient),
                    payload_snapshot=plan.payload,
                    delivered_at=now,
                    last_attempted_at=now,
                    last_error=None,
                    update_delivered_at=True,
                    update_snapshot_fields=True,
                )
            )
            prior_sent_at[ch] = now
        elif outcome is DeliveryOutcome.UNKNOWN:
            pending_upserts.append(
                dict(
                    booking_id=booking_id,
                    channel=ch,
                    outcome="UNKNOWN",
                    last_attempted_at=now,
                    last_error=err,
                    update_snapshot_fields=False,
                )
            )
        else:
            pending_upserts.append(
                dict(
                    booking_id=booking_id,
                    channel=ch,
                    outcome=label,
                    attempt_id=None,
                    first_submitted_at=None,
                    recipient_encrypted=None,
                    payload_snapshot=None,
                    last_attempted_at=now,
                    last_error=err,
                    update_snapshot_fields=True,
                )
            )
    if pending_upserts:
        await _flush_channel_upserts(db, pending_upserts)

    combined_raw: dict[str, tuple[DeliveryOutcome, str | None]] = {}
    for ch, val in pre_resolved.items():
        combined_raw[ch] = val
    for ch, val in fresh_results.items():
        combined_raw[ch] = val

    channel_outcomes = {ch: val[0] for ch, val in combined_raw.items()}

    # Compute overall health across configured reachable targets while keeping
    # walk-in "no_line_identity" from downgrading a confirmed email reminder.
    reachable_outcomes = [
        val[0]
        for val in combined_raw.values()
        if val[1] != "no_line_identity"
    ]
    if not reachable_outcomes:
        reachable_outcomes = list(channel_outcomes.values())

    if fresh_results:
        fresh_list = [val[0] for val in fresh_results.values()]
        if all(o is DeliveryOutcome.SENT for o in fresh_list) and all(
            o is DeliveryOutcome.SENT for o in reachable_outcomes
        ):
            latest_overall = DeliveryOutcome.SENT
        elif any(o is DeliveryOutcome.UNKNOWN for o in reachable_outcomes):
            latest_overall = DeliveryOutcome.UNKNOWN
        elif any(o is DeliveryOutcome.SENT for o in fresh_list) and not any(
            o in (DeliveryOutcome.NOT_SENT, DeliveryOutcome.UNKNOWN)
            for o in reachable_outcomes
        ):
            latest_overall = DeliveryOutcome.SENT
        elif any(o is DeliveryOutcome.NOT_SENT for o in fresh_list):
            latest_overall = DeliveryOutcome.NOT_SENT
        else:
            latest_overall = aggregate_outcomes(reachable_outcomes)
    elif reachable_outcomes:
        latest_overall = aggregate_outcomes(reachable_outcomes)
    else:
        latest_overall = DeliveryOutcome.NOT_SENT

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

    fresh_outcomes = [val[0] for val in fresh_results.values()]
    any_confirmed_now = any(o is DeliveryOutcome.SENT for o in fresh_outcomes)
    any_unknown_now = any(o is DeliveryOutcome.UNKNOWN for o in fresh_outcomes)
    latest_label = _outcome_label(latest_overall)

    update_values: dict[str, Any] = {
        "reminder_claimed_at": None,
        "reminder_latest_outcome": latest_label,
        "reminder_latest_at": now,
        "reminder_email_outcome": email_outcome_str,
        "reminder_email_sent_at": email_sent_at,
        "reminder_line_outcome": line_outcome_str,
        "reminder_line_sent_at": line_sent_at,
    }
    if any_confirmed_now:
        update_values["reminder_sent_at"] = now
        if latest_overall is DeliveryOutcome.SENT:
            update_values["reminder_failed_at"] = None
        else:
            update_values["reminder_failed_at"] = now
    elif latest_overall is DeliveryOutcome.SENT and prior_booking_sent_at is not None:
        update_values["reminder_failed_at"] = None
    elif any_unknown_now:
        if prior_booking_sent_at is None:
            update_values["reminder_sent_at"] = now
        update_values["reminder_failed_at"] = now
    else:
        # Definite failure preserves any earlier confirmed reminder_sent_at cleanly (#11).
        update_values["reminder_failed_at"] = now

    await db.execute(
        update(Booking)
        .where(Booking.id == booking_id, Booking.reminder_claimed_at == token)
        .values(**update_values)
    )
    return True, latest_overall, channel_outcomes


async def _run_claimed_channels(
    db: AsyncSession,
    *,
    booking_id: int,
    token: datetime,
    config: BookingConfig,
    initiated_by_staff: bool,
    confirm_uncertain: bool = False,
) -> ReminderExecutionResult:
    """Shared DB-free execution pipeline for scheduled and staff-triggered reminders."""
    from app.services.booking_notifications import send_email_channel, send_line_channel

    try:
        booking, plans, pre_resolved, prior_sent_at = await _prepare_claimed_channels(
            db,
            booking_id=booking_id,
            token=token,
            config=config,
            initiated_by_staff=initiated_by_staff,
            confirm_uncertain=confirm_uncertain,
        )
    except UncertainReminderRetryExpiredError:
        if not initiated_by_staff:
            await db.execute(
                update(Booking)
                .where(Booking.id == booking_id)
                .values(reminder_failed_at=_utc_now(), reminder_claimed_at=None)
            )
            await db.commit()
            return ReminderExecutionResult(
                overall_outcome=DeliveryOutcome.UNKNOWN,
                channel_outcomes={CHANNEL_LINE: DeliveryOutcome.UNKNOWN},
                channels_attempted=(),
                booking_id=booking_id,
                skipped=True,
            )
        await db.commit()
        raise

    if booking is None:
        await db.commit()
        return ReminderExecutionResult(
            overall_outcome=DeliveryOutcome.NOT_SENT,
            channel_outcomes={},
            channels_attempted=(),
            booking_id=booking_id,
            not_sendable=True,
        )

    prior_booking_sent_at = booking.reminder_sent_at
    prior_channel_summaries = {
        ch.channel: (ch.outcome, ch.delivered_at)
        for ch in (booking.reminder_channels or [])
    }
    # Commit snapshot & claim lease cleanly before network calls so zero DB TX stays open.
    await db.commit()

    fresh_results: dict[str, tuple[DeliveryOutcome, str | None]] = {}
    for plan in plans:
        if plan.channel == CHANNEL_EMAIL:
            fresh_results[CHANNEL_EMAIL] = await send_email_channel(
                plan.recipient,
                subject=plan.payload["subject"],
                body=plan.payload["body"],
            )
        elif plan.channel == CHANNEL_LINE:
            fresh_results[CHANNEL_LINE] = await send_line_channel(
                plan.recipient,
                alt_text=plan.payload["alt_text"],
                contents=plan.payload["contents"],
                retry_key=plan.attempt_id,
            )
    for channel, (outcome, reason) in fresh_results.items():
        if outcome is not DeliveryOutcome.SENT:
            logger.warning(
                "booking.reminder.channel_failed booking=%s channel=%s outcome=%s err=%s",
                booking_id,
                channel,
                _outcome_label(outcome),
                reason,
            )

    won, latest_overall, channel_outcomes = await _finalize_claimed_channels(
        db,
        booking_id=booking_id,
        token=token,
        plans=plans,
        fresh_results=fresh_results,
        pre_resolved=pre_resolved,
        prior_sent_at=prior_sent_at,
        prior_booking_sent_at=prior_booking_sent_at,
        prior_channel_summaries=prior_channel_summaries,
    )
    if not won:
        await db.rollback()
        return ReminderExecutionResult(
            overall_outcome=DeliveryOutcome.NOT_SENT,
            channel_outcomes=channel_outcomes,
            channels_attempted=tuple(p.channel for p in plans),
            booking_id=booking_id,
            lost_lease=True,
        )

    await db.commit()
    return ReminderExecutionResult(
        overall_outcome=latest_overall,
        channel_outcomes=channel_outcomes,
        channels_attempted=tuple(channel_outcomes.keys()),
        booking_id=booking_id,
    )


async def execute_scheduled_reminder(
    db: AsyncSession,
    *,
    booking_id: int,
    token: datetime,
    config: BookingConfig,
) -> ReminderExecutionResult:
    """Run one scheduled reminder claim through the shared per-channel pipeline."""
    return await _run_claimed_channels(
        db,
        booking_id=booking_id,
        token=token,
        config=config,
        initiated_by_staff=False,
        confirm_uncertain=False,
    )


async def execute_staff_reminder_resend(
    db: AsyncSession,
    *,
    booking_id: int,
    token: datetime,
    config: BookingConfig,
    confirm_uncertain: bool = False,
) -> ReminderExecutionResult:
    """Run one staff resend claim through the shared per-channel pipeline."""
    result = await _run_claimed_channels(
        db,
        booking_id=booking_id,
        token=token,
        config=config,
        initiated_by_staff=True,
        confirm_uncertain=confirm_uncertain,
    )
    if result.not_sendable:
        raise ReminderUnavailableError("Booking is no longer sendable")
    if result.lost_lease:
        raise ReminderLeaseLostError("Reminder claim lease lost during delivery")
    return result
