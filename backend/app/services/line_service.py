import logging
import mimetypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple
from uuid import uuid4

import httpx
from linebot.v3.messaging import (
    AsyncMessagingApi,
    AsyncMessagingApiBlob,
    AudioMessage,
    FlexContainer,
    FlexMessage,
    ImagemapMessage,
    ImageMessage,
    LocationMessage,
    PushMessageRequest,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    StickerMessage,
    TemplateMessage,
    TextMessage,
    TextMessageV2,
    VideoMessage,
)
from linebot.v3.messaging.exceptions import ApiException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.http_timeouts import UPLOAD_TIMEOUT
from app.core.line_client import get_async_api_client, get_line_bot_api
from app.models.media_file import MediaFile, detect_category
from app.models.message import Message, MessageDirection

logger = logging.getLogger(__name__)

MAX_LINE_MEDIA_BYTES = 50 * 1024 * 1024  # 50 MB (R3-M8 decision D2: generous; LINE video can be large)


class _MediaTooLarge(Exception):
    """Raised when LINE Blob download exceeds MAX_LINE_MEDIA_BYTES mid-stream."""


# Pinned from installed line-bot-sdk v3 (messaging_api_blob._hosts /
# resource_path); preview downloads still use the SDK as a drift canary.
_LINE_BLOB_PATH = "/v2/bot/message/{mid}/content"
_LINE_BLOB_HOST = "https://api-data.line.me"


