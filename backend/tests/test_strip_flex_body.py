"""Characterization of `strip_flex_body`.

The function has exactly one caller: the bot reply path queues the intent's
text as a separate TextMessage, so the inline Flex payload must lose its
header/body/footer to avoid showing the same text twice. A bubble whose only
content is a body therefore degrades to an empty bubble, which is accepted
because that shape carries no image to keep.
"""
import pytest

from app.utils.url_utils import strip_flex_body


def test_bubble_keeps_hero_size_and_styles_and_drops_the_text_sections():
    payload = {
        "type": "bubble",
        "header": {"type": "box", "layout": "vertical", "contents": [{"type": "text", "text": "H"}]},
        "hero": {"type": "image", "url": "https://cdn.example/h.jpg"},
        "body": {"type": "box", "layout": "vertical", "contents": [{"type": "text", "text": "B"}]},
        "footer": {"type": "box", "layout": "vertical", "contents": [{"type": "text", "text": "F"}]},
        "size": "kilo",
        "styles": {"body": {"backgroundColor": "#EEF4FF"}},
    }

    stripped = strip_flex_body(payload)

    assert stripped == {
        "type": "bubble",
        "hero": {"type": "image", "url": "https://cdn.example/h.jpg"},
        "size": "kilo",
        "styles": {"body": {"backgroundColor": "#EEF4FF"}},
    }
    for dropped in ("header", "body", "footer"):
        assert dropped not in stripped


def test_carousel_strips_every_column():
    payload = {
        "type": "carousel",
        "contents": [
            {
                "type": "bubble",
                "header": {"type": "box", "layout": "vertical",
                           "contents": [{"type": "text", "text": "H1"}]},
                "hero": {"type": "image", "url": "https://cdn.example/a.jpg"},
                "body": {"type": "box", "layout": "vertical",
                         "contents": [{"type": "text", "text": "A"}]},
                "footer": {"type": "box", "layout": "vertical",
                           "contents": [{"type": "text", "text": "F1"}]},
            },
            {"type": "bubble", "hero": {"type": "image", "url": "https://cdn.example/b.jpg"}},
        ],
    }

    stripped = strip_flex_body(payload)

    assert stripped["type"] == "carousel"
    assert [b["hero"]["url"] for b in stripped["contents"]] == [
        "https://cdn.example/a.jpg",
        "https://cdn.example/b.jpg",
    ]
    for column in stripped["contents"]:
        assert "header" not in column
        assert "body" not in column
        assert "footer" not in column


def test_carousel_drops_an_entry_that_is_not_a_bubble():
    """LINE carousel contents are bubbles only; a stray entry is discarded."""
    payload = {
        "type": "carousel",
        "contents": [
            {"type": "text", "text": "not a bubble"},
            {"type": "bubble", "hero": {"type": "image", "url": "https://cdn.example/a.jpg"}},
        ],
    }

    stripped = strip_flex_body(payload)

    assert [b["type"] for b in stripped["contents"]] == ["bubble"]


def test_a_body_only_bubble_degrades_to_an_empty_bubble():
    """Accepted: the text reaches the citizen as the separate TextMessage."""
    stripped = strip_flex_body(
        {"type": "bubble", "body": {"type": "box", "layout": "vertical",
                                    "contents": [{"type": "text", "text": "only text"}]}}
    )

    assert stripped == {"type": "bubble"}


@pytest.mark.parametrize("payload", [{}, {"type": "template"}, None])
def test_a_payload_that_is_not_a_bubble_or_carousel_is_returned_unchanged(payload):
    assert strip_flex_body(payload) == payload
