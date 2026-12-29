import asyncio
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from datetime import datetime
from typing import NamedTuple

from app import logging
from app.content import close_pairs
from app.content import report_times
from app.content import turn_questions
from app.content.context import ContentContext
from app.models import DigestEventPlacement
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import addresses
from app.pipeline import rank
from app.repositories.events import ToldEvent
from app.repositories.story_verdicts import StoryVerdict

logger = logging.get_logger(__name__)

# By the ids of the earlier and the later event.
type _Pairs = Mapping[tuple[str, str], close_pairs.ClosePair]
type _Verdicts = Mapping[tuple[str, str], StoryVerdict]
# With the reports of the later event to ask about.
type _OpenPair = tuple[close_pairs.ClosePair, Sequence[StoredItem]]


class Turns(NamedTuple):
    """Pairs of events that are alike, the earlier one first, of which the later one is
    news to those who had the earlier one. Any other that is alike is a repetition."""

    # By when this service saw the later one.
    news: tuple[tuple[str, str], ...]

    def order_of(self, first: str, second: str) -> tuple[str, str] | None:
        """The two in their order, or None when neither is news after the other."""

        return next(
            (pair for pair in ((first, second), (second, first)) if pair in self.news),
            None,
        )

    def after_merging(self, entries: Sequence[DigestEventPlacement]) -> Turns:
        """What was said of an event holds for the entry it was merged into. When the
        members differ, the entry is news: to tell a story twice does less harm than to
        keep a turn from everybody. A member that is no entry any more is still what
        readers of earlier editions had, so what was said of it stays as well."""

        entry_of = {
            item.event_id: entry.event.id
            for entry in entries
            for item in entry.event.items
            if item.event_id is not None
        }

        # An entry can hold a part from before an event and one from after it. The last
        # one counts.
        found: dict[frozenset[str], tuple[str, str]] = {}

        for earlier, later in self.news:
            pair = entry_of.get(earlier, earlier), entry_of.get(later, later)
            found.pop(frozenset(pair), None)

            if pair[0] != pair[1]:
                found[frozenset(pair)] = pair

        gone = entry_of.keys() - set(entry_of.values())
        of_members = [pair for pair in self.news if not gone.isdisjoint(pair)]

        return Turns((*found.values(), *of_members))


NOTHING_JUDGED = Turns(())


def _reports_in(placement: DigestEventPlacement) -> list[StoredItem]:
    items = _items.chosen_items(placement)

    return [item for item in items if item.kind in _items.REPORT_KINDS] or items


def _unasked(
    pair: close_pairs.ClosePair,
    verdict: StoryVerdict | None,
    placement: DigestEventPlacement | None,
    *,
    paper_sources: Set[str],
) -> list[StoredItem] | None:
    """The reports of the later event to ask about, or None when all is said. After an
    answer those that were there and had no room are asked about. Those that came later
    belong to `split_off`."""

    reports = [] if placement is None else _reports_in(placement)

    if verdict is None:
        return reports

    left = [
        item
        for item in reports
        if item.first_seen_at <= verdict.judged_at and item.id not in verdict.item_ids
    ]

    if (
        verdict.is_new
        or len(left) == 0
        or not report_times.is_worth_asking(
            addresses.coverage(left),
            close_pairs.reports_of(left),
            paper_sources=paper_sources,
        )
    ):
        return None

    return left


async def _questions(
    ctx: ContentContext,
    open_pairs: Sequence[_OpenPair],
    placements: Mapping[str, DigestEventPlacement],
) -> list[turn_questions.Question]:
    texts = await ctx.summaries.list_for(
        sorted(
            {
                id_
                for pair, _ in open_pairs
                for id_ in (pair.earlier.event_id, pair.later.event_id)
            }
        )
    )

    def known(event_id: str, *, before: datetime | None = None) -> Sequence[str]:
        if event_id in texts:
            # NOTE: The first report of a turn can have changed the text of the event it
            # joined. Who read that event before does not know of the turn.
            text = next(
                (
                    text
                    for text in texts[event_id]
                    if before is None or text.created_at < before
                ),
                texts[event_id][-1],
            )

            return turn_questions.known_from(text)

        if event_id in placements:
            reports = turn_questions.newest_of_each_source(
                _reports_in(placements[event_id])
            )

            return [item.title for item in reports]

        return ()

    def question(
        pair: close_pairs.ClosePair, reports: Sequence[StoredItem]
    ) -> turn_questions.Question:
        later = pair.later.event_id
        seen_at = min(report.first_seen_at for report in pair.later.reports)
        earlier = known(pair.earlier.event_id, before=seen_at)

        if len(reports) == 0:
            written_from = texts[later][0].item_ids if later in texts else ()

            return turn_questions.Question(
                earlier, known(later), frozenset(written_from)
            )

        shown = turn_questions.newest_of_each_source(reports)

        return turn_questions.Question(
            earlier,
            [item.title for item in shown],
            frozenset(item.id for item in shown),
        )

    return [question(pair, reports) for pair, reports in open_pairs]


