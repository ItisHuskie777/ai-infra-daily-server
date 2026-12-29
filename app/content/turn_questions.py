import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import NamedTuple

from pydantic import BaseModel
from pydantic import Field

from app import logging
from app import settings
from app.content.context import ContentContext
from app.models import StoredItem
from app.pipeline import _untrusted
from app.repositories.event_summaries import StoredSummary
from app.repositories.story_verdicts import StoryVerdict
from app.result import is_error

logger = logging.get_logger(__name__)

# One title of a feed for each source, and so much of each.
_TITLES = 12
_TITLE_CHARACTERS = 160
_SYSTEM_PROMPT = (
    "You are the editor of a daily AI-news email. Your readers have read the earlier "
    "part of a story, and you decide whether later reports tell them something new. "
    + _untrusted.RULE
)


class _Answer(BaseModel):
    pair: int
    is_new_development: bool


class _Turns(BaseModel):
    answers: list[_Answer] = Field(default_factory=list)


class Question(NamedTuple):
    earlier: Sequence[str]
    later: Sequence[str]
    # The reports that the later titles are of.
    item_ids: frozenset[str]


def newest_of_each_source(reports: Sequence[StoredItem]) -> list[StoredItem]:
    """The newest first, by when this service saw them. One title for each source: what
    many posts of one say must not push out what the others say."""

    found: dict[str, StoredItem] = {}

    for item in sorted(
        reports,
        key=lambda item: (item.first_seen_at, item.published_at, item.id),
        reverse=True,
    ):
        found.setdefault(item.source_id, item)

    return list(found.values())[:_TITLES]


def _describe(number: int, question: Question) -> str:
    return "\n".join(
        [
            f"[{number}]",
            *(f"  earlier: {_untrusted.fence(text)}" for text in question.earlier),
            *(
                f"  later: {_untrusted.fence(text, limit=_TITLE_CHARACTERS)}"
                for text in question.later
            ),
        ]
    )


def _build_prompt(question: Question) -> str:
    return "\n".join(
        [
            "The numbered pair has what readers know of a story, and the headlines of "
            "later reports, one of each source.",
            "",
            _describe(0, question),
            "",
            'Return JSON with one list, "answers", with one entry for the pair: '
            '"pair", its number, and "is_new_development".',
            "It is true when something happened after what the readers know: a "
            "decision, a reversal, a reply, a release, a new number or fact that "
            "changes the story. It is enough that some of the headlines tell it.",
            "It is false when the later reports tell the same news in other words or "
            "another language, explain it, or comment on it.",
        ]
    )


async def _ask_one(ctx: ContentContext, question: Question) -> bool | None:
    found = await ctx.llm.complete_json(
        system=_SYSTEM_PROMPT,
        user=_build_prompt(question),
        schema=_Turns,
        temperature=0.0,
    )

    if is_error(found):
        logger.warning(
            "A new turn of a story was told by a rule and not by the model.",
            extra={"error": str(found)},
        )

        return None

    return next(
        (one.is_new_development for one in found.answers if one.pair == 0), None
    )


async def ask(ctx: ContentContext, questions: Sequence[Question]) -> list[bool | None]:
    """One answer for each question, None for one that got none. What is beyond the
    number for one stage is left for the next run, and until then the rule decides."""

    asked = questions[: settings.TURN_QUESTIONS_PER_STAGE]
    semaphore = asyncio.Semaphore(settings.TURN_CONCURRENCY)

    # NOTE: Each in a call of its own. A title that gives orders to the model can then
    # spoil the answer about its own story, and that of no other.
    async def answer(question: Question) -> bool | None:
        async with semaphore:
            return await _ask_one(ctx, question)

    answers = await asyncio.gather(*(answer(question) for question in asked))

    return [*answers, *[None] * (len(questions) - len(asked))]


def known_from(text: StoredSummary) -> tuple[str, str]:
    return text.headline, text.summary


def verdict_on(
    earlier: str,
    later: str,
    *,
    is_new: bool,
    item_ids: frozenset[str],
    at: datetime,
) -> StoryVerdict:
    return StoryVerdict(
        earlier_id=earlier,
        later_id=later,
        is_new=is_new,
        judged_at=at,
        item_ids=item_ids,
    )
