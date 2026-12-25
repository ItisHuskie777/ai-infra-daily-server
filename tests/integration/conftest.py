"""Helpers shared by the integration tests: storing items with chosen vectors, reading
the partition of items into events, and writing digests in a chosen delivery state."""

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import override

from app.context import AbstractContext
from app.models import DeliveryStatus
from app.models import Digest
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import DigestStyle
from app.models import Event
from app.models import RankedEvent
from app.models import Source
from app.models import SourceItem
from app.models import StoredItem
from app.models import Thread
from app.models import Topic
from app.result import OnSuccess
from app.vectors import Vector
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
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

    thread = (
        None
        if found.thread_id is None
        else await world.ctx.threads.find_by_id(found.thread_id)
    )

    assert not isinstance(thread, str)

    return RankedEvent(
        **found.model_dump(),
        relevance_score=relevance,
        rationale="planted",
        thread=thread,
        topics=topics,
    )


async def placement_for(
    world: World,
    event_id: str,
    *,
    section: DigestSection = DigestSection.MODELS,
    position: int = 0,
    relevance: float = 0.5,
    topics: tuple[Topic, ...] = (Topic.MODELS,),
) -> DigestEventPlacement:
    event = await ranked(world, event_id, relevance=relevance, topics=topics)

    return DigestEventPlacement(
        event=event,
        section=section,
        position=position,
        item_ids=tuple(item.id for item in event.items),
    )


def digest(
    digest_id: str,
    *,
    date: str,
    created_at: datetime,
    status: DeliveryStatus = DeliveryStatus.PENDING,
) -> Digest:
    return Digest(
        id=digest_id,
        date=date,
        style=DigestStyle.BALANCED,
        subject=f"Digest {digest_id}",
        html=f"<p>{digest_id}</p>",
        health=(),
        delivery_status=status,
        delivery_error=None,
        created_at=created_at,
    )


async def save_digest(
    world: World,
    digest_id: str,
    event_ids: Sequence[str],
    *,
    status: DeliveryStatus,
    date: str = "2026-11-02",
    created_at: datetime | None = None,
) -> Digest:
    """A stored digest in the given delivery state that carries the events' items."""

    placements = [
        await placement_for(world, event_id, position=position)
        for position, event_id in enumerate(event_ids)
    ]

    saved = digest(digest_id, date=date, created_at=created_at or world.clock.now())
    await world.ctx.digests.save(saved, placements)

    if status is not DeliveryStatus.PENDING:
        await world.ctx.digests.set_delivery_status(digest_id, status, None)

    return saved.model_copy(update={"delivery_status": status})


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
        self, ctx: AbstractContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)

        try:
            for _ in range(3):
                await asyncio.sleep(0)

            return await super().fetch(ctx, source)
        finally:
            self.in_flight -= 1


STORY_EVENT = "evt-00000000000000000000000000000abc"
STORY_TITLE = "Vllm release adds batching"


async def sent_story(world: World, *, with_thread: bool = True) -> list[SourceItem]:
    """One event reported by alpha and beta, optionally in a thread, placed under the
    topic `agents` in the sent digest `d1`. Returns its two items."""

    items = [
        make_item(source, "story", published_at=world.clock.now())
        for source in ("alpha", "beta")
    ]

    event = await make_event(world, STORY_EVENT, items, title=STORY_TITLE)

    if with_thread:
        await world.ctx.threads.create(
            Thread(
                id="thr-abc",
                title=STORY_TITLE,
                first_seen_at=world.clock.now(),
                last_seen_at=world.clock.now(),
                day_count=1,
                pinned=False,
                pinned_query=None,
            )
        )

        await world.ctx.events.update(event.model_copy(update={"thread_id": "thr-abc"}))

    placement = await placement_for(world, STORY_EVENT, topics=(Topic.AGENTS,))

    await world.ctx.digests.save(
        digest("d1", date="2026-11-02", created_at=world.clock.now()), [placement]
    )

    await world.ctx.digests.set_delivery_status("d1", DeliveryStatus.SENT, None)

    return items


async def weights(world: World) -> dict[str, float]:
    return {
        source.id: source.weight
        for source in await world.ctx.sources.list_all()
        if source.id in {"alpha", "beta", "gamma"}
    }
