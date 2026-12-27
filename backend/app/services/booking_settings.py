"""Read and write the admin-editable booking configuration.

Values live in `system_settings` as free text, so every read has to survive an
admin typo. The reminder scheduler reloads this on every pass — a parse error
that raised would take the background loop down with it — so a bad value falls
back to its default and is logged rather than propagated.
"""
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from time import monotonic
from typing import Any, Mapping, Optional, Sequence
from uuid import uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pubsub_manager import pubsub_manager
from app.core.redis_client import redis_client
from app.models.booking import Booking
from app.services.booking_service import (
    BookingConfig,
    ReminderUnit,
    UnknownServiceTypeError,
    local_now,
)
from app.services.settings_service import SettingsService
from app.services.taxonomy_service import taxonomy_service

logger = logging.getLogger(__name__)


KEY_ENABLED = "booking_enabled"
# What can be booked is the shared topic list (`taxonomy_categories`), so only the
# exceptions are stored. A type added there opens here without another step.
KEY_CLOSED_SERVICE_TYPES = "booking_closed_service_types"
KEY_SLOT_MINUTES = "booking_slot_minutes"
KEY_SLOT_CAPACITY = "booking_slot_capacity"
KEY_ADVANCE_DAYS = "booking_advance_days"
KEY_BLACKOUT_DATES = "booking_blackout_dates"
KEY_REMINDER_ENABLED = "booking_reminder_enabled"
KEY_REMINDER_LEAD_VALUE = "booking_reminder_lead_value"
KEY_REMINDER_LEAD_UNIT = "booking_reminder_lead_unit"
KEY_WALKIN_ENABLED = "booking_walkin_enabled"
KEY_CALENDAR_ENABLED = "booking_calendar_enabled"
KEY_RESEND_ENABLED = "booking_resend_enabled"
KEY_ASSIGN_ENABLED = "booking_assign_enabled"
KEY_EMAIL_ENABLED = "booking_email_enabled"
KEY_LINE_ENABLED = "booking_line_enabled"

ALL_KEYS = (
    KEY_ENABLED,
    KEY_CLOSED_SERVICE_TYPES,
    KEY_SLOT_MINUTES,
    KEY_SLOT_CAPACITY,
    KEY_ADVANCE_DAYS,
    KEY_BLACKOUT_DATES,
    KEY_REMINDER_ENABLED,
    KEY_REMINDER_LEAD_VALUE,
    KEY_REMINDER_LEAD_UNIT,
    KEY_WALKIN_ENABLED,
    KEY_CALENDAR_ENABLED,
    KEY_RESEND_ENABLED,
    KEY_ASSIGN_ENABLED,
    KEY_EMAIL_ENABLED,
    KEY_LINE_ENABLED,
)
# Booking starts switched off: a half-configured feature must not quietly start
# accepting public appointments.
DEFAULTS = BookingConfig(
    enabled=False,
    service_types=(),
    slot_minutes=30,
    slot_capacity=3,
    advance_days=14,
    blackout_dates=frozenset(),
    reminder_enabled=False,
    reminder_lead_value=1,
    reminder_lead_unit=ReminderUnit.DAY,
    walkin_enabled=True,
    calendar_enabled=True,
    resend_enabled=True,
    assign_enabled=False,
    email_enabled=False,
    line_enabled=False,
)

_TRUTHY = {"true", "1", "yes", "on"}

# Minimum viable slot length. Zero or negative would make the slot-generation
# loop advance by nothing and never terminate.
MIN_SLOT_MINUTES = 1


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() in _TRUTHY


