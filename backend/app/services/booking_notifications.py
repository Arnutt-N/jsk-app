"""Outbound notifications for bookings: LINE to the citizen, Telegram to staff.

Every function here is best-effort and returns a bool rather than raising. A
booking that is already CONFIRMED in the database must not be rolled back
because LINE happened to be unreachable — but a failure is never swallowed
silently either; it is logged at ERROR so the existing alerting picks it up.
"""
import logging
from typing import Optional

from linebot.v3.messaging import FlexContainer, FlexMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.booking import Booking
from app.services.booking_email import (
    build_confirmation_email,
    build_reminder_email,
    send_booking_email,
)
from app.services.booking_settings import load_booking_config
from app.services.delivery_outcome import DeliveryOutcome, aggregate_outcomes, as_outcome
from app.services.flex_messages import build_booking_confirmation
from app.services.line_service import line_service, resolve_raw_for_push
from app.services.telegram_service import telegram_service

logger = logging.getLogger(__name__)


def _describe(booking: Booking) -> str:
    return (
        f"{booking.queue_number or '-'} · {booking.service_type or '-'} · "
        f"{booking.booking_date} {booking.booking_time}"
    )


async def _push_flex(
    db: AsyncSession, user, alt_text: str, contents: dict, retry_key: str | None = None
) -> bool:
    """Resolve the push target from the user record and send one Flex bubble.

    The LINE id is resolved through the user relationship rather than stored on
    the booking, so this keeps working when storage flips to pseudonym mode.
    Pure push: the caller checks the channel toggle first. ``retry_key`` pins a
    reminder attempt so a crash-retry dedupes at the provider (F10).
    """
    raw_line_id = await resolve_raw_for_push(db, user)
    if not raw_line_id:
        logger.warning("No LINE id resolvable for user %s; skipping push", getattr(user, "id", "?"))
        return False

    container = FlexContainer.from_dict(contents)
    await line_service.push_messages(
        raw_line_id,
        [FlexMessage(alt_text=alt_text, contents=container)],
        retry_key=retry_key,
    )
    return True


async def notify_booking_confirmed(db: AsyncSession, booking: Booking, user) -> bool:
    """Never raises."""
    try:
        config = await load_booking_config(db)
        sent = False
        if config.email_enabled and booking.email:
            try:
                subject, body = build_confirmation_email(booking)
                if as_outcome(await send_booking_email(booking.email, subject, body)) is DeliveryOutcome.SENT:
                    sent = True
            except Exception as exc:
                logger.error("Booking confirmation email failed for %s: %s", _describe(booking), exc)
        if config.line_enabled:
            try:
                if await _push_flex(
                    db,
                    user,
                    alt_text=f"จองคิวสำเร็จ {booking.queue_number or ''}".strip(),
                    contents=build_booking_confirmation(booking),
                ):
                    sent = True
            except Exception as exc:
                logger.error("Booking confirmation push failed for %s: %s", _describe(booking), exc)
        return sent
    except Exception as exc:
        logger.error("Booking confirmation failed for %s: %s", _describe(booking), exc)
        return False


ReminderOutcome = DeliveryOutcome


def _is_circuit_open(exc: Exception) -> bool:
    """A locally refused push is definite; every other error is ambiguous."""
    return "circuit is open" in str(exc)


def _is_accepted_retry(exc: Exception) -> bool:
    """LINE can answer 409 with the original acceptance id on a retry."""
    if getattr(exc, "status", None) != 409:
        return False
    headers = getattr(exc, "headers", None) or {}
    return any(
        str(key).lower() == "x-line-accepted-request-id" and bool(value)
        for key, value in dict(headers).items()
    )


def _classify_provider_error(exc: Exception) -> DeliveryOutcome:
    """Classify by structured provider fields, never by digits in text."""
    if _is_circuit_open(exc):
        return DeliveryOutcome.NOT_SENT
    if _is_accepted_retry(exc):
        return DeliveryOutcome.SENT
    status = getattr(exc, "status", None)
    if isinstance(status, int) and 400 <= status < 500:
        return DeliveryOutcome.NOT_SENT
    return DeliveryOutcome.UNKNOWN


async def send_booking_reminder_outcome(
    db: AsyncSession, booking: Booking, user
) -> DeliveryOutcome:
    """Never raises. Collapses all channel results into one delivery outcome."""
    outcomes: list[DeliveryOutcome] = []
    try:
        config = await load_booking_config(db)
        if config.email_enabled and booking.email:
            try:
                subject, body = build_reminder_email(booking)
                outcomes.append(as_outcome(await send_booking_email(booking.email, subject, body)))
            except Exception as exc:
                logger.error("Booking reminder email failed for %s: %s", _describe(booking), exc)
                outcomes.append(_classify_provider_error(exc))
        if config.line_enabled:
            try:
                sent = await _push_flex(
                    db,
                    user,
                    alt_text=f"เตือนนัดหมาย {booking.queue_number or ''}".strip(),
                    contents=build_booking_confirmation(booking, title="🔔 เตือนนัดหมาย"),
                    retry_key=getattr(booking, "reminder_attempt_id", None),
                )
                outcomes.append(as_outcome(sent))
            except Exception as exc:
                logger.error("Booking reminder push failed for %s: %s", _describe(booking), exc)
                outcomes.append(_classify_provider_error(exc))
    except Exception as exc:
        logger.error("Booking reminder failed for %s: %s", _describe(booking), exc)
        outcomes.append(DeliveryOutcome.UNKNOWN)

    return aggregate_outcomes(outcomes)


async def send_booking_reminder(db: AsyncSession, booking: Booking, user) -> bool:
    outcome = await send_booking_reminder_outcome(db, booking, user)
    return outcome is DeliveryOutcome.SENT


async def notify_staff_new_booking(
    db: AsyncSession, booking: Booking, contact_name: Optional[str] = None
) -> bool:
    """Telegram alert so staff see the day filling up. Never raises."""
    try:
        text = (
            "📅 มีการจองคิวใหม่\n"
            f"คิว: {booking.queue_number or '-'}\n"
            f"บริการ: {booking.service_type or '-'}\n"
            f"วันเวลา: {booking.booking_date} {booking.booking_time}\n"
            f"ผู้จอง: {contact_name or booking.contact_name or '-'}\n"
            f"โทร: {booking.phone_number or '-'}"
        )
        return await telegram_service.send_alert_message(text, db)
    except Exception as exc:
        logger.error("Telegram alert failed for booking %s: %s", _describe(booking), exc)
        return False
