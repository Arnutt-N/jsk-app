"""Operator-to-user message sending (text and media) and chat-mode toggle."""
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_action
from app.core.logging_utils import mask_line_id
from app.models.chat_session import ChatSession, SessionStatus
from app.models.message import MessageDirection
from app.models.user import ChatMode, User
from app.schemas.message import message_payload_dict
from app.services.chat_intake.routing import pause_intake_for_staff
from app.services.line_service import line_service
from app.services.user_identity_service import resolve_by_line_id

from ._deps import get_sla_service

logger = logging.getLogger(__name__)


class MessagingMixin:
    @audit_action("send_message", "message")
    async def send_message(self, line_user_id: str, text: str, operator_id: int, db: AsyncSession):
        """Send message from operator to user via LINE"""
        from linebot.v3.messaging import TextMessage

        session = await self._require_active_session_owner(line_user_id, operator_id, db)

        # Get operator name
        operator_result = await db.execute(select(User).where(User.id == operator_id))
        operator = operator_result.scalar_one_or_none()
        operator_name = operator.display_name if operator else "Admin"

        # Persist first, then push to LINE — if save fails the user never
        # receives a ghost message with no record.
        saved = await line_service.save_message(
            db=db,
            line_user_id=line_user_id,
            direction=MessageDirection.OUTGOING,
            message_type="text",
            content=text,
            sender_role="ADMIN",
            operator_name=operator_name,
            user_id=session.user_id,
        )
        await db.flush()

        # Ghost-push guard (C8): re-check ownership atomically right before
        # touching LINE — the session may have been transferred or closed
        # between the pre-check above and here (TOCTOU).
        guard = await db.execute(
            update(ChatSession)
            .where(
                ChatSession.id == session.id,
                ChatSession.status == SessionStatus.ACTIVE,
                ChatSession.operator_id == operator_id,
            )
            .values(last_activity_at=datetime.now(timezone.utc))
        )
        if guard.rowcount != 1:
            saved.payload = {"delivery_status": "skipped_not_owner"}
            await db.commit()
            raise HTTPException(status_code=409, detail="เคสนี้ถูกโอนหรือปิดไปแล้ว กรุณารีเฟรช")

        # Push to LINE after persist. On failure the DB record is kept (the
        # caller's commit still persists it for audit/retry) but the send is
        # reported as failed: counters, last-message stamps, and SLA must not
        # move for a message the customer never got (A2).
        try:
            await line_service.push_messages(line_user_id, [TextMessage(text=text)])
            saved.payload = {"delivery_status": "sent"}
        except Exception as e:
            saved.payload = {"delivery_status": "failed"}
            logger.error(f"LINE push failed after persist for {mask_line_id(line_user_id)}: {e}")
            return {
                "success": False,
                "message": message_payload_dict(saved, line_user_id=line_user_id),
                "error": "LINE push failed",
            }

        session.message_count += 1
        session.last_activity_at = datetime.now(timezone.utc)
        if not session.first_response_at:
            session.first_response_at = datetime.now(timezone.utc)
            await get_sla_service().check_frt_on_first_response(session, db)

        user = await resolve_by_line_id(db, line_user_id)
        if user:
            user.last_message_at = datetime.now(timezone.utc)

        return {
            "success": True,
            "message": message_payload_dict(saved, line_user_id=line_user_id),
        }

    @audit_action("send_media", "message")
    async def send_media_message(
        self,
        line_user_id: str,
        operator_id: int,
        file_bytes: bytes,
        file_name: str,
        content_type: Optional[str],
        db: AsyncSession,
    ):
        """Send media from operator to user, persist file, and store outgoing message."""
        from linebot.v3.messaging import TextMessage

        if not file_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is empty",
            )

        media_type = "image" if (content_type or "").startswith("image/") else "file"

        session = await self._require_active_session_owner(line_user_id, operator_id, db)

        operator_result = await db.execute(select(User).where(User.id == operator_id))
        operator = operator_result.scalar_one_or_none()
        operator_name = operator.display_name if operator else "Admin"

        media = await line_service.persist_operator_upload(
            data=file_bytes,
            media_type=media_type,
            file_name=file_name,
            content_type=content_type,
            db=db,
        )

        media_url = media.get("url")
        if not media_url:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist media",
            )

        if media_type == "image":
            if not str(media_url).startswith("http"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="SERVER_BASE_URL must be configured for image sending",
                )
            content = "[Image]"
        else:
            content = file_name or "[File]"

        payload = {
            "url": media_url,
            "preview_url": media.get("preview_url"),
            "file_name": media.get("file_name") or file_name,
            "content_type": media.get("content_type"),
            "size": media.get("size"),
        }
        saved_message = await line_service.save_message(
            db=db,
            line_user_id=line_user_id,
            direction=MessageDirection.OUTGOING,
            message_type=media_type,
            content=content,
            payload=payload,
            sender_role="ADMIN",
            operator_name=operator_name,
            user_id=session.user_id,
        )
        await db.flush()

        # Push to LINE after persist. On failure the DB record is kept (the
        # caller's commit still persists it for audit/retry) but the send is
        # reported as failed: counters and SLA must not move for a message
        # the customer never got (A2).
        try:
            if media_type == "image":
                await line_service.push_image_message(
                    line_user_id=line_user_id,
                    image_url=media_url,
                    preview_url=media.get("preview_url") or media_url,
                )
            else:
                text_msg = f"Attachment: {file_name}\n{media_url}"
                await line_service.push_messages(line_user_id, [TextMessage(text=text_msg[:5000])])
        except Exception as e:
            logger.error(f"LINE push failed after persist for {mask_line_id(line_user_id)}: {e}")
            saved_message.payload = {
                **(saved_message.payload or {}),
                "delivery_status": "failed",
            }
            return {
                "success": False,
                "message": message_payload_dict(saved_message, line_user_id=line_user_id),
                "error": "LINE push failed",
            }

        session.message_count += 1
        session.last_activity_at = datetime.now(timezone.utc)
        if not session.first_response_at:
            session.first_response_at = datetime.now(timezone.utc)
            await get_sla_service().check_frt_on_first_response(session, db)

        return {
            "success": True,
            "message": message_payload_dict(saved_message, line_user_id=line_user_id),
        }

    async def set_chat_mode(self, line_user_id: str, mode: ChatMode, db: AsyncSession):
        """Set chat mode. Caller commits — single atomic unit with the session op."""
        user = await resolve_by_line_id(db, line_user_id)
        if user:
            user.chat_mode = mode
            if mode == ChatMode.HUMAN:
                await pause_intake_for_staff(db, user=user)
            return True
        return False
