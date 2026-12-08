"""LINE fetches an imagemap at `{base_url}/{width}`; that route must answer."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import media as media_endpoints


def _media(mime_type="image/png"):
    return SimpleNamespace(
        data=b"\x89PNG\r\n\x1a\n",
        mime_type=mime_type,
        filename="menu.png",
        public_token="tok",
        is_public=True,
    )


@pytest.fixture
def fake_media(monkeypatch):
    async def _load(_token):
        return _media()

    monkeypatch.setattr(media_endpoints, "_load_public_media", _load)


@pytest.mark.parametrize("width", [240, 300, 460, 700, 1040])
@pytest.mark.asyncio
async def test_imagemap_width_variant_serves_the_public_file(fake_media, width):
    response = await media_endpoints.get_public_file_imagemap_width("tok", width)

    assert response.status_code == 200
    assert response.media_type == "image/png"
    assert response.body == b"\x89PNG\r\n\x1a\n"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.asyncio
async def test_imagemap_rejects_a_width_line_never_requests(fake_media):
    with pytest.raises(HTTPException) as excinfo:
        await media_endpoints.get_public_file_imagemap_width("tok", 999)

    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_imagemap_rejects_a_non_image_source(monkeypatch):
    async def _load(_token):
        return _media(mime_type="application/pdf")

    monkeypatch.setattr(media_endpoints, "_load_public_media", _load)
    with pytest.raises(HTTPException) as excinfo:
        await media_endpoints.get_public_file_imagemap_width("tok", 1040)

    assert excinfo.value.status_code == 404
