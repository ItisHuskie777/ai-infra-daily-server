import asyncio
import json
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta

import pydantic

from app import logging
from app import settings
from app.delivery import fragments
from app.delivery._common import DeliveryContext
from app.delivery.select import Entry
from app.edition_signals import EntrySignals
from app.models import DigestSection
from app.models import EntryView
from app.models import FeedbackSignal
from app.models import ItemKind
from app.models import Topic
from app.pipeline import _words
from app.pipeline import recommend
from app.pipeline import render
from app.repositories.edition_reader import EditionHead
from app.repositories.edition_reader import StoredEdition
from app.repositories.edition_reader import StoredEntry
from app.repositories.system_flags import SystemFlag

logger = logging.get_logger(__name__)

_HEADS = 100
# How long the canary readers have had an edition before everybody gets it although it
# is held for them alone, when the one everybody may have is stale. The operators can
# ask for longer: see `least_hold`.
_SHORTEST_HOLD = timedelta(minutes=10)
# The editions kept in memory: the two in use, and those of batches that are repeated.
_KEPT = 4
_FEEDBACK = (FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.LESS_LIKE_THIS)
_REPORTS = frozenset({ItemKind.PRIMARY, ItemKind.MEDIA})
_TOPICS = pydantic.TypeAdapter(tuple[Topic, ...])


@dataclass(frozen=True, slots=True)
class PreparedEdition:
    """An edition that was checked, in the form the choice and the rendering read."""

    head: EditionHead
    entries: tuple[Entry, ...]
    similar: dict[str, frozenset[str]]
    emails: dict[str, render.EmailEntry]
    topics: dict[str, tuple[Topic, ...]]
    headlines: dict[str, str]


@dataclass(frozen=True, slots=True)
class Offer:
    """What one group of readers gets now. `due_by` is the latest due time that is
    served: while the edition is stale, only digests that have waited long enough."""

    edition: PreparedEdition
    due_by: datetime
    is_stale: bool


@dataclass(frozen=True, slots=True)
class Offers:
    """None where there is no edition young enough to send."""

    regular: Offer | None
    canary: Offer | None


class _Refusal(pydantic.BaseModel):
    event_id: str
    problem: str


def _entry(
    stored: StoredEntry, published_at: datetime, repeats: Mapping[str, frozenset[str]]
) -> Entry:
    signals = EntrySignals.model_validate_json(stored.signals_json)
    age = published_at - signals.published_at

    return Entry(
        event_id=stored.event_id,
        summary_signature=stored.summary_signature,
        section=DigestSection(stored.section),
        topics=_TOPICS.validate_json(stored.topics_json),
        relevance=signals.relevance,
        factor=signals.coverage_factor
        * signals.substance_factor
        * recommend.freshness(age / timedelta(hours=1)),
        sources=tuple(sorted(signals.source_weights.items())),
        lead_source_id=signals.lead_source_id,
        keywords_text=_words.text_of(signals.keywords_text),
        title_key=stored.title_key,
        item_ids=frozenset(json.loads(stored.item_ids_json)),
        report_ids=frozenset(
            item_id for item_id, kind in signals.item_kinds.items() if kind in _REPORTS
        ),
        has_voice=signals.individual_voice,
        is_community_only=set(signals.item_kinds.values()) == {ItemKind.DISCUSSION},
        repeats=repeats.get(stored.event_id, frozenset()),
    )


def _similar(pairs: Sequence[tuple[str, str]]) -> dict[str, frozenset[str]]:
    found: dict[str, set[str]] = {}

    for first, second in pairs:
        found.setdefault(first, set()).add(second)
        found.setdefault(second, set()).add(first)

    return {event_id: frozenset(others) for event_id, others in found.items()}


def _fragment(view: EntryView) -> render.EntryFragment:
    return render.render_entry_fragment(
        render.EntryContent(
            headline=view.title,
            summary=view.summary,
            language=view.language,
            url=view.url,
            day_count=view.day_number,
            takes=tuple(
                render.EntryTake(
                    quote=take.quote,
                    language=take.language,
                    author=take.author,
                    url=take.url,
                    stance=take.stance,
                )
                for take in view.takes
            ),
            feedback=_FEEDBACK,
        )
    )


