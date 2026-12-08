"""Shared LINE Messaging API payload validation for broadcasts."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from linebot.v3.messaging import (
    AudioMessage,
    FlexContainer,
    FlexMessage,
    ImagemapMessage,
    ImageMessage,
    LocationMessage,
    Message,
    StickerMessage,
    TemplateMessage,
    TextMessage,
    TextMessageV2,
    VideoMessage,
)

LINE_MAX_TEXT_UTF16_UNITS = 5000
LINE_MAX_ALT_TEXT_UTF16_UNITS = 400
LINE_MAX_IMAGE_URL_LENGTH = 2000
LINE_MAX_MESSAGES_PER_REQUEST = 5


class BroadcastValidationError(ValueError):
    """Permanent pre-send validation failure; the broadcast is marked INVALID."""


def utf16_length(value: str) -> int:
    """Count UTF-16 code units matching LINE Messaging API character limits."""
    return len(value.encode("utf-16-le")) // 2


def validate_text_content(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        raise BroadcastValidationError("Broadcast has no valid messages: text cannot be empty")
    if utf16_length(text) > LINE_MAX_TEXT_UTF16_UNITS:
        raise BroadcastValidationError(
            f"Broadcast has no valid messages: text exceeds LINE limit of {LINE_MAX_TEXT_UTF16_UNITS} UTF-16 code units"
        )
    return text


def validate_https_url(url: Any, *, field: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise BroadcastValidationError(f"Broadcast has no valid messages: {field} is required")
    trimmed = url.strip()
    if len(trimmed) > LINE_MAX_IMAGE_URL_LENGTH or utf16_length(trimmed) > LINE_MAX_IMAGE_URL_LENGTH:
        raise BroadcastValidationError(
            f"Broadcast has no valid messages: {field} exceeds {LINE_MAX_IMAGE_URL_LENGTH} characters"
        )
    parsed = urlparse(trimmed)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise BroadcastValidationError(f"Broadcast has no valid messages: {field} must be a valid https:// URL")
    return trimmed


def validate_alt_text(alt_text: Any, *, field: str = "alt_text") -> str:
    if not isinstance(alt_text, str) or not alt_text.strip():
        raise BroadcastValidationError(f"Broadcast has no valid messages: {field} is required")
    trimmed = alt_text.strip()
    if utf16_length(trimmed) > LINE_MAX_ALT_TEXT_UTF16_UNITS:
        raise BroadcastValidationError(
            f"Broadcast has no valid messages: {field} exceeds LINE limit of {LINE_MAX_ALT_TEXT_UTF16_UNITS} UTF-16 code units"
        )
    return trimmed


def build_validated_flex_message(flex_content: Any, alt_text: Any) -> FlexMessage:
    if not isinstance(flex_content, dict) or flex_content.get("type") not in ("bubble", "carousel"):
        raise BroadcastValidationError(
            "Broadcast has no valid messages: Flex content must be a JSON object with type 'bubble' or 'carousel'"
        )
    validated_alt = validate_alt_text(alt_text)
    try:
        container = FlexContainer.from_dict(flex_content)
        message = FlexMessage(alt_text=validated_alt, contents=container)
        message.to_dict()
    except BroadcastValidationError:
        raise
    except Exception as exc:
        raise BroadcastValidationError(f"Broadcast has no valid messages: invalid Flex payload ({exc})") from exc
    return message


def validate_line_message(message: Any) -> Message:
    """Validate an already-constructed LINE SDK message against provider constraints."""
    if message is None or not isinstance(message, Message):
        raise BroadcastValidationError("Broadcast has no valid messages: unsupported or empty LINE message")

    if isinstance(message, (TextMessage, TextMessageV2)):
        validate_text_content(message.text)
    elif isinstance(message, ImageMessage):
        validate_https_url(message.original_content_url, field="original_url")
        validate_https_url(message.preview_image_url, field="preview_url")
    elif isinstance(message, FlexMessage):
        validate_alt_text(message.alt_text)
        if message.contents is None:
            raise BroadcastValidationError("Broadcast has no valid messages: Flex contents missing")
    elif isinstance(message, TemplateMessage):
        validate_alt_text(message.alt_text)
        if message.template is None:
            raise BroadcastValidationError("Broadcast has no valid messages: template payload missing")
    elif isinstance(message, VideoMessage):
        validate_https_url(message.original_content_url, field="original_url")
        validate_https_url(message.preview_image_url, field="preview_url")
    elif isinstance(message, AudioMessage):
        validate_https_url(message.original_content_url, field="original_url")
        if not isinstance(message.duration, int) or message.duration <= 0:
            raise BroadcastValidationError("Broadcast has no valid messages: audio duration must be positive")
    elif isinstance(message, ImagemapMessage):
        validate_https_url(message.base_url, field="base_url")
        validate_alt_text(message.alt_text)
    elif isinstance(message, LocationMessage):
        if not isinstance(message.title, str) or not message.title.strip():
            raise BroadcastValidationError("Broadcast has no valid messages: location title is required")
        if not isinstance(message.address, str) or not message.address.strip():
            raise BroadcastValidationError("Broadcast has no valid messages: location address is required")
    elif isinstance(message, StickerMessage):
        if not str(getattr(message, "package_id", "") or "").strip() or not str(getattr(message, "sticker_id", "") or "").strip():
            raise BroadcastValidationError("Broadcast has no valid messages: sticker package_id and sticker_id are required")

    try:
        message.to_dict()
    except Exception as exc:
        raise BroadcastValidationError(f"Broadcast has no valid messages: invalid LINE message ({exc})") from exc
    return message
