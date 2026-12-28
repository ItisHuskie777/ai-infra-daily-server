"""`aid admin event unpublish` at every point of a content run and of a delivery, each
side with the rights of its own role."""

import asyncio
import random
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from app.content_figures import ContentOutcome
from app.repositories import EditionControl
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.deliveries import DeliveryRepository
from app.repositories.edition_reader import EditionReader
from app.repositories.editions import EditionRepository
from app.repositories.editions import EditionSize
from app.repositories.retention import RetentionRepository
from app.result import OnSuccess
from app.result import is_error
from tests.fakes import delivery
from tests.fakes import stores
from tests.fakes.content_world import FULL_EDITION
from tests.fakes.content_world import ContentWorld
from tests.fakes.delivery import MORNING
from tests.fakes.delivery import DeliveryWorld

pytestmark = pytest.mark.postgres

type Connect = Callable[[str], PostgresDatabase]


@pytest.fixture
async def as_role(postgres_url: str) -> AsyncGenerator[Connect]:
    opened: list[PostgresDatabase] = []
    name = postgres_url.rpartition("/")[2]

    def connect(role: str) -> PostgresDatabase:
        database = PostgresDatabase(stores.address_of(postgres_url, name, role=role))
        opened.append(database)

        return database

    yield connect

    for database in opened:
        await database.close()


@pytest.fixture
def operator(as_role: Connect) -> PostgresDatabase:
    return as_role("aid_operator")


@pytest.fixture
async def content(as_role: Connect) -> AsyncGenerator[ContentWorld]:
    """Has published one edition, so its events are known."""

    world = ContentWorld(lambda: as_role("aid_content"))
    await world.prepare()
    world.publish_items(FULL_EDITION)
    first = await world.run()
    assert first.figures.outcome is ContentOutcome.PUBLISHED
    # With another item the next run has a text to write, at which it can stop.
    world.publish_items()

    yield world

    await world.close()


async def _some_event(world: ContentWorld) -> str:
    rows = await world.rows("SELECT event_id FROM edition_entries ORDER BY rank")

    return str(rows[0]["event_id"])


async def _unpublish(
    database: PostgresDatabase, event_id: str
) -> OnSuccess[tuple[str, ...]]:
    async with database.atomic():
        return await EditionControl(database).unpublish_event(event_id)


async def _marks(world: ContentWorld, event_id: str) -> list[object]:
    """Of the entries of the event, in every edition that is published."""

    rows = await world.database.fetch_all(
        "SELECT e.unpublished FROM edition_entries e JOIN editions d "
        "ON d.id = e.edition_id WHERE d.state = 'published' AND e.event_id = ?",
        (event_id,),
    )

    return [row["unpublished"] for row in rows]


async def _until_one_waits(database: PostgresDatabase) -> None:
    """Until a statement on the server waits for the lock of another."""

    async with asyncio.timeout(10):
        while True:
            row = await database.fetch_one(
                "SELECT count(*) AS waiting FROM pg_locks l JOIN pg_stat_activity a "
                "ON a.pid = l.pid WHERE NOT l.granted "
                "AND a.datname = current_database()"
            )

            if row is not None and row["waiting"] != 0:
                return

            await asyncio.sleep(0)


def _when_the_draft_is_stored(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[], Awaitable[object]]
) -> None:
    """The run asks for the sizes of earlier editions between its last two writes."""

    ask = EditionRepository.sizes_since

    async def act_and_ask(
        self: EditionRepository, since: datetime
    ) -> list[EditionSize]:
        await act()

        return await ask(self, since)

    monkeypatch.setattr(EditionRepository, "sizes_since", act_and_ask)


