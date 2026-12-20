"""Shared magic-byte sniffing: single enforcement point for upload mime checks."""
from pathlib import Path
from typing import Optional

_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ACTIVE_TEXT_TOKENS = ("<!doctype", "<html", "<script", "<svg", "<?xml")


def sniff_mime(data: bytes) -> Optional[str]:
    """Real mime from magic bytes, or None when the bytes are neither PNG,
    JPEG, nor PDF."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"%PDF"):
        return "application/pdf"
    return None


def sniff_live_chat_mime(data: bytes, filename: Optional[str] = None) -> Optional[str]:
    """Sniff live-chat attachment MIME types while rejecting active content.

    Matches MessageInput.tsx accept types without allowing SVG or HTML-in-text
    payloads that could execute when served from stored media URLs.
    """
    base_mime = sniff_mime(data)
    if base_mime is not None:
        return base_mime

    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"

    ext = Path(filename).suffix.lower() if filename else ""

    if data.startswith(_ZIP_MAGICS):
        if ext == ".docx":
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext == ".xlsx":
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return "application/zip"

    if data.startswith(_OLE2_MAGIC):
        if ext == ".doc":
            return "application/msword"
        if ext == ".xls":
            return "application/vnd.ms-excel"
        return None

    if ext == ".txt" and len(data) > 0 and b"\x00" not in data:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
        lower_text = text.lower()
        if any(token in lower_text for token in _ACTIVE_TEXT_TOKENS):
            return None
        return "text/plain"

    return None
