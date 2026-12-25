"""Helpers shared by the integration tests: storing items with chosen vectors and
reading the partition of items into events."""

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import override

from app.context import StageContext
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import Event
from app.models import RankedEvent
from app.models import Source
from app.models import SourceItem
from app.models import StoredItem
from app.models import Topic
from app.result import OnSuccess
from app.vectors import Vector
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.world import World


async def store(
    world: World, items: Sequence[SourceItem], vectors: Sequence[Vector] | None = None
) -> None:
    """Stores the items; with `vectors` each item gets its vector as well, so the
    clustering sees exactly the cosines the test planted."""

    await world.ctx.items.insert_new(items, first_seen_at=world.clock.now())

    if vectors is not None:
        await world.ctx.items.store_embeddings(
            [(item.id, vector) for item, vector in zip(items, vectors, strict=True)]
        )


async def partition(world: World) -> set[frozenset[str]]:
    """The item ids of each event, as a set of sets; unclustered items are left out."""

    rows = await world.database.fetch_all(
        "SELECT id, event_id FROM items WHERE event_id IS NOT NULL"
    )

    groups: dict[str, set[str]] = {}

    for row in rows:
        groups.setdefault(str(row["event_id"]), set()).add(str(row["id"]))

    return {frozenset(members) for members in groups.values()}


async def event_of(world: World, item: SourceItem) -> str | None:
    stored = await world.ctx.items.find_by_ids([item.id])

    return stored[0].event_id


async def stored_items(world: World, items: Sequence[SourceItem]) -> list[StoredItem]:
    return await world.ctx.items.find_by_ids([item.id for item in items])


async def make_event(
    world: World,
    event_id: str,
    items: Sequence[SourceItem],
    *,
    title: str = "An event",
    at: datetime | None = None,
) -> Event:
    """Stores the items (when new) and an event that holds them."""

    moment = at or world.clock.now()
    await world.ctx.items.insert_new(items, first_seen_at=moment)

    event = Event(
        id=event_id,
        thread_id=None,
        title=title,
        created_at=moment,
        updated_at=moment,
        centroid_item_id=items[0].id if items else None,
    )

    await world.ctx.events.create(event)
    await world.ctx.items.assign_event([item.id for item in items], event_id)

    return event


async def ranked(
    world: World,
    event_id: str,
    *,
    relevance: float = 0.5,
    topics: tuple[Topic, ...] = (Topic.MODELS,),
) -> RankedEvent:
    found = await world.ctx.events.find_by_id(event_id)
    assert not isinstance(found, str)

    return RankedEvent(
        **found.model_dump(),
        relevance_score=relevance,
        rationale="planted",
        topics=topics,
    )


async def placement_for(
    world: World,
    event_id: str,
    *,
    section: DigestSection = DigestSection.MODELS,
    relevance: float = 0.5,
    topics: tuple[Topic, ...] = (Topic.MODELS,),
) -> DigestEventPlacement:
    event = await ranked(world, event_id, relevance=relevance, topics=topics)

    return DigestEventPlacement(
        event=event,
        section=section,
        item_ids=tuple(item.id for item in event.items),
    )


class CountingAdapter(ScriptedAdapter):
    """Tracks how many fetches are in flight at once; each fetch yields to the loop a
    few times so that overlapping fetches do overlap."""

    __slots__ = ("in_flight", "peak")

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.peak = 0

    @override
    async def fetch(
        self, ctx: StageContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)

        try:
            for _ in range(3):
                await asyncio.sleep(0)

            return await super().fetch(ctx, source)
        finally:
            self.in_flight -= 1
