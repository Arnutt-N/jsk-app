import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.service_request_liff import ServiceRequestCreate
from app.services.chat_intake.contract import (
    ChatIntakeDraft,
    ChatIntakeValidationError,
    resolve_chat_intake,
)

ANSWERS = {
    "topic_category_id": 7,
    "topic_subcategory_id": 8,
    "description": "  ต้องการคำปรึกษา\nเรื่องสัญญา  ",
    "agency": "ศูนย์ยุติธรรมชุมชน",
    "province_id": 9,
    "district_id": 10,
    "sub_district_id": 11,
    "prefix": " นาย ",
    "firstname": " สมมติ ",
    "lastname": " ตัวอย่าง ",
    "phone_number": " +66 81-000-0000 ",
}
TOPIC = ("ขอรับคำปรึกษากฎหมาย", "คดีแพ่ง")
LOCATION = ("จังหวัดตัวอย่าง", "อำเภอตัวอย่าง", "ตำบลตัวอย่าง")
MEDIA_IDS = tuple(UUID(int=i) for i in range(1, 4))
_REPO_ROOT = Path(__file__).resolve().parents[2]
_FRONTEND_ROOT = _REPO_ROOT / "frontend"
_SHARED_FORM_FIXTURE = _FRONTEND_ROOT / "lib" / "liff" / "__tests__" / "standard-intake.json"


def _frontend_const_values(path: Path, name: str) -> frozenset[str]:
    source = path.read_text(encoding="utf-8")
    match = re.search(rf"export const {name} = \[(.*?)\] as const", source, re.DOTALL)
    assert match, f"{name} not found in {path}"
    values = r"\bvalue:\s*'([^']+)'" if name == "AGENCIES" else r"'([^']+)'"
    return frozenset(re.findall(values, match.group(1)))


@pytest.mark.skipif(not _FRONTEND_ROOT.exists(), reason="frontend sources not present in this checkout")
def test_backend_choices_match_frontend_constants() -> None:
    from app.services.chat_intake.contract import AGENCY_LABELS, PREFIXES

    agencies = _frontend_const_values(_FRONTEND_ROOT / "lib" / "constants" / "agencies.ts", "AGENCIES")
    prefixes = _frontend_const_values(_FRONTEND_ROOT / "lib" / "constants" / "prefixes.ts", "NAME_PREFIXES")

    assert frozenset(AGENCY_LABELS) == agencies
    assert frozenset(PREFIXES) == prefixes


@pytest.mark.skipif(not _FRONTEND_ROOT.exists(), reason="frontend sources not present in this checkout")
def test_privacy_sentence_and_link_match_frontend() -> None:
    from app.services.chat_intake.cards import PRIVACY_NOTICE_URL
    from app.services.consent_text import DEFAULT_TEXT, DEFAULT_VERSION

    notice = (_FRONTEND_ROOT / "components" / "liff" / "PrivacyNotice.tsx").read_text(encoding="utf-8")
    hook = (_FRONTEND_ROOT / "hooks" / "useConsentText.ts").read_text(encoding="utf-8")

    assert f"PRIVACY_NOTICE_URL = '{PRIVACY_NOTICE_URL}'" in notice
    assert f"text: '{DEFAULT_TEXT}'" in hook and f"version: '{DEFAULT_VERSION}'" in hook


@pytest.mark.asyncio
async def test_shared_standard_form_fixture_resolves_to_liff_payload() -> None:
    if not _SHARED_FORM_FIXTURE.exists():
        pytest.skip("shared frontend fixture not present in this checkout")
    fixture = json.loads(_SHARED_FORM_FIXTURE.read_text(encoding="utf-8"))
    form_payload = ServiceRequestCreate.model_validate(fixture)

    catalog_ids = {
        "topic_category_id": 7,
        "topic_subcategory_id": 8,
        "province_id": 9,
        "district_id": 10,
        "sub_district_id": 11,
    }
    text_fields = ("description", "agency", "prefix", "firstname", "lastname", "phone_number", "email")
    draft = ChatIntakeDraft.from_answers({
        **catalog_ids,
        **{field: fixture[field] for field in text_fields},
    })
    resolved = await resolve_chat_intake(draft, catalog_session(
        (fixture["topic_category"], fixture["topic_subcategory"]),
        (fixture["province"], fixture["district"], fixture["sub_district"]),
    ))

    assert resolved.request == form_payload


