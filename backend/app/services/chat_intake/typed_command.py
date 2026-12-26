"""Read a typed command that differs from the real one by a small slip.

Only a whole message can be a command. A sentence that merely contains one
("ขอยกเลิกค่ะ") is returned as it was typed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

# Longer than any command with its polite ending; a long answer is never searched.
_LONGEST = 60
_INVISIBLE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_REPEATED_MARK = re.compile(r"([\u0e31\u0e34-\u0e3a\u0e47-\u0e4e])\1+")
_CHECK = re.compile(r"เช[็่้๊๋]?[กค]")
# Taken off one at a time, so "สถานะคะ" stops at "สถานะ" and keeps its own "นะ".
_POLITE = ("ครับผม", "ครับ", "คับ", "ค่ะ", "คะ", "ค่า", "จ้า", "จ้ะ", "นะ", "!", ".", "?", "ๆ")


def _tidy(text: str) -> str:
    text = _REPEATED_MARK.sub(r"\1", _INVISIBLE.sub("", text))
    # Two เ look exactly like one แ on screen.
    return " ".join(text.replace("เเ", "แ").split())


def _key(text: str) -> str:
    return _CHECK.sub("เช็ค", text.replace(" ", ""))


def _without_ending(text: str) -> str:
    ending = next((word for word in _POLITE if text.endswith(word)), None)
    return text[: -len(ending)].rstrip() if ending else ""


def command_reader(commands: Iterable[str], patterns: Iterable[re.Pattern[str]] = ()) -> Callable[[str], str]:
    """A function giving the command a text spells, or the text itself when it spells none.

    ``patterns`` are commands that carry a number, matched with their spaces kept.
    """
    exact = frozenset(commands)
    # "เช็กคิว" and "เช็คคิว" share a key: sorting fixes which one a misspelling gives.
    by_key = {_key(command): command for command in sorted(exact)}
    numbered = tuple(patterns)

    def read(text: str) -> str:
        if text in exact or len(text) > _LONGEST:
            return text
        rest = _tidy(text)
        while rest:
            if command := by_key.get(_key(rest)):
                return command
            if any(pattern.fullmatch(rest) for pattern in numbered):
                return rest
            rest = _without_ending(rest)
        return text

    return read
