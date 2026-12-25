"""The repositories are tested against real SQLite, because their rules live in SQL:
which digests count as sent (FR2.2), what a conflict is, what a seed may overwrite.
Category partition covers the states a row can be in, and boundary values cover the
query chunk of 500 ids and every `>=` or `<` on a timestamp."""

import sqlite3
from datetime import timedelta

import numpy
import pytest

from app import settings
from app.models import DeliveryStatus
from app.models import DigestSection
from app.models import DigestStyle
from app.models import EventScore
from app.models import Feedback
from app.models import FeedbackSignal
from app.models import Interests
from app.models import ItemKind
from app.models import Profile
from app.models import QuizQuestion
from app.models import RssConfig
from app.models import RunStatus
from app.models import SourceItem
from app.models import TechnicalDepth
from app.models import Thread
from app.models import Topic
from app.repositories import StoreError
from app.result import is_error
from app.sources import normalise
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import unit
from tests.fakes.world import START
from tests.fakes.world import World
from tests.integration.conftest import digest
from tests.integration.conftest import event_of
from tests.integration.conftest import make_event
from tests.integration.conftest import placement_for
from tests.integration.conftest import save_digest
from tests.integration.conftest import store


def _one(world: World, source: str, slug: str) -> list[SourceItem]:
    return [
        make_item(source, slug, published_at=world.clock.now() - timedelta(hours=1))
    ]


@pytest.mark.requirement("FR2.2")
@pytest.mark.requirement("QA3")
class TestFilterAlreadySent:
    @pytest.mark.parametrize(
        ("status", "counts"),
        [
            (DeliveryStatus.SENT, True),
            (DeliveryStatus.PENDING, False),
            (DeliveryStatus.FAILED, False),
        ],
    )
    async def test_only_a_sent_digest_makes_its_items_sent(
        self, world: World, status: DeliveryStatus, counts: bool
    ) -> None:
        items = _one(world, "alpha", "a")
        await make_event(world, "evt-a", items)
        await save_digest(world, "d1", ["evt-a"], status=status)

        sent = await world.ctx.items.filter_already_sent([items[0].id, "unknown"])

        assert sent == ({items[0].id} if counts else set())

    async def test_an_item_in_a_failed_and_a_sent_digest_is_sent(
        self, world: World
    ) -> None:
        items = _one(world, "alpha", "a")
        await make_event(world, "evt-a", items)
        await save_digest(world, "d1", ["evt-a"], status=DeliveryStatus.FAILED)

        await save_digest(
            world, "d2", ["evt-a"], status=DeliveryStatus.SENT, date="2026-11-03"
        )

        assert await world.ctx.items.filter_already_sent([items[0].id]) == {items[0].id}

    async def test_no_ids_gives_no_ids(self, world: World) -> None:
        assert await world.ctx.items.filter_already_sent([]) == set()

    @pytest.mark.parametrize("count", [1, 499, 500, 501, 1000, 1001])
    async def test_every_sent_id_is_found_on_both_sides_of_a_query_chunk(
        self, world: World, count: int
    ) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))
        asked = [f"item-{index:04d}" for index in range(count)]
        # Every second id was sent, and so were the ids at the edges of each chunk.
        edges = {0, 498, 499, 500, 501, 999, 1000, count - 1}

        was_sent = {
            item_id
            for index, item_id in enumerate(asked)
            if index % 2 == 0 or index in edges
        }

        placement = await placement_for(world, "evt-a")

        await world.ctx.digests.save(
            digest("d1", date="2026-11-02", created_at=world.clock.now()),
            [placement.model_copy(update={"item_ids": tuple(sorted(was_sent))})],
        )

        await world.ctx.digests.set_delivery_status("d1", DeliveryStatus.SENT, None)

        assert await world.ctx.items.filter_already_sent(asked) == was_sent

    async def test_repeated_ids_in_the_question_do_not_matter(
        self, world: World
    ) -> None:
        items = _one(world, "alpha", "a")
        await make_event(world, "evt-a", items)
        await save_digest(world, "d1", ["evt-a"], status=DeliveryStatus.SENT)
        asked = [items[0].id] * 600 + ["other"] * 600

        assert await world.ctx.items.filter_already_sent(asked) == {items[0].id}


