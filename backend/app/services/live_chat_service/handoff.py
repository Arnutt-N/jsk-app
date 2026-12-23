"""Human handoff initiation and queue-position helpers."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from functools import partial
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.chat_session import ChatSession, SessionStatus
from app.models.user import ChatMode, User
from app.services.business_hours_service import business_hours_service
from app.services.chat_intake.routing import pause_intake_for_staff
from app.services.line_service import line_service
from app.services.line_theme import BRAND_PRIMARY
from app.services.outbox import Outbox, drain_outbox, ephemeral, new_outbox, reply
from app.services.telegram_service import telegram_service
from app.services.user_identity_service import decrypt_user_line_id, resolve_by_line_id

logger = logging.getLogger(__name__)

# Background tasks reference set to prevent garbage collection of fire-and-forget tasks.
_background_tasks: set[asyncio.Task] = set()


class HandoffMixin:
    async def _add_open_session(self, user: User, db: AsyncSession) -> tuple[ChatSession, bool]:
        """Insert a new WAITING session under a SAVEPOINT.

        The partial unique index uq_chat_sessions_open_per_user rejects a second
        open session per user. Losing that race must not poison the caller's
        transaction (the webhook flow still holds the flushed-but-uncommitted
        INCOMING message), so the insert runs in a nested transaction: on
        IntegrityError only the savepoint rolls back and the concurrent winner's
        session is fetched and reused. Returns (session, created).
        """
        session = ChatSession(
            user_id=user.id,
            status=SessionStatus.WAITING,
            started_at=datetime.now(timezone.utc),
            last_activity_at=datetime.now(timezone.utc),
        )
        try:
            async with db.begin_nested():
                db.add(session)
                await db.flush()
        except IntegrityError:
            existing = await self.get_active_session(decrypt_user_line_id(user), db)
            if existing is None:
                raise
            logger.info(
                f"Concurrent handoff race for user {user.id}: reusing open session {existing.id}"
            )
            return existing, False
        return session, True

    async def initiate_handoff(
        self,
        user: User,
        reply_token: str,
        db: AsyncSession,
        background_tasks=None, # Kept for compatibility but unused
        commit: bool = True,
        outbox: Outbox | None = None,
    ):
        """
        Initiate human handoff for a user.

        Checks business hours first. If after hours, sends after-hours message
        and creates an offline ticket for follow-up.
        """
        box = outbox if outbox is not None else new_outbox()
        raw_line_id = decrypt_user_line_id(user)

        existing_session = await self.get_active_session(raw_line_id, db)
        if existing_session:
            user.chat_mode = ChatMode.HUMAN
            await pause_intake_for_staff(db, user=user)
            if commit:
                await db.commit()
            else:
                await db.flush()
            return existing_session

        # 1. Check business hours
        if not await business_hours_service.is_within_business_hours(db):
            next_open = await business_hours_service.get_next_open_time(db)

            after_hours_msg = (
                f"ขออภัยค่ะ/ครับ ขณะนี้อยู่นอกเวลาทำการ\n"
                f"{next_open}\n\n"
                f"กรุณาฝากข้อความไว้ เจ้าหน้าที่จะติดต่อกลับในวันถัดไปค่ะ/ครับ"
            )

            box.append(reply(partial(line_service.reply_text, reply_token, after_hours_msg)))

            # Create offline session (still in WAITING but user notified it's after hours)
            # This allows the user to leave a message that will be handled next business day
            session, created = await self._add_open_session(user, db)
            # chat_mode is set after the savepoint: a savepoint rollback would
            # discard a chat_mode change flushed inside it
            user.chat_mode = ChatMode.HUMAN
            await pause_intake_for_staff(db, user=user)
            if commit:
                await db.commit()
            else:
                await db.flush()

            if created:
                logger.info(f"After-hours handoff for user {user.id}, next open: {next_open}")
            if outbox is None:
                await drain_outbox(box)
            return session

        # 2. Create chat session (savepoint-guarded against the open-session race)
        session, created = await self._add_open_session(user, db)

        # 3. Update user mode — after the savepoint so a rollback there cannot
        #    discard a flushed chat_mode change
        user.chat_mode = ChatMode.HUMAN
        await pause_intake_for_staff(db, user=user)

        if not created:
            # A concurrent handoff won the race and already sent its own
            # greeting and notifications — just adopt its session.
            if commit:
                await db.commit()
            else:
                await db.flush()
            return session

        # 4. Send auto-greeting with queue position
        greeting = "เจ้าหน้าที่จะติดต่อกลับในไม่ช้า กรุณารอสักครู่"
        box.append(reply(partial(line_service.reply_text, reply_token, greeting)))

        # 5. Send queue position info
        queue_info = await self.get_queue_position(raw_line_id, db)
        if queue_info["position"] > 0:
            box.append(ephemeral(partial(self._send_queue_flex_message, raw_line_id, queue_info)))

        # 6. Telegram notification (fire-and-forget, non-blocking)
        admin_url = f"{settings.ADMIN_URL}/admin/live-chat?user={raw_line_id}"
        recent_msgs = await self.get_recent_messages(raw_line_id, 3, db)
        snippets = [m.content for m in recent_msgs if m.content][:3]
        display_name = user.display_name or "Unknown"
        picture_url = user.picture_url

        async def _send_telegram(tg_display_name, tg_picture_url, tg_snippets):
            try:
                async with AsyncSessionLocal() as fresh:
                    await telegram_service.send_handoff_notification(
                        tg_display_name,
                        tg_picture_url,
                        [SimpleNamespace(content=c) for c in tg_snippets],
                        admin_url,
                        fresh,
                    )
            except Exception as e:
                logger.error(f"Failed to send Telegram handoff notification: {e}")

        async def _spawn_telegram():
            task = asyncio.create_task(_send_telegram(
                display_name, picture_url, snippets,
            ))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)

        box.append(ephemeral(_spawn_telegram))

        if commit:
            await db.commit()
        else:
            await db.flush()
        if outbox is None:
            await drain_outbox(box)
        return session

    async def _send_queue_flex_message(self, line_user_id: str, queue_info: dict):
        """Send queue position as a Flex Message"""
        from linebot.v3.messaging import FlexMessage

        flex_content = {
            "type": "bubble",
            "body": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "text",
                        "text": "🕐 กำลังรอเจ้าหน้าที่",
                        "weight": "bold",
                        "size": "lg",
                        "color": BRAND_PRIMARY
                    },
                    {
                        "type": "separator",
                        "margin": "md"
                    },
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "margin": "md",
                        "contents": [
                            {"type": "text", "text": "ตำแหน่งคิว:", "color": "#555555", "flex": 1},
                            {"type": "text", "text": f"{queue_info['position']}/{queue_info['total_waiting']}", "weight": "bold", "flex": 1, "align": "end"}
                        ]
                    },
                    {
                        "type": "box",
                        "layout": "horizontal",
                        "margin": "sm",
                        "contents": [
                            {"type": "text", "text": "เวลารอโดยประมาณ:", "color": "#555555", "flex": 2},
                            {"type": "text", "text": f"~{queue_info['estimated_wait_minutes']} นาที", "weight": "bold", "flex": 1, "align": "end"}
                        ]
                    }
                ]
            }
        }

        flex_message = FlexMessage(
            alt_text=f"ตำแหน่งคิว: {queue_info['position']}/{queue_info['total_waiting']}",
            contents=flex_content
        )

        await line_service.push_messages(line_user_id, [flex_message])

    async def get_queue_position(self, line_user_id: str, db: AsyncSession) -> dict:
        """
        Get user's position in WAITING queue with estimated wait time.

        Args:
            line_user_id: User's LINE ID
            db: Database session

        Returns:
            Dict with position, total_waiting, and estimated_wait_minutes
        """
        resolved = await resolve_by_line_id(db, line_user_id)
        resolved_user_id = resolved.id if resolved else None

        # Total waiting sessions
        total_stmt = select(func.count()).where(
            ChatSession.status == SessionStatus.WAITING
        )
        total_result = await db.execute(total_stmt)
        total_waiting = total_result.scalar() or 0

        # Position: count of waiting sessions that started before this user's session + 1
        position = 0
        if resolved_user_id is not None:
            # Find this user's waiting session start time
            user_session_stmt = select(ChatSession.started_at).where(
                ChatSession.user_id == resolved_user_id,
                ChatSession.status == SessionStatus.WAITING,
            ).limit(1)
            user_result = await db.execute(user_session_stmt)
            user_started_at = user_result.scalar()

            if user_started_at is not None:
                position_stmt = select(func.count()).where(
                    ChatSession.status == SessionStatus.WAITING,
                    ChatSession.started_at <= user_started_at,
                )
                pos_result = await db.execute(position_stmt)
                position = pos_result.scalar() or 0

        # Calculate average wait time from recent sessions
        avg_wait = await self._calculate_avg_wait_time(db)
        estimated_wait = position * avg_wait if position > 0 else 0

        return {
            "position": position,
            "total_waiting": total_waiting,
            "estimated_wait_seconds": estimated_wait,
            "estimated_wait_minutes": round(estimated_wait / 60, 1)
        }

    async def _calculate_avg_wait_time(self, db: AsyncSession, hours: int = 24) -> float:
        """
        Calculate average wait time from sessions claimed in last N hours.

        Args:
            db: Database session
            hours: Lookback period in hours

        Returns:
            Average wait time in seconds (default 120s if no data)
        """
        from sqlalchemy import func

        stmt = select(
            func.avg(
                func.extract('epoch', ChatSession.claimed_at - ChatSession.started_at)
            )
        ).where(
            ChatSession.claimed_at.isnot(None),
            ChatSession.claimed_at > datetime.now(timezone.utc) - timedelta(hours=hours)
        )

        result = await db.execute(stmt)
        avg_seconds = result.scalar()

        # Default 2 minutes if no data
        return avg_seconds if avg_seconds else 120
