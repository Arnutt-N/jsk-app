import enum

from sqlalchemy import (
    JSON,
    Column,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.db.base import Base


class BookingStatus(str, enum.Enum):
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    NOSHOW = "NOSHOW"

class Booking(Base):
    __tablename__ = "bookings"

    id = Column(Integer, primary_key=True, index=True)

    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    user = relationship("User", back_populates="bookings", foreign_keys=[user_id])

    # The shared topic type and the detail under it, as named when booked.
    # Seats are counted per service_type; the detail is for the staff to read.
    service_type = Column(String, nullable=False)
    service_topic = Column(String(200), nullable=True)
    booking_date = Column(Date, nullable=False)
    booking_time = Column(Time, nullable=False)

    queue_number = Column(String, index=True) # A001

    status = Column(Enum(BookingStatus), default=BookingStatus.CONFIRMED)

    # Contact details captured at booking time. Kept on the booking itself rather
    # than read off the user record so staff still have a number to call if the
    # citizen later edits their profile.
    contact_name = Column(String(120), nullable=True)
    phone_number = Column(String(20), nullable=True)
    note = Column(Text, nullable=True)
    email = Column(String(254), nullable=True)

    # Confirmed delivery marker for the advance-reminder scheduler. Must stay
    # NULL on insert: a default would make every new booking look already-reminded.
    reminder_sent_at = Column(DateTime(timezone=True), nullable=True)

    # Short-lived lease taken just before a reminder push and released when the
    # outcome is known.
    reminder_claimed_at = Column(DateTime(timezone=True), nullable=True)

    # Definite provider refusal. The scheduler must not retry these every pass;
    # staff resend clears the marker to request a fresh attempt.
    reminder_failed_at = Column(DateTime(timezone=True), nullable=True)

    # Scalar per-channel & latest summary columns projected from booking_reminder_channels.
    reminder_latest_outcome = Column(String(16), nullable=True)
    reminder_latest_at = Column(DateTime(timezone=True), nullable=True)
    reminder_email_outcome = Column(String(16), nullable=True)
    reminder_email_sent_at = Column(DateTime(timezone=True), nullable=True)
    reminder_line_outcome = Column(String(16), nullable=True)
    reminder_line_sent_at = Column(DateTime(timezone=True), nullable=True)

    cancelled_at = Column(DateTime(timezone=True), nullable=True)

    reminder_channels = relationship(
        "BookingReminderChannel",
        back_populates="booking",
        cascade="all, delete-orphan",
    )

    assigned_staff_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    idempotency_key = Column(String(36), unique=True, index=True, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Declared here under explicit names rather than via `index=True`: Alembic
    # compares indexes by name, so a name that drifts from the one the migration
    # created makes autogenerate propose dropping the production index (PR #183).
    # `ix_bookings_id` and `ix_bookings_queue_number` above keep their
    # `index=True` form because that already matches the names the initial
    # migration created via op.f().
    __table_args__ = (
        # Availability lookups filter a slot by service + date + time.
        Index("ix_bookings_slot", "service_type", "booking_date", "booking_time"),
        # The reminder loop polls for CONFIRMED, not-yet-reminded, upcoming rows.
        Index(
            "ix_bookings_reminder_due",
            "status",
            "reminder_sent_at",
            "booking_date",
        ),
        Index(
            "ix_bookings_reminder_due_active",
            "booking_date",
            "booking_time",
            postgresql_where=text(
                "status = 'CONFIRMED' AND (reminder_sent_at IS NULL OR reminder_line_outcome = 'UNKNOWN')"
            ),
        ),
    )


# Said by LINE and email alike.
ARRIVE_EARLY_TEXT = "กรุณามาก่อนเวลานัด 15 นาที"


def service_label(booking: Booking) -> str:
    """The booked topic type with its detail, the way people read it."""
    return " · ".join(part for part in (booking.service_type, booking.service_topic) if part) or "-"


class BookingReminderChannel(Base):
    __tablename__ = "booking_reminder_channels"

    id = Column(Integer, primary_key=True, autoincrement=True)
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False
    )
    channel = Column(String(16), nullable=False)
    outcome = Column(String(16), nullable=False, server_default="NOT_SENT")
    attempt_id = Column(String(64), nullable=True)
    first_submitted_at = Column(DateTime(timezone=True), nullable=True)
    recipient_encrypted = Column(Text, nullable=True)
    payload_snapshot = Column(JSON, nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    last_attempted_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    booking = relationship("Booking", back_populates="reminder_channels")

    __table_args__ = (
        UniqueConstraint(
            "booking_id",
            "channel",
            name="uq_booking_reminder_channels_booking_channel",
        ),
        Index("ix_booking_reminder_channels_booking_id", "booking_id"),
        Index("ix_booking_reminder_channels_outcome", "outcome"),
    )
