import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Sequence

from pydantic import BaseModel

from app import logging
from app import settings
from app.context import AbstractContext
from app.context import StageContext
from app.models import DigestEventPlacement
from app.models import ItemKind
from app.models import Language
from app.models import Model
from app.models import SourceItem
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import _untrusted
from app.result import is_error
from app.sources import normalise
from app.sources import page
from app.sources.page import Page
from app.sources.page import PageLink

type WasSent = Callable[[str], Awaitable[bool]]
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
    url: str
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


def _describe(index: int, candidate: _Candidate) -> str:
    body = candidate.page.text or candidate.page.description

    return "\n".join(
        [
            f"[{index}] {candidate.url}",
            f"  linked as: {_untrusted.fence(candidate.linked_as or '(bare address)')}",
            f"  title: {_untrusted.fence(candidate.page.title)}",
            f"  text: {_untrusted.fence(_excerpt(body, _CANDIDATE_EXCERPT))}",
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
            "Article text: "
            f"{_untrusted.fence(_excerpt(article.text, _ARTICLE_EXCERPT))}",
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


async def _read(ctx: StageContext, url: str) -> Page | None:
    response = await ctx.http.get(
        url, timeout_seconds=settings.ORIGINAL_FETCH_TIMEOUT_SECONDS
    )

    if is_error(response) or not response.ok:
        return None

    if "html" not in response.headers.get("content-type", "html"):
        return None

    return page.read_page(response.text, base_url=response.url)


async def _candidates(ctx: StageContext, links: Sequence[PageLink]) -> list[_Candidate]:
    chosen = shortlist(links)
    pages = await asyncio.gather(*(_read(ctx, link.url) for link in chosen))
    candidates: list[_Candidate] = []

    for link, read in zip(chosen, pages, strict=True):
        if read is None or read.title == "":
            continue

        # NOTE: The stage looks for what a Chinese article was translated from, so
        # another Chinese page is not what it is after.
        if normalise.detect_language(f"{read.title}\n{read.text}") is Language.ZH:
            continue

        candidates.append(_Candidate(url=link.url, linked_as=link.text, page=read))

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
    read = await _read(ctx, item.url)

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
        url=found.url,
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
    ctx: StageContext, original: SourceItem, event_id: str
) -> StoredItem | None:
    """The original as a stored item of the event. A page another source already
    brought in keeps the event it has."""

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
    placement: DigestEventPlacement,
    found: SourceItem | None,
    was_sent: WasSent,
) -> DigestEventPlacement | None:
    """The placement led by the original found for it, the placement unchanged when
    none was found, or None when the original was already sent."""

    if found is None:
        return placement

    original = await _store(ctx, found, placement.event.id)

    if original is None:
        return placement

    if await was_sent(original.id):
        logger.info(
            "Dropped a translation of a story already sent.",
            extra={"event_id": placement.event.id, "original": original.url},
        )

        return None

    return lead_with(placement, original)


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
    after: Sequence[DigestEventPlacement | None],
) -> list[DigestEventPlacement]:
    """Pure: drops an entry whose original is already carried by another entry of the
    digest, and the entries marked None."""

    carried = {item_id for placement in before for item_id in placement.item_ids}
    kept: list[DigestEventPlacement] = []

    for old, new in zip(before, after, strict=True):
        if new is None:
            continue

        added = [item_id for item_id in new.item_ids if item_id not in old.item_ids]

        if any(item_id in carried for item_id in added):
            continue

        carried.update(added)
        kept.append(new)

    return kept


async def attach_originals(
    ctx: AbstractContext, placements: Sequence[DigestEventPlacement]
) -> list[DigestEventPlacement]:
    """Leaves out an entry whose original the owner has already received."""

    async def was_sent(item_id: str) -> bool:
        return len(await ctx.items.filter_already_sent([item_id])) > 0

    return await attach(ctx, placements, was_sent=was_sent, is_wanted=lambda _: True)


async def attach(
    ctx: StageContext,
    placements: Sequence[DigestEventPlacement],
    *,
    was_sent: WasSent,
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

    # NOTE: Stored one entry after the other, in the order of the digest. Two entries
    # can trace to the same page; the page then belongs to the first of them, which
    # is the one the digest keeps, whichever lookup answered first.
    results = [
        await _led_by(ctx, placement, original, was_sent)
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
                if new is not None and new.item_ids != old.item_ids
            ),
            "dropped": len(placements) - len(kept),
        },
    )

    return kept
