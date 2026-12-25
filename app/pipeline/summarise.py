import asyncio
import re
from collections.abc import Sequence
from typing import override

from pydantic import BaseModel
from pydantic import Field

from app import logging
from app import settings
from app.context import StageContext
from app.models import Comment
from app.models import DigestEventPlacement
from app.models import DigestStyle
from app.models import ItemKind
from app.models import Language
from app.models import Model
from app.models import StoredItem
from app.models import TechnicalDepth
from app.pipeline import _items
from app.pipeline import _style
from app.pipeline import _untrusted
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)

_ITEM_TEXT_LIMIT = 1200
_MAX_COMMENTS_PER_ITEM = 8
_MAX_TITLE_LENGTH = 200
_WHITESPACE = re.compile(r"\s+")
_SYSTEM_PROMPT = (
    "You are the editor of a short daily AI-news email for one reader, a "
    "practitioner who reads it in a few minutes. You write plain, factual "
    "headlines and summaries. " + _untrusted.RULE
)

# Summary length targets in English words; Chinese targets are twice this in characters.
_LENGTH_TARGETS: dict[DigestStyle, int] = {
    DigestStyle.BRIEF: 60,
    DigestStyle.BALANCED: 120,
    DigestStyle.DEEP: 220,
}
_COMPACT_LENGTH_TARGETS: dict[DigestStyle, int] = {
    DigestStyle.BRIEF: 30,
    DigestStyle.BALANCED: 50,
    DigestStyle.DEEP: 80,
}
_CHARACTERS_PER_WORD_CAP = 12
_MAX_KEY_CLAIMS: dict[DigestStyle, int] = {
    DigestStyle.BRIEF: 3,
    DigestStyle.BALANCED: 5,
    DigestStyle.DEEP: 6,
}
_MAX_TAKES: dict[TechnicalDepth, int] = {
    TechnicalDepth.HIGH_LEVEL: 3,
    TechnicalDepth.PRACTICAL: 4,
    TechnicalDepth.DEEP: 5,
}
_DEPTH_GUIDANCE: dict[TechnicalDepth, str] = {
    TechnicalDepth.HIGH_LEVEL: (
        "Write for a busy reader: outcomes and implications, no implementation detail."
    ),
    TechnicalDepth.PRACTICAL: (
        "Write for a practitioner: name concrete capabilities, numbers and what to try."
    ),
    TechnicalDepth.DEEP: (
        "Write for a researcher or infrastructure engineer: architecture, benchmarks, "
        "trade-offs."
    ),
}


class SummariseError(ServiceError):
    LLM_FAILED = "llm_failed"
    EMPTY_EVENT = "empty_event"

    @override
    def service(self) -> str:
        return "summarise"


class Take(Model):
    quote: str
    author: str | None
    url: str
    stance: str


class EventSummary(Model):
    title: str
    summary: str
    key_claims: tuple[str, ...]
    takes: tuple[Take, ...]
    language: Language


class SummarisedEvent(Model):
    placement: DigestEventPlacement
    summary: EventSummary


class Extras(Model):
    """The most key claims and quoted takes a summary may carry."""

    key_claims: int
    takes: int


class _QuoteSource(Model):
    text: str
    author: str | None
    url: str


# NOTE: The reply models are lenient on purpose, like the ranker's: an extra key, a
# take without an author or an over-long title is tidied in code below instead of
# rejecting the whole summary and dropping the event from the digest.
class _ModelTake(BaseModel):
    quote: str = ""
    author: str | None = None
    stance: str = ""


class _ModelSummary(BaseModel):
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    key_claims: list[str] = Field(default_factory=list)
    takes: list[_ModelTake] = Field(default_factory=list)


