"""Open or close the LINE chat intake."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, require_permission
from app.core.audit import create_audit_log
from app.core.permissions import KEY_EDIT_SYSTEM_SETTINGS
from app.db.session import get_db
from app.models.user import User
from app.services.chat_intake import access

router = APIRouter()


class ChatIntakeIn(BaseModel):
    enabled: StrictBool


class ChatIntakeOut(BaseModel):
    enabled: bool
    test_accounts: int


async def _current(db: AsyncSession) -> ChatIntakeOut:
    return ChatIntakeOut(
        enabled=await access.is_switched_on(db), test_accounts=access.listed_account_count()
    )


@router.get("/chat-intake", response_model=ChatIntakeOut)
async def get_chat_intake(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
) -> ChatIntakeOut:
    return await _current(db)


@router.put("/chat-intake", response_model=ChatIntakeOut)
async def save_chat_intake(
    body: ChatIntakeIn,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_EDIT_SYSTEM_SETTINGS)),
) -> ChatIntakeOut:
    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="update_line_chat_intake",
        resource_type="system_setting",
        resource_id=access.SWITCH_KEY,
        details={"old_enabled": await access.is_switched_on(db), "new_enabled": body.enabled},
    )
    await access.save_switch(db, body.enabled)
    return await _current(db)
