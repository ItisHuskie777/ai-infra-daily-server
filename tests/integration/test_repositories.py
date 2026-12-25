"""The repositories are tested against real SQLite, because their rules live in SQL:
what a conflict is, what a seed may overwrite.
Category partition covers the states a row can be in, and boundary values cover the
query chunk of 500 ids and every `>=` or `<` on a timestamp."""

import sqlite3
from datetime import timedelta

import numpy
import pytest

from app.models import EventScore
from app.models import ItemKind
from app.models import RssConfig
from app.models import SourceItem
from app.models import Thread
from app.models import Topic
from app.repositories import StoreError
from app.result import is_error
from app.sources import normalise
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import unit
from tests.fakes.world import START
from tests.fakes.world import World
from tests.integration.conftest import event_of
from tests.integration.conftest import make_event
from tests.integration.conftest import store


def _one(world: World, source: str, slug: str) -> list[SourceItem]:
    return [
        make_item(source, slug, published_at=world.clock.now() - timedelta(hours=1))
    ]


@pytest.mark.requirement("FR2.1")
class TestInsertNew:
    async def test_the_second_insert_of_an_item_stores_nothing(
        self, world: World
    ) -> None:
        items = _one(world, "alpha", "a")

        first = await world.ctx.items.insert_new(items, first_seen_at=world.clock.now())
        world.clock.advance(timedelta(hours=1))

        second = await world.ctx.items.insert_new(
            items, first_seen_at=world.clock.now()
        )

        assert first == [items[0].id]
        assert second == []
        stored = await world.ctx.items.find_by_ids([items[0].id])
        assert stored[0].first_seen_at == START

    async def test_an_item_repeated_in_one_batch_is_stored_once(
        self, world: World
    ) -> None:
        item = _one(world, "alpha", "a")[0]
        other = _one(world, "beta", "b")[0]

        inserted = await world.ctx.items.insert_new(
            [item, other, item], first_seen_at=world.clock.now()
        )

        assert inserted == [item.id, other.id]

    async def test_two_spellings_of_one_address_are_one_row(self, world: World) -> None:
        spellings = [
            "https://Alpha.example.org/post/?utm_source=x&b=2&a=1#top",
            "https://alpha.example.org/post?a=1&b=2",
        ]

        items = [
            normalise.build_item(
                source_id="alpha",
                kind=ItemKind.MEDIA,
                url=url,
                title="One page",
                text="text",
                published_at=world.clock.now(),
            )
            for url in spellings
        ]

        assert not any(is_error(item) for item in items)

        inserted = await world.ctx.items.insert_new(
            items,  # type: ignore[arg-type]
            first_seen_at=world.clock.now(),
        )

        rows = await world.database.fetch_all("SELECT id FROM items")
        assert len(inserted) == 1
        assert len(rows) == 1

    async def test_nothing_to_insert_touches_nothing(self, world: World) -> None:
        assert await world.ctx.items.insert_new([], first_seen_at=START) == []
        assert world.database.writes == 0

    async def test_a_stored_item_reads_back_as_it_was_given(self, world: World) -> None:
        item = make_item(
            "alpha",
            "full",
            published_at=world.clock.now() - timedelta(hours=2),
            author="Ada",
            kind=ItemKind.COMMENTARY,
        ).model_copy(update={"tags": ("a", "b")})

        await world.ctx.items.insert_new([item], first_seen_at=world.clock.now())
        stored = (await world.ctx.items.find_by_ids([item.id]))[0]

        assert stored.model_dump(exclude={"first_seen_at", "event_id"}) == (
            item.model_dump()
        )

        assert stored.event_id is None


