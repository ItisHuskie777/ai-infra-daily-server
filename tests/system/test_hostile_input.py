"""System-level checks of two defects that unit-level properties found: input from a
feed that a parser accepted and a later stage could not handle ended the whole run.
FR1.5 and QA2 are about the run, so each fix is also shown on a whole run. The hostile
entry travels the way a real one does: it is in the body of a feed, the real RSS
adapter parses it, and the run goes on from there."""

from datetime import timedelta

import pytest

from app.models import RunStatus
from app.pipeline import run
from app.pipeline.run import RunOutcome
from app.sources.rss import RssAdapter
from tests.fakes.world import World

pytestmark = [pytest.mark.requirement("FR1.5"), pytest.mark.requirement("QA2")]

_FEED_URL = "https://alpha.example.org/feed"


def _feed(*entries: tuple[str, str, str]) -> str:
    """An RSS body with one item per (title, link, date)."""

    items = "".join(
        f"<item><title>{title}</title><link>{link}</link>"
        f"<description>Body of {title}.</description><pubDate>{date}</pubDate></item>"
        for title, link, date in entries
    )

    return (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>Alpha</title>'
        f"{items}</channel></rss>"
    )


async def _run_with_the_real_adapter(world: World) -> RunOutcome:
    return await run.run_pipeline(
        world.ctx, adapters={"rss": RssAdapter()}, force=False, dry_run=False
    )


async def _stored(world: World) -> dict[str, str]:
    rows = await world.database.fetch_all("SELECT title, published_at FROM items")

    return {str(row["title"]): str(row["published_at"]) for row in rows}


async def test_an_entry_dated_with_the_zero_time_does_not_end_the_run(
    world: World,
) -> None:
    """Before the fix the item reached the database with a date that has no UTC form
    and the run ended as crashed at stage fetch."""

    healthy = (world.clock.now() - timedelta(hours=1)).isoformat()

    world.http.serve(
        _FEED_URL,
        _feed(
            (
                "Zero time",
                "https://alpha.example.org/zero",
                "0001-01-01T00:00:00+08:00",
            ),
            ("Healthy one", "https://alpha.example.org/one", healthy),
        ),
    )

    outcome = await _run_with_the_real_adapter(world)

    assert outcome.status is RunStatus.SENT
    stored = await _stored(world)
    assert set(stored) == {"Zero time", "Healthy one"}
    assert stored["Zero time"].startswith(world.clock.now().date().isoformat())


async def test_an_entry_with_a_malformed_link_is_left_out_and_the_run_goes_on(
    world: World,
) -> None:
    """Before the fix the malformed link raised inside the adapter and the source lost
    every entry of that fetch, the healthy ones included."""

    healthy = (world.clock.now() - timedelta(hours=1)).isoformat()

    world.http.serve(
        _FEED_URL,
        _feed(
            ("Broken link", "https://[broken/x", healthy),
            ("Healthy one", "https://alpha.example.org/one", healthy),
            ("Healthy two", "https://alpha.example.org/two", healthy),
        ),
    )

    outcome = await _run_with_the_real_adapter(world)

    assert outcome.status is RunStatus.SENT
    assert set(await _stored(world)) == {"Healthy one", "Healthy two"}
