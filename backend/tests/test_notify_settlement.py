"""Tests for T2.1: multi-channel staff notification settlement and optional notifiers."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.config import settings
from app.services.delivery_outcome import DeliveryOutcome
from app.services.discord_notify_service import DiscordNotifyService
from app.services.handoff_service import HandoffService
from app.services.notify_settlement import (
    dispatch_with_settlement,
    evaluate_settlement,
    format_pdpa_safe_alert,
    is_overall_sent,
    pending_channels,
    redact_citizen_pii,
)
from app.services.outbox import OutboxKind, drain_outbox, new_outbox
from app.services.sla_service import SLAService
from app.services.staff_line_oa_service import StaffLineOAService


@pytest.mark.asyncio
async def test_retry_sends_only_failed_channels():
    telegram_1 = AsyncMock(return_value=DeliveryOutcome.SENT)
    line_1 = AsyncMock(return_value=DeliveryOutcome.NOT_SENT)

    report_1 = await dispatch_with_settlement(
        {"telegram": telegram_1, "staff_line_oa": line_1}
    )
    assert report_1.overall_sent is True
    assert report_1.overall_outcome is DeliveryOutcome.SENT
    assert report_1.outcomes == {
        "telegram": DeliveryOutcome.SENT,
        "staff_line_oa": DeliveryOutcome.NOT_SENT,
    }
    assert pending_channels(["telegram", "staff_line_oa"], report_1.outcomes) == [
        "staff_line_oa"
    ]

    telegram_2 = AsyncMock(return_value=DeliveryOutcome.SENT)
    line_2 = AsyncMock(return_value=DeliveryOutcome.SENT)
    report_2 = await dispatch_with_settlement(
        {"telegram": telegram_2, "staff_line_oa": line_2},
        prior_outcomes=report_1.outcomes,
    )

    telegram_2.assert_not_awaited()
    line_2.assert_awaited_once()
    assert report_2.outcomes == {
        "telegram": DeliveryOutcome.SENT,
        "staff_line_oa": DeliveryOutcome.SENT,
    }
    assert "telegram" in report_2.skipped


@pytest.mark.asyncio
async def test_notify_01_all_skipped_or_empty_is_not_sent():
    empty_report = await dispatch_with_settlement({})
    assert empty_report.overall_sent is False
    assert empty_report.overall_outcome is DeliveryOutcome.NOT_SENT
    assert evaluate_settlement({}) is DeliveryOutcome.NOT_SENT
    assert is_overall_sent({}) is False

    skipped_report = await dispatch_with_settlement(
        {
            "staff_line_oa": AsyncMock(return_value=None),
            "discord": AsyncMock(return_value=False),
        }
    )
    assert skipped_report.overall_sent is False
    assert skipped_report.overall_outcome is DeliveryOutcome.NOT_SENT


@pytest.mark.asyncio
async def test_exception_isolated_per_channel():
    report = await dispatch_with_settlement(
        {
            "broken": AsyncMock(side_effect=RuntimeError("boom")),
            "healthy": AsyncMock(return_value=True),
        }
    )
    assert report.outcomes["broken"] is DeliveryOutcome.NOT_SENT
    assert report.outcomes["healthy"] is DeliveryOutcome.SENT
    assert report.overall_sent is True


def test_pdpa_redaction_strips_line_id_phone_and_email():
    raw_line_id = "U0123456789abcdef0123456789abcdef"
    raw = f"user={raw_line_id} tel=081-234-5678 alt=0891234567 mail=citizen@example.com"
    cleaned = redact_citizen_pii(raw)

    assert raw_line_id not in cleaned
    assert "081-234-5678" not in cleaned
    assert "0891234567" not in cleaned
    assert "citizen@example.com" not in cleaned

    formatted = format_pdpa_safe_alert(
        "sla_breach",
        session_id=55,
        metric="first_response_seconds",
        summary=raw,
    )
    assert raw_line_id not in formatted
    assert "session=55" in formatted


@pytest.mark.asyncio
async def test_staff_line_oa_disabled_makes_no_http_call(monkeypatch):
    monkeypatch.setattr(settings, "STAFF_LINE_OA_ENABLED", False)
    svc = StaffLineOAService()
    assert svc.is_configured() is False
    with patch("app.services.staff_line_oa_service.httpx.AsyncClient") as client_cls:
        outcome = await svc.send_alert("test alert")
    assert outcome is DeliveryOutcome.NOT_SENT
    client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_staff_line_oa_enabled_status_mapping_and_redaction(monkeypatch):
    monkeypatch.setattr(settings, "STAFF_LINE_OA_ENABLED", True)
    monkeypatch.setattr(settings, "STAFF_LINE_OA_CHANNEL_ACCESS_TOKEN", "tok-test")
    monkeypatch.setattr(settings, "STAFF_LINE_OA_TARGET_ID", "C123456")
    svc = StaffLineOAService()
    raw_id = "U0123456789abcdef0123456789abcdef"

    captured_json = {}

    def _make_client(status_code: int):
        req = httpx.Request("POST", "https://api.line.me/v2/bot/message/push")
        resp = httpx.Response(status_code, request=req)

        async def _post(url, headers=None, json=None):
            captured_json.clear()
            captured_json.update(json or {})
            return resp

        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.post.side_effect = _post
        return mock_client

    with patch("app.services.staff_line_oa_service.httpx.AsyncClient", return_value=_make_client(200)):
        assert await svc.send_alert(f"alert {raw_id}") is DeliveryOutcome.SENT
    assert raw_id not in captured_json["messages"][0]["text"]

    with patch("app.services.staff_line_oa_service.httpx.AsyncClient", return_value=_make_client(400)):
        assert await svc.send_alert("alert") is DeliveryOutcome.NOT_SENT

    with patch("app.services.staff_line_oa_service.httpx.AsyncClient", return_value=_make_client(503)):
        assert await svc.send_alert("alert") is DeliveryOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_discord_notify_disabled_and_enabled(monkeypatch):
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_ENABLED", False)
    svc = DiscordNotifyService()
    assert svc.is_configured() is False
    assert await svc.send_alert("alert") is DeliveryOutcome.NOT_SENT

    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_ENABLED", True)
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_URL", "https://discord.example/hook")
    req = httpx.Request("POST", "https://discord.example/hook")
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.post = AsyncMock(return_value=httpx.Response(204, request=req))
    with patch("app.services.discord_notify_service.httpx.AsyncClient", return_value=mock_client):
        assert await svc.send_alert("ok alert") is DeliveryOutcome.SENT


@pytest.mark.asyncio
async def test_sla_service_retry_skips_sent_telegram_and_redacts_line_id(monkeypatch):
    service = SLAService()
    raw_id = "U0123456789abcdef0123456789abcdef"
    broadcast = AsyncMock()
    telegram_send = AsyncMock(return_value=True)
    staff_line_send = AsyncMock(return_value=DeliveryOutcome.SENT)

    monkeypatch.setattr("app.services.sla_service.ws_manager.broadcast_to_all", broadcast)
    monkeypatch.setattr("app.services.sla_service.telegram_service.send_alert_message", telegram_send)
    monkeypatch.setattr("app.services.sla_service.staff_line_oa_service.is_configured", lambda: True)
    monkeypatch.setattr("app.services.sla_service.staff_line_oa_service.send_alert", staff_line_send)
    monkeypatch.setattr("app.services.sla_service.discord_notify_service.is_configured", lambda: False)
    monkeypatch.setattr("app.services.sla_service.settings.SLA_ALERT_TELEGRAM_ENABLED", True)

    now = datetime.now(timezone.utc)
    report = await service._maybe_emit_alert(
        metric="first_response_seconds",
        value_seconds=200.0,
        threshold_seconds=120,
        line_user_id=raw_id,
        session_id=9,
        db=AsyncMock(),
        prior_outcomes={"telegram": DeliveryOutcome.SENT},
    )
    assert now is not None
    telegram_send.assert_not_awaited()
    staff_line_send.assert_awaited_once()
    sent_text = staff_line_send.await_args.args[0]
    assert raw_id not in sent_text
    assert report.overall_sent is True


@pytest.mark.asyncio
async def test_handoff_queues_staff_notification_in_post_commit_outbox(monkeypatch):
    svc = HandoffService()
    box = new_outbox()
    user = SimpleNamespace(id=77)
    staff_send = AsyncMock(return_value=DeliveryOutcome.SENT)

    monkeypatch.setattr(
        "app.services.handoff_service.live_chat_service.initiate_handoff",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "app.services.handoff_service.staff_line_oa_service.is_configured",
        lambda: True,
    )
    monkeypatch.setattr(
        "app.services.handoff_service.staff_line_oa_service.send_alert",
        staff_send,
    )
    monkeypatch.setattr(
        "app.services.handoff_service.discord_notify_service.is_configured",
        lambda: False,
    )

    ok = await svc._do_handoff(
        user=user,
        reply_token="tok",
        db=AsyncMock(),
        commit=False,
        outbox=box,
        matched_label="exact '0'",
    )
    assert ok is True
    assert any(item.kind is OutboxKind.EPHEMERAL for item in box)
    staff_send.assert_not_awaited()

    await drain_outbox(box)
    staff_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_detailed_health_reports_optional_staff_channels(monkeypatch):
    from app.api.v1.endpoints.health import detailed_health

    db = AsyncMock()
    db.execute = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr("app.api.v1.endpoints.health.redis_client._redis", MagicMock())
    monkeypatch.setattr(
        "app.api.v1.endpoints.health.ws_health_monitor.get_health_status",
        AsyncMock(return_value={"status": "healthy"}),
    )
    monkeypatch.setattr(
        "app.tasks.webhook_recovery.get_recovery_health_snapshot",
        AsyncMock(return_value={"status": "healthy"}),
    )
    monkeypatch.setattr("app.services.staff_line_oa_service.staff_line_oa_service.is_configured", lambda: False)
    monkeypatch.setattr("app.services.discord_notify_service.discord_notify_service.is_configured", lambda: False)

    payload = await detailed_health(db=db, _current_admin=SimpleNamespace(id=1))
    assert payload["services"]["staff_line_oa"] == {"status": "unconfigured", "optional": True}
    assert payload["services"]["discord"] == {"status": "unconfigured", "optional": True}
    assert payload["status"] == "healthy"
