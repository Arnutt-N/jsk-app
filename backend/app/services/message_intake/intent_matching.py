"""Intent keyword matching and reply resolution.

Priority cascade: EXACT > STARTS_WITH > CONTAINS > REGEX, then legacy
AutoReply fallback. Pure query logic — no side effects beyond DB reads.
"""
import logging
import re

from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.auto_reply import AutoReply
from app.models.intent import IntentCategory, IntentKeyword, IntentResponse, MatchType

logger = logging.getLogger(__name__)

MAX_REGEX_PATTERN_LENGTH = 256
MAX_REGEX_TEXT_LENGTH = 1000

# Nested quantifiers like (a+)+ or a++ cause catastrophic backtracking (ReDoS).
_NESTED_QUANTIFIER_RE = re.compile(r"(\+|\*){2,}|\([^)]*[+*][^)]*\)(\+|\*)")

# Compiled REGEX keywords, keyed by keyword id. Stores (pattern, compiled)
# so a stale entry whose pattern no longer matches the row is recompiled
# instead of being reused (also covers tests that reuse ids across rows).
# Invalidated on every keyword write (POST/PUT/DELETE).
_regex_cache: dict[int, tuple[str, re.Pattern]] = {}


def compile_intent_keyword(keyword: str) -> re.Pattern:
    """Write-time guard: reject too-long or ReDoS-prone REGEX keywords."""
    if len(keyword) > MAX_REGEX_PATTERN_LENGTH:
        raise ValueError("รูปแบบยาวเกินไป กรุณาย่อให้สั้นลง")
    if _NESTED_QUANTIFIER_RE.search(keyword):
        raise ValueError("รูปแบบเสี่ยงทำให้ระบบค้าง กรุณาเขียนให้เจาะจงขึ้น")
    return re.compile(keyword, re.IGNORECASE)


def invalidate_intent_regex_cache() -> None:
    _regex_cache.clear()


