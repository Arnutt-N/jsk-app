"""5-minute per-user pre-intake photo buffer and single-field draft edit (T3.4)."""
from __future__ import annotations

import json
import re
import time
from typing import Any

from app.core.redis_client import redis_client

PRE_INTAKE_BUFFER_TTL_SECONDS = 300
PRE_INTAKE_BUFFER_MAX_ITEMS = 3
PRE_INTAKE_BUFFER_KEY_PREFIX = "intake:pre_photos:"
INTAKE_EDITABLE_FIELDS = frozenset(
    {"category", "description", "location", "contact_name", "contact_phone"}
)

_MEDIA_PATH_RE = re.compile(r"/api/v1/media/([0-9a-fA-F-]{8,64})(?:[/?#]|$)")


def _validate_media_id(media_id: str) -> str:
    cleaned = media_id.strip() if isinstance(media_id, str) else ""
    if not cleaned or "://" in cleaned or "/" in cleaned:
        raise ValueError("Pre-intake buffer accepts media IDs only, never raw URLs")
    return cleaned


def extract_media_id_from_payload(payload: dict[str, Any] | None) -> str | None:
    if not payload or not isinstance(payload, dict):
        return None
    explicit = payload.get("media_id")
    if isinstance(explicit, str) and explicit.strip() and "/" not in explicit:
        return explicit.strip()
    url = payload.get("url")
    if isinstance(url, str):
        match = _MEDIA_PATH_RE.search(url)
        if match:
            return match.group(1)
    return None


def apply_single_field_edit(
    draft: dict[str, Any],
    field: str,
    new_value: Any,
    *,
    allowed_fields: frozenset[str] = INTAKE_EDITABLE_FIELDS,
) -> dict[str, Any]:
    if field not in allowed_fields:
        raise ValueError(f"Field {field!r} is not editable")
    updated = dict(draft)
    updated[field] = new_value
    return updated


class PreIntakePhotoBuffer:
    """Stores up to 3 media IDs sent within 5 minutes prior to intake start."""

    def __init__(
        self,
        *,
        ttl_seconds: int = PRE_INTAKE_BUFFER_TTL_SECONDS,
        max_items: int = PRE_INTAKE_BUFFER_MAX_ITEMS,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_items = max_items
        self._memory: dict[str, list[tuple[str, float]]] = {}

    @staticmethod
    def _key(user_key: str) -> str:
        return f"{PRE_INTAKE_BUFFER_KEY_PREFIX}{user_key}"

    async def _entries(self, key: str, current_now: float) -> list[tuple[str, float]]:
        """(media ID, sent at) still inside their own window, oldest first."""
        if redis_client.is_connected:
            raw = await redis_client.get(key)
            try:
                stored = [(str(media_id), float(at)) for media_id, at in json.loads(raw)] if raw else []
            except (TypeError, ValueError):
                stored = []
        else:
            stored = self._memory.get(key, [])
        return [(media_id, at) for media_id, at in stored if current_now < at + self.ttl_seconds]

    async def list_photos(
        self,
        user_key: str,
        *,
        now: float | None = None,
    ) -> list[str]:
        current_now = time.time() if now is None else now
        entries = await self._entries(self._key(user_key), current_now)
        return [media_id for media_id, _ in entries[-self.max_items :]]

    async def has_left_out(self, user_key: str, *, now: float | None = None) -> bool:
        """Whether more photos arrived than the buffer hands on."""
        current_now = time.time() if now is None else now
        return len(await self._entries(self._key(user_key), current_now)) > self.max_items

    async def add_photo(
        self,
        user_key: str,
        media_id: str,
        *,
        now: float | None = None,
    ) -> list[str]:
        valid_id = _validate_media_id(media_id)
        key = self._key(user_key)
        current_now = time.time() if now is None else now
        entries = await self._entries(key, current_now)
        if valid_id not in [stored for stored, _ in entries]:
            entries.append((valid_id, current_now))
        # One more than is handed on, so an overflow can be told.
        entries = entries[-(self.max_items + 1) :]

        if redis_client.is_connected:
            await redis_client.setex(key, self.ttl_seconds, json.dumps(entries))
        else:
            self._memory[key] = entries
        return [stored for stored, _ in entries[-self.max_items :]]

    async def consume_photos(
        self,
        user_key: str,
        *,
        now: float | None = None,
    ) -> list[str]:
        items = await self.list_photos(user_key, now=now)
        await self.clear(user_key)
        return items

    async def clear(self, user_key: str) -> None:
        key = self._key(user_key)
        self._memory.pop(key, None)
        if redis_client.is_connected:
            await redis_client.delete(key)


pre_intake_photo_buffer = PreIntakePhotoBuffer()
