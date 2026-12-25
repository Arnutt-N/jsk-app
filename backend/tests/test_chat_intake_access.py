"""Who gets the chat intake: everyone once switched on, otherwise only the listed test accounts."""

from __future__ import annotations

import logging
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.core.config import Settings, settings
from app.models.audit_log import AuditLog
from app.models.system_setting import SystemSetting
from app.models.user import User, UserRole
from app.services.chat_intake import access, routing
from app.services.user_identity_service import line_id_hash
from tests.identity_helpers import make_line_user_fields
from tests.test_chat_intake_flow import chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_line_tracking import line_chat  # noqa: F401
from tests.test_pdpa_consent import api  # noqa: F401

URL = "/admin/settings/chat-intake"


def _line_id() -> str:
    return "U" + uuid.uuid4().hex


def _start_button(sent) -> str:
    return next(data for data in sent.actions().values() if data.startswith("ci|"))


@pytest_asyncio.fixture(autouse=True)
async def _switch_never_used(draft_sessions):  # noqa: F811
    sessions, _ = draft_sessions

    async def wipe() -> None:
        async with sessions() as db:
            await db.execute(delete(SystemSetting).where(SystemSetting.key == access.SWITCH_KEY))
            await db.commit()

    await wipe()
    yield
    await wipe()


@pytest_asyncio.fixture
async def db(draft_sessions):  # noqa: F811
    async with draft_sessions[0]() as session:
        yield session


@pytest.fixture
def switched_off(monkeypatch):
    """Leave the switch off and set the list of test accounts."""

    def listing(value: str) -> None:
        monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", False)
        monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", value)

    return listing


@pytest_asyncio.fixture
async def sender(line_chat):  # noqa: F811
    """The chat harness, with a sender whose LINE user ID has the real shape."""
    line_chat.line_user_id = _line_id()
    async with line_chat.say.sessions() as db:
        fields = make_line_user_fields(line_chat.line_user_id)
        await db.execute(update(User).where(User.id == line_chat.say.owner_id).values(**fields))
        await db.commit()
    return line_chat


def test_no_account_is_listed_by_default():
    assert Settings.model_fields["LINE_CHAT_INTAKE_TEST_USER_IDS"].default == ""


@pytest.mark.asyncio
async def test_only_listed_accounts_are_answered_while_the_switch_is_off(switched_off, db):
    tester, second, citizen = _line_id(), _line_id(), _line_id()
    switched_off(f" {tester} ,\n{second},")

    assert await access.intake_open_for(db, line_id_hash(tester))
    assert await access.intake_open_for(db, line_id_hash(second))
    assert not await access.intake_open_for(db, line_id_hash(citizen))
    assert not await access.intake_open_for(db, None)


@pytest.mark.asyncio
async def test_the_server_setting_opens_it_to_everyone(db, monkeypatch):
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", True)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", _line_id())

    assert await access.intake_open_for(db, line_id_hash(_line_id()))


@pytest.mark.asyncio
async def test_the_admin_switch_wins_over_the_server_setting(db, monkeypatch):
    citizen = line_id_hash(_line_id())
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", False)
    await access.save_switch(db, True)
    assert await access.intake_open_for(db, citizen)

    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", True)
    await access.save_switch(db, False)
    assert not await access.intake_open_for(db, citizen)


@pytest.mark.asyncio
async def test_the_startup_log_follows_the_admin_switch(db, switched_off, caplog):
    switched_off("")
    await access.save_switch(db, True)

    await access.log_intake_access(db)

    assert "open to everyone" in caplog.text


@pytest.mark.asyncio
async def test_the_startup_log_counts_accounts_without_naming_them(db, switched_off, caplog):
    tester = _line_id()
    switched_off(f"{tester},U123")

    await access.log_intake_access(db)

    assert {record.levelno for record in caplog.records} == {logging.WARNING}  # lower is dropped in production
    assert "1 test account" in caplog.text
    assert "ignored 1" in caplog.text
    assert tester not in caplog.text and "U123" not in caplog.text


@pytest.mark.asyncio
async def test_a_test_account_gets_the_new_chat_while_the_switch_is_off(sender, switched_off):
    switched_off(sender.line_user_id)
    await sender.request()

    assert (await sender.send("เมนู")).cards
    status_button = await sender.tap("action=track_requests")
    assert status_button.messages and not status_button.flex
    notice = await sender.send("แจ้งเรื่อง")
    assert not (await sender.tap(_start_button(notice))).nothing


@pytest.mark.asyncio
async def test_staff_taking_over_pauses_a_draft_even_after_the_intake_is_closed(sender, switched_off):
    switched_off(sender.line_user_id)
    notice = await sender.send("แจ้งเรื่อง")
    await sender.tap(_start_button(notice))
    assert (await sender.say.row()).state == "collecting"
    switched_off("")

    async with sender.say.sessions() as db:
        await routing.pause_intake_for_staff(db, user=await db.get(User, sender.say.owner_id))
        await db.commit()

    assert (await sender.say.row()).state == "paused"


@pytest.mark.asyncio
async def test_flipping_the_admin_switch_changes_what_a_citizen_gets(api, sender, switched_off):  # noqa: F811
    switched_off("")
    assert (await sender.send("เมนู")).nothing

    assert (await api.put(URL, json={"enabled": True})).json() == {"enabled": True, "test_accounts": 0}
    assert (await sender.send("เมนู")).cards

    assert (await api.put(URL, json={"enabled": False})).json() == {"enabled": False, "test_accounts": 0}
    assert (await sender.send("เมนู")).nothing


@pytest.mark.asyncio
async def test_the_page_shows_the_server_setting_until_the_switch_is_used(api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", True)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", f"{_line_id()},{_line_id()},junk")

    assert (await api.get(URL)).json() == {"enabled": True, "test_accounts": 2}


@pytest.mark.asyncio
async def test_each_flip_is_audited(api, chat, switched_off):  # noqa: F811
    switched_off("")

    await api.put(URL, json={"enabled": True})

    async with chat.sessions() as session:
        [audit] = (await session.execute(select(AuditLog).where(AuditLog.admin_id == chat.owner_id))).scalars().all()
    assert audit.action == "update_line_chat_intake"
    assert audit.details == {"old_enabled": False, "new_enabled": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.AGENT, UserRole.VIEWER])
async def test_only_settings_editors_may_flip_the_switch(api, role):  # noqa: F811
    api.actor.role = role

    assert (await api.put(URL, json={"enabled": True})).status_code == 403


@pytest.mark.asyncio
async def test_the_generic_settings_endpoint_cannot_flip_it(api, db, switched_off):  # noqa: F811
    switched_off("")

    response = await api.post("/admin/settings", json={"key": access.SWITCH_KEY, "value": "true"})

    assert response.status_code == 400
    assert not await access.is_switched_on(db)
