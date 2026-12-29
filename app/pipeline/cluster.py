from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta

import numpy

from app import logging
from app import settings
from app import vectors
from app.context import StageContext
from app.models import Event
from app.models import ItemKind
from app.models import Model
from app.models import Source
from app.models import SourceCategory
from app.models import StoredItem
from app.pipeline import addresses
from app.repositories import EmbeddedItem
from app.vectors import Vector

logger = logging.get_logger(__name__)

_PAPER_ORIGIN = "\x00papers"


class ClusterOutcome(Model):
    # When the events were made: one time for all, since the order in which a run comes
    # to them follows from the dates of the feeds.
    at: datetime
    created: tuple[str, ...]
    updated: tuple[str, ...]


class _Placement(Model):
    event_id: str
    score: float


class _Window:
    """Every embedded item of the event window as one matrix, with the event each row
    belongs to; rows are assigned as the run places items."""

    __slots__ = ("closed", "event_of", "items", "matrix", "muted", "origins", "row_of")

    def __init__(
        self,
        embedded: list[EmbeddedItem],
        paper_sources: set[str],
        closed_events: set[str],
    ) -> None:
        self.closed = closed_events
        self.items = [entry.item for entry in embedded]
        self.event_of: list[str | None] = [entry.item.event_id for entry in embedded]
        self.row_of = {item.id: row for row, item in enumerate(self.items)}
        # What others say of an address whose publisher says something itself. Nothing
        # joins an event for being like it.
        self.muted = numpy.zeros(len(self.items), dtype=numpy.bool_)

        # NOTE: All paper feeds count as one origin: cross-listed abstracts of one field
        # resemble each other as much as two posts of a single blog do.
        self.origins = numpy.array(
            [
                _PAPER_ORIGIN if item.source_id in paper_sources else item.source_id
                for item in self.items
            ],
            dtype=numpy.str_,
        )

        self.matrix: Vector = (
            numpy.stack([entry.vector for entry in embedded])
            if len(embedded) > 0
            else numpy.zeros((0, 0), dtype=numpy.float32)
        )

    def pending_rows(self) -> list[int]:
        rows = [row for row, event_id in enumerate(self.event_of) if event_id is None]
        rows.sort(key=lambda row: (self.items[row].published_at, self.items[row].id))

        return rows

    def mute(self, item_id: str) -> None:
        row = self.row_of.get(item_id)

        if row is not None:
            self.muted[row] = True

    def nearest_event(self, row: int) -> _Placement | None:
        """The event of the most similar already placed item that clears the threshold
        for its origin; items of one origin must be closer to count as one event."""

        scores = self.matrix @ self.matrix[row]

        thresholds = numpy.where(
            self.origins == self.origins[row],
            settings.SAME_ORIGIN_SIMILARITY_THRESHOLD,
            settings.EVENT_SIMILARITY_THRESHOLD,
        )

        eligible = numpy.fromiter(
            (
                event_id is not None and event_id not in self.closed
                for event_id in self.event_of
            ),
            dtype=numpy.bool_,
            count=len(self.event_of),
        )

        eligible &= ~self.muted & (scores >= thresholds)
        eligible[row] = False

        if not eligible.any():
            return None

        scores[~eligible] = -numpy.inf
        best = int(numpy.argmax(scores))
        event_id = self.event_of[best]

        if event_id is None:
            return None

        return _Placement(event_id=event_id, score=float(scores[best]))


class _RunState:
    __slots__ = (
        "at_address",
        "created",
        "event_of",
        "events",
        "near_duplicates",
        "now",
        "retitled",
        "sources",
        "updated",
    )

    def __init__(
        self,
        sources: Mapping[str, Source],
        at_address: dict[str, list[StoredItem]],
        *,
        now: datetime,
    ) -> None:
        self.now = now
        self.sources = sources
        # The items that have an event, by address.
        self.at_address = at_address
        self.events: dict[str, Event] = {}
        # Of every item that this run has placed or moved.
        self.event_of: dict[str, str] = {}
        self.created: list[str] = []
        self.updated: list[str] = []
        # Events that lost the item they had their title from.
        self.retitled: list[str] = []
        self.near_duplicates = 0

    def event_id_of(self, item: StoredItem) -> str | None:
        return self.event_of.get(item.id, item.event_id)


def event_id_for(item_id: str) -> str:
    """Deterministic so a retried run converges on the same event instead of a twin."""

    return f"evt-{item_id[:32]}"


async def _load_event(
    ctx: StageContext, state: _RunState, event_id: str
) -> Event | None:
    cached = state.events.get(event_id)

    if cached is not None:
        return cached

    event = (await ctx.events.find_many([event_id])).get(event_id)

    if event is not None:
        state.events[event_id] = event

    return event


