import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from datetime import date

import pytest

from app.adapters.postgres import PostgresDatabase
from app.content_figures import ContentFigures
from app.content_figures import ContentOutcome
from app.repositories.llm_usage import LlmUsageRepository
from tests.fakes import stores
from tests.fakes.content_world import FULL_EDITION
from tests.fakes.content_world import ContentWorld

pytestmark = pytest.mark.postgres


type Prepare = Callable[[str, str], Awaitable[ContentWorld]]


@pytest.fixture
async def prepare() -> AsyncGenerator[Prepare]:
    """Makes a content process on the database at an address, under a name."""

    opened: list[ContentWorld] = []

    async def prepared(address: str, name: str) -> ContentWorld:
        world = ContentWorld(lambda: PostgresDatabase(address), name=name)
        opened.append(world)
        await world.prepare()
        world.publish_items(FULL_EDITION)

        return world

    yield prepared

    for world in opened:
        await world.close()


async def test_a_paused_holder_cannot_publish_over_its_successor(
    postgres_url: str, prepare: Prepare
) -> None:
    """The first process stops in the middle of its summaries for longer than its lease
    lasts. Another takes over and publishes; then the first one goes on."""

    paused = await prepare(postgres_url, "paused")
    successor = await prepare(postgres_url, "successor")
    paused.llm.is_pausing = True
    running = asyncio.create_task(paused.run())
    await paused.llm.reached.wait()

    await successor.database.execute(
        "UPDATE leases SET expires_at = app_now_plus(-1) WHERE name = 'content'"
    )

    published = await successor.run()
    paused.llm.resume.set()
    late = await running

    assert published.figures.outcome is ContentOutcome.PUBLISHED
    assert late.figures.outcome is ContentOutcome.LEASE_LOST
    assert await successor.editions() == [(published.edition_id, "published")]
    rows = await successor.rows("SELECT id, outcome, detail FROM runs ORDER BY id")

    # The successor recorded the first run as abandoned; the run itself knows better.
    assert [
        (
            row["id"],
            row["outcome"],
            ContentFigures.model_validate_json(str(row["detail"])).outcome,
        )
        for row in rows
    ] == [
        (late.run_id, "failed", ContentOutcome.LEASE_LOST),
        (published.run_id, "published", ContentOutcome.PUBLISHED),
    ]


async def test_of_eight_runs_at_once_one_publishes(
    postgres_url: str, prepare: Prepare
) -> None:
    worlds = [await prepare(postgres_url, f"run{number}") for number in range(8)]

    results = await asyncio.gather(*(world.run() for world in worlds))

    outcomes = [result.figures.outcome for result in results]
    assert outcomes.count(ContentOutcome.PUBLISHED) == 1
    assert outcomes.count(ContentOutcome.LEASE_HELD) == 7
    assert len(await worlds[0].editions()) == 1


async def test_no_token_is_lost_when_processes_add_at_once(
    rivals: list[PostgresDatabase],
) -> None:
    day = date(2026, 11, 2)

    totals = await asyncio.gather(
        *(LlmUsageRepository(rival).add(day, 10) for rival in rivals)
    )

    assert sorted(totals) == [10 * count for count in range(1, len(rivals) + 1)]
    assert await LlmUsageRepository(rivals[0]).spent(day) == 10 * len(rivals)


async def test_a_run_needs_no_more_than_the_rights_of_its_role(
    postgres_url: str, prepare: Prepare
) -> None:
    """That role cannot read `users`, so nothing of a reader can reach a prompt."""

    name = postgres_url.rpartition("/")[2]

    world = await prepare(
        stores.address_of(postgres_url, name, role="aid_content"), "limited"
    )

    result = await world.run()

    assert result.figures.outcome is ContentOutcome.PUBLISHED
