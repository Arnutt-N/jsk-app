"""Tests for T3.1: zero-SMTP staff password recovery and pre-chat interception."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from linebot.v3.webhooks import TextMessageContent

from app.api.v1.endpoints.auth import router as auth_router
from app.models.user import UserRole
from app.services.message_intake.message_handler import handle_message_event
from app.services.outbox import OutboxKind, new_outbox
from app.services.staff_recovery_service import (
    RECOVERY_TOKEN_TTL_MINUTES,
    consume_recovery_token,
    hash_recovery_token,
    is_staff_recovery_command,
    issue_recovery_token,
)


def test_is_staff_recovery_command():
    assert is_staff_recovery_command("/recover") is True
    assert is_staff_recovery_command("/recover abc123") is True
    assert is_staff_recovery_command("  /RECOVER token  ") is True
    assert is_staff_recovery_command("hello /recover") is False
    assert is_staff_recovery_command("สวัสดี") is False


@pytest.mark.asyncio
async def test_issue_recovery_token_stores_hash_only_and_audits_without_secret():
    now = datetime(2026, 12, 21, 8, 0, 0, tzinfo=timezone.utc)
    target = SimpleNamespace(id=12, is_active=True, role=UserRole.AGENT)
    target_res = MagicMock()
    target_res.scalar_one_or_none.return_value = target

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[target_res, MagicMock()])
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    with patch(
        "app.services.staff_recovery_service.create_audit_log",
        new=AsyncMock(),
    ) as audit_mock:
        raw_token, record = await issue_recovery_token(
            db,
            target_user_id=12,
            issued_by_admin_id=1,
            now=now,
        )

    assert len(raw_token) >= 32
    assert record.token_hash == hash_recovery_token(raw_token)
    assert record.token_hash != raw_token
    assert record.expires_at == now + timedelta(minutes=RECOVERY_TOKEN_TTL_MINUTES)
    audit_details = audit_mock.await_args.kwargs["details"]
    assert raw_token not in str(audit_details)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_consume_recovery_token_rejects_expired_or_missing():
    db = AsyncMock()
    miss_res = MagicMock()
    miss_res.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=miss_res)

    with pytest.raises(HTTPException) as exc:
        await consume_recovery_token(db, raw_token="expired-token-1234", new_password="NewPassword1!")

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_consume_recovery_token_atomic_burn_allows_only_one_winner():
    now = datetime(2026, 12, 21, 8, 5, 0, tzinfo=timezone.utc)
    record = SimpleNamespace(
        id=9,
        user_id=12,
        token_hash=hash_recovery_token("valid-token-123456"),
        expires_at=now + timedelta(minutes=10),
        used_at=None,
    )
    user = SimpleNamespace(id=12, is_active=True, hashed_password="old")

    find_res = MagicMock()
    find_res.scalar_one_or_none.return_value = record
    user_res = MagicMock()
    user_res.scalar_one_or_none.return_value = user
    claim_win = MagicMock()
    claim_win.scalar_one_or_none.return_value = 9
    claim_lose = MagicMock()
    claim_lose.scalar_one_or_none.return_value = None

    db1 = AsyncMock()
    db1.execute = AsyncMock(side_effect=[find_res, user_res, claim_win])
    db1.commit = AsyncMock()
    db2 = AsyncMock()
    db2.execute = AsyncMock(side_effect=[find_res, user_res, claim_lose])
    db2.rollback = AsyncMock()

    with (
        patch(
            "app.services.staff_recovery_service.get_password_hash_async",
            new=AsyncMock(return_value="hashed-new"),
        ),
        patch(
            "app.services.staff_recovery_service.invalidate_credentials",
            new=AsyncMock(),
        ) as invalidate_mock,
        patch(
            "app.services.staff_recovery_service.create_audit_log",
            new=AsyncMock(),
        ) as audit_mock,
    ):
        winner = await consume_recovery_token(
            db1,
            raw_token="valid-token-123456",
            new_password="NewPassword1!",
            now=now,
        )
        assert winner.hashed_password == "hashed-new"
        invalidate_mock.assert_awaited_once_with(db1, 12)
        assert "valid-token-123456" not in str(audit_mock.await_args.kwargs["details"])

        with pytest.raises(HTTPException) as exc:
            await consume_recovery_token(
                db2,
                raw_token="valid-token-123456",
                new_password="NewPassword2!",
                now=now,
            )
        assert exc.value.status_code == 400
        db2.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_phase_b_recover_command_intercepted_before_chat_persistence():
    msg = MagicMock(spec=TextMessageContent)
    msg.text = "/recover secret-token-123"
    msg.id = "msg-1"
    event = SimpleNamespace(
        reply_token="rt-1",
        source=SimpleNamespace(type="user", user_id="U0123456789abcdef0123456789abcdef"),
        message=msg,
        webhook_event_id="evt-1",
    )
    line_svc = MagicMock()
    line_svc.get_incoming_message_by_line_message_id = AsyncMock(return_value=None)
    line_svc.save_message = AsyncMock()
    line_svc.reply_text = AsyncMock()

    friend_svc = MagicMock()
    friend_svc.get_or_create_user = AsyncMock(return_value=SimpleNamespace(id=5, chat_mode=None))
    friend_svc.refresh_profile = AsyncMock(return_value=None)

    box = new_outbox()
    with (
        patch("app.services.message_intake.message_handler.get_line_service", return_value=line_svc),
        patch("app.services.message_intake.message_handler.get_friend_service", return_value=friend_svc),
        patch("app.services.message_intake.message_handler.get_handoff_service", return_value=MagicMock()),
    ):
        await handle_message_event(event, AsyncMock(), outbox=box)

    line_svc.save_message.assert_not_awaited()
    assert len(box) == 1
    assert box[0].kind is OutboxKind.REPLY


def test_staff_recovery_routes_use_fail_closed_rate_limit():
    for path in ("/staff-recovery/issue", "/staff-recovery/consume"):
        matched = [r for r in auth_router.routes if r.path == path and "POST" in getattr(r, "methods", set())]
        assert len(matched) == 1
        policies = [
            getattr(dep.call, "__rate_limit_policy__", None)
            for dep in matched[0].dependant.dependencies
        ]
        assert "fail_closed" in policies
