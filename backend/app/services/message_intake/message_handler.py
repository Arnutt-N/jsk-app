"""Message event handling — the core intake pipeline for incoming LINE messages."""
import logging
import re
from datetime import datetime, timezone
from functools import partial

from linebot.v3.messaging import TextMessage
from linebot.v3.webhooks import MessageEvent, TextMessageContent
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging_utils import mask_line_id
from app.models.intent import IntentResponse
from app.models.message import MessageDirection
from app.services.chat_intake import routing, tracking
from app.services.chat_intake.access import intake_open_for
from app.services.chat_intake.routing import (
    pause_intake_for_staff,
    route_intake_media,
    route_intake_text,
)
from app.services.chat_intake.tracking import route_service_text
from app.services.chat_intake.typed_command import command_reader
from app.services.line_service import describe_line_message
from app.services.outbox import (
    Outbox,
    drain_outbox,
    effect_room,
    effect_sidebar,
    ephemeral,
    new_outbox,
    reply,
)
from app.services.response_parser import parse_response
from app.services.webhook_effect_service import (
    deliver_room_effect,
    deliver_sidebar_effect,
    record_inbound_effect,
    snapshot_from_saved_message,
)

from ._deps import (
    get_friend_service,
    get_handoff_service,
    get_line_service,
)
from .commands import (
    BOOKING_QUERY_KEYWORDS,
    handle_bind_phone,
    handle_check_booking,
    handle_check_status,
)
from .intake_reply import is_private_chat, queue_intake_reply
from .intent_matching import is_exact_keyword, resolve_reply_responses
from .media_extraction import extract_non_text_message
from .pre_intake_photo_buffer import extract_media_id_from_payload, pre_intake_photo_buffer

logger = logging.getLogger(__name__)

