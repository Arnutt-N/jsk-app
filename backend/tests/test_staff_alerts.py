"""Staff alerts: supplement notification, channel toggles and saved channel settings."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from linebot.v3.webhooks import MessageEvent
from sqlalchemy import delete, select

from app.api.deps import get_current_user
from app.core.config import settings
from app.db.session import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.credential import Credential, Provider
from app.models.system_setting import SystemSetting
from app.models.user import User, UserRole
from app.services import staff_alerts
from app.services.credential_service import credential_service
from app.services.delivery_outcome import DeliveryOutcome
from app.services.discord_notify_service import discord_notify_service, is_discord_webhook_url
from app.services.message_intake import message_handler
from app.services.outbox import drain_outbox, new_outbox
from app.services.staff_line_oa_service import staff_line_oa_service
from app.services.telegram_service import telegram_service
from tests.test_chat_intake_flow import chat  # noqa: F401
from tests.test_chat_intake_photos import _empty_buffer, _send  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_chat_intake_submission import _media
from tests.test_chat_intake_supplement import CONFIRM, _no_leftover_media, _request  # noqa: F401

SAVED_HOOK = "https://discord.com/api/webhooks/1/saved-secret-part"
SAVED_TOKEN = "saved-line-token-abcdef"
SAVED_TARGET = "Csaved-target-123456"


@pytest_asyncio.fixture(autouse=True)
async def _clean_channel_state(chat, monkeypatch):  # noqa: F811
    for name in ("STAFF_LINE_OA_ENABLED", "DISCORD_WEBHOOK_ENABLED"):
        monkeypatch.setattr(settings, name, False)
    monkeypatch.setattr(staff_alerts, "AsyncSessionLocal", chat.sessions)

    async def wipe():
        async with chat.sessions() as db:
            await db.execute(delete(Credential).where(
                Credential.provider.in_([Provider.STAFF_LINE_OA, Provider.DISCORD, Provider.TELEGRAM])
            ))
            await db.execute(delete(SystemSetting).where(SystemSetting.key.like("staff_alert_channels:%")))
            await db.commit()

    await wipe()
    yield
    await wipe()


@pytest.fixture
def senders(monkeypatch):
    sent = SimpleNamespace(
        line=AsyncMock(return_value=DeliveryOutcome.SENT),
        discord=AsyncMock(return_value=DeliveryOutcome.SENT),
        telegram=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(staff_line_oa_service, "send_alert", sent.line)
    monkeypatch.setattr(discord_notify_service, "send_alert", sent.discord)
    monkeypatch.setattr(telegram_service, "send_alert_message", sent.telegram)
    return sent


async def _save(sessions, provider: Provider, secrets: dict) -> None:
    async with sessions() as db:
        db.add(Credential(
            name=f"test {provider.value}",
            provider=provider,
            credentials=credential_service.encrypt_credentials(secrets),
            is_active=True,
            is_default=True,
        ))
        await db.commit()


async def _save_all(sessions) -> None:
    await _save(sessions, Provider.TELEGRAM, {"bot_token": "1:saved-bot-token", "admin_chat_id": "-100"})
    await _save(sessions, Provider.STAFF_LINE_OA, {"channel_access_token": SAVED_TOKEN, "target_id": SAVED_TARGET})
    await _save(sessions, Provider.DISCORD, {"webhook_url": SAVED_HOOK})


async def _text(say, text: str, monkeypatch):
    """One citizen text through the real handler. Returns the unsent outbox."""
    line = SimpleNamespace(
        get_incoming_message_by_line_message_id=AsyncMock(return_value=None),
        save_message=AsyncMock(),
        reply_messages=AsyncMock(),
        reply_text=AsyncMock(),
        show_loading_animation=AsyncMock(),
    )
    handoff = SimpleNamespace(
        check_exact_zero=AsyncMock(return_value=False),
        check_handoff_keywords=AsyncMock(return_value=False),
        get_configurable_keywords=AsyncMock(return_value=[]),
    )
    async with say.sessions() as db:
        user = await db.get(User, say.owner_id)
        friend = SimpleNamespace(get_or_create_user=AsyncMock(return_value=user), refresh_profile=AsyncMock(return_value=None))
        monkeypatch.setattr(message_handler, "get_line_service", lambda: line)
        monkeypatch.setattr(message_handler, "get_friend_service", lambda: friend)
        monkeypatch.setattr(message_handler, "get_handoff_service", lambda: handoff)
        monkeypatch.setattr(message_handler, "is_exact_keyword", AsyncMock(return_value=False))
        monkeypatch.setattr(message_handler, "_enqueue_inbound_message_effects", AsyncMock())
        event = MessageEvent.from_dict({
            "type": "message",
            "mode": "active",
            "timestamp": 1,
            "webhookEventId": uuid.uuid4().hex,
            "deliveryContext": {"isRedelivery": False},
            "replyToken": "token",
            "source": {"type": "user", "userId": "U" + "1" * 32},
            "message": {"type": "text", "id": "1", "text": text, "quoteToken": "q"},
        })
        box = new_outbox()
        await message_handler.handle_message_event(event, db, box)
        await db.commit()
    return box, line


async def _ready_to_confirm(say, photos: int = 2) -> int:
    request_id = await _request(say, phone_number="0810000000", requester_name="ชื่อ ผู้แจ้ง")
    await say(f"เพิ่มรูป {request_id}")
    for _ in range(photos):
        await _send(say, await _media(say))
    return request_id


@pytest.mark.asyncio
async def test_supplement_alerts_staff_only_after_commit_with_number_and_count(chat, senders, monkeypatch):  # noqa: F811
    await _save_all(chat.sessions)
    request_id = await _ready_to_confirm(chat)

    box, _ = await _text(chat, CONFIRM, monkeypatch)

    senders.line.assert_not_awaited()
    senders.discord.assert_not_awaited()
    senders.telegram.assert_not_awaited()

    await drain_outbox(box)

    text = senders.line.await_args.args[0]
    assert text == f"[REQUEST_SUPPLEMENT] request=#{request_id} photos=2"
    assert senders.discord.await_args.args[0] == text
    assert senders.telegram.await_args.args[0] == text


@pytest.mark.asyncio
async def test_repeating_the_confirm_sends_no_second_alert(chat, senders, monkeypatch):  # noqa: F811
    await _save_all(chat.sessions)
    await _ready_to_confirm(chat)
    first, _ = await _text(chat, CONFIRM, monkeypatch)
    await drain_outbox(first)

    second, _ = await _text(chat, CONFIRM, monkeypatch)
    await drain_outbox(second)

    senders.line.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_enabled_channels_are_alerted(chat, senders, monkeypatch):  # noqa: F811
    await _save_all(chat.sessions)
    async with chat.sessions() as db:
        await staff_alerts.save_channels(db, staff_alerts.REQUEST_SUPPLEMENT, ["discord"])
        await db.commit()
    await _ready_to_confirm(chat)

    box, _ = await _text(chat, CONFIRM, monkeypatch)
    await drain_outbox(box)

    senders.discord.assert_awaited_once()
    senders.line.assert_not_awaited()
    senders.telegram.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_alert_never_reaches_the_citizen(chat, senders, monkeypatch):  # noqa: F811
    await _save_all(chat.sessions)
    senders.line.side_effect = RuntimeError("boom")
    senders.telegram.side_effect = RuntimeError("boom")
    request_id = await _ready_to_confirm(chat)

    box, line = await _text(chat, CONFIRM, monkeypatch)
    failures = await drain_outbox(box)

    assert failures == 0
    line.reply_messages.assert_awaited_once()
    assert f"#{request_id}" in str(line.save_message.await_args.kwargs["content"])
    senders.discord.assert_awaited_once()


@pytest.mark.asyncio
async def test_saved_settings_win_and_env_fills_in_when_nothing_is_saved(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "STAFF_LINE_OA_ENABLED", True)
    monkeypatch.setattr(settings, "STAFF_LINE_OA_CHANNEL_ACCESS_TOKEN", "env-token")
    monkeypatch.setattr(settings, "STAFF_LINE_OA_TARGET_ID", "env-target")
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_ENABLED", True)
    monkeypatch.setattr(settings, "DISCORD_WEBHOOK_URL", "https://env.example/hook")

    async with chat.sessions() as db:
        line = await staff_line_oa_service.load_config(db)
        hook = await discord_notify_service.load_config(db)
    assert (line.token, line.target_id, line.source) == ("env-token", "env-target", "env")
    assert (hook.url, hook.source) == ("https://env.example/hook", "env")

    await _save_all(chat.sessions)
    async with chat.sessions() as db:
        line = await staff_line_oa_service.load_config(db)
        hook = await discord_notify_service.load_config(db)
    assert (line.token, line.target_id, line.source) == (SAVED_TOKEN, SAVED_TARGET, "saved")
    assert (hook.url, hook.source) == (SAVED_HOOK, "saved")


@pytest.mark.asyncio
async def test_disabled_env_is_not_connected(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "STAFF_LINE_OA_CHANNEL_ACCESS_TOKEN", "env-token")
    monkeypatch.setattr(settings, "STAFF_LINE_OA_TARGET_ID", "env-target")
    async with chat.sessions() as db:
        assert await staff_line_oa_service.load_config(db) is None
        assert await discord_notify_service.load_config(db) is None


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://discord.com/api/webhooks/1/abc", True),
        ("https://discordapp.com/api/webhooks/1/abc", True),
        ("http://discord.com/api/webhooks/1/abc", False),
        ("https://discord.com.evil.example/api/webhooks/1/abc", False),
        ("https://evil.example/api/webhooks/1/abc", False),
        ("https://discord.com@evil.example/api/webhooks/1/abc", False),
        ("https://user:pw@discord.com/api/webhooks/1/abc", False),
        ("https://discord.com:8443/api/webhooks/1/abc", False),
        ("https://127.0.0.1/api/webhooks/1/abc", False),
        ("https://discord.com/api/users/@me", False),
        ("https://discord.com/api/webhooks/../users/@me", False),
        ("https://evil.example\\@discord.com/api/webhooks/1/abc", False),
        ("https://discord.com:abc/api/webhooks/1/abc", False),
    ],
)
def test_only_discord_webhook_urls_are_accepted(url, ok):
    assert is_discord_webhook_url(url) is ok


@pytest_asyncio.fixture
async def api(chat):  # noqa: F811
    actor = SimpleNamespace(id=chat.owner_id, role=UserRole.ADMIN)

    async def session():
        async with chat.sessions() as db:
            yield db

    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1/admin/settings") as client:
        client.actor = actor
        yield client
    app.dependency_overrides.pop(get_current_user)
    app.dependency_overrides.pop(get_db)
    async with chat.sessions() as db:
        await db.execute(delete(AuditLog).where(AuditLog.admin_id == chat.owner_id))
        await db.commit()


@pytest.mark.asyncio
async def test_saved_secrets_are_encrypted_masked_and_not_audited(api, chat):  # noqa: F811
    saved = await api.put("/staff-line", json={"channel_access_token": SAVED_TOKEN, "target_id": SAVED_TARGET})
    assert saved.status_code == 200
    saved = await api.put("/discord", json={"webhook_url": SAVED_HOOK})
    assert saved.status_code == 200

    shown = (await api.get("/staff-alerts")).text
    async with chat.sessions() as db:
        rows = (await db.execute(select(Credential).where(
            Credential.provider.in_([Provider.STAFF_LINE_OA, Provider.DISCORD])
        ))).scalars().all()
        audits = (await db.execute(select(AuditLog).where(AuditLog.admin_id == chat.owner_id))).scalars().all()
    stored = " ".join(row.credentials for row in rows)
    logged = json.dumps([audit.details for audit in audits])
    for secret in (SAVED_TOKEN, SAVED_TARGET, SAVED_HOOK, "saved-secret-part"):
        assert secret not in shown
        assert secret not in stored
        assert secret not in logged
    assert len(rows) == 2 and len(audits) == 2
    body = json.loads(shown)
    assert body["channels"]["line"]["source"] == "saved"
    assert body["channels"]["discord"]["source"] == "saved"


@pytest.mark.asyncio
async def test_a_non_discord_url_is_refused_and_not_stored(api, chat):  # noqa: F811
    response = await api.put("/discord", json={"webhook_url": "https://169.254.169.254/api/webhooks/1/a"})

    assert response.status_code == 400
    async with chat.sessions() as db:
        assert await discord_notify_service.load_config(db) is None


@pytest.mark.asyncio
async def test_toggles_round_trip_through_the_api(api):
    body = {"line": False, "telegram": True, "discord": False}
    assert (await api.put("/staff-alerts/request_supplement", json=body)).status_code == 200

    alerts = (await api.get("/staff-alerts")).json()["alerts"]

    assert alerts == [{"type": "request_supplement", "channels": body}]
    assert (await api.put("/staff-alerts/unknown", json=body)).status_code == 404


@pytest.mark.asyncio
async def test_test_send_uses_the_saved_channel(api, chat, senders):  # noqa: F811
    nothing = await api.post("/staff-alerts/test/discord")
    assert nothing.json()["success"] is False
    senders.discord.assert_not_awaited()

    await _save(chat.sessions, Provider.DISCORD, {"webhook_url": SAVED_HOOK})
    sent = await api.post("/staff-alerts/test/discord")

    assert sent.json()["success"] is True
    assert senders.discord.await_args.args[1].url == SAVED_HOOK
    assert (await api.post("/staff-alerts/test/sms")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.AGENT, UserRole.VIEWER])
async def test_roles_without_settings_permission_change_nothing(api, role):
    api.actor.role = role
    for method, path, body in (
        ("PUT", "/staff-line", {"channel_access_token": "t" * 20, "target_id": "C1"}),
        ("PUT", "/discord", {"webhook_url": SAVED_HOOK}),
        ("PUT", "/staff-alerts/request_supplement", {"line": False, "telegram": False, "discord": False}),
        ("POST", "/staff-alerts/test/discord", None),
    ):
        response = await api.request(method, path, json=body)
        assert response.status_code == 403, path


@pytest.mark.asyncio
@pytest.mark.parametrize("webhook", [123, ["https://discord.com/api/webhooks/1/a"], {"url": "x"}, None])
async def test_a_non_string_saved_webhook_does_not_stop_the_other_channels(chat, senders, webhook):  # noqa: F811
    await _save(chat.sessions, Provider.TELEGRAM, {"bot_token": "1:saved-bot-token", "admin_chat_id": "-100"})
    await _save(chat.sessions, Provider.STAFF_LINE_OA, {"channel_access_token": SAVED_TOKEN, "target_id": SAVED_TARGET})
    await _save(chat.sessions, Provider.DISCORD, {"webhook_url": webhook})

    await staff_alerts.send_staff_alert(staff_alerts.REQUEST_SUPPLEMENT, "text")

    senders.line.assert_awaited_once()
    senders.telegram.assert_awaited_once()
    senders.discord.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_string_saved_line_values_show_as_not_connected(api, chat):  # noqa: F811
    await _save(chat.sessions, Provider.STAFF_LINE_OA, {"channel_access_token": 123, "target_id": 456})

    response = await api.get("/staff-alerts")

    assert response.status_code == 200
    assert response.json()["channels"]["line"]["connected"] is False


@pytest.mark.asyncio
async def test_saving_the_masked_values_back_is_refused_and_keeps_the_real_ones(api, chat):  # noqa: F811
    real = {"channel_access_token": SAVED_TOKEN, "target_id": SAVED_TARGET}
    shown = (await api.put("/staff-line", json=real)).json()

    for body in (
        {**real, "channel_access_token": shown["token_masked"]},
        {**real, "target_id": shown["target_masked"]},
        {"channel_access_token": "****", "target_id": "****"},
    ):
        assert (await api.put("/staff-line", json=body)).status_code == 422, body

    async with chat.sessions() as db:
        line = await staff_line_oa_service.load_config(db)
    assert (line.token, line.target_id) == (SAVED_TOKEN, SAVED_TARGET)
