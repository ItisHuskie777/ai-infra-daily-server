"""The repositories that version 4 keeps, on the 4.0 schema and on both engines. Their
rules in detail are tested in `test_repositories.py`; what is asked here is whether each
statement is accepted and means the same."""

from datetime import timedelta

import numpy
import pytest

from app.adapters.database import ImplementsDatabase
from app.models import Event
from app.models import EventScore
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import Thread
from app.models import Topic
from app.repositories import EventRepository
from app.repositories import ItemRepository
from app.repositories import SourceRepository
from app.repositories import SourceRun
from app.repositories import StoreError
from app.repositories import SystemFlag
from app.repositories import SystemFlagRepository
from app.repositories import ThreadRepository
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import unit
from tests.fakes.world import START


def _source(source_id: str, *, name: str = "A source", weight: float = 1.0) -> Source:
    return Source(
        id=source_id,
        name=name,
        category=SourceCategory.MEDIA,
        language=Language.EN,
        enabled=True,
        weight=weight,
        config=RssConfig(url=f"https://{source_id}.example.org/feed"),
    )


async def _seed(store: ImplementsDatabase) -> SourceRepository:
    sources = SourceRepository(store)
    await sources.seed([_source("alpha"), _source("beta")], now=START)

    return sources


def _event(event_id: str, *, thread_id: str | None = None, hours: int = 0) -> Event:
    return Event(
        id=event_id,
        thread_id=thread_id,
        title=f"Event {event_id}",
        created_at=START,
        updated_at=START + timedelta(hours=hours),
        centroid_item_id=None,
    )


class TestSources:
    async def test_a_seed_adds_new_sources_and_keeps_what_the_operator_set(
        self, store: ImplementsDatabase
    ) -> None:
        sources = await _seed(store)
        await sources.set_enabled("alpha", enabled=False, now=START)
        await sources.set_weight("alpha", weight=0.5, now=START)

        added = await sources.seed(
            [_source("alpha", name="Renamed"), _source("gamma")], now=START
        )

        alpha = await sources.find_by_id("alpha")
        assert added == 1
        assert not is_error(alpha)
        assert (alpha.name, alpha.enabled, alpha.weight) == ("Renamed", False, 0.5)
        assert [found.id for found in await sources.list_enabled()] == ["beta", "gamma"]
        assert len(await sources.list_all()) == 3

    async def test_a_source_that_is_not_there_cannot_be_changed(
        self, store: ImplementsDatabase
    ) -> None:
        sources = await _seed(store)

        assert await sources.find_by_id("x") is StoreError.NOT_FOUND

        assert (
            await sources.set_enabled("x", enabled=True, now=START)
            is StoreError.NOT_FOUND
        )

        assert (
            await sources.set_weight("x", weight=1.0, now=START) is StoreError.NOT_FOUND
        )

    async def test_weights_outside_the_range_are_listed(
        self, store: ImplementsDatabase
    ) -> None:
        sources = await _seed(store)
        await sources.set_weight("beta", weight=9.5, now=START)

        outside = await sources.weights_outside(minimum=0.2, maximum=2.0)

        assert [(found.source_id, found.weight) for found in outside] == [("beta", 9.5)]

    async def test_old_runs_are_pruned(self, store: ImplementsDatabase) -> None:
        sources = await _seed(store)

        for hours in (0, 1, 2):
            await sources.record_run(
                SourceRun(
                    source_id="alpha",
                    started_at=START + timedelta(hours=hours),
                    finished_at=START + timedelta(hours=hours, seconds=3),
                    ok=hours > 0,
                    error=None if hours > 0 else "timeout",
                    detail=None,
                    item_count=hours,
                )
            )

        assert await sources.prune_runs_before(START + timedelta(hours=1)) == 1

        assert await store.fetch_all(
            "SELECT ok, item_count FROM source_runs ORDER BY started_at"
        ) == [{"ok": 1, "item_count": 1}, {"ok": 1, "item_count": 2}]


