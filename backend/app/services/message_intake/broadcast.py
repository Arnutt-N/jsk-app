"""Deduplicated and cross-worker admin-notification sidebar broadcast."""
from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.schemas.ws_events import WSEventType
from app.services.user_identity_service import resolve_by_line_id

from ._deps import get_live_chat_service, get_ws_manager

if TYPE_CHECKING:
    from app.services.webhook_effect_service import InboundEffectSnapshot

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _sidebar_payload_for_admin(
    *,
    line_user_id: str,
    display_name: str | None,
    picture_url: str | None,
    chat_mode: str,
    content: str | None,
    created_at: str,
    last_user_activity_at: str | None = None,
    message_id: int | None = None,
    unread_count: int | None = None,
) -> dict[str, Any]:
    last_message: dict[str, Any] = {
        "content": content,
        "created_at": created_at,
    }
    if message_id is not None:
        last_message["id"] = message_id

    payload: dict[str, Any] = {
        "line_user_id": line_user_id,
        "display_name": display_name or "LINE User",
        "picture_url": picture_url,
        "chat_mode": chat_mode,
        "last_message": last_message,
    }
    if last_user_activity_at is not None:
        payload["last_user_activity_at"] = last_user_activity_at
    if unread_count is not None:
        payload["unread_count"] = int(unread_count)
    return payload


async def _fanout_sidebar_to_local_admins(
    *,
    ws: Any,
    admins: list[Any],
    line_user_id: str,
    display_name: str | None,
    picture_url: str | None,
    chat_mode: str,
    content: str | None,
    created_at: str,
    counts: dict[Any, int],
    last_user_activity_at: str | None = None,
    message_id: int | None = None,
) -> None:
    if not admins:
        return
    now_iso = _utcnow().isoformat()

    def _msg(admin_id: Any) -> dict[str, Any]:
        # Omit unread_count when absent from computed counts (e.g. concurrent tab/worker
        # registration race or transient unread lookup skip) instead of clobbering with 0.
        unread_count = counts.get(admin_id)
        return {
            "type": WSEventType.CONVERSATION_UPDATE.value,
            "payload": _sidebar_payload_for_admin(
                line_user_id=line_user_id,
                display_name=display_name,
                picture_url=picture_url,
                chat_mode=chat_mode,
                content=content,
                created_at=created_at,
                last_user_activity_at=last_user_activity_at,
                message_id=message_id,
                unread_count=unread_count,
            ),
            "timestamp": now_iso,
        }

    await asyncio.gather(
        *(ws.send_to_admin(admin_id, _msg(admin_id)) for admin_id in admins),
        return_exceptions=False,
    )


async def deliver_local_sidebar_update(event_data: dict[str, Any]) -> None:
    """Compute unread counts once for this worker's admins, close DB, then send frames."""
    ws = get_ws_manager()
    admins = ws.get_connected_admin_ids()
    if not admins:
        return

    line_user_id = str(event_data["line_user_id"])
    user_id = event_data.get("user_id")
    counts: dict[Any, int] = {}
    try:
        async with AsyncSessionLocal() as db:
            counts = await get_live_chat_service().get_unread_counts_for_admins(
                line_user_id=line_user_id,
                admin_ids=admins,
                db=db,
                user_id=user_id,
            )
    except Exception as exc:
        logger.warning("Local sidebar unread lookup failed for %s: %s", line_user_id, exc)

    await _fanout_sidebar_to_local_admins(
        ws=ws,
        admins=admins,
        line_user_id=line_user_id,
        display_name=event_data.get("display_name"),
        picture_url=event_data.get("picture_url"),
        chat_mode=event_data.get("chat_mode") or "BOT",
        content=event_data.get("content"),
        created_at=event_data["created_at"],
        counts=counts,
        last_user_activity_at=event_data.get("last_user_activity_at"),
        message_id=event_data.get("message_id"),
    )


async def _maybe_publish_sidebar(ws: Any, event_data: dict[str, Any]) -> None:
    publish_fn = getattr(ws, "publish_sidebar_event", None)
    if callable(publish_fn):
        res = publish_fn(event_data)
        if inspect.isawaitable(res):
            await res