class TestItemQueries:
    async def test_find_by_ids_keeps_the_order_asked_and_skips_unknown_ids(
        self, world: World
    ) -> None:
        a, b = _one(world, "alpha", "a")[0], _one(world, "beta", "b")[0]
        await store(world, [a, b])

        found = await world.ctx.items.find_by_ids([b.id, "missing", a.id])

        assert [item.id for item in found] == [b.id, a.id]
        assert await world.ctx.items.find_by_ids([]) == []

    async def test_the_embedding_queue_is_newest_first_and_limited(
        self, world: World
    ) -> None:
        items = [
            make_item(
                "alpha",
                f"p{age}",
                published_at=world.clock.now() - timedelta(hours=age),
            )
            for age in (3, 1, 2)
        ]

        await store(world, items)

        queue = await world.ctx.items.list_unembedded(limit=2)

        assert [item.id for item in queue] == [items[1].id, items[2].id]

    async def test_a_vector_reads_back_bit_for_bit(self, world: World) -> None:
        item = _one(world, "alpha", "a")[0]
        vector = numpy.linspace(-1, 1, 64, dtype=numpy.float32)
        await store(world, [item], [vector])

        found = await world.ctx.items.find_embedding(item.id)

        assert found is not None
        assert found.dtype == numpy.float32
        assert numpy.array_equal(found, vector)
        assert await world.ctx.items.find_embedding("missing") is None
        assert await world.ctx.items.list_unembedded(limit=10) == []

    async def test_embedded_items_are_listed_from_the_boundary_on_oldest_first(
        self, world: World
    ) -> None:
        since = world.clock.now() - timedelta(hours=72)
        before = make_item("alpha", "before", published_at=since - timedelta(seconds=1))
        edge = make_item("alpha", "edge", published_at=since)
        after = make_item("alpha", "after", published_at=since + timedelta(hours=1))
        bare = make_item("alpha", "bare", published_at=since + timedelta(hours=2))
        await store(world, [after, before, edge], [unit(0), unit(1), unit(2)])
        await store(world, [bare])

        listed = await world.ctx.items.list_embedded_since(since)

        assert [entry.item.id for entry in listed] == [edge.id, after.id]
        assert numpy.array_equal(listed[0].vector, unit(2))

    async def test_assigning_no_items_writes_nothing(self, world: World) -> None:
        await world.ctx.items.assign_event([], "evt-a")

        assert world.database.writes == 0


class TestStoredVectors:
    async def test_a_vector_of_wider_floats_is_stored_as_32_bit_floats(
        self, world: World
    ) -> None:
        """The column holds little-endian float32 bytes and is read back as such. A
        vector that arrives as 64-bit floats must be narrowed on the way in, or it
        comes back twice as long and as different numbers."""

        item = make_item("alpha", "wide", published_at=world.clock.now())
        await store(world, [item])
        wide = numpy.array([0.6, 0.8, 0.0, 0.0], dtype="float64")

        await world.ctx.items.store_embeddings([(item.id, wide)])  # type: ignore[list-item]

        stored = await world.ctx.items.find_embedding(item.id)
        assert stored is not None
        assert stored.dtype == numpy.dtype("<f4")
        assert stored.tolist() == pytest.approx([0.6, 0.8, 0.0, 0.0])


