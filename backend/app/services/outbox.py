"""Post-commit outbox for external notifications (R3-M3, F15)."""
from __future__ import annotations

import logging
from collections.abc import Iterable
from enum import Enum
from typing import Awaitable, Callable, NamedTuple

from app.services.delivery_outcome import DeliveryOutcome
from app.services.line_reply_classifier import (
    classify_line_reply_error,
    reply_error_to_delivery_outcome,
)

logger = logging.getLogger(__name__)


class OutboxKind(str, Enum):
    REPLY = "reply"
    EFFECT_ROOM = "effect_room"
    EFFECT_SIDEBAR = "effect_sidebar"
    EPHEMERAL = "ephemeral"


class OutboxItem(NamedTuple):
    kind: OutboxKind
    send: Callable[[], Awaitable[None]]
    effect_dedupe_key: str | None = None
    attempt: int = 1

    async def __call__(self) -> None:
        await self.send()


def reply(send: Callable[[], Awaitable[None]], *, attempt: int = 1) -> OutboxItem:
    return OutboxItem(OutboxKind.REPLY, send, attempt=attempt)


def effect_room(
    send: Callable[[], Awaitable[None]],
    *,
    dedupe_key: str | None = None,
) -> OutboxItem:
    return OutboxItem(OutboxKind.EFFECT_ROOM, send, dedupe_key)


def effect_sidebar(
    send: Callable[[], Awaitable[None]],
    *,
    dedupe_key: str | None = None,
) -> OutboxItem:
    return OutboxItem(OutboxKind.EFFECT_SIDEBAR, send, dedupe_key)


def ephemeral(send: Callable[[], Awaitable[None]]) -> OutboxItem:
    return OutboxItem(OutboxKind.EPHEMERAL, send)


def _require_outbox_item(item: object) -> OutboxItem:
    if not isinstance(item, OutboxItem):
        raise TypeError(
            "Outbox items must be tagged via reply(), effect_room(), "
            f"effect_sidebar(), or ephemeral() (got {type(item).__name__})"
        )
    return item


class Outbox(list[OutboxItem]):
    """Strict list of tagged OutboxItem entries with recorded per-effect outcomes."""

    def __init__(self, items: Iterable[OutboxItem] = ()) -> None:
        validated = [_require_outbox_item(item) for item in items]
        super().__init__(validated)
        self.effect_outcomes: dict[
            tuple[str, OutboxKind], tuple[DeliveryOutcome, str | None]
        ] = {}
        self.effect_claim_tokens: dict[str, object] = {}

    def append(self, item: OutboxItem) -> None:
        super().append(_require_outbox_item(item))

    def extend(self, items: Iterable[OutboxItem]) -> None:
        super().extend([_require_outbox_item(item) for item in items])


def new_outbox() -> Outbox:
    return Outbox()


def _classify(
    exc: Exception,
    *,
    kind: OutboxKind | None = None,
    attempt: int = 1,
) -> DeliveryOutcome:
    if "circuit is open" in str(exc).lower():
        return DeliveryOutcome.NOT_SENT
    if getattr(exc, "status", None) == 409:
        headers = getattr(exc, "headers", None) or {}
        if any(
            str(k).lower() == "x-line-accepted-request-id" and bool(v)
            for k, v in dict(headers).items()
        ):
            return DeliveryOutcome.SENT
    if kind is OutboxKind.REPLY:
        err_class = classify_line_reply_error(exc, attempt=attempt)
        return reply_error_to_delivery_outcome(err_class)
    status = getattr(exc, "status", None)
    if isinstance(status, int) and 400 <= status < 500:
        return DeliveryOutcome.NOT_SENT
    return DeliveryOutcome.UNKNOWN


async def drain_outbox_outcomes(box: Iterable[OutboxItem]) -> dict[OutboxKind, DeliveryOutcome]:
    """Send every deferred announcement and fold results per kind.

    Also records per-target outcomes for any item carrying ``effect_dedupe_key``
    on ``box.effect_outcomes`` when ``box`` is an ``Outbox``.
    """
    outcomes: dict[OutboxKind, list[DeliveryOutcome]] = {}
    if isinstance(box, Outbox):
        box.effect_outcomes.clear()

    for raw_item in box:
        item = _require_outbox_item(raw_item)
        kind = item.kind
        try:
            await item.send()
            outcome = DeliveryOutcome.SENT
            error_msg: str | None = None
        except Exception as exc:
            if kind is OutboxKind.REPLY:
                err_class = classify_line_reply_error(exc, attempt=item.attempt)
                logger.error(
                    "Outbox announce failed (%s, error_class=%s, attempt=%s): %s",
                    kind.value,
                    err_class.value,
                    item.attempt,
                    exc,
                )
            else:
                logger.error("Outbox announce failed (%s): %s", kind.value, exc)
            outcome = _classify(exc, kind=kind, attempt=item.attempt)
            error_msg = str(exc)

        outcomes.setdefault(kind, []).append(outcome)
        if isinstance(box, Outbox) and item.effect_dedupe_key:
            box.effect_outcomes[(item.effect_dedupe_key, kind)] = (outcome, error_msg)

    return {kind: _fold(results) for kind, results in outcomes.items()}


def _fold(results: list[DeliveryOutcome]) -> DeliveryOutcome:
    values = set(results)
    if DeliveryOutcome.SENT in values:
        return DeliveryOutcome.SENT
    if DeliveryOutcome.UNKNOWN in values:
        return DeliveryOutcome.UNKNOWN
    return DeliveryOutcome.NOT_SENT


async def drain_outbox(box: Iterable[OutboxItem]) -> int:
    """Backward-compatible failure count for non-webhook callers."""
    failures = 0
    for raw_item in box:
        item = _require_outbox_item(raw_item)
        try:
            await item.send()
        except Exception as exc:
            failures += 1
            logger.error("Outbox announce failed (%s): %s", item.kind.value, exc)
    return failures
