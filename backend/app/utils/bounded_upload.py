from fastapi import HTTPException, UploadFile

DEFAULT_UPLOAD_CHUNK_SIZE = 65536


async def read_bounded_upload(
    upload: UploadFile,
    max_bytes: int,
    *,
    detail: str = "File too large",
    chunk_size: int = DEFAULT_UPLOAD_CHUNK_SIZE,
) -> bytes:
    """Checks upload.size first so declared-oversize bodies are never read."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    if upload.size is not None and upload.size > max_bytes:
        raise HTTPException(status_code=413, detail=detail)

    buf = bytearray()
    while True:
        chunk = await upload.read(min(chunk_size, max_bytes - len(buf) + 1))
        if not chunk:
            break
        buf.extend(chunk)
        # Re-check per chunk because multipart size headers may be missing or spoofed.
        if len(buf) > max_bytes:
            raise HTTPException(status_code=413, detail=detail)

    return bytes(buf)
