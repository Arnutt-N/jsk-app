"""Request/response schemas for appointment booking.

Validation here is the outer boundary: anything reaching the service layer has
already been shape-checked, so the service can focus on the rules that need a
database (capacity, duplicates) rather than re-checking field types.
"""
import re
from datetime import date, datetime, time
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.person_name import compose_person_name
from app.services.booking_service import ReminderUnit

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class SlotOut(BaseModel):
    """One bookable slot as the LIFF app sees it."""

    time: time
    capacity: int
    booked: int
    remaining: int
    is_full: bool


class BookingOptionsOut(BaseModel):
    """What the LIFF app needs before it can ask about a specific slot.

    Deliberately narrow: capacity and reminder settings are operational detail
    the public app has no use for. `max_range_days` is the one exception —
    the app needs it to shape its range request, and serving it here keeps the
    range cap from being hardcoded on both sides of the wire.
    """

    service_types: List[str]
    # The details to choose from under each of those types.
    service_topics: Dict[str, List[str]]
    advance_days: int
    blackout_dates: List[date]
    max_range_days: int
    # The server keeps enforcing this transactionally; advertising it lets the
    # app show the limit before it starts collecting details.
    max_upcoming_bookings: int
    email_enabled: bool
    line_enabled: bool


class LineQuotaOut(BaseModel):
    """All counts, not percents.

    `quota`/`remaining` are None on an unlimited plan (LINE returns no value).
    """

    quota: int | None
    consumption: int
    remaining: int | None


class AvailabilityOut(BaseModel):
    service_type: str
    date: date
    slots: List[SlotOut]


class DayAvailabilityOut(BaseModel):
    """One day in a range: open at all, and how many seats remain."""

    # Validated straight from the service's DayAvailability dataclass; the
    # field list here is the public contract, so nothing is hand-mapped.
    model_config = ConfigDict(from_attributes=True)

    date: date
    is_open: bool
    remaining: int


class AvailabilityRangeOut(BaseModel):
    service_type: str
    days: List[DayAvailabilityOut]


class ContactFields(BaseModel):
    """Contact details shared by booking create and update.

    The validators are duplicated logic that must stay identical between the
    two schemas, so they live on one base both inherit from.
    """

    # A refused value is personal data, and the error text ends up in logs.
    model_config = ConfigDict(hide_input_in_errors=True)

    contact_name: Optional[str] = Field(default=None, max_length=120)
    phone_number: Optional[str] = Field(default=None, max_length=20)
    note: Optional[str] = Field(default=None, max_length=1000)
    email: Optional[str] = Field(default=None, max_length=254)
    # No new columns: the trio composes into contact_name.

    prefix: Optional[str] = Field(default=None, max_length=20)
    firstname: Optional[str] = Field(default=None, max_length=100)
    lastname: Optional[str] = Field(default=None, max_length=100)

    @field_validator("phone_number")
    @classmethod
    def _digits_only(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip().replace("-", "").replace(" ", "")
        if not cleaned:
            return None
        if not cleaned.isdigit():
            raise ValueError("phone_number must contain digits only")
        return cleaned

    @field_validator("email")
    @classmethod
    def _valid_email(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return ""
        if len(cleaned) > 254 or not _EMAIL_RE.fullmatch(cleaned):
            raise ValueError("email must be a valid address")
        return cleaned

    @field_validator("contact_name", "note")
    @classmethod
    def _strip_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None

    @model_validator(mode="after")
    def _compose_contact_name(self) -> "ContactFields":
        """Trio wins over legacy; oversize rejected, not truncated."""
        composed = compose_person_name(self.prefix, self.firstname, self.lastname, max_length=120)
        if composed is not None:
            self.contact_name = composed
        return self


class BookingCreate(ContactFields):
    service_type: str = Field(min_length=1, max_length=200)
    service_topic: Optional[str] = Field(default=None, max_length=200)
    booking_date: date
    booking_time: time
    idempotency_key: Optional[str] = Field(default=None, max_length=36)

    @field_validator("service_topic", "idempotency_key")
    @classmethod
    def _strip_optional(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return value.strip() or None


class BookingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    service_type: str
    service_topic: Optional[str] = None
    booking_date: date
    booking_time: time
    queue_number: Optional[str]
    status: str
    contact_name: Optional[str]
    phone_number: Optional[str]
    note: Optional[str]
    reminder_sent_at: Optional[datetime] = None
    reminder_failed_at: Optional[datetime] = None
    reminder_latest_outcome: Optional[str] = None
    reminder_latest_at: Optional[datetime] = None
    reminder_email_outcome: Optional[str] = None
    reminder_email_sent_at: Optional[datetime] = None
    reminder_line_outcome: Optional[str] = None
    reminder_line_sent_at: Optional[datetime] = None
    assigned_staff_id: Optional[int] = None
    email: Optional[str] = None

    @field_validator("status", mode="before")
    @classmethod
    def _enum_to_value(cls, value):
        return getattr(value, "value", value)


class BookingUpdateIn(ContactFields):
    """Citizen-editable contact fields. All optional — send only what changed.

    Deliberately excludes service/date/time: changing those means cancelling
    and re-booking, so the seat accounting stays sound. Unknown fields are
    rejected rather than silently ignored.
    """

    model_config = ConfigDict(extra="forbid")


class BookingAssignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assigned_staff_id: Optional[int] = None


class BookingSettingsIn(BaseModel):
    """Admin-editable configuration. Rejects values that would break the engine."""

    enabled: bool
    service_types: List[str] = Field(default_factory=list)
    slot_minutes: int = Field(ge=5, le=480)
    slot_capacity: int = Field(ge=0, le=1000)
    advance_days: int = Field(ge=0, le=365)
    blackout_dates: List[date] = Field(default_factory=list)
    reminder_enabled: bool
    reminder_lead_value: int = Field(ge=1, le=90)
    reminder_lead_unit: ReminderUnit
    # Defaulted so older payloads (and the counter UI before its update)
    # keep validating; the settings page always sends the stored value.
    walkin_enabled: bool = True
    calendar_enabled: bool = True
    resend_enabled: bool = True
    assign_enabled: bool = False
    # None means "not sent": the settings endpoint keeps the stored value,
    # so a stale client that omits the field can never flip the channel.
    email_enabled: Optional[bool] = None
    line_enabled: bool | None = None

    @field_validator("service_types")
    @classmethod
    def _clean_service_types(cls, values: List[str]) -> List[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("service_types must not contain duplicates")
        return cleaned


class BookingSettingsOut(BookingSettingsIn):
    pass


class BookingViewerSettingsOut(BaseModel):
    service_types: List[str]
    calendar_enabled: bool
    email_enabled: bool
