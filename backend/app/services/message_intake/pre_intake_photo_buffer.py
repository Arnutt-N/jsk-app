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
        self._memory: dict[str, tuple[float, list[str]]] = {}

    @staticmethod
    def _key(user_key: str) -> str:
        return f"{PRE_INTAKE_BUFFER_KEY_PREFIX}{user_key}"

    def _read_memory(self, key: str, current_now: float) -> list[str]:
        entry = self._memory.get(key)
        if entry is None:
            return []
        expires_at, items = entry
        if current_now >= expires_at:
            self._memory.pop(key, None)
            return []
        return list(items)

    async def list_photos(
        self,
        user_key: str,
        *,
        now: float | None = None,
    ) -> list[str]:
        key = self._key(user_key)
        if redis_client.is_connected:
            raw = await redis_client.get(key)
            if not raw:
                return []
            try:
                parsed = json.loads(raw)
                return [str(x) for x in parsed] if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                return []
        current_now = time.monotonic() if now is None else now
        return self._read_memory(key, current_now)

    async def add_photo(
        self,
        user_key: str,
        media_id: str,
        *,
        now: float | None = None,
    ) -> list[str]:
        valid_id = _validate_media_id(media_id)
        key = self._key(user_key)
        current_now = time.monotonic() if now is None else now
        items = await self.list_photos(user_key, now=current_now)
        if valid_id not in items:
            items.append(valid_id)
        trimmed = items[-self.max_items :]

        if redis_client.is_connected:
            await redis_client.setex(key, self.ttl_seconds, json.dumps(trimmed))
        else:
            self._memory[key] = (current_now + self.ttl_seconds, list(trimmed))
        return trimmed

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
