import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.geography import District, Province, SubDistrict
from app.models.taxonomy import TaxonomyCategory, TaxonomyTopic
from app.schemas.service_request_liff import ServiceRequestCreate

# ponytail: mirror frontend/lib/constants/{prefixes,agencies}.ts until LIFF serves these choices.
PREFIXES = ("นาย", "นาง", "นางสาว", "เด็กชาย", "เด็กหญิง", "พระ", "อื่นๆ")
AGENCY_LABELS = {
    "ศูนย์ยุติธรรมชุมชน": "ศูนย์ยุติธรรมชุมชน",
    "ศูนย์ดำรงธรรม": "ศูนย์ดำรงธรรม",
    "สถานีตำรวจภูธร": "สถานีตำรวจภูธร",
    "ผู้นำชุมชนและจิตอาสา": "กำนัน ผู้ใหญ่บ้าน จิตอาสา ผู้นำชุมชน",
}

_PHONE_SEPARATORS = re.compile(r"[-\s]")
_PHONE_DIGITS = re.compile(r"[0-9]{9,15}")
# Native input[type=email] syntax used by the LIFF forms with browser validation.
_EMAIL_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_EMAIL = re.compile(
    rf"[a-z0-9.!#$%&'*+/=?^_`{{|}}~-]+@{_EMAIL_LABEL}(?:\.{_EMAIL_LABEL})*",
    re.ASCII | re.IGNORECASE,
)
_CATALOG_LABEL_MAX_LENGTH = 100
_CatalogId = Annotated[int, Field(gt=0, le=2**31 - 1)]
_MediaId = Annotated[UUID, Field(strict=False)]


def normalize_phone(value: str) -> str | None:
    compact = _PHONE_SEPARATORS.sub("", value)
    digits = "0" + compact[3:] if compact.startswith("+66") else compact.removeprefix("+")
    return digits if _PHONE_DIGITS.fullmatch(digits) else None


def is_email(value: str) -> bool:
    return _EMAIL.fullmatch(value) is not None


def max_length_of(model: type[BaseModel], field: str) -> int:
    return next(rule.max_length for rule in model.model_fields[field].metadata if hasattr(rule, "max_length"))


class ChatIntakeValidationError(ValueError):
    def __init__(self, field_errors: Mapping[str, str]) -> None:
        self.field_errors = dict(field_errors)
        super().__init__("Invalid chat intake answers")


class ChatIntakeDraft(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True,
        str_strip_whitespace=True,
    )

    topic_category_id: _CatalogId
    topic_subcategory_id: _CatalogId
    description: str = Field(min_length=1, max_length=5000)
    agency: str = Field(min_length=1, max_length=200)
    province_id: _CatalogId
    district_id: _CatalogId
    sub_district_id: _CatalogId
    prefix: str = Field(min_length=1, max_length=20)
    firstname: str = Field(min_length=1, max_length=100)
    lastname: str = Field(min_length=1, max_length=100)
    phone_number: str = Field(min_length=1, max_length=20)
    email: str | None = Field(default=None, max_length=254)
    media_ids: tuple[_MediaId, ...] = Field(default=(), max_length=3, strict=False)

    @classmethod
    def from_answers(cls, answers: object) -> "ChatIntakeDraft":
        try:
            return cls.model_validate(dict(answers) if isinstance(answers, Mapping) else answers)
        except ValidationError as error:
            field_errors: dict[str, str] = {}
            for item in error.errors(include_input=False, include_context=False):
                path = item["loc"]
                field = path[0] if path else None
                key = field if isinstance(field, str) and field in cls.model_fields else "__root__"
                field_errors[key] = item["type"]
        raise ChatIntakeValidationError(field_errors)

    @field_validator("prefix", "agency")
    @classmethod
    def _check_choice(cls, value: str, info: ValidationInfo) -> str:
        choices = PREFIXES if info.field_name == "prefix" else AGENCY_LABELS
        if value not in choices:
            raise PydanticCustomError("invalid_choice", "Select a listed option")
        return value

    @field_validator("phone_number")
    @classmethod
    def _normalize_phone(cls, value: str) -> str:
        digits = normalize_phone(value)
        if digits is None:
            raise PydanticCustomError("invalid_phone", "Enter a valid phone number")
        return digits

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str | None) -> str | None:
        if value and not is_email(value):
            raise PydanticCustomError("invalid_email", "Enter a valid email address")
        return value or None

    @field_validator("media_ids", mode="before")
    @classmethod
    def _check_media_sequence(cls, value: object) -> object:
        if not isinstance(value, (list, tuple)):
            raise PydanticCustomError("invalid_media_list", "Use an ordered list of media IDs")
        return value

    @field_validator("media_ids")
    @classmethod
    def _check_media_duplicates(cls, value: tuple[UUID, ...]) -> tuple[UUID, ...]:
        if len(value) != len(set(value)):
            raise PydanticCustomError("duplicate_media", "Media IDs must be distinct")
        return value


@dataclass(frozen=True)
class ResolvedChatIntake:
    request: ServiceRequestCreate
    # Ownership and eligibility still need checking in the submitting flow.
    media_ids: tuple[UUID, ...]


def _catalog_label(value: str | None, field: str) -> str:
    label = (value or "").strip()
    if not label or len(label) > _CATALOG_LABEL_MAX_LENGTH:
        raise ChatIntakeValidationError({field: "unavailable_choice"})
    return label


async def _resolve_topics(draft: ChatIntakeDraft, db: AsyncSession) -> tuple[str, str]:
    result = await db.execute(
        select(TaxonomyCategory.name, TaxonomyTopic.name)
        .select_from(TaxonomyCategory)
        .outerjoin(
            TaxonomyTopic,
            and_(
                TaxonomyTopic.category_id == TaxonomyCategory.id,
                TaxonomyTopic.id == draft.topic_subcategory_id,
                TaxonomyTopic.is_active.is_(True),
            ),
        )
        .where(TaxonomyCategory.id == draft.topic_category_id, TaxonomyCategory.is_active.is_(True))
    )
    category, topic = result.one_or_none() or (None, None)
    return (
        _catalog_label(category, "topic_category_id"),
        _catalog_label(topic, "topic_subcategory_id"),
    )


async def _resolve_location(draft: ChatIntakeDraft, db: AsyncSession) -> tuple[str, str, str]:
    result = await db.execute(
        select(Province.name_th, District.name_th, SubDistrict.name_th)
        .select_from(Province)
        .outerjoin(
            District,
            and_(District.province_id == Province.id, District.id == draft.district_id),
        )
        .outerjoin(
            SubDistrict,
            and_(SubDistrict.district_id == District.id, SubDistrict.id == draft.sub_district_id),
        )
        .where(Province.id == draft.province_id)
    )
    province, district, sub_district = result.one_or_none() or (None, None, None)
    return (
        _catalog_label(province, "province_id"),
        _catalog_label(district, "district_id"),
        _catalog_label(sub_district, "sub_district_id"),
    )


async def resolve_chat_intake(draft: ChatIntakeDraft, db: AsyncSession) -> ResolvedChatIntake:
    category, topic = await _resolve_topics(draft, db)
    province, district, sub_district = await _resolve_location(draft, db)
    return ResolvedChatIntake(
        request=ServiceRequestCreate(
            topic_category=category,
            topic_subcategory=topic,
            description=draft.description,
            agency=draft.agency,
            province=province,
            district=district,
            sub_district=sub_district,
            prefix=draft.prefix,
            firstname=draft.firstname,
            lastname=draft.lastname,
            phone_number=draft.phone_number,
            email=draft.email,
        ),
        media_ids=draft.media_ids,
    )
