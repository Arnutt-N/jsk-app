"""Tests for T2.3: CSAT round_ref + neutral stars, Rich Menu swap/abort, LIFF ES256 audit."""
from __future__ import annotations

import inspect
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.chat_session import SessionStatus
from app.models.rich_menu import RichMenuStatus
from app.services.csat_service import CsatService, csat_service
from app.services.message_intake.postback_handler import handle_csat_response
from app.services.outbox import new_outbox
from app.services.rich_menu_service import RichMenuService
from app.tasks import rich_menu_display_scheduler


def test_csat_survey_flex_uses_neutral_secondary_stars_and_round_ref():
    flex = csat_service._build_survey_flex(42, round_ref="abc123def456")
    rows = flex["footer"]["contents"]
    buttons = [btn for row in rows for btn in row["contents"]]

    assert len(buttons) == 5
    for idx, btn in enumerate(buttons, start=1):
        assert btn["style"] == "secondary"
        assert btn["action"]["data"] == f"csat|42|{idx}|abc123def456"


def test_csat_compute_round_ref_deterministic_and_sensitive_to_closed_at():
    closed_naive = datetime(2026, 12, 21, 5, 0, 0)
    closed_utc = datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)
    reopened_closed = datetime(2026, 12, 21, 6, 0, 0, tzinfo=timezone.utc)

    ref_naive = CsatService.compute_round_ref(7, closed_naive)
    ref_utc = CsatService.compute_round_ref(7, closed_utc)
    ref_later = CsatService.compute_round_ref(7, reopened_closed)

    assert ref_naive == ref_utc
    assert ref_utc != ref_later
    assert len(ref_utc) == 12


@pytest.mark.asyncio
async def test_csat_record_response_accepts_matching_round_ref():
    closed_at = datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)
    round_ref = CsatService.compute_round_ref(10, closed_at)

    db = AsyncMock()
    db.get = AsyncMock(
        return_value=SimpleNamespace(id=10, status=SessionStatus.CLOSED, closed_at=closed_at)
    )
    db.scalar = AsyncMock(return_value=None)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    result = await csat_service.record_response(
        session_id=10,
        score=4,
        feedback=None,
        db=db,
        user_id=99,
        round_ref=round_ref,
    )

    assert result is not None
    db.add.assert_called_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_csat_record_response_rejects_mismatched_round_ref():
    closed_at = datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)

    db = AsyncMock()
    db.get = AsyncMock(
        return_value=SimpleNamespace(id=10, status=SessionStatus.CLOSED, closed_at=closed_at)
    )
    db.add = MagicMock()
    db.commit = AsyncMock()

    result = await csat_service.record_response(
        session_id=10,
        score=5,
        feedback=None,
        db=db,
        user_id=99,
        round_ref="stale0000000",
    )

    assert result is None
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_csat_record_response_rejects_non_closed_session_with_round_ref():
    db = AsyncMock()
    db.get = AsyncMock(
        return_value=SimpleNamespace(id=10, status=SessionStatus.ACTIVE, closed_at=None)
    )
    db.add = MagicMock()
    db.commit = AsyncMock()

    result = await csat_service.record_response(
        session_id=10,
        score=3,
        feedback=None,
        db=db,
        user_id=99,
        round_ref="abc123def456",
    )

    assert result is None
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_csat_record_response_legacy_none_round_ref_still_writes():
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=None)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    result = await csat_service.record_response(
        session_id=10, score=5, feedback=None, db=db, user_id=99
    )

    assert result is not None
    db.add.assert_called_once()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_postback_handler_parses_4_part_and_skips_reply_when_rejected():
    db = AsyncMock()
    box = new_outbox()

    with (
        patch(
            "app.services.user_identity_service.resolve_by_line_id",
            new=AsyncMock(return_value=SimpleNamespace(id=7)),
        ),
        patch(
            "app.services.csat_service.csat_service.record_response",
            new=AsyncMock(return_value=None),
        ) as record_mock,
    ):
        await handle_csat_response("U1", "csat|10|4|stale1234567", "tok", db, outbox=box)

    record_mock.assert_awaited_once_with(
        session_id=10,
        score=4,
        feedback=None,
        db=db,
        user_id=7,
        round_ref="stale1234567",
    )
    assert len(box) == 0


