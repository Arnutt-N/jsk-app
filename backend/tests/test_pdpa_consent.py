"""The editable PDPA sentence: every consent records the version the citizen saw."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.api.deps import get_current_user
from app.api.v1.endpoints import liff
from app.db.session import get_db
from app.main import app
from app.models import ChatIntakeDraft
from app.models.audit_log import AuditLog
from app.models.debt_mediation import DebtMediationRequest
from app.models.service_request import ServiceRequest
from app.models.system_setting import SystemSetting
from app.models.user import UserRole
from app.services import consent_text
from app.services.chat_intake.submission import CONSENT_FIELD
from tests.test_chat_intake_cards import _buttons, _tap
from tests.test_chat_intake_flow import _fill, chat  # noqa: F401
from tests.test_chat_intake_photos import _empty_buffer, _send  # noqa: F401
from tests.test_chat_intake_storage import draft_sessions  # noqa: F401
from tests.test_chat_intake_submission import _media
from tests.test_chat_intake_supplement import CONFIRM, _get, _no_leftover_media, _request  # noqa: F401

SUBMIT = "ยืนยันส่งเรื่อง"
EDITED = "ข้อความยินยอมฉบับแก้ไข สำหรับทดสอบ"
EDITED_VERSION = consent_text.consent_for(EDITED).version


@pytest_asyncio.fixture(autouse=True)
async def _default_text(chat):  # noqa: F811
    async def wipe():
        async with chat.sessions() as db:
            await db.execute(delete(SystemSetting).where(SystemSetting.key == consent_text.SETTING_KEY))
            await db.commit()

    await wipe()
    yield
    await wipe()


async def _edit(say, text: str) -> None:
    async with say.sessions() as db:
        await consent_text.save_text(db, text)


async def _requests(say) -> list[ServiceRequest]:
    async with say.sessions() as db:
        query = select(ServiceRequest).where(ServiceRequest.user_id == say.owner_id)
        return list((await db.execute(query)).scalars().all())


def test_the_default_and_each_edit_have_their_own_version():
    default = consent_text.consent_for(consent_text.DEFAULT_TEXT)

    assert default.version == consent_text.DEFAULT_VERSION != consent_text.FIRST_VERSION
    assert EDITED_VERSION.startswith("pdpa-") and len(EDITED_VERSION) == 17
    assert consent_text.consent_for(EDITED + " อีก").version != EDITED_VERSION


@pytest.mark.asyncio
async def test_review_shows_the_saved_text_and_the_request_records_its_version(chat):  # noqa: F811
    await _edit(chat, EDITED)

    review = await _fill(chat)
    assert EDITED in review and consent_text.DEFAULT_TEXT not in review
    assert "เลขติดตาม" in await chat(SUBMIT)

    [saved] = await _requests(chat)
    assert saved.details["consent"]["version"] == EDITED_VERSION


@pytest.mark.asyncio
async def test_text_changed_after_review_shows_it_again_before_saving(chat):  # noqa: F811
    old_review = await _fill(chat)
    old_button = _buttons(old_review)[SUBMIT]
    await _edit(chat, EDITED)

    again = await chat(SUBMIT)

    assert EDITED in again and "เลขติดตาม" not in again
    assert await _requests(chat) == []
    assert (await _tap(chat, old_button))[0] == "กดปุ่มเดิม"
    assert await _requests(chat) == []

    assert "เลขติดตาม" in await chat(SUBMIT)
    [saved] = await _requests(chat)
    assert saved.details["consent"]["version"] == EDITED_VERSION


@pytest.mark.asyncio
async def test_reverting_to_the_default_also_shows_the_review_again(chat):  # noqa: F811
    await _edit(chat, EDITED)
    await _fill(chat)
    await _edit(chat, consent_text.DEFAULT_TEXT)

    again = await chat(SUBMIT)
    assert consent_text.DEFAULT_TEXT in again and await _requests(chat) == []

    await chat(SUBMIT)
    [saved] = await _requests(chat)
    assert saved.details["consent"]["version"] == consent_text.DEFAULT_VERSION


@pytest.mark.asyncio
async def test_a_draft_that_saw_the_earlier_default_is_asked_again(chat):  # noqa: F811
    await _fill(chat)
    async with chat.sessions() as db:
        row = await db.get(ChatIntakeDraft, (await chat.row()).id)
        row.answers = [pair for pair in row.answers if pair[0] != CONSENT_FIELD]
        await db.commit()

    again = await chat(SUBMIT)

    assert consent_text.DEFAULT_TEXT in again and await _requests(chat) == []
    await chat(SUBMIT)
    [saved] = await _requests(chat)
    assert saved.details["consent"]["version"] == consent_text.DEFAULT_VERSION


@pytest.mark.asyncio
async def test_adding_photos_shows_changed_text_again_and_records_it(chat):  # noqa: F811
    request_id = await _request(chat)
    await chat(f"เพิ่มรูป {request_id}")
    card = await _send(chat, await _media(chat))
    assert consent_text.DEFAULT_TEXT in card
    await _edit(chat, EDITED)

    again = await chat(CONFIRM)

    assert EDITED in again
    assert (await _get(chat, request_id)).attachments == []

    await chat(CONFIRM)
    stored = await _get(chat, request_id)
    assert stored.details["supplements"][0]["consent"]["version"] == EDITED_VERSION


@pytest_asyncio.fixture
async def api(chat, monkeypatch):  # noqa: F811
    actor = SimpleNamespace(id=chat.owner_id, role=UserRole.ADMIN)

    async def session():
        async with chat.sessions() as db:
            yield db

    async def anonymous(token):
        return ""

    monkeypatch.setattr(liff, "require_liff_identity", anonymous)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = session
    transport = httpx.ASGITransport(app=app)
    tag = uuid.uuid4().hex
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api/v1") as client:
        client.actor = actor
        client.tag = tag
        yield client
    app.dependency_overrides.pop(get_current_user)
    app.dependency_overrides.pop(get_db)
    async with chat.sessions() as db:
        await db.execute(delete(ServiceRequest).where(ServiceRequest.description == tag))
        await db.execute(delete(DebtMediationRequest).where(DebtMediationRequest.counterparty_name == tag))
        await db.execute(delete(AuditLog).where(AuditLog.admin_id == chat.owner_id))
        await db.commit()


@pytest.mark.asyncio
async def test_liff_reads_the_current_text(api, chat):  # noqa: F811
    assert (await api.get("/liff/consent")).json() == {
        "text": consent_text.DEFAULT_TEXT,
        "version": consent_text.DEFAULT_VERSION,
    }
    await _edit(chat, EDITED)

    assert (await api.get("/liff/consent")).json() == {"text": EDITED, "version": EDITED_VERSION}


@pytest.mark.asyncio
async def test_liff_service_request_records_the_version_sent(api, chat):  # noqa: F811
    body = {"description": api.tag, "consent_version": EDITED_VERSION}
    headers = {"x-submission-id": api.tag}

    created = await api.post("/liff/service-requests", json=body, headers=headers)
    replayed = await api.post(
        "/liff/service-requests", json={**body, "consent_version": "liff-pdpa-1"}, headers=headers
    )

    assert (created.status_code, replayed.status_code) == (201, 201)
    assert replayed.json()["id"] == created.json()["id"]
    async with chat.sessions() as db:
        saved = await db.get(ServiceRequest, created.json()["id"])
    assert saved.details["consent"]["version"] == EDITED_VERSION
    assert saved.details["consent"]["channel"] == "LIFF"


@pytest.mark.asyncio
async def test_old_liff_clients_still_submit_and_bad_versions_are_refused(api, chat):  # noqa: F811
    old = await api.post("/liff/service-requests", json={"description": api.tag})
    bad = await api.post("/liff/service-requests", json={"description": api.tag, "consent_version": "x" * 20})

    assert (old.status_code, bad.status_code) == (201, 422)
    async with chat.sessions() as db:
        saved = await db.get(ServiceRequest, old.json()["id"])
    assert "consent" not in saved.details


@pytest.mark.asyncio
@pytest.mark.parametrize("version", consent_text.BUILTIN_VERSIONS)
async def test_liff_takes_every_shipped_default_version(api, chat, version):  # noqa: F811
    body = {"description": api.tag, "consent_version": version}

    response = await api.post("/liff/service-requests", json=body)

    assert response.status_code == 201
    async with chat.sessions() as db:
        saved = await db.get(ServiceRequest, response.json()["id"])
    assert saved.details["consent"]["version"] == version


@pytest.mark.asyncio
async def test_liff_debt_mediation_records_the_version_sent(api, chat):  # noqa: F811
    response = await api.post("/liff/debt-mediation", json={
        "submitter_type": "CREDITOR",
        "full_name": "ผู้ทดสอบ",
        "phone_number": "0812345678",
        "province": "สกลนคร",
        "debt_amount": "1000",
        "debt_type": "FORMAL",
        "counterparty_name": api.tag,
        "issue_category": "ลูกหนี้หลบหนีหนี้",
        "consent_version": EDITED_VERSION,
    })

    assert response.status_code == 201
    async with chat.sessions() as db:
        saved = await db.get(DebtMediationRequest, response.json()["id"])
    assert saved.details["consent"]["version"] == EDITED_VERSION


@pytest.mark.asyncio
async def test_editing_keeps_old_and_new_text_in_the_audit_log(api, chat):  # noqa: F811
    response = await api.put("/admin/settings/pdpa-consent", json={"text": f"  {EDITED}\r\n"})

    assert response.status_code == 200
    assert response.json()["version"] == EDITED_VERSION
    assert (await api.get("/admin/settings/pdpa-consent")).json()["text"] == EDITED
    async with chat.sessions() as db:
        [audit] = (await db.execute(select(AuditLog).where(AuditLog.admin_id == chat.owner_id))).scalars().all()
    assert audit.action == "update_pdpa_consent"
    assert audit.details == {
        "old_text": consent_text.DEFAULT_TEXT,
        "old_version": consent_text.DEFAULT_VERSION,
        "new_text": EDITED,
        "new_version": EDITED_VERSION,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "   ", "ก" * 1001])
async def test_blank_or_oversized_text_is_refused(api, text):
    assert (await api.put("/admin/settings/pdpa-consent", json={"text": text})).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.AGENT, UserRole.VIEWER])
async def test_only_settings_editors_may_change_the_text(api, role):
    api.actor.role = role

    assert (await api.put("/admin/settings/pdpa-consent", json={"text": EDITED})).status_code == 403


@pytest.mark.asyncio
async def test_the_generic_settings_endpoint_cannot_bypass_the_audit(api):
    response = await api.post(
        "/admin/settings", json={"key": consent_text.SETTING_KEY, "value": EDITED}
    )

    assert response.status_code == 400
    assert (await api.get("/liff/consent")).json()["version"] == consent_text.DEFAULT_VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize("redraw", ["แก้ไข", "แจ้งเรื่อง"])
async def test_a_redrawn_review_with_new_text_expires_the_old_card(chat, redraw):  # noqa: F811
    old_card = await _fill(chat)
    await _edit(chat, EDITED)
    new_card = await chat(redraw)
    assert EDITED in new_card

    said, _ = await _tap(chat, _buttons(old_card)[SUBMIT])

    assert said == "กดปุ่มเดิม"
    assert await _requests(chat) == []

    _, receipt = await _tap(chat, _buttons(new_card)[SUBMIT])
    assert "เลขติดตาม" in receipt
    [saved] = await _requests(chat)
    assert saved.details["consent"]["version"] == EDITED_VERSION


@pytest.mark.asyncio
async def test_the_old_card_stays_expired_when_the_new_review_never_arrives(chat):  # noqa: F811
    old_card = await _fill(chat)
    await _edit(chat, EDITED)
    await chat("แก้ไข")  # Committed, but the reply is lost.

    _, shown_again = await _tap(chat, _buttons(old_card)[SUBMIT])

    assert EDITED in shown_again and await _requests(chat) == []
    await _tap(chat, _buttons(shown_again)[SUBMIT])
    [saved] = await _requests(chat)
    assert saved.details["consent"]["version"] == EDITED_VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [True, False])
async def test_a_redrawn_photo_card_with_new_text_expires_the_old_card(chat, delivered):  # noqa: F811
    request_id = await _request(chat)
    await chat(f"เพิ่มรูป {request_id}")
    old_card = await _send(chat, await _media(chat))
    await _edit(chat, EDITED)
    new_card = await chat("แจ้งเรื่อง")
    assert EDITED in new_card

    said, shown_again = await _tap(chat, _buttons(old_card)[CONFIRM])

    assert said == "กดปุ่มเดิม"
    assert (await _get(chat, request_id)).attachments == []

    await _tap(chat, _buttons(new_card if delivered else shown_again)[CONFIRM])
    stored = await _get(chat, request_id)
    assert stored.details["supplements"][0]["consent"]["version"] == EDITED_VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["ยินยอม\x00", "\u200b\u200b", "\u2060 \ufeff\u200d\u00ad", "\u3164\u115f\u2800", "\ufe0f\u034f"],
)
async def test_text_that_cannot_be_stored_or_seen_is_refused(api, text):
    assert (await api.put("/admin/settings/pdpa-consent", json={"text": text})).status_code == 422
    assert (await api.get("/liff/consent")).json()["version"] == consent_text.DEFAULT_VERSION


@pytest.mark.asyncio
async def test_zero_width_breaks_inside_real_text_are_kept(api):
    text = "ข้อมูล\u200bของท่าน"

    response = await api.put("/admin/settings/pdpa-consent", json={"text": text})

    assert response.json()["text"] == text