@pytest.mark.requirement("FR1.4")
class TestSources:
    async def test_a_seed_never_overwrites_what_an_operator_edited(
        self, world: World
    ) -> None:
        now = world.clock.now()
        await world.ctx.sources.set_enabled("alpha", enabled=False, now=now)
        await world.ctx.sources.set_weight("alpha", weight=1.7, now=now)
        found = await world.ctx.sources.find_by_id("alpha")
        assert not is_error(found)

        changed = found.model_copy(
            update={
                "name": "Renamed",
                "enabled": True,
                "weight": 0.5,
                "config": RssConfig(url="https://alpha.example.org/new-feed"),
            }
        )

        added = await world.ctx.sources.seed([changed], now=now)

        after = await world.ctx.sources.find_by_id("alpha")
        assert added == 0
        assert not is_error(after)
        assert after.name == "Renamed"
        assert after.config == RssConfig(url="https://alpha.example.org/new-feed")
        assert after.enabled is False
        assert after.weight == 1.7

    async def test_a_seed_counts_only_the_sources_it_added(self, world: World) -> None:
        existing = await world.ctx.sources.find_by_id("alpha")
        assert not is_error(existing)
        new = existing.model_copy(update={"id": "delta", "weight": 0.9})

        added = await world.ctx.sources.seed([existing, new], now=world.clock.now())

        assert added == 1
        assert await world.ctx.sources.find_by_id("delta") == new

    async def test_enabled_sources_are_listed_by_id(self, world: World) -> None:
        await world.add_source("aardvark", enabled=False)

        enabled = await world.ctx.sources.list_enabled()
        everything = await world.ctx.sources.list_all()

        assert [source.id for source in enabled] == ["alpha", "beta", "gamma"]

        assert [source.id for source in everything] == sorted(
            source.id for source in everything
        )

        assert "aardvark" in {source.id for source in everything}

    async def test_editing_an_unknown_source_is_not_found(self, world: World) -> None:
        now = world.clock.now()
        before = await world.ctx.sources.list_all()

        assert (
            await world.ctx.sources.set_enabled("nope", enabled=True, now=now)
            is StoreError.NOT_FOUND
        )

        assert (
            await world.ctx.sources.set_weight("nope", weight=1.0, now=now)
            is StoreError.NOT_FOUND
        )

        assert await world.ctx.sources.find_by_id("nope") is StoreError.NOT_FOUND
        # An edit is one conditional statement, so it is sent and changes no row.
        assert await world.ctx.sources.list_all() == before

    async def test_an_edit_changes_one_source_only(self, world: World) -> None:
        now = world.clock.now()

        assert await world.ctx.sources.set_weight("alpha", weight=0.2, now=now) is None

        assert (
            await world.ctx.sources.set_enabled("beta", enabled=False, now=now) is None
        )

        sources = {source.id: source for source in await world.ctx.sources.list_all()}
        assert (sources["alpha"].weight, sources["alpha"].enabled) == (0.2, True)
        assert (sources["beta"].weight, sources["beta"].enabled) == (1.0, False)
        assert (sources["gamma"].weight, sources["gamma"].enabled) == (1.0, True)


class TestEvents:
    async def test_scores_are_kept_per_event(self, world: World) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))
        await make_event(world, "evt-b", _one(world, "beta", "b"))

        score = EventScore(
            relevance=0.6, rationale="r", topics=(Topic.MODELS,), signature="sig"
        )

        await world.ctx.events.save_scores({"evt-a": score})

        assert await world.ctx.events.scores(["evt-a", "evt-b", "x"]) == {
            "evt-a": score
        }

        assert await world.ctx.events.scores([]) == {}

    async def test_creation_times_are_returned_for_known_events(
        self, world: World
    ) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))

        times = await world.ctx.events.creation_times(["evt-a", "missing"])

        assert times == {"evt-a": START}
        assert await world.ctx.events.creation_times([]) == {}

    async def test_events_are_listed_from_the_boundary_on_newest_first(
        self, world: World
    ) -> None:
        since = world.clock.now()

        await make_event(
            world, "evt-old", _one(world, "alpha", "o"), at=since - timedelta(seconds=1)
        )

        await make_event(world, "evt-edge", _one(world, "alpha", "e"), at=since)

        await make_event(
            world, "evt-new", _one(world, "alpha", "n"), at=since + timedelta(hours=1)
        )

        listed = await world.ctx.events.list_updated_since(since)

        assert [event.id for event in listed] == ["evt-new", "evt-edge"]
        assert [len(event.items) for event in listed] == [1, 1]

    async def test_an_update_keeps_the_creation_time(self, world: World) -> None:
        event = await make_event(world, "evt-a", _one(world, "alpha", "a"))
        later = START + timedelta(hours=3)

        await world.ctx.events.update(
            event.model_copy(
                update={
                    "title": "New title",
                    "updated_at": later,
                    "created_at": later,
                    "centroid_item_id": None,
                }
            )
        )

        found = await world.ctx.events.find_by_id("evt-a")
        assert not is_error(found)

        assert (found.title, found.updated_at, found.created_at) == (
            "New title",
            later,
            START,
        )

        assert found.centroid_item_id is None
        assert await world.ctx.events.find_by_id("missing") is StoreError.NOT_FOUND


