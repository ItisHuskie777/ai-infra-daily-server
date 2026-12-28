import asyncio
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence

from pydantic import BaseModel

from app import logging
from app import settings
from app.context import StageContext
from app.models import DigestEventPlacement
from app.models import ItemKind
from app.models import Language
from app.models import Model
from app.models import Source
from app.models import SourceItem
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import _untrusted
from app.pipeline import addresses
from app.result import is_error
from app.sources import normalise
from app.sources.page import Page
from app.sources.page import PageLink

type IsWanted = Callable[[DigestEventPlacement], bool]

logger = logging.get_logger(__name__)

_ARTICLE_EXCERPT = 1500
_CANDIDATE_EXCERPT = 500
_ORIGINAL_TEXT_LIMIT = 8000
# An original is linked where the story is first mentioned or in a closing "source"
# line, so a long list of links keeps its two ends.
_LINKS_FROM_END = 3
_SYSTEM_PROMPT = (
    "You trace news articles back to the publication they are based on. "
    + _untrusted.RULE
)


class _Verdict(BaseModel):
    original: int | None = None
    translated_from: int | None = None


class _Article(Model):
    title: str
    text: str


class _Candidate(Model):
    linked_as: str
    page: Page


def articles_to_trace(placement: DigestEventPlacement) -> list[StoredItem]:
    """The reports of an entry that has only Chinese coverage and no primary source:
    the case where the news may be a translation of something the digest could link
    directly."""

    reports = [
        item
        for item in _items.chosen_items(placement)
        if item.kind in _items.REPORT_KINDS
    ]

    if any(
        item.kind is ItemKind.PRIMARY or item.language is not Language.ZH
        for item in reports
    ):
        return []

    return reports[: settings.ORIGINAL_ARTICLES_PER_EVENT]


def shortlist(links: Sequence[PageLink]) -> list[PageLink]:
    limit = settings.ORIGINAL_MAX_LINKS

    if len(links) <= limit:
        return list(links)

    return [*links[: limit - _LINKS_FROM_END], *links[-_LINKS_FROM_END:]]


def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…"


def _fenced_excerpt(text: str, limit: int) -> str:
    return _untrusted.fence(_excerpt(text, limit), limit=limit + 1)


def _describe(index: int, candidate: _Candidate) -> str:
    body = candidate.page.text or candidate.page.description

    return "\n".join(
        [
            f"[{index}] {_untrusted.fence(candidate.page.url)}",
            f"  linked as: {_untrusted.fence(candidate.linked_as or '(bare address)')}",
            f"  title: {_untrusted.fence(candidate.page.title)}",
            f"  text: {_fenced_excerpt(body, _CANDIDATE_EXCERPT)}",
        ]
    )


def _build_prompt(article: _Article, candidates: Sequence[_Candidate]) -> str:
    return "\n".join(
        [
            "Below are a news article and the pages it links to. Decide whether the "
            "article is a translation or a retelling of something published "
            "elsewhere first.",
            "",
            f"Article title: {_untrusted.fence(article.title)}",
            f"Article text: {_fenced_excerpt(article.text, _ARTICLE_EXCERPT)}",
            "",
            "Linked pages, numbered:",
            *(
                _describe(index, candidate)
                for index, candidate in enumerate(candidates)
            ),
            "",
            "Return JSON with two fields:",
            '- "original": the number of the first-hand publication the article is '
            "about, written by the organisation or people the news is about: their "
            "announcement, blog post, paper, release notes or repository. null when "
            "no linked page is that.",
            '- "translated_from": the number of another news outlet\'s article that '
            "this article translates or closely follows. null when no linked page "
            "is that.",
            "Choose a page only when the whole article is about what that page "
            "publishes. A page cited in passing, for background or for one quote is "
            "neither. When unsure, answer null.",
        ]
    )


def _pick(candidates: Sequence[_Candidate], index: int | None) -> _Candidate | None:
    if index is None or index not in range(len(candidates)):
        return None

    return candidates[index]