_STATUS_COMMANDS = frozenset({"ติดตาม", "สถานะ"})
_PHONE_PATTERN = r"^0\d{9}$"
_RECOVERY_WARNING = "เพื่อความปลอดภัย กรุณาใช้รหัสกู้คืนผ่านหน้าเว็บตั้งรหัสผ่านใหม่โดยตรง ระบบจะไม่บันทึกข้อความนี้"
# Read by the chat intake routers only, so nothing changes while it is off.
_SERVICE_BOOKING_COMMANDS = BOOKING_QUERY_KEYWORDS | {"เช็กคิว", "เช็คคิว"}
_read_command = command_reader(
    tracking.COMMANDS | routing.COMMANDS | _SERVICE_BOOKING_COMMANDS,
    (*tracking.NUMBERED_COMMANDS, *routing.NUMBERED_COMMANDS),
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utcnow_isoformat() -> str:
    return _utcnow().isoformat()


async def _enqueue_inbound_message_effects(
    db: AsyncSession,
    event,
    line_user_id: str,
    user,
    saved_message,
    box: Outbox,
) -> None:
    """Persist durable inbound effect intent and queue separate room/sidebar tasks."""
    event_id = getattr(event, "webhook_event_id", None)
    claim_token = await record_inbound_effect(
        db, event_id, line_user_id, getattr(saved_message, "id", None)
    )
    snapshot = snapshot_from_saved_message(
        event_id=event_id,
        line_user_id=line_user_id,
        user=user,
        saved_message=saved_message,
    )
    dedupe_key = snapshot.dedupe_key or None
    if claim_token is not None and dedupe_key and isinstance(box, Outbox):
        box.effect_claim_tokens[dedupe_key] = claim_token
    box.append(effect_room(partial(deliver_room_effect, snapshot), dedupe_key=dedupe_key))
    box.append(
        effect_sidebar(partial(deliver_sidebar_effect, snapshot), dedupe_key=dedupe_key)
    )


async def handle_message_event(
    event: MessageEvent, db: AsyncSession, outbox: Outbox | None = None
):
    """Process an incoming LINE MessageEvent: persist, broadcast, and reply.

    When `outbox` is given (webhook path), announces are collected for
    the caller to drain after commit. When None (direct calls), the
    handler drains immediately — same sends, backward compatible.
    """
    if outbox is None:
        box = new_outbox()
        try:
            await _handle_message_event_inner(event, db, box)
        except Exception:
            box.clear()  # mutate failed: announce nothing
            raise
        await drain_outbox(box)
    else:
        await _handle_message_event_inner(event, db, outbox)


async def _keyword_messages(text: str, db: AsyncSession) -> list:
    """The LINE messages the admin's keywords and intents answer `text` with."""
    responses, cat_name, keyword_match = await resolve_reply_responses(text, db)

    if not responses:
        return []

    all_messages = []

    for res in responses:
        if len(all_messages) >= 5:
            break

        text_content = res.text_content if isinstance(res, IntentResponse) else res["text_content"]
        payload = res.payload if isinstance(res, IntentResponse) else res["payload"]

        try:
            if payload:
                from linebot.v3.messaging import FlexContainer, FlexMessage

                from app.utils.url_utils import resolve_payload_urls, strip_flex_body

                resolved_payload = resolve_payload_urls(payload)
                stripped_payload = strip_flex_body(resolved_payload)
                container = FlexContainer.from_dict(stripped_payload)

                if text_content:
                    all_messages.append(TextMessage(text=text_content))

                if len(all_messages) < 5:
                    keyword_label = keyword_match.keyword if keyword_match else res.get("keyword", "Bot")
                    all_messages.append(FlexMessage(alt_text=keyword_label, contents=container))
            else:
                msgs = await parse_response(text_content or "", db)
                if msgs:
                    for m in msgs:
                        if len(all_messages) < 5:
                            all_messages.append(m)
                elif text_content:
                    all_messages.append(TextMessage(text=text_content))
        except Exception as e:
            logger.error(f"Error building response in category {cat_name}: {e}")

    return all_messages


async def _answer_shared_chat(event: MessageEvent, db: AsyncSession, box: Outbox):
    """Answer a group or room with public content only.

    The sender's 1:1 chat belongs to them alone: nothing said here is saved to
    it, switches it to staff, moves it in the inbox or touches a draft. Personal
    lookups stay silent, since everyone here would read the answer.
    """
    if not isinstance(event.message, TextMessageContent):
        return
    text = event.message.text.strip()
    line_svc = get_line_service()

    from app.services.staff_recovery_service import is_staff_recovery_command

    if is_staff_recovery_command(text):
        box.append(reply(partial(line_svc.reply_text, event.reply_token, _RECOVERY_WARNING)))
        return
    if text in _STATUS_COMMANDS or text in BOOKING_QUERY_KEYWORDS or re.match(_PHONE_PATTERN, text):
        return
    messages = await _keyword_messages(text, db)
    if messages:
        box.append(reply(partial(line_svc.reply_messages, event.reply_token, messages)))


async def _handle_message_event_inner(event: MessageEvent, db: AsyncSession, box: Outbox):
    line_svc = get_line_service()
    friend_svc = get_friend_service()
    handoff_svc = get_handoff_service()

    if event.reply_token == "00000000000000000000000000000000":
        logger.info("Received Verify Event (dummy token). Skipping reply.")
        return

    if not is_private_chat(event):
        await _answer_shared_chat(event, db, box)
        return

    line_user_id = event.source.user_id
    line_message_id = str(getattr(event.message, "id", "")) or None

    if line_message_id:
        existing_message = await line_svc.get_incoming_message_by_line_message_id(
            db=db,
            line_user_id=line_user_id,
            line_message_id=line_message_id,
        )
        if existing_message:
            logger.info(
                "Skipping re-delivered LINE message %s for user %s because it is already persisted",
                line_message_id,
                mask_line_id(line_user_id),
            )
            return

    user = await friend_svc.get_or_create_user(line_user_id, db, commit=False)
    user = await friend_svc.refresh_profile(
        line_user_id,
        db,
        force=False,
        stale_after_hours=24,
        commit=False,
    ) or user

    user.last_message_at = _utcnow()

    if isinstance(event.message, TextMessageContent):
        text = event.message.text.strip()

        from app.services.staff_recovery_service import is_staff_recovery_command

        if is_staff_recovery_command(text):
            # Intercept before save_message so recovery tokens never enter chat history.
            box.append(
                reply(
                    partial(line_svc.reply_text, event.reply_token, _RECOVERY_WARNING)
                )
            )
            return

        saved_message = await line_svc.save_message(
            db=db,
            line_user_id=line_user_id,
            direction=MessageDirection.INCOMING,
            message_type="text",
            content=text,
            payload={"line_message_id": line_message_id} if line_message_id else None,
            commit=False,
            user_id=user.id,
        )
        await _enqueue_inbound_message_effects(
            db, event, line_user_id, user, saved_message, box
        )

        if user.chat_mode and user.chat_mode.value == "HUMAN":
            logger.info(f"User {mask_line_id(line_user_id)} in HUMAN mode - skipping bot reply")
            await pause_intake_for_staff(db, user=user)
            return

        box.append(ephemeral(partial(line_svc.show_loading_animation, line_user_id)))

        # Legacy exact-"0" handoff (SakonNakhonBot parity): pure exact match,
        # BEFORE substring handoff keywords and BEFORE the ^0\d{9}$ phone
        # branch. Bare "0" must NEVER enter HANDOFF_KEYWORDS (substring "0"
        # would match every message containing the digit 0).
        if await handoff_svc.check_exact_zero(
            text,
            user,
            event.reply_token,
            db,
            commit=False,
            outbox=box,
        ):
            return

        # Ahead of the substring handoff keywords and the phone branch: an open
        # draft owns its answers, which can contain either.
        routed_text = _read_command(text)
        intake_reply = await route_service_text(
            db,
            user=user,
            text=routed_text,
            event_id=getattr(event, "webhook_event_id", None),
            booking_commands=_SERVICE_BOOKING_COMMANDS,
        )
        if intake_reply is None:
            intake_reply = await route_intake_text(
                db,
                user=user,
                text=routed_text,
                event_id=getattr(event, "webhook_event_id", None),
                reserved=_STATUS_COMMANDS | BOOKING_QUERY_KEYWORDS,
                handoff_keywords=partial(handoff_svc.get_configurable_keywords, db),
                is_command=partial(is_exact_keyword, db),
            )
        if intake_reply is not None:
            if intake_reply:
                await line_svc.save_message(
                    db=db,
                    line_user_id=line_user_id,
                    direction=MessageDirection.OUTGOING,
                    message_type="text",
                    content=intake_reply,
                    sender_role="BOT",
                    commit=False,
                    user_id=user.id,
                )
                queue_intake_reply(box, line_svc, event.reply_token, intake_reply)
            return

        if await handoff_svc.check_handoff_keywords(
            text,
            user,
            event.reply_token,
            db,
            commit=False,
            outbox=box,
        ):
            return

        lookup = None
        if text in _STATUS_COMMANDS:
            lookup = partial(handle_check_status, line_user_id)
        elif text in BOOKING_QUERY_KEYWORDS:
            lookup = partial(handle_check_booking, line_user_id)
        elif re.match(_PHONE_PATTERN, text):
            lookup = partial(handle_bind_phone, text, line_user_id)
        if lookup:
            await lookup(event.reply_token, db, outbox=box)
            return

        all_messages = await _keyword_messages(text, db)

        if all_messages:
            for sent_message in all_messages:
                m_type, m_content, m_payload = describe_line_message(sent_message)
                await line_svc.save_message(
                    db=db,
                    line_user_id=line_user_id,
                    direction=MessageDirection.OUTGOING,
                    message_type=m_type,
                    content=m_content,
                    payload=m_payload,
                    sender_role="BOT",
                    commit=False,
                    user_id=user.id,
                )

            async def _reply_all():
                await line_svc.reply_messages(event.reply_token, all_messages)

            box.append(reply(_reply_all))

    else:
        # Only a location needs the switch. Reading it flushes, and locks, the user row during a media download.
        is_location = getattr(event.message, "type", None) == "location"
        message_type, content, payload = await extract_non_text_message(
            event.message, db, intake_open=is_location and await intake_open_for(db, user.line_user_id_hash)
        )
        if not message_type:
            logger.info("Unsupported non-text message type: %s", getattr(event.message, "type", "unknown"))
            return
        if message_type == "image" and not (user.chat_mode and user.chat_mode.value == "HUMAN"):
            media_id = extract_media_id_from_payload(payload)
            if media_id:
                await pre_intake_photo_buffer.add_photo(f"user:{user.id}", media_id)

        saved_message = await line_svc.save_message(
            db=db,
            line_user_id=line_user_id,
            direction=MessageDirection.INCOMING,
            message_type=message_type,
            content=content,
            payload=payload,
            sender_role="USER",
            commit=False,
            user_id=user.id,
        )
        await _enqueue_inbound_message_effects(
            db, event, line_user_id, user, saved_message, box
        )

        answer = await route_intake_media(
            db,
            user=user,
            message_type=message_type,
            media_id=extract_media_id_from_payload(payload),
            event_id=getattr(event, "webhook_event_id", None),
            skipped=(payload or {}).get("skipped"),
        )
        if answer:
            await line_svc.save_message(
                db=db,
                line_user_id=line_user_id,
                direction=MessageDirection.OUTGOING,
                message_type="text",
                content=answer,
                sender_role="BOT",
                commit=False,
                user_id=user.id,
            )
            queue_intake_reply(box, line_svc, event.reply_token, answer)