@pytest.mark.requirement("FR2.2")
class TestSentTitles:
    async def test_titles_come_from_sent_digests_inside_the_window(
        self, world: World
    ) -> None:
        for slug in ("early", "edge", "late", "pending"):
            await make_event(world, f"evt-{slug}", _one(world, "alpha", slug))

        now = world.clock.now()
        since = now - timedelta(days=7)

        await save_digest(
            world,
            "d-early",
            ["evt-early"],
            status=DeliveryStatus.SENT,
            created_at=since - timedelta(microseconds=1),
        )

        await save_digest(
            world, "d-edge", ["evt-edge"], status=DeliveryStatus.SENT, created_at=since
        )

        await save_digest(
            world, "d-late", ["evt-late"], status=DeliveryStatus.SENT, created_at=now
        )

        await save_digest(
            world, "d-pending", ["evt-pending"], status=DeliveryStatus.PENDING
        )

        titles = await world.ctx.items.sent_titles_since(since)

        assert sorted(titles) == [
            "Report edge from alpha",
            "Report late from alpha",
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


class TestPruneItems:
    async def test_pruning_empties_old_items_and_keeps_their_rows(
        self, world: World
    ) -> None:
        cutoff = world.clock.now() - timedelta(days=30)
        old = make_item("alpha", "old", published_at=cutoff - timedelta(seconds=1))
        edge = make_item("alpha", "edge", published_at=cutoff)
        await make_event(world, "evt-old", [old])
        await store(world, [edge])
        await world.ctx.items.store_embeddings([(old.id, unit(0)), (edge.id, unit(1))])
        await save_digest(world, "d1", ["evt-old"], status=DeliveryStatus.SENT)

        pruned = await world.ctx.items.prune_before(cutoff)

        assert pruned == 1
        kept_old, kept_edge = await world.ctx.items.find_by_ids([old.id, edge.id])
        assert kept_old.text == ""
        assert kept_old.comments == ()
        assert kept_old.title == old.title
        assert kept_old.event_id == "evt-old"
        assert kept_edge.text == edge.text
        assert await world.ctx.items.find_embedding(old.id) is None
        assert await world.ctx.items.find_embedding(edge.id) is not None
        # An emptied item must not be embedded again, and it still counts as sent.
        assert await world.ctx.items.list_unembedded(limit=10) == []
        assert await world.ctx.items.filter_already_sent([old.id]) == {old.id}
        assert await world.ctx.items.prune_before(cutoff) == 0

    async def test_an_old_item_with_text_and_no_vector_is_pruned_out_of_the_queue(
        self, world: World
    ) -> None:
        cutoff = world.clock.now() - timedelta(days=30)
        old = make_item("alpha", "old", published_at=cutoff - timedelta(days=1))
        await store(world, [old])

        assert await world.ctx.items.prune_before(cutoff) == 1
        assert await world.ctx.items.list_unembedded(limit=10) == []


class TestDigests:
    async def test_a_digest_and_its_placements_read_back(self, world: World) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))
        await make_event(world, "evt-b", _one(world, "beta", "b"))

        placements = [
            await placement_for(
                world,
                "evt-b",
                section=DigestSection.RESEARCH,
                position=0,
                relevance=0.25,
                topics=(Topic.RESEARCH, Topic.AGENTS),
            ),
            await placement_for(world, "evt-a", position=1, relevance=0.75),
        ]

        saved = digest("d1", date="2026-11-02", created_at=world.clock.now())

        await world.ctx.digests.save(saved, placements)

        assert await world.ctx.digests.find_by_id("d1") == saved
        listed = await world.ctx.digests.list_placements("d1")

        assert [(p.event_id, p.section, p.position) for p in listed] == [
            ("evt-a", DigestSection.MODELS, 1),
            ("evt-b", DigestSection.RESEARCH, 0),
        ]

        assert listed[1].topics == (Topic.RESEARCH, Topic.AGENTS)
        assert listed[1].relevance_score == 0.25
        assert listed[1].rationale == "planted"
        assert listed[1].item_ids == placements[0].item_ids
        assert await world.ctx.digests.list_placements("missing") == []

    async def test_a_save_that_fails_half_way_leaves_nothing(
        self, world: World
    ) -> None:
        await make_event(world, "evt-a", _one(world, "alpha", "a"))
        good = await placement_for(world, "evt-a")
        saved = digest("d1", date="2026-11-02", created_at=world.clock.now())

        # The same event twice breaks the primary key on the second placement.
        with pytest.raises(sqlite3.IntegrityError):
            await world.ctx.digests.save(saved, [good, good])

        assert is_error(await world.ctx.digests.find_by_id("d1"))
        assert await world.ctx.digests.list_placements("d1") == []
        # The connection is usable again: the failed transaction was rolled back.
        await world.ctx.digests.save(saved, [good])
        assert len(await world.ctx.digests.list_placements("d1")) == 1

    async def test_the_latest_sent_date_ignores_unsent_digests(
        self, world: World
    ) -> None:
        assert await world.ctx.digests.latest_sent_date() is None

        await save_digest(
            world, "d1", [], status=DeliveryStatus.SENT, date="2026-11-01"
        )

        await save_digest(
            world, "d0", [], status=DeliveryStatus.SENT, date="2026-10-30"
        )

        await save_digest(
            world, "d2", [], status=DeliveryStatus.PENDING, date="2026-11-02"
        )

        await save_digest(
            world, "d3", [], status=DeliveryStatus.FAILED, date="2026-11-03"
        )

        assert await world.ctx.digests.latest_sent_date() == "2026-11-01"

    async def test_the_delivery_status_and_error_are_stored(self, world: World) -> None:
        await save_digest(world, "d1", [], status=DeliveryStatus.PENDING)

        await world.ctx.digests.set_delivery_status(
            "d1", DeliveryStatus.FAILED, "network"
        )

        failed = await world.ctx.digests.find_by_id("d1")
        await world.ctx.digests.set_delivery_status("d1", DeliveryStatus.SENT, None)
        sent = await world.ctx.digests.find_by_id("d1")

        assert not is_error(failed)
        assert not is_error(sent)
        assert (failed.delivery_status, failed.delivery_error) == ("failed", "network")
        assert (sent.delivery_status, sent.delivery_error) == ("sent", None)

    async def test_the_digest_of_a_date_is_the_newest_one_built_for_it(
        self, world: World
    ) -> None:
        now = world.clock.now()
        await save_digest(world, "d1", [], status=DeliveryStatus.FAILED, created_at=now)

        await save_digest(
            world,
            "d2",
            [],
            status=DeliveryStatus.PENDING,
            created_at=now + timedelta(hours=1),
        )

        await save_digest(
            world, "other", [], status=DeliveryStatus.SENT, date="2026-11-03"
        )

        found = await world.ctx.digests.find_by_date("2026-11-02")

        assert not is_error(found)
        assert found.id == "d2"

        assert (
            await world.ctx.digests.find_by_date("2026-11-04") is StoreError.NOT_FOUND
        )

        assert await world.ctx.digests.find_by_id("missing") is StoreError.NOT_FOUND

    async def test_recent_digests_are_newest_first_and_limited(
        self, world: World
    ) -> None:
        now = world.clock.now()

        for index in range(3):
            await save_digest(
                world,
                f"d{index}",
                [],
                status=DeliveryStatus.SENT,
                date=f"2026-11-0{index + 1}",
                created_at=now + timedelta(days=index),
            )

        recent = await world.ctx.digests.list_recent(limit=2)

        assert [found.id for found in recent] == ["d2", "d1"]


