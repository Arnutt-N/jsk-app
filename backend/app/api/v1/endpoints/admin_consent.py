"""Edit the PDPA sentence citizens are shown."""

import unicodedata

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, require_permission
from app.core.audit import create_audit_log
from app.core.permissions import KEY_EDIT_SYSTEM_SETTINGS
from app.db.session import get_db
from app.models.user import User
from app.services import consent_text

router = APIRouter()

# Characters that draw nothing although Unicode files them as letters or symbols.
_BLANK_GLYPHS = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def _is_visible(char: str) -> bool:
    # C: control and format. Z: separators. Mn: marks, which need a base character.
    category = unicodedata.category(char)
    return category[0] not in "CZ" and category != "Mn" and char not in _BLANK_GLYPHS


class ConsentIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    text: str = Field(..., min_length=1, max_length=consent_text.MAX_LENGTH)

    @field_validator("text")
    @classmethod
    def _storable_and_visible(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("text must not contain NUL characters")
        if not any(map(_is_visible, value)):
            raise ValueError("text must have visible characters")
        return value.replace("\r\n", "\n")


class ConsentOut(BaseModel):
    text: str
    version: str
    default_text: str = consent_text.DEFAULT_TEXT


@router.get("/pdpa-consent", response_model=ConsentOut)
async def get_pdpa_consent(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
) -> ConsentOut:
    consent = await consent_text.load_consent(db)
    return ConsentOut(text=consent.text, version=consent.version)


@router.put("/pdpa-consent", response_model=ConsentOut)
async def save_pdpa_consent(
    body: ConsentIn,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_EDIT_SYSTEM_SETTINGS)),
) -> ConsentOut:
    old = await consent_text.load_consent(db)
    new = consent_text.consent_for(body.text)
    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="update_pdpa_consent",
        resource_type="system_setting",
        resource_id=consent_text.SETTING_KEY,
        details={
            "old_text": old.text,
            "old_version": old.version,
            "new_text": new.text,
            "new_version": new.version,
        },
    )
    await consent_text.save_text(db, new.text)
    return ConsentOut(text=new.text, version=new.version)
