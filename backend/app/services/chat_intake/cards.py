"""LINE Flex cards and quick replies for chat intake.

A reply is still its plain text (history, tests, fallback); the card and
buttons ride along. Button payloads carry IDs only, never citizen data.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from linebot.v3.messaging import (
    CameraAction,
    CameraRollAction,
    FlexContainer,
    FlexMessage,
    ImageMessage,
    MessageAction,
    PostbackAction,
    QuickReply,
    QuickReplyItem,
    TextMessage,
)

from app.services.chat_intake.transitions import DraftSnapshot
from app.services.line_theme import BRAND_NAVY, TEXT_SECONDARY

POSTBACK_PREFIX = "ci|"
# Words a citizen types that more than one kind of draft answers to.
ENTRY_COMMANDS = frozenset({"แจ้งเรื่อง", "แจ้งเรื่องใหม่"})
RESUME_COMMAND = "เริ่มแจ้งเรื่อง"
CANCEL_COMMAND = "ยกเลิก"
REMOVE_PHOTO_COMMAND = "ลบรูปล่าสุด"
BACK_COMMAND = "ย้อนกลับ"
CONTINUE_COMMAND = "ทำต่อ"
YES_COMMANDS = frozenset({"ใช่", "ยืนยันยกเลิก"})
NO_COMMANDS = frozenset({"ไม่", CONTINUE_COMMAND})
EDIT_PATTERN = re.compile(r"แก้ไข\s*([0-9]{1,2})")
ADD_COMMAND = "เพิ่มรูป"
ADD_PATTERN = re.compile(rf"{ADD_COMMAND}(?: #?([0-9]{{1,9}}))?")
# Service menu buttons that other handlers answer. A draft never takes them.
STAFF_BUTTON = "ติดต่อเจ้าหน้าที่"
FAQ_BUTTON = "คำถามที่พบบ่อย"
PRIVACY_NOTICE_URL = "https://www.moj.go.th/th/view/qjyfq3tjg63cq4y3niwbxe17"
_DANGER = "#B91C1C"
# LINE limits for action labels.
_BUTTON_LABEL = 40
_QUICK_LABEL = 20
_TILES_PER_ROW = 3


@dataclass(frozen=True, slots=True)
class Button:
    label: str
    command: str
    arg: str = ""
    style: str = "secondary"


@dataclass(frozen=True, slots=True)
class LinkButton:
    """Opens a web page. It is not bound to a draft, so it never goes stale."""

    label: str
    url: str


PRIVACY_LINK = LinkButton("ประกาศความเป็นส่วนตัว", PRIVACY_NOTICE_URL)


def notice_line(sentence: str) -> str:
    """The privacy sentence with its link, for the plain-text form of a card."""
    return f"{sentence} {PRIVACY_NOTICE_URL}"


@dataclass(frozen=True, slots=True)
class Token:
    """What a button is bound to. A newer draft version makes it stale."""

    draft_id: str
    version: int

    def data(self, button: Button) -> str:
        return f"{POSTBACK_PREFIX}{self.draft_id}|{self.version}|{button.command}|{button.arg}"


class IntakeReply(str):
    """Reply text plus how to draw it on LINE."""

    alt: str = ""
    bubble: dict | None = None
    quick: tuple[QuickReplyItem, ...] = ()
    lead: str = ""
    # https picture sent above the card.
    image_url: str | None = None
    # Replies sent together on one token, in place of this one's own card.
    parts: tuple[IntakeReply, ...] = ()
    # Run once the caller's transaction has committed.
    after_commit: Callable[[], Awaitable[None]] | None = None

    def __new__(
        cls,
        text: str,
        *,
        bubble: dict | None = None,
        alt: str = "",
        quick: Sequence[QuickReplyItem] = (),
        lead: str = "",
        image_url: str | None = None,
        after_commit: Callable[[], Awaitable[None]] | None = None,
    ) -> "IntakeReply":
        reply = super().__new__(cls, f"{lead}\n\n{text}" if lead else text)
        reply.bubble, reply.alt, reply.quick, reply.lead = bubble, alt, tuple(quick), lead
        reply.image_url, reply.after_commit = image_url, after_commit
        return reply

    def messages(self) -> list:
        if self.parts:
            return [message for part in self.parts for message in part.messages()]
        quick = QuickReply(items=list(self.quick)) if self.quick else None
        if self.bubble is None:
            return [TextMessage(text=str(self), quickReply=quick)]
        card = FlexMessage(
            altText=self.alt, contents=FlexContainer.from_dict(self.bubble), quickReply=quick
        )
        above: list = [TextMessage(text=self.lead)] if self.lead else []
        if self.image_url:
            above.append(ImageMessage(originalContentUrl=self.image_url, previewImageUrl=self.image_url))
        return [*above, card]


def with_lead(lead: str, reply: str) -> IntakeReply:
    if not isinstance(reply, IntakeReply):
        return IntakeReply(reply, lead=lead)
    if reply.lead == lead:
        return reply
    led = IntakeReply(
        str(reply), bubble=reply.bubble, alt=reply.alt, quick=reply.quick, lead=lead, image_url=reply.image_url
    )
    if reply.lead:
        # The text already carries the first lead; the card would lose it.
        led.lead = f"{lead}\n\n{reply.lead}"
    return led


def joined(*replies: IntakeReply) -> IntakeReply:
    """One reply that sends each in turn and records all their text."""
    together = IntakeReply("\n\n".join(replies))
    together.parts = replies
    return together


def quick_reply(token: Token, *buttons: Button) -> list[QuickReplyItem]:
    return [
        QuickReplyItem(
            action=PostbackAction(
                label=button.label[:_QUICK_LABEL], data=token.data(button), displayText=button.label
            )
        )
        for button in buttons
    ]


def message_quick_reply(*choices: tuple[str, str]) -> list[QuickReplyItem]:
    """(label, text) buttons that send text, so they outlive the draft."""
    return [QuickReplyItem(action=MessageAction(label=label, text=text)) for label, text in choices]


def photo_quick_reply() -> list[QuickReplyItem]:
    return [
        QuickReplyItem(action=CameraAction(label="ถ่ายรูป")),
        QuickReplyItem(action=CameraRollAction(label="เลือกรูป")),
    ]


def token_of(draft: DraftSnapshot) -> Token:
    return Token(draft.draft_id, draft.version)


def is_add_command(text: str) -> bool:
    return ADD_PATTERN.fullmatch(text) is not None


def _text(text: str, **extra: object) -> dict:
    return {"type": "text", "text": text, "wrap": True, "size": "sm", **extra}


def _postback(token: Token, button: Button) -> dict:
    return {
        "type": "postback",
        "label": button.label[:_BUTTON_LABEL],
        "data": token.data(button),
        "displayText": button.label[:300],
    }


def _button(token: Token, button: Button) -> dict:
    component = {
        "type": "button",
        "height": "sm",
        "style": "link" if button.style == "danger" else button.style,
        "action": _postback(token, button),
    }
    color = {"primary": BRAND_NAVY, "link": BRAND_NAVY, "danger": _DANGER}.get(button.style)
    if color:
        component["color"] = color
    return component


def _link(button: LinkButton) -> dict:
    return {
        "type": "button",
        "height": "sm",
        "style": "link",
        "color": BRAND_NAVY,
        "action": {"type": "uri", "label": button.label[:_BUTTON_LABEL], "uri": button.url},
    }


def bubble(
    token: Token,
    title: str,
    subtitle: str,
    *,
    body: Sequence[dict] = (),
    buttons: Sequence[Button | LinkButton] = (),
    rows: bool = False,
) -> dict:
    card: dict = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": BRAND_NAVY,
            "paddingAll": "16px",
            "spacing": "4px",
            "contents": [
                {"type": "text", "text": title, "weight": "bold", "size": "lg", "color": "#FFFFFF"},
                {"type": "text", "text": subtitle, "size": "xs", "color": "#DBEAFE"},
            ],
        },
    }
    if body:
        card["body"] = {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "16px",
            "paddingBottom": "8px",
            "spacing": "none" if rows else "8px",
            "contents": list(body),
        }
    if buttons:
        card["footer"] = {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "16px",
            "paddingTop": "8px" if body else "16px",
            "spacing": "8px",
            "contents": [
                _link(button) if isinstance(button, LinkButton) else _button(token, button)
                for button in buttons
            ],
        }
    return card


def paragraph(text: str) -> dict:
    return _text(text)


def _tile(token: Token, button: Button, note: str) -> dict:
    return {
        "type": "box",
        "layout": "vertical",
        "flex": 1,
        "paddingAll": "8px",
        "cornerRadius": "8px",
        "borderWidth": "1px",
        "borderColor": BRAND_NAVY,
        "action": _postback(token, button),
        "contents": [
            _text(button.label, align="center", weight="bold", color=BRAND_NAVY),
            {"type": "text", "text": note, "size": "xs", "align": "center", "color": TEXT_SECONDARY},
        ],
    }


def tile_rows(token: Token, tiles: Sequence[tuple[Button, str]]) -> list[dict]:
    """Small (button, note) tap targets, three to a row, for choices too many for full buttons."""
    rows = []
    for start in range(0, len(tiles), _TILES_PER_ROW):
        cells = [_tile(token, button, note) for button, note in tiles[start : start + _TILES_PER_ROW]]
        blanks = [{"type": "filler"}] * (_TILES_PER_ROW - len(cells))
        rows.append({"type": "box", "layout": "horizontal", "spacing": "8px", "contents": [*cells, *blanks]})
    return rows


def edit_row(token: Token, number: int, title: str, value: str) -> dict:
    """One answer in the review. The whole row is the tap target."""
    return {
        "type": "box",
        "layout": "baseline",
        "spacing": "12px",
        "paddingTop": "8px",
        "paddingBottom": "8px",
        "action": {
            "type": "postback",
            "label": "แก้ไข",
            "data": token.data(Button("แก้ไข", "edit", str(number))),
            "displayText": f"แก้ไข {title}",
        },
        "contents": [
            _text(title, color=TEXT_SECONDARY, flex=3),
            _text(value or "-", flex=5),
            _text("แก้ไข", color=BRAND_NAVY, weight="bold", flex=0, wrap=False),
        ],
    }
