"""Typing เมนู shows the sender's rich menu picture above the service card."""

from __future__ import annotations

import uuid

import httpx
import pytest
import pytest_asyncio
from linebot.v3.messaging import FlexMessage, ImageMessage
from sqlalchemy import delete

from app.core.config import settings
from app.models.media_file import FileCategory, MediaFile
from app.models.rich_menu import RichMenu
from app.models.user_rich_menu_link import UserRichMenuLink
from app.services.rich_menu_service import RichMenuService
from tests.test_chat_intake_flow import chat  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_line_tracking import line_chat  # noqa: F401


@pytest.fixture
def line_default(monkeypatch):
    """Set what LINE says its default menu is: a menu id, None, or an error to raise."""

    def answer(value) -> None:
        async def get_default(db, timeout):
            if isinstance(value, Exception):
                raise value
            return {"richMenuId": value} if value else None

        monkeypatch.setattr(RichMenuService, "get_default_on_line", get_default)

    return answer


@pytest_asyncio.fixture
async def menus(line_chat, monkeypatch):  # noqa: F811
    """Add a published rich menu; returns (its LINE id, its picture URL)."""
    monkeypatch.setattr(settings, "SERVER_BASE_URL", "https://bot.example/")
    sessions, made = line_chat.say.sessions, []

    async def add(*, linked=False, public=True) -> tuple[str, str]:
        async with sessions() as db:
            media = MediaFile(
                filename="menu.png", mime_type="image/png", data=b"x", size_bytes=1,
                category=FileCategory.IMAGE, is_public=public,
            )
            db.add(media)
            await db.flush()
            menu = RichMenu(
                name="t", chat_bar_text="t", config={}, status="PUBLISHED",
                image_media_id=media.id, line_rich_menu_id=f"richmenu-{uuid.uuid4().hex}",
            )
            db.add(menu)
            await db.flush()
            if linked:
                db.add(UserRichMenuLink(user_id=line_chat.say.owner_id, rich_menu_id=menu.id))
            made.append((menu.id, media.id))
            result = menu.line_rich_menu_id, f"https://bot.example/api/v1/media/{media.id}"
            await db.commit()
            return result

    yield add
    async with sessions() as db:
        ids = [menu_id for menu_id, _ in made]
        await db.execute(delete(UserRichMenuLink).where(UserRichMenuLink.rich_menu_id.in_(ids)))
        await db.execute(delete(RichMenu).where(RichMenu.id.in_(ids)))
        await db.execute(delete(MediaFile).where(MediaFile.id.in_([media_id for _, media_id in made])))
        await db.commit()


async def _pictures(line_chat) -> list[str]:  # noqa: F811
    sent = await line_chat.send("เมนู")
    assert isinstance(sent.messages[-1], FlexMessage)
    pictures = [m for m in sent.messages if isinstance(m, ImageMessage)]
    assert sent.messages[: len(pictures)] == pictures
    assert all(m.original_content_url == m.preview_image_url for m in pictures)
    return [m.original_content_url for m in pictures]


@pytest.mark.asyncio
async def test_the_default_menu_picture_comes_before_the_card(line_chat, menus, line_default):  # noqa: F811
    default, picture = await menus()
    await menus()  # published later or edited since, but not what LINE shows
    line_default(default)

    assert await _pictures(line_chat) == [picture]


@pytest.mark.asyncio
async def test_a_menu_linked_to_the_sender_wins(line_chat, menus, line_default):  # noqa: F811
    _, own = await menus(linked=True)
    default, _ = await menus()
    line_default(default)

    assert await _pictures(line_chat) == [own]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [None, "richmenu-made-elsewhere", httpx.ConnectTimeout("slow"), RuntimeError("no token")],
    ids=["no-default", "unknown-menu", "line-timeout", "no-token"],
)
async def test_only_the_card_is_sent_when_no_menu_is_known(line_chat, menus, line_default, answer):  # noqa: F811
    await menus()
    line_default(answer)

    assert await _pictures(line_chat) == []


@pytest.mark.asyncio
async def test_a_picture_line_cannot_fetch_is_left_out(line_chat, menus, line_default, monkeypatch):  # noqa: F811
    private, _ = await menus(public=False)
    line_default(private)
    assert await _pictures(line_chat) == []

    public, _ = await menus()
    line_default(public)
    monkeypatch.setattr(settings, "SERVER_BASE_URL", "http://localhost:8000")
    assert await _pictures(line_chat) == []