async def notify_sidebar_from_snapshot(snapshot: InboundEffectSnapshot) -> None:
    """Publish sidebar update across all workers and deliver locally with zero open intake DB."""
    ws = get_ws_manager()
    event_data: dict[str, Any] = {
        "line_user_id": snapshot.line_user_id,
        "user_id": snapshot.user_id,
        "display_name": snapshot.display_name or "LINE User",
        "picture_url": snapshot.picture_url,
        "chat_mode": snapshot.chat_mode or "BOT",
        "content": snapshot.content,
        "created_at": snapshot.created_at_iso,
        "last_user_activity_at": (
            snapshot.created_at_iso if snapshot.direction == "INCOMING" else None
        ),
        "message_id": snapshot.message_id,
    }
    await _maybe_publish_sidebar(ws, event_data)
    await deliver_local_sidebar_update(event_data)


async def notify_admins_conversation_update(
    line_user_id: str,
    user,
    saved_message,
    content: str,
    db: AsyncSession,
) -> None:
    """Broadcast CONVERSATION_UPDATE to connected admins with per-admin unread counts."""
    ws = get_ws_manager()

    display_name = getattr(user, "display_name", None) or "LINE User"
    picture_url = getattr(user, "picture_url", None)
    chat_mode_val = getattr(user, "chat_mode", None)
    chat_mode = chat_mode_val.value if chat_mode_val else "BOT"
    created_at_iso = saved_message.created_at.isoformat()
    message_id = getattr(saved_message, "id", None)

    await _maybe_publish_sidebar(
        ws,
        {
            "line_user_id": line_user_id,
            "user_id": getattr(user, "id", None),
            "display_name": display_name,
            "picture_url": picture_url,
            "chat_mode": chat_mode,
            "content": content,
            "created_at": created_at_iso,
            "last_user_activity_at": created_at_iso,
            "message_id": message_id,
        },
    )

    admins = ws.get_connected_admin_ids()
    if not admins:
        return

    counts = await get_live_chat_service().get_unread_counts_for_admins(
        line_user_id=line_user_id,
        admin_ids=admins,
        db=db,
        user=user,
    )
    await _fanout_sidebar_to_local_admins(
        ws=ws,
        admins=admins,
        line_user_id=line_user_id,
        display_name=display_name,
        picture_url=picture_url,
        chat_mode=chat_mode,
        content=content,
        created_at=created_at_iso,
        counts=counts,
        last_user_activity_at=created_at_iso,
        message_id=message_id,
    )


async def notify_admins_message_sent(
    line_user_id: str,
    display_name: str | None,
    picture_url: str | None,
    chat_mode: str,
    content: str,
    created_at: str,
    db: AsyncSession | None = None,
    *,
    broadcast_new_message: bool = False,
    new_message_payload: dict | None = None,
    user_id: int | None = None,
) -> None:
    """Broadcast sidebar update across workers after an admin-sent message."""
    ws = get_ws_manager()
    room_id = ws.get_room_id(line_user_id)

    if broadcast_new_message and new_message_payload:
        await ws.broadcast_to_room(
            room_id,
            {
                "type": WSEventType.NEW_MESSAGE.value,
                "payload": new_message_payload,
                "timestamp": _utcnow().isoformat(),
            },
        )

    message_id = new_message_payload.get("id") if isinstance(new_message_payload, dict) else None
    await _maybe_publish_sidebar(
        ws,
        {
            "line_user_id": line_user_id,
            "user_id": user_id,
            "display_name": display_name or "LINE User",
            "picture_url": picture_url,
            "chat_mode": chat_mode,
            "content": content,
            "created_at": created_at,
            "last_user_activity_at": None,
            "message_id": message_id,
        },
    )

    admins = ws.get_connected_admin_ids()
    if not admins:
        return

    if db is not None:
        user = await resolve_by_line_id(db, line_user_id)
        counts = await get_live_chat_service().get_unread_counts_for_admins(
            line_user_id=line_user_id,
            admin_ids=admins,
            db=db,
            user=user,
        )
    else:
        async with AsyncSessionLocal() as read_db:
            user = await resolve_by_line_id(read_db, line_user_id) if user_id is None else None
            counts = await get_live_chat_service().get_unread_counts_for_admins(
                line_user_id=line_user_id,
                admin_ids=admins,
                db=read_db,
                user=user,
                user_id=user_id,
            )

    await _fanout_sidebar_to_local_admins(
        ws=ws,
        admins=admins,
        line_user_id=line_user_id,
        display_name=display_name,
        picture_url=picture_url,
        chat_mode=chat_mode,
        content=content,
        created_at=created_at,
        counts=counts,
        last_user_activity_at=None,
        message_id=message_id,
    )
