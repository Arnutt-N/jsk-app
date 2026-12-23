"""Send a chat intake reply, with its card and buttons when it has them."""

from app.services.chat_intake.cards import IntakeReply


async def send_intake_reply(line_service, reply_token: str, answer: str) -> None:
    if isinstance(answer, IntakeReply) and (answer.bubble or answer.quick or answer.lead):
        await line_service.reply_messages(reply_token, answer.messages())
    else:
        await line_service.reply_text(reply_token, str(answer))


def is_private_chat(event) -> bool:
    """A draft holds personal data, so groups and rooms never read or show one."""
    return event.source.type == "user"
