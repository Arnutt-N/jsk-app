from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import admin_live_chat
from app.utils.bounded_upload import read_bounded_upload
from app.utils.mime_sniff import sniff_live_chat_mime

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
GIF87_BYTES = b"GIF87a" + b"\x00" * 8
GIF89_BYTES = b"GIF89a" + b"\x00" * 8
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 8
PDF_BYTES = b"%PDF-1.4\nbody"
ZIP_LOCAL = b"PK\x03\x04" + b"\x00" * 12
ZIP_EMPTY = b"PK\x05\x06" + b"\x00" * 12
ZIP_SPAN = b"PK\x07\x08" + b"\x00" * 12
OLE2_BYTES = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 12


class _ChunkedUpload:
    def __init__(self, chunks: list[bytes], size: int | None):
        self._chunks = list(chunks)
        self.size = size
        self.read_calls: list[int] = []

    async def read(self, n: int = -1) -> bytes:
        self.read_calls.append(n)
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


@pytest.mark.asyncio
async def test_read_bounded_upload_spoofed_small_size_stops_early():
    upload = _ChunkedUpload(
        [b"1234", b"5678", b"9012", b"extra", b""],
        size=4,
    )
    with pytest.raises(HTTPException) as exc:
        await read_bounded_upload(upload, max_bytes=10, detail="too big", chunk_size=4)

    assert exc.value.status_code == 413
    assert exc.value.detail == "too big"
    assert upload.read_calls == [4, 4, 3]


@pytest.mark.asyncio
async def test_read_bounded_upload_rejects_invalid_bounds():
    upload = _ChunkedUpload([b"a", b""], size=1)
    with pytest.raises(ValueError, match="max_bytes"):
        await read_bounded_upload(upload, max_bytes=-1)
    with pytest.raises(ValueError, match="chunk_size"):
        await read_bounded_upload(upload, max_bytes=10, chunk_size=0)
    with pytest.raises(ValueError, match="chunk_size"):
        await read_bounded_upload(upload, max_bytes=10, chunk_size=-4)


@pytest.mark.asyncio
async def test_read_bounded_upload_exact_limit_succeeds():
    upload = _ChunkedUpload([b"1234", b"567890", b""], size=10)
    data = await read_bounded_upload(upload, max_bytes=10, chunk_size=6)
    assert data == b"1234567890"


@pytest.mark.asyncio
async def test_read_bounded_upload_declared_oversize_skips_read():
    upload = _ChunkedUpload([b"0" * 64], size=64)
    with pytest.raises(HTTPException) as exc:
        await read_bounded_upload(upload, max_bytes=10)

    assert exc.value.status_code == 413
    assert upload.read_calls == []


@pytest.mark.parametrize(
    ("data", "filename", "expected"),
    [
        (PNG_BYTES, "a.png", "image/png"),
        (JPEG_BYTES, "a.jpg", "image/jpeg"),
        (GIF87_BYTES, "a.gif", "image/gif"),
        (GIF89_BYTES, "a.gif", "image/gif"),
        (WEBP_BYTES, "a.webp", "image/webp"),
        (PDF_BYTES, "a.pdf", "application/pdf"),
        (
            ZIP_LOCAL,
            "report.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            ZIP_LOCAL,
            "sheet.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (ZIP_LOCAL, "archive.zip", "application/zip"),
        (ZIP_EMPTY, "empty.zip", "application/zip"),
        (ZIP_SPAN, "spanned.zip", "application/zip"),
        (OLE2_BYTES, "legacy.doc", "application/msword"),
        (OLE2_BYTES, "legacy.xls", "application/vnd.ms-excel"),
        ("สวัสดี plain text".encode("utf-8"), "note.txt", "text/plain"),
    ],
)
def test_sniff_live_chat_mime_accepts_safe_types(data, filename, expected):
    assert sniff_live_chat_mime(data, filename) == expected


@pytest.mark.parametrize(
    ("data", "filename"),
    [
        (b"<html><body>hi</body></html>", "evil.png"),
        (b"<!DOCTYPE html><html></html>", "evil.txt"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "evil.svg"),
        (b"<?xml version='1.0'?><svg/>", "evil.txt"),
        (b"alert(1)", "evil.js"),
        (b"MZ\x90\x00\x03\x00", "app.exe"),
        (b"\x7fELF\x02\x01\x01\x00", "bin"),
        (b"#!/bin/sh\necho hi\n", "run.sh"),
        (b"hello <script>alert(1)</script>", "note.txt"),
        (b"hello\n<svg onload=alert(1)>", "note.txt"),
        (b"\xef\xbb\xbf<svg onload=alert(1)>", "note.txt"),
        (b"\xef\xbb\xbf<html><body>hi</body></html>", "note.txt"),
        (b"  <html><body>hi</body></html>", "note.txt"),
        (b"<svg onload=alert(1)>", "note.txt"),
        (b"has\x00nul", "note.txt"),
        (b"", "note.txt"),
        (b"\xff\xfe\xfd", "note.txt"),
        (OLE2_BYTES, "unknown.bin"),
        (b"\x01\x02\x03\x04", "blob.bin"),
    ],
)
def test_sniff_live_chat_mime_rejects_unsafe_or_unknown(data, filename):
    assert sniff_live_chat_mime(data, filename) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "filename"),
    [
        (b"<html><script>alert(1)</script></html>", "evil.png"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "evil.png"),
    ],
)
async def test_send_media_rejects_spoofed_active_payload(payload, filename):
    db = AsyncMock()
    current_user = SimpleNamespace(id=7)
    upload = SimpleNamespace(
        size=len(payload),
        filename=filename,
        content_type="image/png",
        read=AsyncMock(side_effect=[payload, b""]),
    )
    with patch.object(
        admin_live_chat.live_chat_service,
        "send_media_message",
        new=AsyncMock(),
    ) as send_mock:
        with pytest.raises(HTTPException) as exc:
            await admin_live_chat.send_media("U1", upload, db, current_user)

    assert exc.value.status_code == 422
    send_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_media_passes_sniffed_mime_over_spoofed_header():
    db = AsyncMock()
    current_user = SimpleNamespace(id=7)
    upload = SimpleNamespace(
        size=len(PNG_BYTES),
        filename="photo.txt",
        content_type="text/html",
        read=AsyncMock(side_effect=[PNG_BYTES, b""]),
    )
    with (
        patch.object(
            admin_live_chat.live_chat_service,
            "send_media_message",
            new=AsyncMock(
                return_value={"success": True, "message": {"created_at": "2026-01-01T00:00:00Z"}}
            ),
        ) as send_mock,
        patch.object(
            admin_live_chat.live_chat_service,
            "get_conversation_identity",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            admin_live_chat,
            "notify_admins_message_sent",
            new=AsyncMock(),
        ),
    ):
        await admin_live_chat.send_media("U1", upload, db, current_user)

    assert send_mock.await_args.kwargs["content_type"] == "image/png"