def catalog_session(
    topic: tuple[str, str | None] | None = TOPIC,
    location: tuple[str, str | None, str | None] | None = LOCATION,
) -> AsyncSession:
    def execute(statement: object) -> Mock:
        table = statement.get_final_froms()[0].left
        while hasattr(table, "left"):
            table = table.left
        return Mock(one_or_none=Mock(return_value={
            "taxonomy_categories": topic,
            "provinces": location,
        }[table.name]))

    return AsyncMock(spec=AsyncSession, execute=AsyncMock(side_effect=execute))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("form_agency", "form_email"),
    [
        pytest.param("ศูนย์ยุติธรรมชุมชน", "", id="service-request"),
        pytest.param("ผู้นำชุมชนและจิตอาสา", "fixture+tag@example.test", id="request-v2"),
        pytest.param("สถานีตำรวจภูธร", "fixture@example.test", id="service-request-single"),
    ],
)
async def test_resolved_fields_match_form_body(form_agency: str, form_email: str) -> None:
    draft = ChatIntakeDraft.from_answers({
        **ANSWERS, "agency": f" {form_agency} ", "email": f" {form_email} "
    })
    resolved = await resolve_chat_intake(draft, catalog_session())

    form_payload = ServiceRequestCreate(
        topic_category=TOPIC[0],
        topic_subcategory=TOPIC[1],
        description="ต้องการคำปรึกษา\nเรื่องสัญญา",
        agency=form_agency,
        province=LOCATION[0],
        district=LOCATION[1],
        sub_district=LOCATION[2],
        prefix="นาย",
        firstname="สมมติ",
        lastname="ตัวอย่าง",
        phone_number="0810000000",
        email=form_email or None,
    )
    assert resolved.request == form_payload
    assert resolved.media_ids == ()


@pytest.mark.parametrize("field", sorted(ANSWERS))
def test_each_standard_answer_is_required(field: str) -> None:
    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({k: v for k, v in ANSWERS.items() if k != field})

    assert set(error.value.field_errors) == {field}


@pytest.mark.parametrize("field", ["agency", "prefix", "firstname", "lastname", "description"])
def test_required_text_cannot_be_blank(field: str) -> None:
    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({**ANSWERS, field: " \t\n "})

    assert set(error.value.field_errors) == {field}


@pytest.mark.parametrize(("field", "limit"), [("description", 5000), ("firstname", 100), ("lastname", 100)])
def test_length_checks_use_trimmed_text(field: str, limit: int) -> None:
    text = "ก" * limit
    draft = ChatIntakeDraft.from_answers({**ANSWERS, field: f" {text} "})
    assert getattr(draft, field) == text

    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({**ANSWERS, field: f" {text}ข "})

    assert set(error.value.field_errors) == {field}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  021234567  ", "021234567"),
        (" +66 81-000-0000 ", "0810000000"),
        ("+1 234-567-8901", "12345678901"),
        ("01234 56789 01234  -", "012345678901234"),
    ],
)
def test_phone_normalizes_like_liff(raw: str, expected: str) -> None:
    assert ChatIntakeDraft.from_answers({**ANSWERS, "phone_number": raw}).phone_number == expected


@pytest.mark.parametrize(
    "raw",
    ["", "08100000", "0123456789012345", "0810000000ext", "๐๘๑๐๐๐๐๐๐๐", "0" + "-" * 12 + "12345678", 810000000],
)
def test_malformed_phone_is_field_error(raw: str | int) -> None:
    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({**ANSWERS, "phone_number": raw})

    assert set(error.value.field_errors) == {"phone_number"}


def test_email_uses_native_form_syntax_and_trimmed_cap() -> None:
    email = "a" * 239 + "@example.testxx"
    assert len(email) == 254
    draft = ChatIntakeDraft.from_answers({**ANSWERS, "email": f" {email} "})
    assert draft.email == email
    assert ChatIntakeDraft.from_answers({**ANSWERS, "email": " "}).email is None

    for bad_email in (f"a{email}", "bad example.test", "x@-example.test"):
        with pytest.raises(ChatIntakeValidationError) as error:
            ChatIntakeDraft.from_answers({**ANSWERS, "email": bad_email})
        assert set(error.value.field_errors) == {"email"}