def _as_judged(
    pair: close_pairs.ClosePair, verdicts: _Verdicts
) -> close_pairs.ClosePair:
    """Once judged, a pair keeps its order."""

    ids = pair.earlier.event_id, pair.later.event_id

    if ids in verdicts or (ids[1], ids[0]) not in verdicts:
        return pair

    return pair._replace(
        earlier=pair.later,
        later=pair.earlier,
        earlier_is_current=pair.later_is_current,
        later_is_current=pair.earlier_is_current,
    )


async def _alike(
    current: Sequence[ToldEvent], earlier: Sequence[ToldEvent], paper_sources: Set[str]
) -> list[close_pairs.ClosePair]:
    return await asyncio.to_thread(
        lambda: [
            pair
            for pair in close_pairs.find(current, earlier, paper_sources=paper_sources)
            if pair.is_alike
        ]
    )


async def _verdicts_about(
    ctx: ContentContext, pairs: Sequence[close_pairs.ClosePair]
) -> _Verdicts:
    event_ids = {
        id_ for pair in pairs for id_ in (pair.earlier.event_id, pair.later.event_id)
    }

    return {
        (one.earlier_id, one.later_id): one
        for one in await ctx.verdicts.about(sorted(event_ids))
    }


def _open(
    pairs: _Pairs,
    verdicts: _Verdicts,
    current: Mapping[str, DigestEventPlacement],
    paper_sources: Set[str],
) -> list[_OpenPair]:
    """The best covered first, since there may be more than one stage can ask about."""

    found: list[_OpenPair] = [
        (pair, reports)
        for ids, pair in pairs.items()
        if (
            reports := _unasked(
                pair,
                verdicts.get(ids),
                current.get(pair.later.event_id),
                paper_sources=paper_sources,
            )
        )
        is not None
    ]

    found.sort(
        key=lambda entry: (
            -len(entry[0].later.source_ids),
            entry[0].later.event_id,
            entry[0].earlier.event_id,
        )
    )

    return found


async def _answers(
    ctx: ContentContext,
    open_pairs: Sequence[_OpenPair],
    verdicts: _Verdicts,
    current: Mapping[str, DigestEventPlacement],
) -> _Verdicts:
    """Only of the pairs that got one. A second answer covers the reports of the first
    as well."""

    questions = await _questions(ctx, open_pairs, current)
    answers = await turn_questions.ask(ctx, questions)
    fresh: dict[tuple[str, str], StoryVerdict] = {}

    for (pair, _), question, answer in zip(open_pairs, questions, answers, strict=True):
        if answer is None:
            continue

        ids = pair.earlier.event_id, pair.later.event_id
        before = verdicts[ids].item_ids if ids in verdicts else frozenset[str]()

        fresh[ids] = turn_questions.verdict_on(
            *ids,
            is_new=answer,
            item_ids=before | question.item_ids,
            at=ctx.clock.now(),
        )

    return fresh


def _is_news(pair: close_pairs.ClosePair, verdict: StoryVerdict | None) -> bool:
    if verdict is not None:
        return verdict.is_new

    return report_times.is_news_by_rule(
        pair.earlier.reports,
        pair.later.reports,
        in_one_run=pair.earlier.created_at == pair.later.created_at,
    )


async def judge(
    ctx: ContentContext,
    placements: Sequence[DigestEventPlacement],
    earlier: Sequence[ToldEvent],
    *,
    paper_sources: Set[str],
) -> Turns:
    """Each pair of events that are alike is asked about once, when there are reports of
    the later one that can tell something new."""

    vectors = await rank.centroid_vectors(ctx, [entry.event for entry in placements])
    told = close_pairs.told_by(placements, vectors)
    alike = await _alike(told, earlier, paper_sources)
    verdicts = await _verdicts_about(ctx, alike)

    pairs = {
        (pair.earlier.event_id, pair.later.event_id): pair
        for pair in (_as_judged(pair, verdicts) for pair in alike)
        if report_times.is_worth_asking(
            pair.later.source_ids, pair.later.reports, paper_sources=paper_sources
        )
    }

    current = {entry.event.id: entry for entry in placements}
    open_pairs = _open(pairs, verdicts, current, paper_sources)
    fresh = await _answers(ctx, open_pairs, verdicts, current)
    await ctx.verdicts.save(list(fresh.values()))

    logger.info(
        "Judged stories that are alike.",
        extra={"pairs": len(pairs), "open": len(open_pairs), "answered": len(fresh)},
    )

    places = close_pairs.places_of(told, earlier)

    news = [
        (places[pair.later.event_id], ids)
        for ids, pair in pairs.items()
        if _is_news(pair, fresh.get(ids, verdicts.get(ids)))
    ]

    return Turns(tuple(ids for _, ids in sorted(news)))
