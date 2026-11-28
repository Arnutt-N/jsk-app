"""Deduplicated admin-notification broadcast.

Extracted from webhook.py where the same "notify all connected admins with
per-admin unread counts" pattern appeared twice (text + non-text branches).
"""
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.ws_events import WSEventType
from app.services.user_identity_service import resolve_by_line_id

from ._deps import get_live_chat_service, get_ws_manager


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def notify_admins_conversation_update(
    line_user_id: str,
    user,
    saved_message,
    content: str,
    db: AsyncSession,
) -> None:
    """Broadcast CONVERSATION_UPDATE to all connected admins with per-admin unread counts."""
    ws = get_ws_manager()

    admins = ws.get_connected_admin_ids()
    if not admins:
        return

    # One MGET + at most two count queries for the whole fan-out, then the
    # per-admin sends are pure network work (F22).
    counts = await get_live_chat_service().get_unread_counts_for_admins(
        line_user_id=line_user_id,
        admin_ids=admins,
        db=db,
        user=user,
    )

    for admin_id in admins:
        await ws.send_to_admin(admin_id, {
            "type": WSEventType.CONVERSATION_UPDATE.value,
            "payload": {
                "line_user_id": line_user_id,
                "display_name": user.display_name or "LINE User",
                "picture_url": user.picture_url,
                "chat_mode": user.chat_mode.value if user.chat_mode else "BOT",
                "last_message": {
                    "content": content,
                    "created_at": saved_message.created_at.isoformat(),
                },
                "last_user_activity_at": saved_message.created_at.isoformat(),
                "unread_count": counts.get(admin_id, 0),
            },
            "timestamp": _utcnow().isoformat(),
        })


async def notify_admins_message_sent(
    line_user_id: str,
    display_name: str | None,
    picture_url: str | None,
    chat_mode: str,
    content: str,
    created_at: str,
    db: AsyncSession,
    *,
    broadcast_new_message: bool = False,
    new_message_payload: dict | None = None,
) -> None:
    """Broadcast sidebar update after an admin-sent message.

    Unlike notify_admins_conversation_update (which takes model objects for the
    webhook path), this accepts pre-resolved display fields because callers
    obtain them from different sources (resolve_by_line_id, get_conversation_detail).
    """
    ws = get_ws_manager()
    room_id = ws.get_room_id(line_user_id)

    if broadcast_new_message and new_message_payload:
        await ws.broadcast_to_room(room_id, {
            "type": WSEventType.NEW_MESSAGE.value,
            "payload": new_message_payload,
            "timestamp": _utcnow().isoformat(),
        })

    admins = ws.get_connected_admin_ids()
    if not admins:
        return

    user = await resolve_by_line_id(db, line_user_id)
    counts = await get_live_chat_service().get_unread_counts_for_admins(
        line_user_id=line_user_id,
        admin_ids=admins,
        db=db,
        user=user,
    )
    for admin_id in admins:
        await ws.send_to_admin(admin_id, {
            "type": WSEventType.CONVERSATION_UPDATE.value,
            "payload": {
                "line_user_id": line_user_id,
                "display_name": display_name or "LINE User",
                "picture_url": picture_url,
                "chat_mode": chat_mode,
                "last_message": {
                    "content": content,
                    "created_at": created_at,
                },
                "unread_count": counts.get(admin_id, 0),
            },
            "timestamp": _utcnow().isoformat(),
        })