class TestContentRun:
    async def test_an_event_withdrawn_before_the_run_is_left_out(
        self, content: ContentWorld, operator: PostgresDatabase
    ) -> None:
        event_id = await _some_event(content)
        await _unpublish(operator, event_id)

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert await _marks(content, event_id) == [1]

    async def test_an_event_withdrawn_while_the_texts_are_written_is_taken_out(
        self, content: ContentWorld, operator: PostgresDatabase
    ) -> None:
        """The run has chosen the event and has no draft that the command could mark."""

        event_id = await _some_event(content)
        content.llm.is_pausing = True
        running = asyncio.create_task(content.run())
        await content.llm.reached.wait()

        await _unpublish(operator, event_id)
        content.llm.resume.set()
        result = await running

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert await _marks(content, event_id) == [1, 1]

    async def test_the_draft_waits_for_a_command_that_has_not_ended(
        self, content: ContentWorld, operator: PostgresDatabase
    ) -> None:
        """The command has looked at every edition and found no draft, and the run
        cannot see the mark yet."""

        event_id = await _some_event(content)
        content.llm.is_pausing = True
        running = asyncio.create_task(content.run())
        await content.llm.reached.wait()

        async with operator.atomic():
            await EditionControl(operator).unpublish_event(event_id)
            content.llm.resume.set()
            await _until_one_waits(content.database)

        result = await running

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert await _marks(content, event_id) == [1, 1]

    async def test_an_event_withdrawn_after_the_draft_is_taken_out(
        self,
        content: ContentWorld,
        operator: PostgresDatabase,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event_id = await _some_event(content)
        _when_the_draft_is_stored(monkeypatch, lambda: _unpublish(operator, event_id))

        result = await content.run()

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert await _marks(content, event_id) == [1, 1]

    async def test_the_publication_waits_for_a_command_that_came_first(
        self,
        content: ContentWorld,
        operator: PostgresDatabase,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event_id = await _some_event(content)
        is_done = asyncio.Event()
        commands: list[asyncio.Task[None]] = []

        async def withdraw() -> None:
            async with operator.atomic():
                await EditionControl(operator).unpublish_event(event_id)
                is_done.set()
                await _until_one_waits(content.database)

        async def start() -> None:
            commands.append(asyncio.create_task(withdraw()))
            await is_done.wait()

        _when_the_draft_is_stored(monkeypatch, start)

        result = await content.run()
        await asyncio.gather(*commands)

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert await _marks(content, event_id) == [1, 1]

    async def test_a_command_waits_for_a_publication_that_came_first(
        self,
        content: ContentWorld,
        operator: PostgresDatabase,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        event_id = await _some_event(content)
        publish = EditionRepository.publish
        commands: list[asyncio.Task[OnSuccess[tuple[str, ...]]]] = []

        async def start_and_publish(
            self: EditionRepository, edition_id: str, *, hold: timedelta
        ) -> bool:
            commands.append(asyncio.create_task(_unpublish(operator, event_id)))
            await _until_one_waits(operator)

            return await publish(self, edition_id, hold=hold)

        monkeypatch.setattr(EditionRepository, "publish", start_and_publish)

        result = await content.run()
        (withdrawn,) = await asyncio.gather(*commands)

        assert result.figures.outcome is ContentOutcome.PUBLISHED
        assert withdrawn == (event_id,)
        assert await _marks(content, event_id) == [1, 1]


@pytest.fixture
async def world(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[DeliveryWorld]:
    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 10_000.0)
    monkeypatch.setattr(settings, "EMAIL_REQUESTS_PER_SECOND", 10_000.0)
    monkeypatch.setattr(settings, "CANARY_PERCENT", 0.0)
    built = await delivery.create_world(delivery.postgres(postgres_url))

    yield built

    await built.close()
    await built.database.close()


class TestPurge:
    async def test_the_mark_lives_as_long_as_the_event(
        self,
        content: ContentWorld,
        operator: PostgresDatabase,
        as_role: Connect,
        database: PostgresDatabase,
    ) -> None:
        event_id = await _some_event(content)
        await _unpublish(operator, event_id)
        retention = RetentionRepository(as_role("aid_maintain"))
        later = content.clock.now() + timedelta(days=100)

        async def purge_events() -> list[dict[str, object]]:
            await retention.delete_empty_events(before=later, limit=100)

            return await content.rows("SELECT event_id FROM withdrawn_events")

        shown = await purge_events()
        await database.execute("DELETE FROM editions")
        with_items = await purge_events()
        await database.execute("UPDATE items SET event_id = NULL")
        await database.execute("DELETE FROM event_summaries")
        gone = await purge_events()

        assert shown == with_items == [{"event_id": event_id}]
        assert gone == []


class TestDelivery:
    async def test_no_batch_after_the_command_has_the_event(
        self, world: DeliveryWorld, operator: PostgresDatabase
    ) -> None:
        await world.add_users(60)
        await world.add_edition("old", age=timedelta(hours=2))
        await world.add_edition("new", age=timedelta(minutes=5))
        await world.enqueue()
        ctx = world.rival("worker")
        asked: list[int] = []

        async def withdraw() -> None:
            await _unpublish(operator, "event-3")

            rows = await world.database.fetch_all(
                "SELECT id FROM deliveries WHERE state IN ('queued', 'claimed', "
                "'built') AND placements_json LIKE '%\"event-3\"%'"
            )

            asked.append(len(rows))

        await asyncio.gather(world.deliver(ctx), withdraw())
        await world.advance(minutes=1)
        await world.deliver(ctx)

        assert asked == [0]
        assert len(world.recipients) == len(set(world.recipients)) == 60

    @pytest.mark.parametrize("change", ["take_back_built", "release"])
    async def test_digests_are_locked_in_the_order_of_their_ids(
        self,
        world: DeliveryWorld,
        operator: PostgresDatabase,
        rivals: list[PostgresDatabase],
        change: str,
    ) -> None:
        """So two changes of the same digests cannot end in a deadlock. One digest in
        the middle is locked, and what the change holds while it waits is looked at."""

        await world.add_users(100)
        await world.add_edition()
        await world.enqueue()
        ids = sorted(await world.states())
        shuffled = random.Random(4).sample(ids, len(ids))

        # Rows are found in the order of the table or of `available_at`; both are not
        # that of the ids.
        for number, id in enumerate(shuffled):
            await world.database.execute(
                "UPDATE deliveries SET state = 'built', placements_json = '[]', "
                "edition_id = 'edition', claimed_by = 'w', claim_epoch = 1, "
                "attempts = 1, available_at = app_now_plus(?) WHERE id = ?",
                (-number, id),
            )

        repository = DeliveryRepository(operator)

        async def run() -> None:
            if change == "release":
                claims = [_claimed(id) for id in shuffled]
                await repository.release(claims, delay_seconds=0)
            else:
                await repository.take_back_built(["edition"])

        blocker, observer = rivals[:2]

        async with blocker.atomic():
            await blocker.execute(
                "UPDATE deliveries SET error = NULL WHERE id = ?", (ids[50],)
            )

            changing = asyncio.create_task(run())
            await _until_one_waits(world.database)

            free = await observer.fetch_all(
                "SELECT id FROM deliveries ORDER BY id FOR UPDATE SKIP LOCKED"
            )

        await changing

        assert [row["id"] for row in free] == ids[51:]

        assert set((await world.states()).values()) == (
            {"built"} if change == "release" else {"queued"}
        )


def _claimed(id: str) -> ClaimedDelivery:
    return ClaimedDelivery(
        id=id,
        user_id=id.partition(":")[0],
        local_date="now",
        claimed_by="w",
        epoch=1,
        due_at=MORNING,
        expires_at=MORNING,
        pins=None,
    )


async def _look(database: PostgresDatabase) -> frozenset[str] | None:
    """What a worker asks right before it stores a batch: which events are out of the
    edition, or None when the edition may not be sent."""

    editions = EditionReader(database)

    async with database.atomic():
        if not await editions.lock_published("edition"):
            return None

        return frozenset(await editions.unpublished_events("edition"))


async def _act(operator: PostgresDatabase, action: str) -> object:
    control = EditionControl(operator)

    async with operator.atomic():
        match action:
            case "hold":
                return await control.hold("edition")
            case "revoke":
                return await control.revoke("edition")
            case _:
                return await control.unpublish_event("event-3")


@pytest.fixture
async def edition(postgres_url: str) -> AsyncGenerator[PostgresDatabase]:
    """Is published, and this looks at it with every right."""

    world = await delivery.create_world(delivery.postgres(postgres_url))
    await world.add_edition()
    database = PostgresDatabase(postgres_url)

    yield database

    await database.close()
    await world.close()
    await world.database.close()


@pytest.mark.parametrize("action", ["hold", "revoke", "unpublish_event"])
class TestOrder:
    """The lock of a worker, which has no right on the state of an edition."""

    async def test_an_operator_waits_for_the_batch_that_is_being_stored(
        self,
        action: str,
        edition: PostgresDatabase,
        operator: PostgresDatabase,
        as_role: Connect,
    ) -> None:
        worker = as_role("aid_app")

        async with worker.atomic():
            is_published = await EditionReader(worker).lock_published("edition")
            acting = asyncio.create_task(_act(operator, action))
            await _until_one_waits(edition)
            unpublished = await EditionReader(worker).unpublished_events("edition")
            has_acted = acting.done()

        result = await acting

        assert is_published
        assert unpublished == frozenset()
        assert not has_acted
        assert not is_error(result)

    async def test_a_batch_waits_for_an_operator_and_sees_the_change(
        self,
        action: str,
        edition: PostgresDatabase,
        operator: PostgresDatabase,
        as_role: Connect,
    ) -> None:
        async with operator.atomic():
            await _act(operator, action)
            looking = asyncio.create_task(_look(as_role("aid_app")))
            await _until_one_waits(edition)
            has_looked = looking.done()

        seen = await looking

        assert not has_looked
        assert seen == (frozenset({"event-3"}) if action == "unpublish_event" else None)
