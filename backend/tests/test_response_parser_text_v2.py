"""Text v2 reply objects must keep their substitution map.

A `{}` placeholder with a substitution map renders as an emoji or a replaced
value in LINE. Downgrading the message to plain text shipped the literal
braces to the citizen (2026-11-30 audit).
"""
from types import SimpleNamespace

import pytest
from linebot.v3.messaging import TextMessage, TextMessageV2

from app.models.reply_object import ObjectType
from app.services.response_parser import build_message_from_object


def _obj(object_type, payload):
    return SimpleNamespace(
        object_id="text_v2_1",
        object_type=object_type,
        payload=payload,
        alt_text="alt",
        name="name",
    )


def test_text_v2_with_substitution_keeps_the_map():
    obj = _obj(
        ObjectType.TEXT_V2,
        {
            "text": "{name} ขอบคุณครับ {star}",
            "substitution": {
                "name": {"type": "mention", "mentionee": {"type": "user", "userId": "U1"}},
                "star": {"type": "emoji", "productId": "5ac1bfd5040ab15980c9b435",
                         "emojiId": "001"},
            },
        },
    )
    message = build_message_from_object(obj)

    assert isinstance(message, TextMessageV2)
    assert message.text == "{name} ขอบคุณครับ {star}"
    assert set(message.substitution or {}) == {"name", "star"}


def test_text_v2_without_substitution_is_still_text_v2():
    obj = _obj(ObjectType.TEXT_V2, {"text": "hello"})
    message = build_message_from_object(obj)

    assert isinstance(message, TextMessageV2)
    assert message.substitution is None


def test_plain_text_stays_a_plain_text_message():
    obj = _obj(ObjectType.TEXT, {"text": "hello"})
    message = build_message_from_object(obj)

    assert isinstance(message, TextMessage)
    assert not isinstance(message, TextMessageV2)


@pytest.mark.parametrize("empty", [None, {}, "nope"])
def test_text_v2_with_a_non_dict_substitution_is_not_passed_through(empty):
    obj = _obj(ObjectType.TEXT_V2, {"text": "hello", "substitution": empty})
    message = build_message_from_object(obj)

    assert isinstance(message, TextMessageV2)
    assert message.substitution is None
