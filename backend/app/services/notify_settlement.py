"""Per-channel staff notification settlement and PDPA-safe alert formatting."""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import NamedTuple

from app.services.delivery_outcome import DeliveryOutcome, as_outcome

logger = logging.getLogger(__name__)

_LINE_USER_ID_RE = re.compile(r"\bU[0-9a-fA-F]{32}\b")
_THAI_PHONE_RE = re.compile(r"\b0\d(?:[-\s]?\d){7,9}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class SettlementReport(NamedTuple):
    outcomes: dict[str, DeliveryOutcome]
    overall_outcome: DeliveryOutcome
    overall_sent: bool
    skipped: tuple[str, ...]


def is_overall_sent(outcomes: Mapping[str, DeliveryOutcome]) -> bool:
    """NOTIFY-01: at least one channel must confirm real delivery."""
    return any(outcome is DeliveryOutcome.SENT for outcome in outcomes.values())


def evaluate_settlement(outcomes: Mapping[str, DeliveryOutcome]) -> DeliveryOutcome:
    if not outcomes:
        return DeliveryOutcome.NOT_SENT
    values = set(outcomes.values())
    if DeliveryOutcome.SENT in values:
        return DeliveryOutcome.SENT
    if DeliveryOutcome.UNKNOWN in values:
        return DeliveryOutcome.UNKNOWN
    if DeliveryOutcome.TEMPORARY_FAILURE in values:
        return DeliveryOutcome.TEMPORARY_FAILURE
    return DeliveryOutcome.NOT_SENT


def pending_channels(
    channels: Iterable[str],
    prior_outcomes: Mapping[str, DeliveryOutcome] | None = None,
) -> list[str]:
    if not prior_outcomes:
        return list(channels)
    return [
        channel
        for channel in channels
        if prior_outcomes.get(channel) is not DeliveryOutcome.SENT
    ]


async def dispatch_with_settlement(
    senders: Mapping[str, Callable[[], Awaitable[object]]],
    *,
    prior_outcomes: Mapping[str, DeliveryOutcome] | None = None,
) -> SettlementReport:
    outcomes: dict[str, DeliveryOutcome] = dict(prior_outcomes or {})
    skipped: list[str] = []

    for channel, send in senders.items():
        if outcomes.get(channel) is DeliveryOutcome.SENT:
            skipped.append(channel)
            continue
        try:
            raw_result = await send()
            if raw_result is None:
                outcomes[channel] = DeliveryOutcome.NOT_SENT
                skipped.append(channel)
            else:
                outcomes[channel] = as_outcome(raw_result)
        except Exception as exc:
            logger.error("Staff notification failed channel=%s error=%s", channel, exc)
            outcomes[channel] = DeliveryOutcome.NOT_SENT

    overall_outcome = evaluate_settlement(outcomes)
    return SettlementReport(
        outcomes=outcomes,
        overall_outcome=overall_outcome,
        overall_sent=is_overall_sent(outcomes),
        skipped=tuple(skipped),
    )


def redact_citizen_pii(text: str) -> str:
    redacted = _LINE_USER_ID_RE.sub("[LINE_ID]", text)
    redacted = _EMAIL_RE.sub("[EMAIL]", redacted)
    redacted = _THAI_PHONE_RE.sub("[PHONE]", redacted)
    return redacted


def format_pdpa_safe_alert(
    event_type: str,
    *,
    session_id: int | None = None,
    metric: str | None = None,
    summary: str | None = None,
) -> str:
    parts = [f"[{event_type.upper()}]"]
    if metric:
        parts.append(f"metric={metric}")
    if session_id is not None:
        parts.append(f"session={session_id}")
    if summary:
        parts.append(redact_citizen_pii(summary))
    return " ".join(parts)
