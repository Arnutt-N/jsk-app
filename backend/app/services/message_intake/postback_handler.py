"""Postback event handling (button taps): routing, CSAT survey."""
import logging
from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging_utils import mask_line_id
from app.models.message import MessageDirection
from app.services.chat_intake.cards import POSTBACK_PREFIX
from app.services.chat_intake.routing import route_intake_postback
from app.services.chat_intake.tracking import handles_postback, route_service_postback
from app.services.outbox import Outbox, drain_outbox, new_outbox, reply

from ._deps import get_friend_service, get_line_service
from .commands import handle_check_status
from .intake_reply import is_private_chat, queue_intake_reply

logger = logging.getLogger(__name__)


async def handle_postback_event(event, db: AsyncSession, outbox: Outbox | None = None):
    """Route a LINE PostbackEvent to the appropriate command handler.

    Mutations announce via the shared outbox after commit (D2, mirrors R3-M3);
    the loading animation stays a direct call (ephemeral, not persisted data).
    """
    line_user_id = event.source.user_id
    data = event.postback.data

    await get_line_service().show_loading_animation(line_user_id)

    box = outbox if outbox is not None else new_outbox()
    if data.startswith(POSTBACK_PREFIX):
        await handle_intake_postback(event, db, box, route_intake_postback)
    elif await handles_postback(db, data, line_user_id):
        await handle_intake_postback(event, db, box, route_service_postback)
    elif data == "action=track_requests":
        if is_private_chat(event):
            await handle_check_status(line_user_id, event.reply_token, db, outbox=box)
    elif data.startswith("csat|"):
        await handle_csat_response(line_user_id, data, event.reply_token, db, outbox=box)
    else:
        logger.info("Unhandled postback data '%s' from user %s", data, mask_line_id(line_user_id))
    if outbox is None:
        await drain_outbox(box)


async def handle_intake_postback(event, db: AsyncSession, box: Outbox, route) -> None:
    """A button on a chat intake or service card. The caller owns commit."""
    if not is_private_chat(event):
        return
    line_user_id = event.source.user_id
    user = await get_friend_service().get_or_create_user(line_user_id, db, commit=False)
    routed = await route(
        db, user=user, data=event.postback.data, event_id=getattr(event, "webhook_event_id", None)
    )
    if routed is None:
        return
    said, answer = routed
    line_service = get_line_service()
    for direction, content, role in (
        (MessageDirection.INCOMING, said, None),
        (MessageDirection.OUTGOING, str(answer), "BOT"),
    ):
        await line_service.save_message(
            db=db,
            line_user_id=line_user_id,
            direction=direction,
            message_type="text",
            content=content,
            sender_role=role,
            commit=False,
            user_id=user.id,
        )
    queue_intake_reply(box, line_service, event.reply_token, answer)


async def handle_csat_response(line_user_id: str, data: str, reply_token: str, db: AsyncSession, outbox: Outbox | None = None):
    """Handle CSAT survey postback: csat|{session_id}|{score}[|{round_ref}]"""
    box = outbox if outbox is not None else new_outbox()
    try:
        parts = data.split("|")
        if len(parts) not in (3, 4):
            logger.warning(f"Invalid CSAT postback data: {data}")
            return

        session_id = int(parts[1])
        score = int(parts[2])
        round_ref = parts[3] if len(parts) == 4 else None

        if not 1 <= score <= 5:
            logger.warning(f"Invalid CSAT score: {score}")
            return

        from app.services.csat_service import csat_service
        from app.services.user_identity_service import resolve_by_line_id

        resolved_user = await resolve_by_line_id(db, line_user_id)
        recorded = await csat_service.record_response(
            session_id=session_id,
            score=score,
            feedback=None,
            db=db,
            user_id=resolved_user.id if resolved_user else None,
            round_ref=round_ref,
        )
        if recorded is None:
            return

        thank_you = csat_service.get_thank_you_message(score)
        box.append(reply(partial(get_line_service().reply_text, reply_token, thank_you)))
        if outbox is None:
            await drain_outbox(box)

    except (ValueError, IndexError) as e:
        logger.error(f"Error parsing CSAT postback '{data}': {e}")
    except Exception as e:
        logger.error(f"Error recording CSAT response: {e}")