def prepare(stored: StoredEdition) -> PreparedEdition | _Refusal:
    repeats = _similar(stored.repeats)
    entries: list[Entry] = []
    emails: dict[str, render.EmailEntry] = {}
    headlines: dict[str, str] = {}

    for row in stored.entries:
        try:
            entry = _entry(row, stored.head.published_at, repeats)
        except ValueError:
            # NOTE: Neither pydantic nor json has a reader that does not raise.
            return _Refusal(event_id=row.event_id, problem="signals")

        try:
            view = EntryView.model_validate_json(row.view_json)
        except ValueError:
            return _Refusal(event_id=row.event_id, problem="view")

        fragment = _fragment(view)
        problem = fragments.problem_with(fragment.html, fragment.text)

        if problem is not None:
            return _Refusal(event_id=row.event_id, problem=problem)

        entries.append(entry)
        headlines[row.event_id] = view.title

        emails[row.event_id] = render.EmailEntry(
            event_id=row.event_id,
            source_id=entry.lead_source_id,
            section=entry.section,
            fragment=fragment,
        )

    return PreparedEdition(
        head=stored.head,
        entries=tuple(entries),
        similar=_similar(stored.pairs),
        emails=emails,
        topics={entry.event_id: entry.topics for entry in entries},
        headlines=headlines,
    )


class Editions:
    """The editions in use. The entries of an edition never change, so they are read
    and checked once; which editions are published is read every time."""

    __slots__ = ("_ctx", "_prepared", "_refused")

    def __init__(self, ctx: DeliveryContext) -> None:
        self._ctx = ctx
        self._prepared: dict[str, PreparedEdition] = {}
        self._refused: set[str] = set()

    async def get(self, edition_id: str) -> PreparedEdition | None:
        """None when the edition is gone or was refused."""

        if edition_id in self._refused:
            return None

        kept = self._prepared.pop(edition_id, None)

        if kept is None:
            kept = await self._load(edition_id)

        if kept is None:
            return None

        # The one used last stands at the end, so the first is the one to drop.
        self._prepared[edition_id] = kept

        while len(self._prepared) > _KEPT:
            del self._prepared[next(iter(self._prepared))]

        return kept

    async def offers(self, now: datetime) -> Offers:
        heads = await self._ctx.editions.published(limit=_HEADS)

        regular = await self._offer(
            [head for head in heads if head.released_at <= now], now
        )

        if (regular is None or regular.is_stale) and not await self._is_paused():
            hold = max(_SHORTEST_HOLD, await self._ctx.editions.least_hold())

            sooner = await self._offer(
                [
                    head
                    for head in heads
                    if head.released_at <= now or now - head.published_at >= hold
                ],
                now,
            )

            regular = sooner if sooner is not None and not sooner.is_stale else regular

        return Offers(regular=regular, canary=await self._offer(heads, now))

    async def _is_paused(self) -> bool:
        """An operator who stops the publishing wants no edition to come out sooner."""

        return await self._ctx.flags.is_set(SystemFlag.PUBLISH_PAUSED)

    async def _offer(self, heads: Sequence[EditionHead], now: datetime) -> Offer | None:
        """The newest usable edition. An edition that is refused is passed over, and
        the age of the one before it decides whether that one is stale."""

        for head in heads:
            age = now - head.published_at

            if age > timedelta(hours=settings.EDITION_FALLBACK_MAX_AGE_HOURS):
                return None

            edition = await self.get(head.id)

            if edition is None:
                continue

            is_stale = age > timedelta(hours=settings.EDITION_MAX_AGE_HOURS)
            wait = settings.EDITION_DEFER_MINUTES if is_stale else 0

            return Offer(
                edition=edition,
                due_by=now - timedelta(minutes=wait),
                is_stale=is_stale,
            )

        return None

    async def _load(self, edition_id: str) -> PreparedEdition | None:
        stored = await self._ctx.editions.load(edition_id)

        if stored is None:
            return None

        prepared = await asyncio.to_thread(prepare, stored)

        if isinstance(prepared, _Refusal):
            self._refused.add(edition_id)

            logger.error(
                "Edition refused: an entry is not what an entry may be.",
                extra={
                    "edition_id": edition_id,
                    "event_id": prepared.event_id,
                    "problem": prepared.problem,
                },
            )

            return None

        return prepared