@pytest.mark.parametrize(
    ("field", "raw"),
    [
        ("topic_category_id", "ขอรับคำปรึกษากฎหมาย"),
        ("province_id", "9"),
        ("district_id", True),
        ("sub_district_id", 0),
        ("topic_subcategory_id", 2**31),
        ("prefix", "ศาสตราจารย์"),
        ("agency", "หน่วยงานนอกตัวเลือก"),
    ],
)
def test_only_valid_selection_shapes_enter_draft(field: str, raw: object) -> None:
    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({**ANSWERS, field: raw})

    assert set(error.value.field_errors) == {field}


@pytest.mark.asyncio
async def test_resolution_uses_current_labels_each_time() -> None:
    draft = ChatIntakeDraft.from_answers(ANSWERS)
    first = await resolve_chat_intake(draft, catalog_session())
    renamed = await resolve_chat_intake(
        draft, catalog_session(("หมวดปัจจุบัน", "หัวข้อปัจจุบัน"), ("จังหวัดใหม่", "อำเภอใหม่", "ตำบลใหม่"))
    )

    assert first.request.topic_category == TOPIC[0]
    assert renamed.request.topic_category == "หมวดปัจจุบัน"
    assert renamed.request.topic_subcategory == "หัวข้อปัจจุบัน"
    assert (renamed.request.province, renamed.request.district, renamed.request.sub_district) == (
        "จังหวัดใหม่", "อำเภอใหม่", "ตำบลใหม่"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topic", "location", "field"),
    [
        (None, LOCATION, "topic_category_id"),
        ((TOPIC[0], None), LOCATION, "topic_subcategory_id"),
        (TOPIC, None, "province_id"),
        (TOPIC, (LOCATION[0], None, None), "district_id"),
        (TOPIC, (LOCATION[0], LOCATION[1], None), "sub_district_id"),
        (("ก" * 101, TOPIC[1]), LOCATION, "topic_category_id"),
        ((" ", TOPIC[1]), LOCATION, "topic_category_id"),
    ],
)
async def test_unavailable_or_unstorable_catalog_choice_is_field_error(
    topic: tuple[str, str | None] | None,
    location: tuple[str, str | None, str | None] | None,
    field: str,
) -> None:
    draft = ChatIntakeDraft.from_answers(ANSWERS)

    with pytest.raises(ChatIntakeValidationError) as error:
        await resolve_chat_intake(draft, catalog_session(topic, location))

    assert set(error.value.field_errors) == {field}


@pytest.mark.asyncio
async def test_media_ids_keep_order_without_creating_liff_attachments() -> None:
    ids = [str(ref) for ref in reversed(MEDIA_IDS)]
    draft = ChatIntakeDraft.from_answers({**ANSWERS, "media_ids": ids})
    ids.clear()
    with pytest.raises(ValueError):
        draft.media_ids = ()

    resolved = await resolve_chat_intake(draft, catalog_session())
    assert resolved.media_ids == MEDIA_IDS[::-1]
    assert resolved.request.attachments == []
    assert resolved.request.line_user_id is None


@pytest.mark.parametrize(
    "media_ids",
    [
        [*MEDIA_IDS, UUID(int=4)],
        [MEDIA_IDS[0], str(MEDIA_IDS[0])],
        ["https://example.test/file"],
        {"id": str(MEDIA_IDS[0])},
        set(MEDIA_IDS),
    ],
)
def test_invalid_media_references_are_field_errors(media_ids: object) -> None:
    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({**ANSWERS, "media_ids": media_ids})

    assert set(error.value.field_errors) == {"media_ids"}


def test_errors_omit_answers_and_unknown_field_names() -> None:
    with pytest.raises(ChatIntakeValidationError) as error:
        ChatIntakeDraft.from_answers({
            **ANSWERS,
            "phone_number": "SYNTHETIC-INVALID-PHONE",
            "line_user_id": "SYNTHETIC-UNTRUSTED-USER",
            "SYNTHETIC-UNTRUSTED-KEY": "SYNTHETIC-INVALID-KEY-VALUE",
        })

    assert set(error.value.field_errors) == {"phone_number", "__root__"}
    assert "SYNTHETIC" not in repr(error.value.field_errors)
    assert "SYNTHETIC" not in repr(error.value)


def test_liff_schema_still_accepts_anonymous_tip() -> None:
    tip = ServiceRequestCreate(
        topic_category="แจ้งเบาะแสยาเสพติด",
        description="ข้อความทดสอบแบบไม่ระบุชื่อ",
    )
    assert (tip.prefix, tip.firstname, tip.lastname, tip.phone_number) == (None,) * 4
