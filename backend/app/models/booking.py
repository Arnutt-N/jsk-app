import enum

from sqlalchemy import (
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

    service_type = Column(String, nullable=False)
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

    # Stable id for one reminder attempt, reused as the LINE retry key while the
    # attempt is pending. A crash after the provider accepted the push therefore
    # retries under the same key (no duplicate) until the outcome is recorded;
    # finalize/fail/clear release it so the next attempt gets a new id (F10).
    reminder_attempt_id = Column(String(64), nullable=True)

    cancelled_at = Column(DateTime(timezone=True), nullable=True)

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
    )
