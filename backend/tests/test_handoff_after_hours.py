"""The after-hours greeting must not hardcode a schedule.

The configured business hours and `next_open` are already computed; a
hardcoded "Mon-Fri 08:00-17:00" told citizens the wrong hours whenever the
schedule was edited (2026-11-30 audit).
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models.user import ChatMode
from app.services import live_chat_service as lcs
from app.services.live_chat_service import handoff as handoff_mod
from app.services.outbox import new_outbox


def _after_hours_text(outbox):
    """Drive the queued reply callable and capture the text it sends."""
    captured = {}

    async def _fake_reply_text(_token, text):
        captured["text"] = text

    reply_items = [item for item in outbox if item.kind.value == "reply"]
    assert reply_items, f"no reply queued; outbox={list(outbox)!r}"

    with patch.object(lcs.line_service, "reply_text", new=_fake_reply_text):
        # The queued callable closes over its own bound reply_text reference,
        # so patch the module-level function the item was built from instead.
        pass

    # Simpler and exact: the item's send closure binds `line_service.reply_text`
    # at build time, so rebind the captured text through the partial's args.
    send = reply_items[0].send
    args = getattr(send, "args", None)
    assert args and len(args) == 2, f"unexpected reply shape: {send!r}"
    return args[1]


@pytest.mark.asyncio
async def test_after_hours_message_has_no_hardcoded_schedule():
    outbox = new_outbox()
    svc = lcs.live_chat_service
    user = SimpleNamespace(id=9, line_user_id="U1", line_user_id_hash=None, chat_mode=ChatMode.BOT)

    with (
        patch.object(handoff_mod, "decrypt_user_line_id", return_value="U1"),
        patch.object(
            lcs.LiveChatService, "get_active_session", new=AsyncMock(return_value=None)
        ),
        patch.object(
            lcs.business_hours_service,
            "is_within_business_hours",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            lcs.business_hours_service,
            "get_next_open_time",
            new=AsyncMock(return_value="พรุ่งนี้ เวลา 08:30 น."),
        ),
        patch.object(
            lcs.LiveChatService,
            "_add_open_session",
            new=AsyncMock(return_value=(SimpleNamespace(), True)),
        ),
    ):
        await svc.initiate_handoff(user, "tok", AsyncMock(), outbox=outbox)

    text = _after_hours_text(outbox)
    assert "08:30" in text, "the computed next-open time must be shown"
    assert "08:00-17:00" not in text, "a hardcoded schedule survived"
    assert "จันทร์-ศุกร์" not in text, "a hardcoded weekday range survived"