@pytest.mark.requirement("FR7.2b")
class TestActsOnce:
    def _feedback(
        self,
        world: World,
        signal: FeedbackSignal = FeedbackSignal.MORE_LIKE_THIS,
        *,
        source_id: str | None = "alpha",
        digest_id: str | None = "d1",
    ) -> Feedback:
        return Feedback(
            created_at=world.clock.now(),
            digest_id=digest_id,
            event_id=None,
            item_id=None,
            source_id=source_id,
            signal=signal,
        )

    async def test_the_same_feedback_twice_is_a_conflict(self, world: World) -> None:
        await save_digest(world, "d1", [], status=DeliveryStatus.SENT)

        first = await world.ctx.digests.record_feedback(self._feedback(world))
        world.clock.advance(timedelta(days=1))
        second = await world.ctx.digests.record_feedback(self._feedback(world))

        assert first is None
        assert second is StoreError.CONFLICT
        rows = await world.database.fetch_all("SELECT id FROM feedback")
        assert len(rows) == 1

    async def test_feedback_that_differs_in_one_field_is_recorded(
        self, world: World
    ) -> None:
        await save_digest(world, "d1", [], status=DeliveryStatus.SENT)

        await save_digest(
            world, "d2", [], status=DeliveryStatus.SENT, date="2026-11-03"
        )

        variants = [
            self._feedback(world),
            self._feedback(world, FeedbackSignal.LESS_LIKE_THIS),
            self._feedback(world, source_id="beta"),
            self._feedback(world, source_id=None),
            self._feedback(world, digest_id="d2"),
            self._feedback(world, digest_id=None),
        ]

        outcomes = [
            await world.ctx.digests.record_feedback(variant) for variant in variants
        ]

        repeats = [
            await world.ctx.digests.record_feedback(variant) for variant in variants
        ]

        assert outcomes == [None] * 6
        assert repeats == [StoreError.CONFLICT] * 6

    async def test_a_question_takes_one_answer_per_digest(self, world: World) -> None:
        await save_digest(world, "d1", [], status=DeliveryStatus.SENT)

        await save_digest(
            world, "d2", [], status=DeliveryStatus.SENT, date="2026-11-03"
        )

        now = world.clock.now()
        record = world.ctx.digests.record_quiz_answer

        assert await record("d1", QuizQuestion.LENGTH, "less", now=now) is None

        assert (
            await record("d1", QuizQuestion.LENGTH, "more", now=now)
            is StoreError.CONFLICT
        )

        assert await record("d1", QuizQuestion.DEPTH, "less", now=now) is None
        assert await record("d2", QuizQuestion.LENGTH, "less", now=now) is None

        rows = await world.database.fetch_all(
            "SELECT answer FROM quiz_answers WHERE digest_id = 'd1' "
            "AND question = 'length'"
        )

        assert rows == [{"answer": "less"}]