async def _candidates(ctx: StageContext, links: Sequence[PageLink]) -> list[_Candidate]:
    chosen = shortlist(links)
    pages = await ctx.pages.read(list(dict.fromkeys(link.url for link in chosen)))
    candidates: list[_Candidate] = []

    for link in chosen:
        read = pages.get(link.url)

        if read is None or read.title == "":
            continue

        # NOTE: The stage looks for what a Chinese article was translated from, so
        # another Chinese page is not what it is after.
        if normalise.detect_language(f"{read.title}\n{read.text}") is Language.ZH:
            continue

        candidates.append(_Candidate(linked_as=link.text, page=read))

    return candidates


async def _trace(
    ctx: StageContext, article: _Article, links: Sequence[PageLink], *, steps: int
) -> _Candidate | None:
    """Follows the article's links to the page it was written from. A translation of
    another outlet's report is followed one step further, to the publication that
    report is about; when that cannot be found the report itself is the original."""

    candidates = await _candidates(ctx, links)

    if len(candidates) == 0:
        return None

    verdict = await ctx.llm.complete_json(
        system=_SYSTEM_PROMPT,
        user=_build_prompt(article, candidates),
        schema=_Verdict,
        temperature=0.0,
    )

    if is_error(verdict):
        logger.warning("Tracing an original failed.", extra={"error": str(verdict)})

        return None

    first_hand = _pick(candidates, verdict.original)

    if first_hand is not None:
        return first_hand

    upstream = _pick(candidates, verdict.translated_from)

    if upstream is None or steps <= 1:
        return upstream

    further = await _trace(
        ctx,
        _Article(title=upstream.page.title, text=upstream.page.text),
        upstream.page.links,
        steps=steps - 1,
    )

    return further or upstream


async def _find_original(ctx: StageContext, item: StoredItem) -> SourceItem | None:
    read = (await ctx.pages.read([item.url])).get(item.url)

    if read is None or len(read.links) == 0:
        return None

    # NOTE: A feed entry is often a headline alone; the page holds the article.
    article = _Article(title=item.title, text=read.text or item.text)
    found = await _trace(ctx, article, read.links, steps=settings.ORIGINAL_MAX_STEPS)

    if found is None:
        return None

    published = normalise.parse_datetime(
        found.page.published, fallback=item.published_at
    )

    built = normalise.build_item(
        # NOTE: The original belongs to the source that led to it, so its weight and
        # a "mute source" still apply.
        source_id=item.source_id,
        kind=ItemKind.PRIMARY,
        # NOTE: Where the page was in the end. A link at one site can lead to the words
        # of another.
        url=found.page.url,
        title=found.page.title,
        text=(found.page.text or found.page.description)[:_ORIGINAL_TEXT_LIMIT],
        published_at=min(published, item.published_at),
        language_hint=Language.EN,
    )

    if is_error(built):
        return None

    logger.info(
        "Traced an article to its original.",
        extra={"article": item.url, "original": built.url},
    )

    return built


async def _store(
    ctx: StageContext,
    sources: Mapping[str, Source],
    original: SourceItem,
    event_id: str,
) -> StoredItem | None:
    """The original as a stored item of the event. When its publisher is a source too,
    that item is the original, with the event it has."""

    known = await ctx.items.list_by_addresses([original.canonical_url])

    speaker = addresses.speaker_of(
        [item for item in known if item.event_id is not None], sources
    )

    if speaker is not None:
        return speaker

    await ctx.items.insert_new([original], first_seen_at=ctx.clock.now())
    stored = await ctx.items.find_by_ids([original.id])

    if len(stored) == 0:
        return None

    if stored[0].event_id is not None:
        return stored[0]

    await ctx.items.assign_event([original.id], event_id)

    return stored[0].model_copy(update={"event_id": event_id})