@pytest.mark.asyncio
async def test_postback_handler_legacy_3_part_passes_none_round_ref():
    db = AsyncMock()
    box = new_outbox()

    with (
        patch(
            "app.services.user_identity_service.resolve_by_line_id",
            new=AsyncMock(return_value=SimpleNamespace(id=7)),
        ),
        patch(
            "app.services.csat_service.csat_service.record_response",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ) as record_mock,
    ):
        await handle_csat_response("U1", "csat|10|5", "tok", db, outbox=box)

    record_mock.assert_awaited_once_with(
        session_id=10,
        score=5,
        feedback=None,
        db=db,
        user_id=7,
        round_ref=None,
    )
    assert len(box) == 1


@pytest.mark.asyncio
async def test_rich_menu_recreate_order_create_upload_setdefault_before_delete():
    order: list[str] = []
    media = SimpleNamespace(size_bytes=123, data=b"img", mime_type="image/png")
    rich_menu = SimpleNamespace(
        id=1,
        line_rich_menu_id="old-menu",
        image_media_id=10,
        config={"name": "test"},
        status=RichMenuStatus.PUBLISHED.value,
    )
    alias_res = MagicMock()
    alias_res.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.get = AsyncMock(return_value=media)
    db.execute = AsyncMock(return_value=alias_res)

    async def _create(_db, _cfg):
        order.append("create")
        return "new-menu"

    async def _upload(_db, _id, _data, _mime):
        order.append("upload")

    async def _set_default(_db, _id):
        order.append("set_default")

    async def _delete(_db, menu_id):
        order.append(f"delete:{menu_id}")

    with (
        patch.object(RichMenuService, "create_on_line", side_effect=_create),
        patch.object(RichMenuService, "upload_image_to_line", side_effect=_upload),
        patch.object(RichMenuService, "_linked_line_user_ids", new=AsyncMock(return_value=([], []))),
        patch.object(RichMenuService, "set_default_on_line", side_effect=_set_default),
        patch.object(RichMenuService, "delete_from_line", side_effect=_delete),
        patch.object(RichMenuService, "update_sync_status", new=AsyncMock()),
    ):
        res = await RichMenuService._recreate_on_line(db, rich_menu)

    assert res["success"] is True
    assert order == ["create", "upload", "set_default", "delete:old-menu"]


@pytest.mark.asyncio
async def test_rich_menu_recreate_does_not_delete_old_when_set_default_fails():
    deleted: list[str] = []
    rich_menu = SimpleNamespace(
        id=1,
        line_rich_menu_id="old-menu",
        image_media_id=None,
        config={"name": "test"},
        status=RichMenuStatus.PUBLISHED.value,
    )
    alias_res = MagicMock()
    alias_res.scalars.return_value.all.return_value = []
    db = AsyncMock()
    db.execute = AsyncMock(return_value=alias_res)

    async def _delete(_db, menu_id):
        deleted.append(menu_id)

    with (
        patch.object(RichMenuService, "create_on_line", new=AsyncMock(return_value="new-menu")),
        patch.object(RichMenuService, "_linked_line_user_ids", new=AsyncMock(return_value=([], []))),
        patch.object(
            RichMenuService, "set_default_on_line", new=AsyncMock(side_effect=RuntimeError("boom"))
        ),
        patch.object(RichMenuService, "delete_from_line", side_effect=_delete),
    ):
        with pytest.raises(RuntimeError):
            await RichMenuService._recreate_on_line(db, rich_menu)

    assert "old-menu" not in deleted
    assert deleted == ["new-menu"]


@pytest.mark.asyncio
async def test_rich_menu_expiry_aborts_when_get_default_fails():
    menu = SimpleNamespace(
        id=5,
        line_rich_menu_id="rm-sched",
        status=RichMenuStatus.PUBLISHED.value,
    )
    query_result = MagicMock()
    query_result.scalars.return_value.all.return_value = [menu]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=query_result)
    db.rollback = AsyncMock()

    with (
        patch.object(
            RichMenuService, "get_default_on_line", new=AsyncMock(side_effect=RuntimeError("LINE down"))
        ),
        patch.object(RichMenuService, "cancel_default_on_line", new=AsyncMock()) as cancel_mock,
    ):
        await rich_menu_display_scheduler._expire_due(db, datetime.now(timezone.utc))

    cancel_mock.assert_not_awaited()
    assert menu.status == RichMenuStatus.PUBLISHED.value
    db.rollback.assert_awaited_once()


def test_liff_verify_token_uses_line_es256_endpoint_not_local_jwt():
    from app.api.v1.endpoints.liff import verify_liff_token

    source = inspect.getsource(verify_liff_token)
    assert "https://api.line.me/oauth2/v2.1/verify" in source
    assert "jwt.decode" not in source