async def _join_event(
    ctx: StageContext,
    state: _RunState,
    item: StoredItem,
    event_id: str,
    *,
    is_news: bool = True,
) -> bool:
    event = await _load_event(ctx, state, event_id)

    if event is None:
        logger.warning(
            "Item refers to a missing event; placing it afresh.",
            extra={"item_id": item.id, "event_id": event_id},
        )

        return False

    state.event_of[item.id] = event_id

    if is_news and event_id not in state.created and event_id not in state.updated:
        state.updated.append(event_id)

    return True


async def _create_event_for(
    ctx: StageContext, state: _RunState, item: StoredItem
) -> str:
    event_id = event_id_for(item.id)
    existing = await _load_event(ctx, state, event_id)

    # NOTE: An existing row means an earlier attempt created the event; join it.
    if existing is not None:
        await _join_event(ctx, state, item, event_id)

        return event_id

    state.events[event_id] = Event(
        id=event_id,
        thread_id=None,
        title=item.title,
        created_at=state.now,
        updated_at=state.now,
        centroid_item_id=item.id,
    )

    state.created.append(event_id)
    state.event_of[item.id] = event_id

    return event_id


async def _place_by_likeness(
    ctx: StageContext, state: _RunState, window: _Window, row: int
) -> str:
    item = window.items[row]
    nearest = window.nearest_event(row)

    if nearest is None or not await _join_event(ctx, state, item, nearest.event_id):
        return await _create_event_for(ctx, state, item)

    score = round(nearest.score, 4)

    if nearest.score >= settings.DUPLICATE_SIMILARITY_THRESHOLD:
        state.near_duplicates += 1

        logger.info(
            "Item is a near-duplicate of an event member (FR2.3).",
            extra={"item_id": item.id, "event_id": nearest.event_id, "score": score},
        )
    else:
        logger.debug(
            "Assigned item to event.",
            extra={"item_id": item.id, "event_id": nearest.event_id, "score": score},
        )

    return nearest.event_id


async def _members_of(
    ctx: StageContext, state: _RunState, window: _Window, event_id: str
) -> list[StoredItem]:
    stored = await ctx.items.list_by_event(event_id)
    known = {item.id for item in stored}

    joined = [
        item
        for item in window.items
        if item.id not in known and state.event_of.get(item.id) == event_id
    ]

    return [item for item in [*stored, *joined] if state.event_id_of(item) == event_id]


async def _take_over(
    ctx: StageContext, state: _RunState, item: StoredItem, event_id: str
) -> bool:
    """The event was made by what others said of the address, and is the publisher's
    from here on. What it continues is asked again too."""

    if not await _join_event(ctx, state, item, event_id):
        return False

    state.events[event_id] = state.events[event_id].model_copy(
        update={"title": item.title, "centroid_item_id": item.id, "thread_id": None}
    )

    return True


async def _give_new_title(
    ctx: StageContext, state: _RunState, window: _Window, event_id: str
) -> None:
    """After an item was moved out: the event goes on under the first of the rest."""

    event = await _load_event(ctx, state, event_id)
    rest = await _members_of(ctx, state, window, event_id)

    if (
        event is None
        or len(rest) == 0
        or event.centroid_item_id in {item.id for item in rest}
    ):
        return

    first = min(rest, key=lambda item: (item.published_at, item.id))

    state.events[event_id] = event.model_copy(
        update={"title": first.title, "centroid_item_id": first.id}
    )

    state.retitled.append(event_id)


async def _place_publisher(
    ctx: StageContext,
    state: _RunState,
    window: _Window,
    row: int,
    others: Sequence[StoredItem],
) -> str:
    """The publisher comes after what others said of its address. An event of nothing
    else becomes the publisher's. Out of any other they are moved to where the publisher
    belongs, since a stranger must not choose what its story is told with."""

    item = window.items[row]
    homes = dict.fromkeys(filter(None, map(state.event_id_of, others)))
    target: str | None = None

    for other in others:
        window.mute(other.id)

    for home in homes:
        members = await _members_of(ctx, state, window, home)

        if all(member.canonical_url == item.canonical_url for member in members) and (
            await _take_over(ctx, state, item, home)
        ):
            target = home

            break

    if target is None:
        target = await _place_by_likeness(ctx, state, window, row)

    for other in others:
        state.event_of[other.id] = target

        if other.id in window.row_of:
            window.event_of[window.row_of[other.id]] = target

    for home in homes:
        if home != target:
            await _give_new_title(ctx, state, window, home)

    return target