async def _stream_line_bytes(
    client: httpx.AsyncClient, message_id: str, token: str
) -> Tuple[bytes, Optional[str]]:
    """Stream LINE Blob bytes with a mid-stream size cap (D3).

    Avoids loading multi-hundred-MB bodies into memory; raises
    _MediaTooLarge as soon as the cap is exceeded.
    """
    chunks: list[bytes] = []
    total = 0
    content_type: Optional[str] = None
    async with client.stream(
        "GET",
        _LINE_BLOB_HOST + _LINE_BLOB_PATH.format(mid=message_id),
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type")
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > MAX_LINE_MEDIA_BYTES:
                raise _MediaTooLarge(message_id)
            chunks.append(chunk)
    return b"".join(chunks), content_type


def describe_line_message(message) -> Tuple[str, str, Optional[dict]]:
    """Map a LINE SDK send-message object to a (message_type, content, payload)
    triple for the messages table, so the admin panel renders the real reply
    the customer received instead of a summary string."""
    if isinstance(message, TextMessageV2):
        # TextMessageV2 is not a TextMessage subclass; without this branch the
        # fallback would label it "[TextMessageV2]" instead of its real text.
        return "text", message.text, None
    if isinstance(message, TextMessage):
        return "text", message.text, None
    if isinstance(message, ImageMessage):
        return "image", "[Image]", {
            "url": message.original_content_url,
            "preview_url": message.preview_image_url,
        }
    if isinstance(message, VideoMessage):
        return "video", "[Video]", {
            "url": message.original_content_url,
            "preview_url": message.preview_image_url,
        }
    if isinstance(message, AudioMessage):
        return "audio", "[Audio]", {
            "url": message.original_content_url,
            "duration": message.duration,
        }
    if isinstance(message, StickerMessage):
        return "sticker", "[Sticker]", {
            "package_id": str(message.package_id),
            "sticker_id": str(message.sticker_id),
        }
    if isinstance(message, LocationMessage):
        content = message.title or message.address or "[Location]"
        return "location", content, {
            "lat": message.latitude,
            "lng": message.longitude,
            "address": message.address,
        }
    if isinstance(message, FlexMessage):
        return "flex", message.alt_text or "Rich Content", None
    if isinstance(message, TemplateMessage):
        return "template", message.alt_text or "[Template]", None
    if isinstance(message, ImagemapMessage):
        return "imagemap", message.alt_text or "[Imagemap]", None
    alt = getattr(message, "alt_text", None) or getattr(message, "text", None)
    return "text", alt or f"[{type(message).__name__}]", None


class LineService:
    def __init__(self):
        self._api = None
        self._blob_api = None
        self._cb_failures = 0
        self._cb_open_until: Optional[datetime] = None
        self._cb_failure_threshold = 5
        self._cb_recovery_timeout_seconds = 30
        # Read-only quota calls get their own breaker: an informational
        # readout must never trip (or be tripped by) citizen pushes.
        self._quota_cb_failures = 0
        self._quota_cb_open_until: Optional[datetime] = None

    @property
    def api(self) -> AsyncMessagingApi:
        """Lazy initialization of LINE API client"""
        if self._api is None:
            self._api = get_line_bot_api()
        return self._api

    @property
    def blob_api(self) -> AsyncMessagingApiBlob:
        """Lazy initialization of LINE Blob API client"""
        if self._blob_api is None:
            self._blob_api = AsyncMessagingApiBlob(get_async_api_client())
        return self._blob_api

    async def _call_with_circuit(self, operation: str, call):
        return await self._call_with_breaker(
            operation, call, "_cb_failures", "_cb_open_until"
        )

    async def _call_with_quota_circuit(self, operation: str, call):
        return await self._call_with_breaker(
            operation, call, "_quota_cb_failures", "_quota_cb_open_until"
        )

    async def _call_with_breaker(
        self, operation: str, call, failures_attr: str, open_attr: str
    ):
        now = datetime.now(timezone.utc)
        open_until = getattr(self, open_attr)
        # Legacy tests/data may still set naive UTC datetimes.
        if open_until and open_until.tzinfo is None:
            open_until = open_until.replace(tzinfo=timezone.utc)
        if open_until and now < open_until:
            logger.warning(
                "LINE circuit open; fast-fail operation=%s until=%s",
                operation,
                open_until.isoformat(),
            )
            raise RuntimeError("LINE API circuit is open")

        try:
            result = await call()
        except Exception as exc:
            failures = getattr(self, failures_attr) + 1
            setattr(self, failures_attr, failures)
            if failures >= self._cb_failure_threshold:
                setattr(
                    self,
                    open_attr,
                    datetime.now(timezone.utc) + timedelta(seconds=self._cb_recovery_timeout_seconds),
                )
                logger.error(
                    "LINE circuit opened after %s failures; operation=%s error=%s",
                    failures,
                    operation,
                    exc,
                )
            else:
                logger.warning(
                    "LINE API failure %s/%s; operation=%s error=%s",
                    failures,
                    self._cb_failure_threshold,
                    operation,
                    exc,
                )
            raise

        if getattr(self, failures_attr) > 0 or getattr(self, open_attr):
            logger.info("LINE circuit closed after successful operation=%s", operation)
        setattr(self, failures_attr, 0)
        setattr(self, open_attr, None)
        return result

    async def reply_text(self, reply_token: str, text: str):
        await self._call_with_circuit(
            "reply_text",
            lambda: self.api.reply_message(
                ReplyMessageRequest(
                    reply_token=reply_token,
                    messages=[TextMessage(text=text)]
                )
            ),
        )

    async def reply_flex(self, reply_token: str, alt_text: str, contents: dict):
        container = FlexContainer.from_dict(contents)
        await self._call_with_circuit(
            "reply_flex",
            lambda: self.api.reply_message(
                ReplyMessageRequest(
                    reply_token=reply_token,
                    messages=[FlexMessage(alt_text=alt_text, contents=container)]
                )
            ),
        )

    async def reply_messages(self, reply_token: str, messages: list):
        """
        Reply with multiple messages at once (max 5 per LINE API).
        
        Args:
            reply_token: LINE reply token
            messages: List of LINE message objects (TextMessage, FlexMessage, etc.)
        """
        if not messages:
            return
        
        # LINE API limit: max 5 messages per reply
        await self._call_with_circuit(
            "reply_messages",
            lambda: self.api.reply_message(
                ReplyMessageRequest(
                    reply_token=reply_token,
                    messages=messages[:5]
                )
            ),
        )

    async def push_messages(self, line_user_id: str, messages: list, retry_key: str | None = None):
        """Push messages to a user proactively (no reply token needed).

        ``retry_key`` is a stable per-attempt id (F10). LINE dedupes a retried
        push under the same key, so a crash after the provider accepted the
        first request does not deliver the reminder twice.
        """
        if not messages:
            return

        # LINE API limit: max 5 messages per push
        await self._call_with_circuit(
            "push_messages",
            lambda: self.api.push_message(
                PushMessageRequest(
                    to=line_user_id,
                    messages=messages[:5]
                ),
                x_line_retry_key=retry_key,
            ),
        )

    async def get_push_quota(self) -> dict:
        """`quota`/`remaining` are None on an unlimited plan. Raises on upstream
        failure so the endpoint can map it to a 502."""
        quota_resp = await self._call_with_quota_circuit(
            "get_message_quota",
            lambda: self.api.get_message_quota(),
        )
        consumption_resp = await self._call_with_quota_circuit(
            "get_message_quota_consumption",
            lambda: self.api.get_message_quota_consumption(),
        )
        quota_raw = getattr(quota_resp, "value", None)
        quota = int(quota_raw) if quota_raw is not None else None
        used = int(getattr(consumption_resp, "total_usage", 0) or 0)
        return {
            "quota": quota,
            "consumption": used,
            "remaining": (max(0, quota - used) if quota is not None else None),
        }

    async def show_loading_animation(self, chat_id: str, loading_seconds: int = 20):
        try:
            await self._call_with_circuit(
                "show_loading_animation",
                lambda: self.api.show_loading_animation(
                    ShowLoadingAnimationRequest(chatId=chat_id, loadingSeconds=loading_seconds)
                ),
            )
        except Exception as e:
            # Helper: Log but don't crash if loading animation fails (e.g. rate limit)
            logger.warning("Error showing loading animation: %s", e)

    async def get_incoming_message_by_line_message_id(
        self,
        db: AsyncSession,
        line_user_id: str,
        line_message_id: str,
    ) -> Optional[Message]:
        """Return an already-persisted incoming LINE message by LINE message id."""
        from app.services.user_identity_service import child_filter, resolve_by_line_id

        user = await resolve_by_line_id(db, line_user_id)
        result = await db.execute(
            select(Message).where(
                child_filter(Message, line_user_id, user.id if user else None),
                Message.direction == MessageDirection.INCOMING,
                Message.payload["line_message_id"].astext == line_message_id,
            ).limit(1)
        )
        # .limit(1) + first(): payload->>'line_message_id' is not unique — a
        # single duplicate row would make scalar_one_or_none() raise
        # MultipleResultsFound and permanently fail every redelivery of the
        # message (review finding L1).
        return result.scalars().first()

    async def save_message(
        self,
        db: AsyncSession,
        line_user_id: str,
        direction: MessageDirection,
        message_type: str,
        content: str,
        payload: dict = None,
        sender_role: str = None,
        operator_name: str = None,
        commit: bool = True,
        user_id: int = None,
    ):
        """
        Save a message to the database.

        Args:
            db: Database session
            line_user_id: LINE user ID
            direction: INCOMING or OUTGOING
            message_type: text, image, sticker, etc.
            content: Message content
            payload: Full JSON payload for complex messages
            sender_role: USER, BOT, or ADMIN
            operator_name: Display name of admin operator (for live chat)
            user_id: Internal user ID (resolved from line_user_id when omitted)
        """
        if user_id is None and line_user_id:
            from app.services.user_identity_service import resolve_by_line_id

            resolved = await resolve_by_line_id(db, line_user_id)
            if not resolved:
                raise RuntimeError(
                    f"ไม่พบผู้ใช้สำหรับ LINE ID {line_user_id} — "
                    "ต้องสร้างผู้ใช้ก่อนบันทึกข้อความ"
                )
            user_id = resolved.id
        message = Message(
            user_id=user_id,
            direction=direction,
            message_type=message_type,
            content=content,
            payload=payload,
            sender_role=sender_role,
            operator_name=operator_name
        )
        db.add(message)
        if commit:
            await db.commit()
            await db.refresh(message)
        else:
            await db.flush()
            await db.refresh(message)
        return message

    async def download_message_content(self, message_id: str, preview: bool = False) -> Tuple[bytes, Optional[str]]:
        """Download message content bytes and content-type from LINE Blob API."""
        try:
            if preview:
                resp = await self.blob_api.get_message_content_preview_with_http_info(message_id=message_id)
                data = bytes(resp.data) if resp and resp.data is not None else b""
                content_type = resp.headers.get("Content-Type") if resp and resp.headers else None
                return data, content_type
            async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT) as client:
                return await _stream_line_bytes(
                    client, message_id, settings.LINE_CHANNEL_ACCESS_TOKEN
                )
        except _MediaTooLarge:
            raise
        except ApiException as e:
            logger.warning("Failed to download LINE media %s (ApiException): %s", message_id, e)
            return b"", None
        except Exception as e:
            logger.warning("Failed to download LINE media %s: %s", message_id, e)
            return b"", None

    @staticmethod
    async def _store_media_row(
        db: AsyncSession, filename: str, mime_type: Optional[str], data: bytes
    ) -> MediaFile:
        """Store bytes as a public MediaFile row (C2). Flushes; caller commits.

        Public follows the rich-menu-image precedent: LINE's servers fetch
        push-image URLs without credentials and admin <img> tags cannot send
        auth headers. Row ids are unguessable UUIDs, set explicitly so the
        serving URL is known before commit.
        """
        media = MediaFile(
            id=uuid4(),
            filename=filename,
            mime_type=mime_type or "application/octet-stream",
            data=data,
            size_bytes=len(data),
            category=detect_category(
                mime_type or "application/octet-stream", filename
            ),
            is_public=True,
        )
        db.add(media)
        await db.flush()
        return media

    @staticmethod
    def _media_file_url(media_id) -> str:
        base = (settings.SERVER_BASE_URL or "").rstrip("/")
        relative_url = f"/api/v1/media/{media_id}"
        return f"{base}{relative_url}" if base else relative_url

    async def persist_line_media(
        self,
        message_id: str,
        media_type: str,
        file_name: Optional[str] = None,
        db: AsyncSession | None = None,
    ) -> dict:
        """
        Download LINE message binary content into a MediaFile row (C2).
        Returns URL metadata for message payload.
        """
        if db is None:
            raise ValueError("persist_line_media requires a db session")

        try:
            data, content_type = await self.download_message_content(message_id=message_id, preview=False)
        except _MediaTooLarge:
            logger.warning(
                "LINE media %s exceeds %d bytes mid-stream — skipping persist",
                message_id, MAX_LINE_MEDIA_BYTES,
            )
            return {
                "url": None,
                "preview_url": None,
                "content_type": None,
                "size": None,
                "file_name": None,
                "skipped": "too_large",
            }
        if not data:
            return {"url": None, "preview_url": None, "content_type": content_type, "size": None}

        if len(data) > MAX_LINE_MEDIA_BYTES:
            logger.warning(
                "LINE media %s too large (%d bytes) — skipping persist",
                message_id, len(data),
            )
            return {
                "url": None,
                "preview_url": None,
                "content_type": content_type,
                "size": len(data),
                "file_name": None,
                "skipped": "too_large",
            }

        ext = ""
        guessed = mimetypes.guess_extension(content_type or "") if content_type else None
        if guessed:
            ext = guessed
        elif media_type == "image":
            ext = ".jpg"
        elif media_type == "video":
            ext = ".mp4"
        elif media_type == "audio":
            ext = ".m4a"

        raw_name = file_name or f"{media_type}_{uuid4().hex}{ext}"
        safe_name = Path(raw_name).name.replace("..", "").strip()
        if not safe_name:
            safe_name = f"{media_type}_{uuid4().hex}{ext}"
        if not Path(safe_name).suffix and ext:
            safe_name = f"{safe_name}{ext}"

        media = await self._store_media_row(db, safe_name, content_type, data)
        absolute_url = self._media_file_url(media.id)

        preview_url = None
        if media_type == "image":
            preview_data, preview_ct = await self.download_message_content(message_id=message_id, preview=True)
            if preview_data and len(preview_data) > MAX_LINE_MEDIA_BYTES:
                logger.warning(
                    "LINE media %s preview too large (%d bytes) — skipping preview",
                    message_id, len(preview_data),
                )
                preview_data = None
            if preview_data:
                preview_name = f"preview_{uuid4().hex}{mimetypes.guess_extension(preview_ct or '') or '.jpg'}"
                preview_media = await self._store_media_row(
                    db, preview_name, preview_ct, preview_data
                )
                preview_url = self._media_file_url(preview_media.id)

        return {
            "url": absolute_url,
            "preview_url": preview_url,
            "content_type": content_type,
            "size": len(data),
            "file_name": safe_name,
        }

    async def persist_operator_upload(
        self,
        data: bytes,
        media_type: str,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        db: AsyncSession | None = None,
    ) -> dict:
        """Persist operator-uploaded media as a MediaFile row (C2)."""
        if db is None:
            raise ValueError("persist_operator_upload requires a db session")

        ext = ""
        guessed = mimetypes.guess_extension(content_type or "") if content_type else None
        if guessed:
            ext = guessed
        elif media_type == "image":
            ext = ".jpg"

        base_name = Path(file_name or f"{media_type}_{uuid4().hex}{ext}").name
        if not Path(base_name).suffix and ext:
            base_name = f"{base_name}{ext}"
        if not base_name:
            base_name = f"{media_type}_{uuid4().hex}{ext}"

        safe_name = f"{uuid4().hex}_{base_name}"
        media = await self._store_media_row(db, safe_name, content_type, data)
        absolute_url = self._media_file_url(media.id)

        return {
            "url": absolute_url,
            "preview_url": absolute_url if media_type == "image" else None,
            "content_type": content_type,
            "size": len(data),
            "file_name": safe_name,
        }

    async def push_image_message(
        self,
        line_user_id: str,
        image_url: str,
        preview_url: Optional[str] = None,
        retry_key: str | None = None,
    ):
        """Push image message via LINE using public HTTPS URLs."""
        await self._call_with_circuit(
            "push_image_message",
            lambda: self.api.push_message(
                PushMessageRequest(
                    to=line_user_id,
                    messages=[
                        ImageMessage(
                            original_content_url=image_url,
                            preview_image_url=preview_url or image_url,
                        )
                    ],
                ),
                x_line_retry_key=retry_key,
            ),
        )

# Singleton instance
line_service = LineService()


async def resolve_raw_for_push(db: AsyncSession, user) -> str:
    """Resolve the raw LINE user ID for outbound push (fail-loud)."""
    from app.services.user_identity_service import decrypt_user_line_id

    if user is None:
        raise RuntimeError("resolve_raw_for_push: ไม่พบผู้ใช้ — ไม่สามารถส่งข้อความ push ได้")
    return decrypt_user_line_id(user)