@pytest.mark.requirement("FR1.4")
class TestSources:
    async def test_a_seed_never_overwrites_what_the_owner_edited(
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


class TestRuns:
    async def _finished(
        self, world: World, run_id: str, outcome: RunStatus | None, minutes: int = 0
    ) -> None:
        started = world.clock.now() + timedelta(minutes=minutes)
        await world.ctx.runs.start(run_id, now=started)

        if outcome is not None:
            await world.ctx.runs.finish(
                run_id, now=started, outcome=outcome, detail="d", digest_id=None
            )

    @pytest.mark.requirement("FR7.1")
    async def test_failed_crashed_and_abandoned_runs_count_as_failures(
        self, world: World
    ) -> None:
        for status in RunStatus:
            await self._finished(world, f"run-{status.value}", status)

        await self._finished(world, "run-open", None)

        assert await world.ctx.runs.count_failed_since(world.clock.now()) == 3

    @pytest.mark.requirement("FR7.1")
    async def test_a_failure_counts_from_the_start_of_the_period_on(
        self, world: World
    ) -> None:
        await self._finished(world, "edge", RunStatus.FAILED)
        since = world.clock.now()

        assert await world.ctx.runs.count_failed_since(since) == 1

        assert (
            await world.ctx.runs.count_failed_since(since + timedelta(microseconds=1))
            == 0
        )

        assert await world.ctx.runs.count_failed_since(since - timedelta(days=1)) == 1

    async def test_a_run_record_follows_the_run(self, world: World) -> None:
        await save_digest(world, "d1", [], status=DeliveryStatus.SENT)
        await world.ctx.runs.start("r1", now=world.clock.now())
        started = (await world.ctx.runs.list_recent(limit=1))[0]
        await world.ctx.runs.set_stage("r1", "fetch")
        world.clock.advance(timedelta(minutes=5))

        await world.ctx.runs.finish(
            "r1",
            now=world.clock.now(),
            outcome=RunStatus.SENT,
            detail="sent",
            digest_id="d1",
        )

        finished = (await world.ctx.runs.list_recent(limit=1))[0]

        assert started.model_dump() == {
            "id": "r1",
            "started_at": START,
            "finished_at": None,
            "stage": "started",
            "outcome": None,
            "detail": None,
            "digest_id": None,
        }

        assert finished.model_dump() == {
            "id": "r1",
            "started_at": START,
            "finished_at": START + timedelta(minutes=5),
            "stage": "fetch",
            "outcome": RunStatus.SENT,
            "detail": "sent",
            "digest_id": "d1",
        }

    async def test_unfinished_runs_are_abandoned_except_the_current_one(
        self, world: World
    ) -> None:
        await self._finished(world, "dead", None)
        await self._finished(world, "done", RunStatus.SENT, minutes=1)
        await self._finished(world, "current", None, minutes=2)
        world.clock.advance(timedelta(hours=2))

        await world.ctx.runs.abandon_unfinished(
            except_id="current", now=world.clock.now()
        )

        runs = {run.id: run for run in await world.ctx.runs.list_recent(limit=10)}
        assert runs["dead"].outcome is RunStatus.ABANDONED
        assert runs["dead"].finished_at == world.clock.now()
        assert runs["done"].outcome is RunStatus.SENT
        assert runs["done"].finished_at == START + timedelta(minutes=1)
        assert runs["current"].outcome is None
        assert runs["current"].finished_at is None

    async def test_recent_runs_are_newest_first_and_limited(self, world: World) -> None:
        await self._finished(world, "first", RunStatus.SENT, minutes=0)
        await self._finished(world, "third", RunStatus.SENT, minutes=2)
        await self._finished(world, "second", RunStatus.SENT, minutes=1)
        await self._finished(world, "tie", RunStatus.SENT, minutes=2)

        recent = await world.ctx.runs.list_recent(limit=3)

        assert [run.id for run in recent] == ["tie", "third", "second"]

    async def test_pruning_keeps_recent_and_unfinished_runs(self, world: World) -> None:
        await self._finished(world, "old", RunStatus.SENT, minutes=-1)
        await self._finished(world, "old-open", None, minutes=-1)
        await self._finished(world, "edge", RunStatus.SENT)

        await world.database.execute(
            "INSERT INTO source_runs (source_id, started_at, finished_at, ok, "
            "item_count) VALUES ('alpha', ?, ?, 1, 0), ('alpha', ?, ?, 1, 0)",
            (
                "2026-11-02T08:59:00.000000Z",
                "2026-11-02T08:59:00.000000Z",
                "2026-11-02T09:00:00.000000Z",
                "2026-11-02T09:00:00.000000Z",
            ),
        )

        removed = await world.ctx.runs.prune_before(world.clock.now())

        assert removed == 2
        kept = {run.id for run in await world.ctx.runs.list_recent(limit=10)}
        assert kept == {"old-open", "edge"}
        rows = await world.database.fetch_all("SELECT started_at FROM source_runs")
        assert rows == [{"started_at": "2026-11-02T09:00:00.000000Z"}]


class TestPreferences:
    async def test_before_any_edit_the_profile_comes_from_the_settings(
        self, world: World
    ) -> None:
        assert await world.ctx.preferences.profile() == Profile(
            email=settings.OWNER_EMAIL,
            timezone="Europe/London",
            delivery_hour=8,
            digest_style=DigestStyle.BALANCED,
        )

        assert await world.ctx.preferences.interests() == Interests()

    async def test_saved_preferences_read_back_and_the_last_save_wins(
        self, world: World
    ) -> None:
        now = world.clock.now()

        profile = Profile(
            email="me@example.org",
            timezone="Asia/Shanghai",
            delivery_hour=23,
            digest_style=DigestStyle.DEEP,
        )

        interests = Interests(
            topics=("agents",),
            keywords_include=("vllm",),
            blocked_sources=("beta",),
            technical_depth=TechnicalDepth.DEEP,
            topic_weights={Topic.AGENTS: 1.3},
        )

        await world.ctx.preferences.save_profile(
            profile.model_copy(update={"delivery_hour": 1}), now=now
        )

        await world.ctx.preferences.save_profile(profile, now=now)
        await world.ctx.preferences.save_interests(interests, now=now)

        assert await world.ctx.preferences.profile() == profile
        assert await world.ctx.preferences.interests() == interests
        rows = await world.database.fetch_all("SELECT key FROM preferences")
        assert sorted(str(row["key"]) for row in rows) == ["interests", "profile"]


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
            pinned=False,
            pinned_query=None,
        )

    async def test_a_pipeline_update_cannot_change_a_pin(self, world: World) -> None:
        thread = self._thread("t1")
        await world.ctx.threads.create(thread)

        assert (
            await world.ctx.threads.set_pinned("t1", pinned=True, query="vllm release")
            is None
        )

        await world.ctx.threads.update(
            thread.model_copy(update={"day_count": 4, "title": "Renamed"})
        )

        found = await world.ctx.threads.find_by_id("t1")
        assert not is_error(found)

        assert found == thread.model_copy(
            update={
                "day_count": 4,
                "title": "Renamed",
                "pinned": True,
                "pinned_query": "vllm release",
            }
        )

    async def test_unpinning_clears_the_query(self, world: World) -> None:
        await world.ctx.threads.create(self._thread("t1"))
        await world.ctx.threads.set_pinned("t1", pinned=True, query="q")

        await world.ctx.threads.set_pinned("t1", pinned=False, query="ignored")

        assert await world.ctx.threads.find_by_id("t1") == self._thread("t1")

    async def test_pinning_an_unknown_thread_is_not_found(self, world: World) -> None:
        assert (
            await world.ctx.threads.set_pinned("nope", pinned=True, query="q")
            is StoreError.NOT_FOUND
        )

        assert await world.ctx.threads.find_by_id("nope") is StoreError.NOT_FOUND

    @pytest.mark.requirement("FR4.2")
    async def test_active_and_pinned_lists_start_at_the_boundary(
        self, world: World
    ) -> None:
        for thread_id, seen in (
            ("stale", timedelta(seconds=-1)),
            ("edge", timedelta(0)),
            ("fresh", timedelta(hours=1)),
            ("unpinned", timedelta(hours=2)),
        ):
            await world.ctx.threads.create(self._thread(thread_id, seen=seen))

            if thread_id != "unpinned":
                await world.ctx.threads.set_pinned(thread_id, pinned=True, query="q")

        active = await world.ctx.threads.list_active(since=START)
        pinned = await world.ctx.threads.list_pinned(since=START)

        assert [thread.id for thread in active] == ["unpinned", "fresh", "edge"]
        assert [thread.id for thread in pinned] == ["fresh", "edge"]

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