async def _place_row(
    ctx: StageContext, state: _RunState, window: _Window, row: int
) -> None:
    """What is at one address is one event, whatever the vectors say."""

    item = window.items[row]
    others = state.at_address.setdefault(item.canonical_url, [])
    speaker = addresses.speaker_of(others, state.sources)
    event_id: str | None = None

    if speaker is None and addresses.speaker_of([item], state.sources) is not None:
        event_id = (
            await _place_publisher(ctx, state, window, row, others)
            if len(others) > 0
            else None
        )
    elif len(others) > 0:
        home = state.event_id_of(speaker or others[0])
        # NOTE: A stranger who names the address of a publisher is no news.
        is_news = speaker is None or item.kind is ItemKind.DISCUSSION

        if speaker is not None:
            window.mute(item.id)

        if home is not None and await _join_event(
            ctx, state, item, home, is_news=is_news
        ):
            event_id = home

    if event_id is None:
        event_id = await _place_by_likeness(ctx, state, window, row)

    window.event_of[row] = event_id
    others.append(item)


async def _persist(ctx: StageContext, state: _RunState) -> None:
    now = ctx.clock.now()

    for event_id in state.created:
        await ctx.events.create(state.events[event_id])

    for event_id in state.updated:
        touched = state.events[event_id].model_copy(update={"updated_at": now})
        state.events[event_id] = touched
        await ctx.events.update(touched)

    for event_id in state.retitled:
        if event_id not in state.created and event_id not in state.updated:
            await ctx.events.update(state.events[event_id])

    members: dict[str, list[str]] = {}

    for item_id, event_id in state.event_of.items():
        members.setdefault(event_id, []).append(item_id)

    for event_id, item_ids in members.items():
        await ctx.items.assign_event(item_ids, event_id)


async def _placed_by_address(
    ctx: StageContext,
    window: _Window,
    sources: Mapping[str, Source],
    *,
    now: datetime,
) -> dict[str, list[StoredItem]]:
    """What is known of each address that a new item has. An address that has been
    silent for longer than readers are kept from a repetition is news again: a page is
    linked again a year later for another reason. Mutes what others say of the address
    of a publisher on the way."""

    wanted = {
        item.canonical_url
        for item in window.items
        if item.event_id is None or addresses.speaker_of([item], sources) is None
    }

    placed = [
        item
        for item in await ctx.items.list_by_addresses(sorted(wanted))
        if item.event_id is not None
    ]

    created = await ctx.events.creation_times(
        list({item.event_id for item in placed if item.event_id is not None})
    )

    since = now - timedelta(days=settings.REPEAT_LOOKBACK_DAYS)

    found = addresses.by_address(
        [item for item in placed if created.get(item.event_id or "", now) >= since]
    )

    for group in found.values():
        speaker = addresses.speaker_of(group, sources)

        if speaker is not None:
            for item in group:
                if item.id != speaker.id:
                    window.mute(item.id)

    return found


async def _closed_events(
    ctx: StageContext, embedded: list[EmbeddedItem], *, now: datetime
) -> set[str]:
    """Events created more than EVENT_OPEN_HOURS ago take no new items."""

    event_ids = list({entry.item.event_id for entry in embedded if entry.item.event_id})
    created = await ctx.events.creation_times(event_ids)
    cutoff = now - timedelta(hours=settings.EVENT_OPEN_HOURS)

    return {event_id for event_id, at in created.items() if at < cutoff}


async def _cluster(ctx: StageContext) -> ClusterOutcome:
    now = ctx.clock.now()
    window_start = now - timedelta(hours=settings.EVENT_WINDOW_HOURS)
    sources = {source.id: source for source in await ctx.sources.list_all()}

    paper_sources = {
        source.id
        for source in sources.values()
        if source.category == SourceCategory.PAPER
    }

    embedded = await ctx.items.list_embedded_since(window_start)

    window = _Window(
        embedded, paper_sources, await _closed_events(ctx, embedded, now=now)
    )

    state = _RunState(
        sources, await _placed_by_address(ctx, window, sources, now=now), now=now
    )

    rows = window.pending_rows()

    for row in rows:
        await _place_row(ctx, state, window, row)

    await _persist(ctx, state)

    logger.info(
        "Clustered recent items.",
        extra={
            "items": len(rows),
            "events_created": len(state.created),
            "events_updated": len(state.updated),
            "near_duplicates": state.near_duplicates,
        },
    )

    return ClusterOutcome(
        at=now, created=tuple(state.created), updated=tuple(state.updated)
    )


async def cluster_recent_items(ctx: StageContext) -> ClusterOutcome:
    """Groups every unclustered embedded item of the event window into events by
    address and then by vector similarity (FR3.1); the event keeps its centroid item's
    title until it is summarised."""

    # NOTE: One product per item, each small. The run lease keeps a second clustering
    # from starting inside this block.
    with vectors.one_thread():
        return await _cluster(ctx)