class TestItems:
    async def test_only_new_items_are_stored_and_reported(
        self, store: ImplementsDatabase
    ) -> None:
        await _seed(store)
        items = ItemRepository(store)
        a, b = (make_item("alpha", slug, published_at=START) for slug in "ab")

        first = await items.insert_new([a, a], first_seen_at=START)
        second = await items.insert_new([a, b], first_seen_at=START)
        found = await items.find_by_ids([b.id, "missing", a.id])

        assert (first, second) == ([a.id], [b.id])
        assert [item.id for item in found] == [b.id, a.id]

        assert found[1].model_dump(exclude={"first_seen_at", "event_id"}) == (
            a.model_dump()
        )

    async def test_more_items_than_one_statement_takes_are_stored(
        self, store: ImplementsDatabase
    ) -> None:
        await _seed(store)
        items = ItemRepository(store)

        many = [
            make_item("alpha", f"p{number}", published_at=START)
            for number in range(1001)
        ]

        inserted = await items.insert_new(many, first_seen_at=START)

        assert inserted == [item.id for item in many]
        assert len(await items.find_by_ids(inserted)) == 1001
        assert await items.insert_new(many, first_seen_at=START) == []

    async def test_vectors_are_kept_and_pruned(self, store: ImplementsDatabase) -> None:
        await _seed(store)
        items = ItemRepository(store)
        old = make_item("alpha", "old", published_at=START - timedelta(days=40))
        new = make_item("beta", "new", published_at=START)
        await items.insert_new([old, new], first_seen_at=START)
        queue = [item.id for item in await items.list_unembedded(limit=10)]
        await items.store_embeddings([(old.id, unit(0)), (new.id, unit(1))])

        pruned = await items.prune_before(START - timedelta(days=30))

        vector = await items.find_embedding(new.id)
        assert queue == [new.id, old.id]
        assert pruned == 1
        assert vector is not None
        assert numpy.array_equal(vector, unit(1))
        assert await items.find_embedding(old.id) is None
        assert await items.list_unembedded(limit=10) == []
        listed = await items.list_embedded_since(START - timedelta(days=60))
        assert [entry.item.id for entry in listed] == [new.id]


class TestEventsAndThreads:
    async def test_an_event_is_read_with_its_items_and_scores(
        self, store: ImplementsDatabase
    ) -> None:
        await _seed(store)
        items = ItemRepository(store)
        events = EventRepository(store, items)
        item = make_item("alpha", "a", published_at=START)

        score = EventScore(
            relevance=0.5, rationale="why", topics=(Topic.MODELS,), signature="s"
        )

        await items.insert_new([item], first_seen_at=START)
        await events.create(_event("e1"))
        await events.create(_event("e2", hours=1))
        await items.assign_event([item.id], "e1")
        await events.save_scores({"e1": score})

        recent = await events.list_updated_since(START)

        assert [event.id for event in recent] == ["e2", "e1"]
        assert [found.id for found in recent[1].items] == [item.id]
        assert await events.scores(["e1", "e2"]) == {"e1": score}
        assert await events.creation_times(["e1", "x"]) == {"e1": START}
        assert await events.find_by_id("x") is StoreError.NOT_FOUND

    async def test_a_thread_lists_its_events(self, store: ImplementsDatabase) -> None:
        threads = ThreadRepository(store)
        events = EventRepository(store, ItemRepository(store))

        thread = Thread(
            id="t",
            title="A thread",
            first_seen_at=START,
            last_seen_at=START,
            day_count=1,
            pinned=False,
            pinned_query=None,
        )

        await threads.create(thread)
        await events.create(_event("e1"))
        await events.update(_event("e1", thread_id="t"))
        await threads.update(thread.model_copy(update={"day_count": 2}))

        assert await threads.set_pinned("t", pinned=True, query="q") is None

        assert (
            await threads.set_pinned("x", pinned=True, query="q")
            is StoreError.NOT_FOUND
        )

        assert [event.id for event in await events.list_by_thread("t")] == ["e1"]
        pinned = await threads.list_pinned(since=START)
        assert pinned == await threads.list_active(since=START)
        assert [(found.day_count, found.pinned_query) for found in pinned] == [(2, "q")]
        assert await threads.find_by_id("t") == pinned[0]
        assert await threads.find_by_id("x") is StoreError.NOT_FOUND


class TestSystemFlags:
    async def test_a_flag_nobody_changed_is_not_set(
        self, store: ImplementsDatabase
    ) -> None:
        flags = SystemFlagRepository(store)

        assert not await flags.is_set(SystemFlag.DELIVERY_PAUSED)
        states = await flags.list_all()
        assert [state.flag for state in states] == list(SystemFlag)
        assert not any(state.is_set or state.updated_by for state in states)

    @pytest.mark.parametrize("last", [True, False])
    async def test_the_last_change_of_a_flag_counts_and_names_its_actor(
        self, store: ImplementsDatabase, last: bool
    ) -> None:
        flags = SystemFlagRepository(store)
        await flags.change(SystemFlag.PUBLISH_PAUSED, is_set=not last, actor="ann")
        before = await store.now()

        await flags.change(SystemFlag.PUBLISH_PAUSED, is_set=last, actor="bob")

        state = (await flags.list_all())[1]
        assert await flags.is_set(SystemFlag.PUBLISH_PAUSED) is last
        assert (state.is_set, state.updated_by) == (last, "bob")
        assert state.updated_at is not None
        assert state.updated_at >= before
        assert not await flags.is_set(SystemFlag.SIGNUP_PAUSED)
