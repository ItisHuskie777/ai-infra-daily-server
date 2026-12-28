import asyncio
from datetime import timedelta

from app.delivery.figures import FiguresLoop
from app.repositories import delivery_figures
from app.sources import fetch_all
from app.sources._common import FetchError
from tests.fakes.adapters import make_item
from tests.fakes.delivery import MORNING
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted


async def _add_source(
    world: DeliveryWorld, source_id: str, *runs: tuple[str | None, str | None]
) -> None:
    """The runs are an error and a detail each, the oldest first."""

    await world.database.execute(
        "INSERT INTO sources (id, name, kind, category, language, enabled, "
        "config_json, created_at, updated_at) "
        "VALUES (?, ?, 'rss', 'media', 'en', 1, '{}', app_now(), app_now())",
        (source_id, source_id),
    )

    await world.database.execute_many(
        "INSERT INTO source_runs (source_id, started_at, finished_at, ok, error, "
        "detail) VALUES (?, ?, '', ?, ?, ?)",
        [
            (source_id, f"2026-12-24T0{hour}", int(error is None), error, detail)
            for hour, (error, detail) in enumerate(runs)
        ],
    )


async def test_the_newest_run_says_whether_a_source_is_odd(
    world: DeliveryWorld,
) -> None:
    rests, silent = ("quarantined", "since then"), (None, "newest item of 2026-01-02")
    await _add_source(world, "rests", (None, None), rests)
    await _add_source(world, "silent", (None, None), silent)
    await _add_source(world, "well-again", rests, silent, (None, None))
    await _add_source(world, "fails", ("fetch_failed", "deadline"))
    await _add_source(world, "never-read")
    await _add_source(world, "off", rests)
    await world.database.execute("UPDATE sources SET enabled = 0 WHERE id = 'off'")

    await FiguresLoop(world.context(), asyncio.Event()).refresh()

    assert counted("aid_odd_sources", state="quarantined") == 1
    assert counted("aid_odd_sources", state="silent") == 1


def test_the_words_are_those_the_content_run_writes() -> None:
    old = make_item("alpha", "old", published_at=MORNING - timedelta(days=90))
    note = fetch_all._age_note([old], now=MORNING)

    assert note is not None
    assert note.startswith(delivery_figures.SILENT_NOTE)
    assert delivery_figures.QUARANTINED == FetchError.QUARANTINED
