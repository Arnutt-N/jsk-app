"""Adding photos to a request that was already submitted."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

from app.models import ChatIntakeDraft
from app.models.media_file import MediaFile
from app.models.service_request import RequestStatus, ServiceRequest
from app.models.user import User, UserRole
from app.services.chat_intake import routing, supplement
from app.services.chat_intake.storage import pause_open_draft, photo_ids
from app.services.consent_text import DEFAULT_TEXT as CONSENT_TEXT
from app.services.consent_text import DEFAULT_VERSION as CONSENT_VERSION
from app.services.message_intake.pre_intake_photo_buffer import pre_intake_photo_buffer
from tests.test_chat_intake_cards import _buttons, _tap
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_photos import _empty_buffer, _send  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_chat_intake_submission import _media

CONFIRM = "ยืนยันเพิ่มรูป"


@pytest_asyncio.fixture(autouse=True)
async def _no_leftover_media(chat):  # noqa: F811
    yield
    async with chat.sessions() as db:
        await db.execute(delete(MediaFile).where(MediaFile.filename == "evidence.jpg"))
        await db.commit()


@pytest_asyncio.fixture
async def stranger(chat):  # noqa: F811
    async with chat.sessions() as db:
        user = User(username=f"other-{uuid.uuid4().hex}", line_user_id_hash=uuid.uuid4().hex, role=UserRole.USER)
        db.add(user)
        await db.commit()
    yield user.id
    async with chat.sessions() as db:
        await db.execute(delete(ServiceRequest).where(ServiceRequest.user_id == user.id))
        await db.execute(delete(User).where(User.id == user.id))
        await db.commit()


def _attached(count: int) -> list[dict]:
    return [{"id": str(uuid.uuid4()), "url": "/x", "name": "old.jpg"} for _ in range(count)]


async def _request(say, *, files: int = 0, owner: int | None = None, **values) -> int:
    async with say.sessions() as db:
        request = ServiceRequest(
            user_id=owner or say.owner_id,
            topic_category="หัวข้อ",
            attachments=_attached(files),
            details={"source": "LINE chat"},
            **values,
        )
        db.add(request)
        await db.commit()
        return request.id


async def _get(say, request_id: int) -> ServiceRequest:
    async with say.sessions() as db:
        return await db.get(ServiceRequest, request_id)


async def _change(say, request_id: int, **values) -> None:
    async with say.sessions() as db:
        await db.execute(update(ServiceRequest).where(ServiceRequest.id == request_id).values(**values))
        await db.commit()


async def _draft_count(say) -> int:
    async with say.sessions() as db:
        query = select(ChatIntakeDraft.id).where(ChatIntakeDraft.owner_id == say.owner_id)
        return len((await db.execute(query)).all())


async def _draft_photos(say) -> list[str]:
    return photo_ids(dict((await say.row()).answers))


@pytest.mark.asyncio
async def test_the_list_offers_only_own_open_requests_with_room(chat, stranger):  # noqa: F811
    open_ids = [await _request(chat) for _ in range(6)]
    closed = await _request(chat, status=RequestStatus.COMPLETED)
    rejected = await _request(chat, status=RequestStatus.REJECTED)
    full = await _request(chat, files=3)
    foreign = await _request(chat, owner=stranger)

    reply = await chat("เพิ่มรูป")

    offered = [item.action.text for item in reply.quick]
    assert offered == [f"เพิ่มรูป {request_id}" for request_id in reversed(open_ids[1:])]
    assert not any(f"#{other}" in reply for other in (closed, rejected, full, foreign))
    assert await _draft_count(chat) == 0


@pytest.mark.asyncio
async def test_nothing_to_add_to_offers_staff(chat):  # noqa: F811
    await _request(chat, status=RequestStatus.COMPLETED)

    assert await chat("เพิ่มรูป") == supplement.NONE_TEXT


@pytest.mark.asyncio
async def test_foreign_and_missing_requests_look_the_same(chat, stranger):  # noqa: F811
    foreign = await _request(chat, owner=stranger)

    assert await chat(f"เพิ่มรูป {foreign}") == supplement.NOT_FOUND_TEXT
    assert await chat("เพิ่มรูป 999999999") == supplement.NOT_FOUND_TEXT
    assert await _draft_count(chat) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"status": RequestStatus.COMPLETED}, "CLOSED_TEXT"),
        ({"status": RequestStatus.REJECTED}, "CLOSED_TEXT"),
        ({"files": 3}, "NO_ROOM_TEXT"),
    ],
)
async def test_closed_or_full_requests_take_no_draft(chat, values, expected):  # noqa: F811
    request_id = await _request(chat, **values)

    assert await chat(f"เพิ่มรูป {request_id}") == getattr(supplement, expected)
    assert await _draft_count(chat) == 0


@pytest.mark.asyncio
async def test_confirm_appends_once_and_changes_nothing_else(chat):  # noqa: F811
    target = await _request(chat, files=1, status=RequestStatus.IN_PROGRESS, assigned_agent_id=None)
    bystander = await _request(chat, files=1)
    before, untouched = await _get(chat, target), await _get(chat, bystander)

    start = await chat(f"เพิ่มรูป {target}")
    assert f"#{target}" in start and (await chat.row()).state == "review"
    media_id = await _media(chat)
    card = await _send(chat, media_id)
    confirm = _buttons(card)[CONFIRM]
    assert f"#{target}" in card and "เลือกประเภทเรื่อง" not in card and "ตรวจสอบข้อมูล" not in card

    _, first = await _tap(chat, confirm)
    _, tapped_again = await _tap(chat, confirm)
    typed_again = await chat(CONFIRM)

    after = await _get(chat, target)
    assert first == tapped_again == typed_again and f"#{target}" in first
    assert after.attachments == [
        *before.attachments,
        {"id": media_id, "url": f"/api/v1/media/{media_id}", "name": "evidence.jpg"},
    ]
    assert (after.status, after.assigned_agent_id) == (RequestStatus.IN_PROGRESS, None)
    assert after.details["source"] == "LINE chat"
    [entry] = after.details["supplements"]
    assert entry["media_ids"] == [media_id] and entry["channel"] == "line" and entry["at"]
    assert entry["draft_id"] == (await chat.row()).draft_id
    assert entry["consent"] == {"version": CONSENT_VERSION, "action": CONFIRM, "at": entry["at"], "channel": "line"}
    same = await _get(chat, bystander)
    assert (same.attachments, same.details) == (untouched.attachments, untouched.details)
    assert (await chat.row()).state == "submitted"


@pytest.mark.asyncio
async def test_the_losing_confirm_of_a_race_appends_nothing(chat, monkeypatch):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    await _send(chat, await _media(chat))
    await _send(chat, await _media(chat))
    real = supplement._attach

    async def overtaken(*args, **kwargs):
        monkeypatch.setattr(supplement, "_attach", real)
        await chat(CONFIRM)  # the other delivery wins here
        return await real(*args, **kwargs)

    monkeypatch.setattr(supplement, "_attach", overtaken)

    assert await chat(CONFIRM) == ""

    saved = await _get(chat, target)
    assert len(saved.attachments) == 2 and len(saved.details["supplements"]) == 1


@pytest.mark.asyncio
async def test_existing_files_count_against_three(chat):  # noqa: F811
    target = await _request(chat, files=2)
    await chat(f"เพิ่มรูป {target}")

    replies = await asyncio.gather(*[_send(chat, await _media(chat)) for _ in range(3)])

    assert len(await _draft_photos(chat)) == 1
    assert sum(reply.startswith(supplement.EXCESS_TEXT) for reply in replies) == 2
    await chat(CONFIRM)
    assert len((await _get(chat, target)).attachments) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [0, 2])
async def test_photos_sent_beforehand_are_preloaded_up_to_the_room(chat, files):  # noqa: F811
    target = await _request(chat, files=files)
    early = [await _media(chat), await _media(chat)]
    for media_id in early:
        await pre_intake_photo_buffer.add_photo(f"user:{chat.owner_id}", media_id)

    reply = await chat(f"เพิ่มรูป {target}")

    room = 3 - files
    assert await _draft_photos(chat) == early[:room]
    assert f"รูปใหม่ {min(room, 2)} รูป" in reply
    assert reply.startswith(supplement.LEFT_OUT_TEXT) == (room < 2)
    assert await pre_intake_photo_buffer.list_photos(f"user:{chat.owner_id}") == []
    assert len((await _get(chat, target)).attachments) == files


@pytest.mark.asyncio
async def test_confirm_needs_a_photo(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")

    assert (await chat(CONFIRM)).startswith(supplement.EMPTY_TEXT)
    assert (await chat.row()).state == "review"
    assert "supplements" not in (await _get(chat, target)).details


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["closed", "reassigned"])
async def test_the_target_is_checked_again_at_save(chat, stranger, change):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    await _send(chat, await _media(chat))
    values = {"status": RequestStatus.COMPLETED} if change == "closed" else {"user_id": stranger}
    await _change(chat, target, **values)

    reply = await chat(CONFIRM)

    assert reply == (supplement.CLOSED_TEXT if change == "closed" else supplement.NOT_FOUND_TEXT)
    assert (await _get(chat, target)).attachments == []
    assert (await chat.row()).state == "cancelled"


@pytest.mark.asyncio
async def test_files_added_elsewhere_block_the_save_until_a_photo_is_removed(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    keep = await _media(chat)
    await _send(chat, keep)
    await _send(chat, await _media(chat))
    await _change(chat, target, attachments=_attached(2))

    blocked = await chat(CONFIRM)

    assert blocked.startswith(supplement.OVER_TEXT) and len(await _draft_photos(chat)) == 2
    assert len((await _get(chat, target)).attachments) == 2
    await chat("ลบรูปล่าสุด")
    await chat(CONFIRM)
    assert [item["id"] for item in (await _get(chat, target)).attachments][-1] == keep


@pytest.mark.asyncio
async def test_a_request_filled_elsewhere_closes_the_draft(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    await _send(chat, await _media(chat))
    await _change(chat, target, attachments=_attached(3))

    assert await chat(CONFIRM) == supplement.NO_ROOM_TEXT
    assert (await chat.row()).state == "cancelled"


@pytest.mark.asyncio
async def test_a_missing_photo_is_dropped_before_saving(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    good = await _media(chat)
    await _send(chat, good)
    await _send(chat, str(uuid.uuid4()))

    reply = await chat(CONFIRM)

    assert reply.startswith(routing.PHOTOS_GONE_TEXT)
    assert await _draft_photos(chat) == [good]
    assert (await _get(chat, target)).attachments == []


@pytest.mark.asyncio
async def test_cancel_drops_the_draft_only(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    await _send(chat, await _media(chat))

    assert await chat("ยกเลิก") == supplement.CANCELLED_TEXT

    assert ((await chat.row()).state, (await chat.row()).answers) == ("cancelled", [])
    assert (await _get(chat, target)).attachments == []


@pytest.mark.asyncio
async def test_other_messages_pass_through_an_open_supplement(chat):  # noqa: F811
    target, other = await _request(chat), await _request(chat)
    await chat(f"เพิ่มรูป {target}")

    for text in ("สวัสดี", "สถานะ", "เจ้าหน้าที่"):
        assert await chat(text) is None
    for text in ("แจ้งเรื่อง", "เพิ่มรูป", f"เพิ่มรูป {other}"):
        reply = await chat(text)
        assert reply.startswith(supplement.ACTIVE_TEXT) and f"#{target}" in reply
    assert (await _send(chat, message_type="sticker")).startswith(routing.ONLY_PHOTOS_TEXT)


@pytest.mark.asyncio
async def test_an_open_intake_draft_keeps_its_photos(chat):  # noqa: F811
    target = await _request(chat)
    await _fill(chat, until="firstname")

    for text in ("เพิ่มรูป", f"เพิ่มรูป {target}"):
        reply = await chat(text)
        assert reply.startswith(routing.PHOTOS_TO_DRAFT_TEXT) and "กรุณาพิมพ์ชื่อ" in reply
    assert "firstname" not in dict((await chat.row()).answers)
    assert await _draft_count(chat) == 1


@pytest.mark.asyncio
async def test_staff_pause_and_resume(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    async with chat.sessions() as db:
        await pause_open_draft(db, owner_id=chat.owner_id, channel="line", now=datetime.now(timezone.utc))
        await db.commit()

    assert await chat("สวัสดี") is None
    assert (await _send(chat)).startswith(routing.PAUSED_PHOTO_TEXT)
    offer = await chat("เพิ่มรูป")
    assert f"#{target}" in offer and (await chat.row()).state == "paused"
    _, resumed = await _tap(chat, _buttons(offer)["ทำต่อ"])

    assert resumed.startswith(supplement.RESUMED_TEXT) and (await chat.row()).state == "review"


@pytest.mark.asyncio
async def test_an_idle_supplement_expires(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    async with chat.sessions() as db:
        await db.execute(
            update(ChatIntakeDraft)
            .where(ChatIntakeDraft.owner_id == chat.owner_id)
            .values(idle_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        )
        await db.commit()

    assert await chat(CONFIRM) is None
    assert (await chat.row()).state == "expired"


@pytest.mark.asyncio
async def test_a_redelivered_start_does_not_reopen_a_cancelled_draft(chat):  # noqa: F811
    target = await _request(chat)
    event_id = uuid.uuid4().hex

    async def deliver() -> str | None:
        async with chat.sessions() as db:
            user = await db.get(User, chat.owner_id)
            reply = await routing.route_intake_text(db, user=user, text=f"เพิ่มรูป {target}", event_id=event_id)
            await db.commit()
            return reply

    assert await deliver()
    await chat("ยกเลิก")

    assert await deliver() == ""
    assert await _draft_count(chat) == 1


@pytest.mark.asyncio
async def test_the_submission_receipt_offers_more_photos(chat):  # noqa: F811
    await _fill(chat)
    receipt = await chat("ยืนยันส่งเรื่อง")

    [offer] = [item.action.text for item in receipt.quick if item.action.label == "เพิ่มรูป"]

    assert "รูปใหม่ 0 รูป" in await chat(offer)


@pytest.mark.asyncio
async def test_the_confirmation_shows_the_consent_sentence(chat):  # noqa: F811
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")

    reply = await _send(chat, await _media(chat))

    assert CONSENT_TEXT in reply
    assert CONSENT_TEXT in json.dumps(reply.bubble, ensure_ascii=False)


_REFUSED = {
    "closed": ({"status": RequestStatus.COMPLETED}, supplement.CLOSED_TEXT),
    "full": ({"attachments": _attached(3)}, supplement.NO_ROOM_TEXT),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _REFUSED)
@pytest.mark.parametrize("action", ["photo", "sticker", CONFIRM, "เพิ่มรูป", "แจ้งเรื่อง", "ลบรูปล่าสุด"])
async def test_a_target_that_stops_taking_photos_ends_an_empty_draft(chat, change, action):  # noqa: F811
    values, told = _REFUSED[change]
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    await _change(chat, target, **values)

    if action == "photo":
        reply = await _send(chat, await _media(chat))
    elif action == "sticker":
        reply = await _send(chat, message_type="sticker")
    else:
        reply = await chat(action)

    assert reply == told
    assert ((await chat.row()).state, (await chat.row()).answers) == ("cancelled", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _REFUSED)
async def test_an_old_button_on_a_refused_target_ends_the_draft(chat, change):  # noqa: F811
    values, told = _REFUSED[change]
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    old = await _send(chat, await _media(chat))
    await _send(chat, await _media(chat))
    await _change(chat, target, **values)

    _, reply = await _tap(chat, _buttons(old)[CONFIRM])

    assert reply == told
    assert (await chat.row()).state == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _REFUSED)
async def test_resuming_onto_a_refused_target_ends_the_draft(chat, change):  # noqa: F811
    values, told = _REFUSED[change]
    target = await _request(chat)
    await chat(f"เพิ่มรูป {target}")
    async with chat.sessions() as db:
        await pause_open_draft(db, owner_id=chat.owner_id, channel="line", now=datetime.now(timezone.utc))
        await db.commit()
    await _change(chat, target, **values)

    assert await chat("สวัสดี") is None
    assert await chat("เริ่มแจ้งเรื่อง") == told
    assert (await chat.row()).state == "cancelled"