async def _original_of(
    ctx: StageContext, placement: DigestEventPlacement
) -> SourceItem | None:
    """The original of the first article of the entry that has one. Only reads and
    asks the model, so the lookups of several entries can run side by side."""

    for item in articles_to_trace(placement):
        found = await _find_original(ctx, item)

        if found is not None:
            return found

    return None


async def _led_by(
    ctx: StageContext,
    sources: Mapping[str, Source],
    placement: DigestEventPlacement,
    found: SourceItem | None,
) -> DigestEventPlacement:
    """The placement led by the original found for it, or unchanged without one."""

    if found is None:
        return placement

    original = await _store(ctx, sources, found, placement.event.id)

    if original is None:
        return placement

    led = lead_with(placement, original)
    event = addresses.as_published(led.event, sources)
    left = {item.id for item in event.items}

    return led.model_copy(
        update={
            "event": event,
            "item_ids": tuple(id_ for id_ in led.item_ids if id_ in left),
        }
    )


def lead_with(
    placement: DigestEventPlacement, original: StoredItem
) -> DigestEventPlacement:
    """Pure: the original joins the entry as its primary source, which the summary and
    the headline link then follow."""

    others = tuple(item for item in placement.event.items if item.id != original.id)

    return placement.model_copy(
        update={
            "event": placement.event.model_copy(update={"items": (original, *others)}),
            "item_ids": (
                original.id,
                *(item_id for item_id in placement.item_ids if item_id != original.id),
            ),
        }
    )


def without_shared_originals(
    before: Sequence[DigestEventPlacement],
    after: Sequence[DigestEventPlacement],
) -> list[DigestEventPlacement]:
    """Pure: drops an entry whose original is already carried by another entry of the
    edition, by whichever source."""

    carried = {
        item.canonical_url
        for placement in before
        for item in placement.event.items
        if item.id in placement.item_ids
    }

    kept: list[DigestEventPlacement] = []

    for old, new in zip(before, after, strict=True):
        own = {item.canonical_url for item in old.event.items}

        added = {
            item.canonical_url
            for item in new.event.items
            if item.id in new.item_ids and item.id not in old.item_ids
        } - own

        if not carried.isdisjoint(added):
            continue

        carried.update(added)
        kept.append(new)

    return kept


async def attach(
    ctx: StageContext,
    placements: Sequence[DigestEventPlacement],
    *,
    is_wanted: IsWanted,
) -> list[DigestEventPlacement]:
    """Entries whose only coverage is Chinese media are traced through the links of
    the article to the page it was translated from. That page is stored as the entry's
    primary source, so the digest links to it and summarises it in its own language.
    An entry stays as it is when the article links no original. `is_wanted` is asked
    just before an entry is looked up, so it can also end the lookups."""

    semaphore = asyncio.Semaphore(settings.ORIGINAL_LOOKUP_CONCURRENCY)

    async def traced(placement: DigestEventPlacement) -> SourceItem | None:
        if len(articles_to_trace(placement)) == 0:
            return None

        async with semaphore:
            if not is_wanted(placement):
                return None

            return await _original_of(ctx, placement)

    found = await asyncio.gather(*(traced(placement) for placement in placements))
    # NOTE: Stored one entry after the other, in the order given. Two entries
    # can trace to the same page; the page then belongs to the first of them, which
    # is the one that is kept, whichever lookup answered first.
    sources = {source.id: source for source in await ctx.sources.list_all()}

    results = [
        await _led_by(ctx, sources, placement, original)
        for placement, original in zip(placements, found, strict=True)
    ]

    kept = without_shared_originals(placements, results)

    logger.info(
        "Originals attached.",
        extra={
            "candidates": sum(
                1 for placement in placements if articles_to_trace(placement)
            ),
            "attached": sum(
                1
                for old, new in zip(placements, results, strict=True)
                if new.item_ids != old.item_ids
            ),
            "dropped": len(placements) - len(kept),
        },
    )

    return kept
