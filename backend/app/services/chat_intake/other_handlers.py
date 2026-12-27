"""Words an open draft must leave to the rest of the bot."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OtherHandlers:
    """``reserved`` are lookups; the two callables ask staff handoff and the admin's own keywords."""

    reserved: frozenset[str] = frozenset()
    handoff_keywords: Callable[[], Awaitable[list[str]]] | None = None
    is_command: Callable[[str], Awaitable[bool]] | None = None

    async def _staff_words(self) -> list[str]:
        return await self.handoff_keywords() if self.handoff_keywords else []

    async def is_staff_word(self, text: str) -> bool:
        return text.lower() in await self._staff_words()

    async def asks_for_staff(self, text: str) -> bool:
        lowered = text.lower()
        return any(word in lowered for word in await self._staff_words())

    async def is_bot_command(self, text: str) -> bool:
        return self.is_command is not None and await self.is_command(text)
