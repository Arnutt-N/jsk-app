"""LINE Flex cards and quick replies for chat intake.

A reply is still its plain text (history, tests, fallback); the card and
buttons ride along. Button payloads carry IDs only, never citizen data.
"""

from __future__ import annotations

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

from app.services.line_theme import BRAND_NAVY, TEXT_SECONDARY

POSTBACK_PREFIX = "ci|"
# Words a citizen types that both intake and supplement drafts answer to.
ENTRY_COMMANDS = frozenset({"แจ้งเรื่อง", "แจ้งเรื่องใหม่"})
RESUME_COMMAND = "เริ่มแจ้งเรื่อง"
CANCEL_COMMAND = "ยกเลิก"
REMOVE_PHOTO_COMMAND = "ลบรูปล่าสุด"
# Service menu buttons that other handlers answer. A draft never takes them.
STAFF_BUTTON = "ติดต่อเจ้าหน้าที่"
FAQ_BUTTON = "คำถามที่พบบ่อย"
_DANGER = "#B91C1C"
# LINE limits for action labels.
_BUTTON_LABEL = 40
_QUICK_LABEL = 20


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
    return IntakeReply(
        str(reply), bubble=reply.bubble, alt=reply.alt, quick=reply.quick, lead=lead, image_url=reply.image_url
    )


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


def _text(text: str, **extra: object) -> dict:
    return {"type": "text", "text": text, "wrap": True, "size": "sm", **extra}


def _button(token: Token, button: Button) -> dict:
    component = {
        "type": "button",
        "height": "sm",
        "style": "link" if button.style == "danger" else button.style,
        "action": {
            "type": "postback",
            "label": button.label[:_BUTTON_LABEL],
            "data": token.data(button),
            "displayText": button.label[:300],
        },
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
