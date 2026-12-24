"""LINE_CHAT_INTAKE_TEST_USER_IDS opens the chat intake to named accounts while the switch stays off."""

from __future__ import annotations

import logging
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import update

from app.core.config import Settings, settings
from app.models.user import User
from app.services.chat_intake import access, routing
from app.services.user_identity_service import line_id_hash
from tests.identity_helpers import make_line_user_fields
from tests.test_chat_intake_flow import chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_line_tracking import line_chat  # noqa: F401


def _line_id() -> str:
    return "U" + uuid.uuid4().hex


def _start_button(sent) -> str:
    return next(data for data in sent.actions().values() if data.startswith("ci|"))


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


def test_only_listed_accounts_are_answered_while_the_switch_is_off(switched_off):
    tester, second, citizen = _line_id(), _line_id(), _line_id()
    switched_off(f" {tester} ,\n{second},")

    assert access.intake_open_for(line_id_hash(tester))
    assert access.intake_open_for(line_id_hash(second))
    assert not access.intake_open_for(line_id_hash(citizen))
    assert not access.intake_open_for(None)


def test_the_switch_opens_it_to_everyone(monkeypatch):
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_ENABLED", True)
    monkeypatch.setattr(settings, "LINE_CHAT_INTAKE_TEST_USER_IDS", _line_id())

    assert access.intake_open_for(line_id_hash(_line_id()))


def test_the_startup_log_counts_accounts_without_naming_them(switched_off, caplog):
    tester = _line_id()
    switched_off(f"{tester},U123")

    access.log_intake_access()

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
async def test_staff_taking_over_pauses_a_test_accounts_draft(sender, switched_off):
    switched_off(sender.line_user_id)
    notice = await sender.send("แจ้งเรื่อง")
    await sender.tap(_start_button(notice))
    assert (await sender.say.row()).state == "collecting"

    async with sender.say.sessions() as db:
        await routing.pause_intake_for_staff(db, user=await db.get(User, sender.say.owner_id))
        await db.commit()

    assert (await sender.say.row()).state == "paused"