def _normalise_whitespace(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def _excerpt(text: str) -> str:
    flat = _normalise_whitespace(text)

    if len(flat) <= _ITEM_TEXT_LIMIT:
        return flat

    return f"{flat[:_ITEM_TEXT_LIMIT]}…"


def _select_items(placement: DigestEventPlacement) -> list[StoredItem]:
    return sorted(
        _items.chosen_items(placement), key=lambda item: _items.KIND_ORDER[item.kind]
    )


def _top_comments(item: StoredItem) -> list[Comment]:
    ranked = sorted(item.comments, key=lambda comment: comment.score or 0, reverse=True)

    return ranked[:_MAX_COMMENTS_PER_ITEM]


def _describe_item(item: StoredItem) -> str:
    lines = [
        f"- [{item.kind}] {_untrusted.fence(item.title)}",
        f"  source: {item.source_id} | author: "
        f"{_untrusted.fence(item.author or 'unknown')} | language: {item.language}",
        f"  text: {_untrusted.fence(_excerpt(item.text))}",
    ]

    for comment in _top_comments(item):
        author = _untrusted.fence(comment.author or "anonymous")
        score = "" if comment.score is None else f" (score {comment.score})"
        text = _untrusted.fence(_normalise_whitespace(comment.text))
        lines.append(f"  comment by {author}{score}: {text}")

    return "\n".join(lines)


def _length_target(style: DigestStyle) -> int:
    if settings.DIGEST_COMPACT:
        return _COMPACT_LENGTH_TARGETS[style]

    return _LENGTH_TARGETS[style]


def _max_key_claims(style: DigestStyle) -> int:
    return 0 if settings.DIGEST_COMPACT else _MAX_KEY_CLAIMS[style]


def _max_takes(depth: TechnicalDepth) -> int:
    return 0 if settings.DIGEST_COMPACT else _MAX_TAKES[depth]


def _length_instruction(style: DigestStyle, language: Language) -> str:
    target = _length_target(style)

    if language is Language.ZH:
        return (
            f"The summary is one paragraph of at most {target * 2} Chinese characters."
        )

    return f"The summary is one paragraph of at most {target} words."


def _describe_extras(extras: Extras) -> str:
    if extras.key_claims == 0 and extras.takes == 0:
        return "Return empty lists for key_claims and takes."

    return f"At most {extras.key_claims} key claims and {extras.takes} takes."


def _extras_instruction(style: DigestStyle, depth: TechnicalDepth) -> str:
    return _describe_extras(_extras_for(style, depth))


def _extras_for(style: DigestStyle, depth: TechnicalDepth) -> Extras:
    return Extras(key_claims=_max_key_claims(style), takes=_max_takes(depth))


def _build_prompt(
    placement: DigestEventPlacement,
    items: Sequence[StoredItem],
    language: Language,
    *,
    style: DigestStyle,
    depth: TechnicalDepth,
    extras_instruction: str,
) -> str:
    coverage = [item for item in items if item.kind in _items.REPORT_KINDS]
    voices = [item for item in items if item.kind not in _items.REPORT_KINDS]
    output_language = "Chinese (Simplified)" if language is Language.ZH else "English"
    coverage_text = "\n".join(_describe_item(item) for item in coverage) or "(none)"
    voices_text = "\n".join(_describe_item(item) for item in voices) or "(none)"
    # NOTE: The event keeps the title of its first item; a story that continues for
    # days needs a headline from today's items, so the newest report leads.
    newest = max(items, key=lambda item: item.published_at)

    return "\n".join(
        [
            "Summarise one news event for the digest. Write the headline about the "
            "newest development in the items below.",
            f"Newest report: {_untrusted.fence(newest.title)}",
            "",
            "Rules:",
            f"- Write the title, summary and key claims in {output_language}.",
            "- Language policy: an event is written in the language of its primary "
            "source, English or Chinese, and any other language in English. Items "
            "in another language are translations or reactions; take facts from "
            "the primary source first.",
            "- The summary is neutral and factual and opens with what happened. "
            "Never comment on the sources themselves or on what they leave out. Key "
            "claims are short statements made by the sources.",
            '- "takes" quotes individual commentary and comments that add a distinct '
            "viewpoint. Each quote MUST be copied verbatim from the input text "
            "below, in its original language, never translated or paraphrased. "
            "Omit takes rather than invent them. Label each take's stance with one "
            "or two English words (for example supportive, sceptical, neutral).",
            f"- {_DEPTH_GUIDANCE[depth]}",
            f"- {_length_instruction(style, language)}",
            f"- {extras_instruction}",
            "",
            _style.RULES_ZH if language is Language.ZH else _style.RULES_EN,
            "",
            "## Primary sources and media coverage",
            coverage_text,
            "",
            "## Individual commentary and community discussion",
            voices_text,
        ]
    )


def _quote_sources_for(items: Sequence[StoredItem]) -> list[_QuoteSource]:
    sources: list[_QuoteSource] = []

    for item in items:
        sources.append(_QuoteSource(text=item.title, author=item.author, url=item.url))
        sources.append(_QuoteSource(text=item.text, author=item.author, url=item.url))

        for comment in item.comments:
            sources.append(
                _QuoteSource(
                    text=comment.text,
                    author=comment.author,
                    url=comment.url or item.url,
                )
            )

    return sources


def _verify_takes(
    takes: Sequence[_ModelTake], sources: Sequence[_QuoteSource]
) -> list[Take]:
    """QA5-style guard: keeps only quotes found verbatim in the input, attributed from
    the input rather than from the model."""

    verified: list[Take] = []

    for take in takes:
        quote = _normalise_whitespace(take.quote)

        if quote == "":
            continue

        source = next(
            (
                candidate
                for candidate in sources
                if quote in _normalise_whitespace(candidate.text)
            ),
            None,
        )

        if source is None:
            continue

        verified.append(
            Take(
                quote=quote,
                author=source.author or take.author,
                url=source.url,
                stance=take.stance.strip(),
            )
        )

    return verified


def _cap_summary(text: str, style: DigestStyle) -> str:
    flat = text.strip()
    cap = _length_target(style) * _CHARACTERS_PER_WORD_CAP

    if len(flat) <= cap:
        return flat

    return f"{flat[:cap].rstrip()}…"


def summary_language_for(items: Sequence[StoredItem]) -> Language:
    """FR6.4: Chinese items are summarised in Chinese, English and every other language
    in English. An event with a primary source follows that source, so a story is
    told in the language it was published in however many translations report it;
    without one the majority decides and a tie goes to English."""

    primary = next((item for item in items if item.kind is ItemKind.PRIMARY), None)

    if primary is not None:
        return Language.ZH if primary.language is Language.ZH else Language.EN

    chinese = sum(1 for item in items if item.language is Language.ZH)

    return Language.ZH if chinese > len(items) - chinese else Language.EN


async def summarise_event(
    ctx: StageContext,
    placement: DigestEventPlacement,
    *,
    style: DigestStyle,
    depth: TechnicalDepth,
    extras: Extras | None = None,
) -> OnSuccess[EventSummary]:
    """Without `extras` the style and the depth decide how many there are."""

    items = _select_items(placement)

    if not items:
        return SummariseError.EMPTY_EVENT

    language = summary_language_for(items)
    instruction = _extras_instruction(style, depth)

    if extras is None:
        extras = _extras_for(style, depth)
    else:
        instruction = _describe_extras(extras)

    prompt = _build_prompt(
        placement,
        items,
        language,
        style=style,
        depth=depth,
        extras_instruction=instruction,
    )

    generated = await ctx.llm.complete_json(
        system=_SYSTEM_PROMPT, user=prompt, schema=_ModelSummary, temperature=0.3
    )

    if is_error(generated):
        logger.error(
            "Event summary failed.",
            extra={"event_id": placement.event.id, "error": str(generated)},
        )

        return SummariseError.LLM_FAILED

    takes = _verify_takes(generated.takes, _quote_sources_for(items))
    dropped = len(generated.takes) - len(takes)

    if dropped > 0:
        logger.warning(
            "Dropped takes not found in input.",
            extra={"event_id": placement.event.id, "dropped": dropped},
        )

    claims = [claim.strip() for claim in generated.key_claims if claim.strip() != ""]

    return EventSummary(
        title=_style.tidy_headline(generated.title, language)[:_MAX_TITLE_LENGTH],
        summary=_cap_summary(_style.tidy(generated.summary, language), style),
        key_claims=tuple(claims[: extras.key_claims]),
        takes=tuple(takes[: extras.takes]),
        language=language,
    )


async def summarise_events(
    ctx: StageContext,
    placements: Sequence[DigestEventPlacement],
    *,
    style: DigestStyle,
    depth: TechnicalDepth,
) -> list[SummarisedEvent]:
    """Summarises the placements side by side and keeps their order. An event whose
    summary failed is left out, so it is not recorded as sent and can appear in the
    next digest."""

    semaphore = asyncio.Semaphore(settings.SUMMARY_CONCURRENCY)

    async def summarised(placement: DigestEventPlacement) -> OnSuccess[EventSummary]:
        async with semaphore:
            return await summarise_event(ctx, placement, style=style, depth=depth)

    summaries = await asyncio.gather(*(summarised(entry) for entry in placements))
    events: list[SummarisedEvent] = []

    for placement, summary in zip(placements, summaries, strict=True):
        if is_error(summary):
            logger.warning(
                "Event summary failed; event skipped.",
                extra={"event_id": placement.event.id, "error": str(summary)},
            )

            continue

        events.append(SummarisedEvent(placement=placement, summary=summary))

    return events