async def is_exact_keyword(db: AsyncSession, text: str) -> bool:
    """Whether the whole text is one of the bot's active keywords."""
    stmt = (
        select(IntentKeyword.id)
        .join(IntentCategory)
        .where(
            func.lower(IntentKeyword.keyword) == text.lower(),
            IntentKeyword.is_active.is_(True),
            IntentCategory.is_active.is_(True),
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


def _like_safe(col):
    """Escape LIKE wildcards (\\, %, _) inside a keyword column expression."""
    return func.replace(
        func.replace(func.replace(col, "\\", "\\\\"), "%", "\\%"), "_", "\\_"
    )


def _intent_eager_options():
    return selectinload(IntentKeyword.category).selectinload(
        IntentCategory.responses.and_(IntentResponse.is_active.is_(True))
    )


def _intent_keyword_stmt(*filters):
    # Serviceable gate at SQL time: only active keywords of active categories
    # can match, so a soft-deleted row cannot shadow a live one in the LIMIT 1
    # pick. (resolve_reply_responses keeps its per-row check as defense in depth.)
    return (
        select(IntentKeyword)
        .options(_intent_eager_options())
        .join(IntentKeyword.category)
        .where(
            IntentKeyword.is_active.is_(True),
            IntentCategory.is_active.is_(True),
        )
        .filter(*filters)
        # Deterministic tiebreak: oldest rule (lowest id) wins when several
        # keywords match the same branch (R3-M14).
        .order_by(IntentKeyword.id.asc())
    )


async def find_intent_keyword(text: str, db: AsyncSession) -> IntentKeyword | None:
    """Match an IntentKeyword against the user's text.

    Priority: EXACT > STARTS_WITH > CONTAINS > REGEX — most specific first, so
    a broad CONTAINS/REGEX rule cannot shadow a precise one. All comparisons
    are case-insensitive. REGEX is evaluated in Python (not SQL) so an invalid
    pattern degrades to a logged skip instead of failing the whole query.
    """
    _exact = (func.lower(IntentKeyword.keyword) == text.lower()) & (
        IntentKeyword.match_type == MatchType.EXACT
    )
    _starts = (
        literal(text).ilike(
            func.concat(_like_safe(IntentKeyword.keyword), '%'), escape="\\"
        )
        & (IntentKeyword.match_type == MatchType.STARTS_WITH)
    )
    _contains = (
        literal(text).ilike(
            func.concat('%', _like_safe(IntentKeyword.keyword), '%'), escape="\\"
        )
        & (IntentKeyword.match_type == MatchType.CONTAINS)
    )
    prio = case((_exact, 0), (_starts, 1), (_contains, 2), else_=3)
    stmt = (
        select(IntentKeyword)
        .options(_intent_eager_options())
        .join(IntentKeyword.category)
        .where(
            IntentKeyword.is_active.is_(True),
            IntentCategory.is_active.is_(True),
        )
        .where(or_(_exact, _starts, _contains))
        .order_by(prio, IntentKeyword.id.asc())
        .limit(1)
    )
    match = (await db.execute(stmt)).scalars().first()
    if match:
        return match

    stmt = _intent_keyword_stmt(IntentKeyword.match_type == MatchType.REGEX)
    regex_keywords = (await db.execute(stmt)).scalars().all()
    probe = text[:MAX_REGEX_TEXT_LENGTH]
    for kw in regex_keywords:
        pattern = kw.keyword or ""
        if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
            logger.warning(
                f"Skipping REGEX intent keyword {kw.id}: pattern longer than "
                f"{MAX_REGEX_PATTERN_LENGTH} chars"
            )
            continue
        cached = _regex_cache.get(kw.id)
        if cached is not None and cached[0] == pattern:
            compiled = cached[1]
        else:
            try:
                compiled = re.compile(pattern, re.IGNORECASE)
            except re.error as exc:
                logger.warning(f"Skipping invalid REGEX intent keyword {kw.id}: {exc}")
                continue
            _regex_cache[kw.id] = (pattern, compiled)
        if compiled.search(probe):
            return kw
    return None


async def _find_autoreply_rule(text: str, db: AsyncSession):
    """Legacy AutoReply lookup: active exact keyword, then active contains."""
    _exact = AutoReply.keyword == text
    _contains = literal(text).ilike(
        func.concat('%', _like_safe(AutoReply.keyword), '%'), escape="\\"
    )
    prio = case((_exact, 0), else_=1)
    stmt = (
        select(AutoReply)
        .where(
            or_(
                _exact & (AutoReply.is_active.is_(True)),
                _contains & (AutoReply.is_active.is_(True)),
            )
        )
        .order_by(prio, AutoReply.id.asc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()


async def resolve_reply_responses(text: str, db: AsyncSession):
    """Resolve which responses answer ``text`` (issue #122).

    Tries an IntentKeyword match first, using its category's responses only when
    the category is active AND has >=1 active response. Otherwise — no keyword, an
    inactive category, or a category with no active responses — falls through to
    legacy AutoReply (exact -> contains) so a matched-but-unserviceable intent
    never dead-ends the message.

    Returns ``(responses, category_name, keyword_match)``. ``keyword_match`` is
    None whenever the answer comes from AutoReply, so the caller labels the reply
    from the rule rather than the dead intent. Returns ``([], "", None)`` when
    nothing can answer — the bot stays silent, which is the correct default.
    """
    keyword_match = await find_intent_keyword(text, db)
    if keyword_match:
        category = keyword_match.category
        if category and category.is_active and category.responses:
            return list(category.responses), category.name, keyword_match
        logger.info(
            "Intent keyword '%s' matched but its category is unavailable "
            "(inactive or no active responses) — falling through to AutoReply.",
            keyword_match.keyword,
        )

    rule = await _find_autoreply_rule(text, db)
    if not rule:
        logger.info(f"No auto-reply or intent found for: {text}")
        return [], "", None

    responses = [{
        "reply_type": rule.reply_type,
        "text_content": rule.text_content,
        "payload": rule.payload,
        "keyword": rule.keyword,
    }]
    return responses, "Legacy", None