class TestThreads:
    def _thread(self, thread_id: str, *, seen: timedelta = timedelta(0)) -> Thread:
        return Thread(
            id=thread_id,
            title=f"Thread {thread_id}",
            first_seen_at=START - timedelta(days=10),
            last_seen_at=START + seen,
            day_count=1,
        )

    async def test_an_update_changes_the_day_count_and_the_last_seen_time(
        self, world: World
    ) -> None:
        thread = self._thread("t1")
        await world.ctx.threads.create(thread)
        later = thread.model_copy(update={"day_count": 4, "last_seen_at": START})

        await world.ctx.threads.update(later)

        assert await world.ctx.threads.find_by_id("t1") == later
        assert await world.ctx.threads.find_by_id("nope") is StoreError.NOT_FOUND

    async def test_the_active_list_starts_at_the_boundary(self, world: World) -> None:
        for thread_id, seen in (
            ("stale", timedelta(seconds=-1)),
            ("edge", timedelta(0)),
            ("fresh", timedelta(hours=1)),
        ):
            await world.ctx.threads.create(self._thread(thread_id, seen=seen))

        active = await world.ctx.threads.list_active(since=START)

        assert [thread.id for thread in active] == ["fresh", "edge"]

    async def test_the_events_of_a_thread_are_listed_oldest_first(
        self, world: World
    ) -> None:
        await world.ctx.threads.create(self._thread("t1"))

        for event_id, hours in (("evt-late", 2), ("evt-early", 1)):
            event = await make_event(
                world,
                event_id,
                _one(world, "alpha", event_id),
                at=START + timedelta(hours=hours),
            )

            await world.ctx.events.update(event.model_copy(update={"thread_id": "t1"}))

        await make_event(world, "evt-other", _one(world, "beta", "o"))

        listed = await world.ctx.events.list_by_thread("t1")

        assert [event.id for event in listed] == ["evt-early", "evt-late"]


def _one_more_than_a_statement_takes() -> int:
    """SQLite refuses a statement with more bound values than its build allows (999
    in old builds, 32,766 in current ones). The number is read from the library, so
    the test asks one more than whatever the runner's build takes."""

    connection = sqlite3.connect(":memory:")
    limit = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    connection.close()

    return limit + 1


class TestMoreIdsThanOneStatementTakes:
    """A security scanner flagged nine queries built with an f-string. All nine put
    only question marks into the text, so none is an injection. Reading them showed
    something else: `filter_already_sent` asked in chunks of 500 and five other
    queries bound one value per id in a single statement, which SQLite refuses above
    its limit. A run that fetched that many items crashed at the insert, and the next
    hourly run would have fetched them again (D22)."""

    async def test_a_batch_of_new_items_larger_than_one_statement_is_stored(
        self, world: World
    ) -> None:
        count = _one_more_than_a_statement_takes()
        published = world.clock.now() - timedelta(hours=1)

        items = [
            make_item("alpha", f"n{index}", published_at=published)
            for index in range(count)
        ]

        stored = await world.ctx.items.insert_new(items, first_seen_at=published)

        assert len(stored) == count
        row = await world.database.fetch_one("SELECT COUNT(*) AS rows FROM items")
        assert row is not None
        assert row["rows"] == count

    async def test_items_are_found_by_more_ids_than_one_statement_takes(
        self, world: World
    ) -> None:
        items = _one(world, "alpha", "a")
        await store(world, items)

        asked = [
            f"absent-{index}" for index in range(_one_more_than_a_statement_takes())
        ]

        found = await world.ctx.items.find_by_ids([*asked, items[0].id])

        assert [item.id for item in found] == [items[0].id]

    async def test_an_event_is_assigned_to_more_items_than_one_statement_takes(
        self, world: World
    ) -> None:
        items = _one(world, "alpha", "a")
        await make_event(world, "evt-a", _one(world, "beta", "b"))
        await store(world, items)

        asked = [
            f"absent-{index}" for index in range(_one_more_than_a_statement_takes())
        ]

        await world.ctx.items.assign_event([*asked, items[0].id], "evt-a")

        assert await event_of(world, items[0]) == "evt-a"

    async def test_scores_are_read_for_more_events_than_one_statement_takes(
        self, world: World
    ) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))

        asked = [
            f"absent-{index}" for index in range(_one_more_than_a_statement_takes())
        ]

        assert await world.ctx.events.scores([*asked, "evt-a"]) == {}

    async def test_creation_times_are_read_for_more_events_than_one_statement_takes(
        self, world: World
    ) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))

        asked = [
            f"absent-{index}" for index in range(_one_more_than_a_statement_takes())
        ]

        times = await world.ctx.events.creation_times([*asked, "evt-a"])

        assert set(times) == {"evt-a"}
