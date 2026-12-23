"""Send a chat intake reply, with its card and buttons when it has them."""

from functools import partial

from app.services.chat_intake.cards import IntakeReply
from app.services.outbox import Outbox, ephemeral, reply


async def send_intake_reply(line_service, reply_token: str, answer: str) -> None:
    if isinstance(answer, IntakeReply) and (answer.bubble or answer.quick or answer.lead or answer.parts):
        await line_service.reply_messages(reply_token, answer.messages())
    else:
        await line_service.reply_text(reply_token, str(answer))


def queue_intake_reply(box: Outbox, line_service, reply_token: str, answer: str) -> None:
    """The citizen's reply first, then whatever the answer asked to run after commit."""
    box.append(reply(partial(send_intake_reply, line_service, reply_token, answer)))
    if isinstance(answer, IntakeReply) and answer.after_commit:
        box.append(ephemeral(answer.after_commit))


def is_private_chat(event) -> bool:
    """A draft holds personal data, so groups and rooms never read or show one."""
    return event.source.type == "user"
