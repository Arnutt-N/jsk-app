"""Tests for T3.4: 5-minute pre-intake photo buffer and single-field draft edit."""
from __future__ import annotations

import pytest

from app.core.redis_client import redis_client
from app.services.message_intake.pre_intake_photo_buffer import (
    PRE_INTAKE_BUFFER_MAX_ITEMS,
    PRE_INTAKE_BUFFER_TTL_SECONDS,
    PreIntakePhotoBuffer,
    apply_single_field_edit,
    extract_media_id_from_payload,
)


@pytest.fixture(autouse=True)
def _force_memory_buffer(monkeypatch):
    # Fake monotonic clock tests require the in-process backend instead of live CI Redis.
    monkeypatch.setattr(redis_client, "_redis", None)


@pytest.mark.asyncio
async def test_buffer_expires_after_5_minutes():
    buf = PreIntakePhotoBuffer()
    await buf.add_photo("u1", "media-1", now=100.0)

    assert await buf.list_photos("u1", now=100.0 + PRE_INTAKE_BUFFER_TTL_SECONDS - 1) == ["media-1"]
    assert await buf.list_photos("u1", now=100.0 + PRE_INTAKE_BUFFER_TTL_SECONDS + 1) == []


@pytest.mark.asyncio
async def test_buffer_caps_at_3_most_recent_items_and_clears_on_consume():
    buf = PreIntakePhotoBuffer()
    for i in range(1, 5):
        await buf.add_photo("u2", f"media-{i}", now=100.0 + i)

    assert PRE_INTAKE_BUFFER_MAX_ITEMS == 3
    assert await buf.list_photos("u2", now=110.0) == ["media-2", "media-3", "media-4"]
    assert await buf.consume_photos("u2", now=110.0) == ["media-2", "media-3", "media-4"]
    assert await buf.list_photos("u2", now=110.0) == []


@pytest.mark.asyncio
async def test_buffer_rejects_raw_urls():
    buf = PreIntakePhotoBuffer()
    with pytest.raises(ValueError):
        await buf.add_photo("u3", "https://example.com/photo.jpg")
    with pytest.raises(ValueError):
        await buf.add_photo("u3", "/api/v1/media/abc-123")


def test_extract_media_id_from_payload():
    assert extract_media_id_from_payload({"media_id": "abc-123"}) == "abc-123"
    assert (
        extract_media_id_from_payload({"url": "https://api.example.com/api/v1/media/12345678-abcd"})
        == "12345678-abcd"
    )
    assert extract_media_id_from_payload({"url": "https://cdn.example.com/other.jpg"}) is None
    assert extract_media_id_from_payload(None) is None


def test_apply_single_field_edit_preserves_siblings():
    draft = {
        "category": "ปรึกษากฎหมาย",
        "description": "ข้อความเดิม",
        "location": "สกลนคร",
        "photo_media_ids": ["m1", "m2"],
    }
    updated = apply_single_field_edit(draft, "description", "ข้อความใหม่")

    assert updated["description"] == "ข้อความใหม่"
    assert updated["category"] == "ปรึกษากฎหมาย"
    assert updated["location"] == "สกลนคร"
    assert updated["photo_media_ids"] == ["m1", "m2"]
    assert draft["description"] == "ข้อความเดิม"

    with pytest.raises(ValueError):
        apply_single_field_edit(draft, "unknown_field", "x")


@pytest.mark.asyncio
async def test_a_later_upload_does_not_extend_an_earlier_photo():
    buf = PreIntakePhotoBuffer()
    await buf.add_photo("u4", "media-1", now=100.0)
    await buf.add_photo("u4", "media-2", now=100.0 + PRE_INTAKE_BUFFER_TTL_SECONDS - 1)

    assert await buf.list_photos("u4", now=100.0 + PRE_INTAKE_BUFFER_TTL_SECONDS + 1) == ["media-2"]