def _parse_int(raw: str | int, *, key: str, default: int, minimum: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid %s=%r; using default %s", key, raw, default)
        return default
    if value < minimum:
        logger.warning("Clamping %s=%s up to the minimum %s", key, value, minimum)
        return minimum
    return value


def _parse_json_list(raw: str, *, key: str) -> Optional[list]:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("Ignoring malformed JSON in %s=%r", key, raw)
        return None
    if not isinstance(parsed, list):
        logger.warning("Ignoring %s: expected a JSON list, got %s", key, type(parsed).__name__)
        return None
    return parsed


def _parse_closed_service_types(raw: str) -> Optional[tuple]:
    items = _parse_json_list(raw, key=KEY_CLOSED_SERVICE_TYPES)
    if items is None:
        return None
    return tuple(str(item) for item in items)


def _parse_blackout_dates(raw: str) -> Optional[frozenset]:
    items = _parse_json_list(raw, key=KEY_BLACKOUT_DATES)
    if items is None:
        return None
    parsed = set()
    for item in items:
        try:
            parsed.add(date.fromisoformat(str(item)))
        except ValueError:
            # One bad entry must not discard the whole holiday list.
            logger.warning("Skipping unparseable blackout date %r in %s", item, KEY_BLACKOUT_DATES)
    return frozenset(parsed)


def _parse_reminder_unit(raw: str) -> Optional[ReminderUnit]:
    try:
        return ReminderUnit(raw.strip().upper())
    except ValueError:
        logger.warning(
            "Ignoring unknown %s=%r; using default %s",
            KEY_REMINDER_LEAD_UNIT,
            raw,
            DEFAULTS.reminder_lead_unit.value,
        )
        return None


def _coalesce(raw: str, parser: Callable[[str], Any], default: Any) -> Any:
    """Apply `parser` to a non-empty value, falling back to `default`."""
    if raw is None or str(raw).strip() == "":
        return default
    parsed = parser(raw)
    return default if parsed is None else parsed


async def _read_booking_config(db: AsyncSession) -> BookingConfig:
    """Build a typed, immutable config from `system_settings`, topic types not filled in.

    Never raises: an unreadable value degrades to its default so the reminder
    loop and the public booking endpoints keep working. One query reads the
    whole config, so a concurrent save is seen as one complete version (F07).
    """
    raw = await SettingsService.get_many(db, ALL_KEYS)

    def get(key: str) -> str:
        return raw.get(key) or ""

    return BookingConfig(
        enabled=_coalesce(get(KEY_ENABLED), _parse_bool, DEFAULTS.enabled),
        service_types=DEFAULTS.service_types,
        closed_service_types=_coalesce(
            get(KEY_CLOSED_SERVICE_TYPES),
            _parse_closed_service_types,
            DEFAULTS.closed_service_types,
        ),
        slot_minutes=_parse_int(
            get(KEY_SLOT_MINUTES) or DEFAULTS.slot_minutes,
            key=KEY_SLOT_MINUTES,
            default=DEFAULTS.slot_minutes,
            minimum=MIN_SLOT_MINUTES,
        ),
        slot_capacity=_parse_int(
            get(KEY_SLOT_CAPACITY) or DEFAULTS.slot_capacity,
            key=KEY_SLOT_CAPACITY,
            default=DEFAULTS.slot_capacity,
            minimum=0,
        ),
        advance_days=_parse_int(
            get(KEY_ADVANCE_DAYS) or DEFAULTS.advance_days,
            key=KEY_ADVANCE_DAYS,
            default=DEFAULTS.advance_days,
            minimum=0,
        ),
        blackout_dates=_coalesce(
            get(KEY_BLACKOUT_DATES), _parse_blackout_dates, DEFAULTS.blackout_dates
        ),
        reminder_enabled=_coalesce(
            get(KEY_REMINDER_ENABLED), _parse_bool, DEFAULTS.reminder_enabled
        ),
        reminder_lead_value=_parse_int(
            get(KEY_REMINDER_LEAD_VALUE) or DEFAULTS.reminder_lead_value,
            key=KEY_REMINDER_LEAD_VALUE,
            default=DEFAULTS.reminder_lead_value,
            minimum=1,
        ),
        reminder_lead_unit=_coalesce(
            get(KEY_REMINDER_LEAD_UNIT), _parse_reminder_unit, DEFAULTS.reminder_lead_unit
        ),
        walkin_enabled=_coalesce(
            get(KEY_WALKIN_ENABLED), _parse_bool, DEFAULTS.walkin_enabled
        ),
        calendar_enabled=_coalesce(
            get(KEY_CALENDAR_ENABLED), _parse_bool, DEFAULTS.calendar_enabled
        ),
        resend_enabled=_coalesce(
            get(KEY_RESEND_ENABLED), _parse_bool, DEFAULTS.resend_enabled
        ),
        assign_enabled=_coalesce(
            get(KEY_ASSIGN_ENABLED), _parse_bool, DEFAULTS.assign_enabled
        ),
        email_enabled=_coalesce(
            get(KEY_EMAIL_ENABLED), _parse_bool, DEFAULTS.email_enabled
        ),
        line_enabled=_coalesce(
            get(KEY_LINE_ENABLED), _parse_bool, DEFAULTS.line_enabled
        ),
    )


_CONFIG_CACHE_TTL_SECONDS = 60.0
BOOKING_CONFIG_VERSION_KEY = "booking:config:version"
BOOKING_CONFIG_CHANNEL = "booking:config:invalidate"
_WORKER_ORIGIN = uuid4().hex

_cached_config: Optional[BookingConfig] = None
_cached_at = 0.0
_cached_version: Optional[str] = None
_cache_epoch = 0


@dataclass(frozen=True)
class BookingSettingsUpdate:
    """Authoritative partial update payload; None channel toggles preserve stored values."""

    enabled: bool
    service_types: tuple[str, ...]
    slot_minutes: int
    slot_capacity: int
    advance_days: int
    blackout_dates: frozenset[date]
    reminder_enabled: bool
    reminder_lead_value: int
    reminder_lead_unit: ReminderUnit
    walkin_enabled: bool = True
    calendar_enabled: bool = True
    resend_enabled: bool = True
    assign_enabled: bool = False
    email_enabled: Optional[bool] = None
    line_enabled: Optional[bool] = None


class BookingConfigCache:
    """Coherent local + Redis versioned cache for booking configuration."""

    async def get_remote_version(self) -> Optional[str]:
        if not (redis_client.is_connected and redis_client._redis):
            return None
        try:
            raw = await redis_client.get(BOOKING_CONFIG_VERSION_KEY)
            return str(raw) if raw is not None else None
        except Exception as exc:
            logger.warning("Failed to read booking config version from Redis: %s", exc)
            return None

    async def publish_invalidation(self) -> None:
        _invalidate_booking_config_cache()
        if not (redis_client.is_connected and redis_client._redis):
            return
        version = uuid4().hex
        try:
            await redis_client.set(BOOKING_CONFIG_VERSION_KEY, version)
        except Exception as exc:
            logger.warning("Failed to update Redis booking config version: %s", exc)
        try:
            await pubsub_manager.publish(
                BOOKING_CONFIG_CHANNEL,
                {"type": "invalidate", "origin": _WORKER_ORIGIN, "version": version},
            )
        except Exception as exc:
            logger.warning("Failed to publish booking config invalidation: %s", exc)


booking_config_cache = BookingConfigCache()


def _invalidate_booking_config_cache() -> None:
    global _cached_config, _cached_at, _cached_version, _cache_epoch
    _cached_config = None
    _cached_at = 0.0
    _cached_version = None
    _cache_epoch += 1


async def handle_booking_config_invalidation(data: dict) -> None:
    """Clear local booking config cache when another worker commits new settings."""
    if data.get("origin") == _WORKER_ORIGIN:
        return
    _invalidate_booking_config_cache()
    # The other worker may have renamed a topic type.
    taxonomy_service.invalidate()


async def invalidate_booking_config_cluster() -> None:
    """Clear local cache and notify peer workers after settings commit."""
    await booking_config_cache.publish_invalidation()


def _with_shared_topics(
    config: BookingConfig, shared: Mapping[str, Sequence[str]]
) -> BookingConfig:
    offered = {
        name: tuple(topics)
        for name, topics in shared.items()
        if name not in config.closed_service_types
    }
    return replace(config, service_types=tuple(offered), service_topics=offered)


async def load_booking_config(db: AsyncSession, *, fresh: bool = False) -> BookingConfig:
    """The booking settings with the topic types open right now.

    The shared list has its own cache, cleared by its own editor, so it is joined
    on every load instead of being held in this one.
    """
    stored = await _load_stored_config(db, fresh=fresh)
    return _with_shared_topics(stored, await taxonomy_service.get_taxonomy_map(db))


async def _load_stored_config(db: AsyncSession, *, fresh: bool) -> BookingConfig:
    global _cached_config, _cached_at, _cached_version
    now = monotonic()
    start_epoch = _cache_epoch
    remote_version = await booking_config_cache.get_remote_version()
    version_matches = remote_version is None or remote_version == _cached_version
    if (
        not fresh
        and _cached_config is not None
        and (now - _cached_at) < _CONFIG_CACHE_TTL_SECONDS
        and version_matches
    ):
        return _cached_config
    config = await _read_booking_config(db)
    # Prevent an in-flight reader started before an invalidation from repopulating stale state.
    if start_epoch == _cache_epoch:
        after_version = await booking_config_cache.get_remote_version()
        if after_version == remote_version:
            _cached_config = config
            _cached_at = now
            _cached_version = remote_version
    return config


async def _read_closed_service_types(db: AsyncSession) -> tuple[str, ...]:
    raw = await SettingsService.get_setting(db, KEY_CLOSED_SERVICE_TYPES, "")
    return _coalesce(raw, _parse_closed_service_types, ())


async def save_booking_config(
    db: AsyncSession,
    config: BookingConfig | BookingSettingsUpdate,
    *,
    invalidate_cache: bool = True,
) -> BookingConfig:
    """Persist booking config atomically and optionally invalidate local cache.

    Raises `UnknownServiceTypeError` for a type that is not on the shared list.
    """
    shared = await taxonomy_service.get_taxonomy_map(db)
    unknown = [name for name in config.service_types if name not in shared]
    if unknown:
        raise UnknownServiceTypeError(", ".join(unknown))
    # A closed type that is hidden for now stays closed for when it is shown again.
    hidden = [name for name in await _read_closed_service_types(db) if name not in shared]
    closed = [name for name in shared if name not in config.service_types] + hidden
    values: dict[str, str] = {
        KEY_ENABLED: "true" if config.enabled else "false",
        KEY_CLOSED_SERVICE_TYPES: json.dumps(closed, ensure_ascii=False),
        KEY_SLOT_MINUTES: str(config.slot_minutes),
        KEY_SLOT_CAPACITY: str(config.slot_capacity),
        KEY_ADVANCE_DAYS: str(config.advance_days),
        KEY_BLACKOUT_DATES: json.dumps(
            sorted(d.isoformat() for d in config.blackout_dates), ensure_ascii=False
        ),
        KEY_REMINDER_ENABLED: "true" if config.reminder_enabled else "false",
        KEY_REMINDER_LEAD_VALUE: str(config.reminder_lead_value),
        KEY_REMINDER_LEAD_UNIT: config.reminder_lead_unit.value,
        KEY_WALKIN_ENABLED: "true" if config.walkin_enabled else "false",
        KEY_CALENDAR_ENABLED: "true" if config.calendar_enabled else "false",
        KEY_RESEND_ENABLED: "true" if config.resend_enabled else "false",
        KEY_ASSIGN_ENABLED: "true" if config.assign_enabled else "false",
    }
    if config.email_enabled is not None:
        values[KEY_EMAIL_ENABLED] = "true" if config.email_enabled else "false"
    if config.line_enabled is not None:
        values[KEY_LINE_ENABLED] = "true" if config.line_enabled else "false"

    await SettingsService.set_many(db, values)
    stored = config if isinstance(config, BookingConfig) else await _read_booking_config(db)
    result = _with_shared_topics(replace(stored, closed_service_types=tuple(closed)), shared)
    if invalidate_cache:
        _invalidate_booking_config_cache()
    return result


async def rename_service_type(db: AsyncSession, old: str, new: str) -> None:
    """Carry a renamed topic type into booking.

    The caller commits, then calls `invalidate_booking_config_cluster`.

    Seats and closed types are matched by name, so without this a rename would
    free every booked seat and reopen a closed type. Past bookings keep the name
    they were made under.
    """
    await db.execute(
        update(Booking)
        .where(Booking.service_type == old, Booking.booking_date >= local_now().date())
        .values(service_type=new)
        .execution_options(synchronize_session=False)
    )
    closed = await _read_closed_service_types(db)
    if old in closed:
        renamed = [new if name == old else name for name in closed]
        await SettingsService.set_many(
            db, {KEY_CLOSED_SERVICE_TYPES: json.dumps(renamed, ensure_ascii=False)}
        )
