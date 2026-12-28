"""The records that say why a source was unhealthy in a run.

The digest footer and the `source_runs` table name the error of a failed source. The
log is where the operator reads the rest: which adapter raised, with its traceback,
and which source ran into the deadline. These tests fetch a set of sources that fail
in every way `fetch_all` knows and compare each record with the contract in
`tests/contracts/log_records.py`."""

import asyncio
from typing import override

import pytest

from app import logging as service_logging
from app import settings
from app.context import ImplementsSourceAdapter
from app.context import StageContext
from app.models import HackerNewsConfig
from app.models import Language
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.sources import fetch_all
from app.sources._common import FetchError
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.instrumentation import logs

pytestmark = pytest.mark.requirement("FR1.5")

_DEADLINE = 0.05


async def _add_unsupported(world: World, source_id: str) -> None:
    """A source of a kind no adapter in the test is registered for."""

    await world.ctx.sources.seed(
        [
            Source(
                id=source_id,
                name=f"Source {source_id}",
                category=SourceCategory.COMMUNITY,
                language=Language.EN,
                enabled=True,
                weight=1.0,
                config=HackerNewsConfig(mode="front", min_points=0, comment_limit=0),
            )
        ],
        now=world.clock.now(),
    )


async def _fetch_failing_sources(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> fetch_all.FetchOutcome:
    """alpha hangs past the deadline, beta raises, gamma returns an error value,
    delta has no adapter and epsilon is healthy."""

    monkeypatch.setattr(settings, "SOURCE_DEADLINE_SECONDS", _DEADLINE)
    await _add_unsupported(world, "delta")
    await world.add_source("epsilon")
    world.adapter.hang("alpha", _DEADLINE * 40)
    world.adapter.explode("beta", RuntimeError("feed server on fire"))
    world.adapter.fail("gamma", FetchError.RATE_LIMITED)

    world.adapter.give(
        "epsilon", [make_item("epsilon", "p1", published_at=world.clock.now())]
    )

    return await fetch_all.fetch_all(
        world.ctx,
        await world.ctx.sources.list_enabled(),
        adapters={world.adapter.kind: world.adapter},
    )


async def test_a_source_past_its_deadline_is_named(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _fetch_failing_sources(world, monkeypatch)

    assert logs.interface_record(caplog, "Source fetch hit its deadline.") == {
        "source": "alpha"
    }


async def test_an_adapter_that_raised_is_named_with_its_traceback(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _fetch_failing_sources(world, monkeypatch)

    assert logs.interface_record(caplog, "Source adapter raised.") == {"source": "beta"}
    (record,) = logs.records(caplog, "Source adapter raised.")
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "feed server on fire"


async def test_every_unhealthy_source_gets_one_record_with_its_error_and_detail(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The four kinds of detail: `deadline`, the text of the exception, nothing for
    an error value the adapter returned, and the kind of a source without an
    adapter. The healthy source gets no record."""

    outcome = await _fetch_failing_sources(world, monkeypatch)

    failed = logs.interface_records(caplog, "Source fetch failed.")

    assert sorted(failed, key=lambda fields: str(fields["source"])) == [
        {"source": "alpha", "error": "fetch_failed", "detail": "deadline"},
        {"source": "beta", "error": "fetch_failed", "detail": "feed server on fire"},
        {"source": "delta", "error": "unsupported", "detail": "hn"},
        {"source": "gamma", "error": "rate_limited", "detail": None},
    ]

    # The records come as the sources end, the outcome in the order of the sources.
    assert [health.source_id for health in outcome.health if not health.ok] == [
        "alpha",
        "beta",
        "delta",
        "gamma",
    ]

    assert [health.source_id for health in outcome.health if health.ok] == ["epsilon"]


async def test_a_run_of_healthy_sources_logs_no_failure(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    await fetch_all.fetch_all(
        world.ctx,
        await world.ctx.sources.list_enabled(),
        adapters={world.adapter.kind: world.adapter},
    )

    assert logs.interface_records(caplog, "Source fetch failed.") == []
    assert logs.interface_records(caplog, "Source fetch hit its deadline.") == []
    assert logs.interface_records(caplog, "Source adapter raised.") == []


class _AdapterThatLogs(ImplementsSourceAdapter):
    """Writes two lines from inside its fetch, with a pause between them so that the
    fetches of several sources interleave. The lines stand for what the HTTP adapter
    writes when a request of a source fails: they name a URL and no source."""

    @property
    @override
    def kind(self) -> SourceKind:
        return "rss"

    @override
    async def fetch(
        self, ctx: StageContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        logger = service_logging.get_logger("app.adapters.http")
        logger.warning("First attempt.", extra={"asked_for": source.id})
        await asyncio.sleep(0)
        logger.warning("Second attempt.", extra={"asked_for": source.id})

        return FetchError.FETCH_FAILED


async def test_a_line_written_while_a_source_is_fetched_carries_its_source_id(
    world: World,
) -> None:
    """`README.md` describes the logging as scoped by `run_id` and
    `source_id`."""

    with logs.json_lines() as lines:
        await fetch_all.fetch_all(
            world.ctx,
            await world.ctx.sources.list_enabled(),
            adapters={"rss": _AdapterThatLogs()},
        )

    inside = [line for line in lines if "asked_for" in line]
    after = [line for line in lines if "asked_for" not in line]
    assert len(inside) == 6
    assert all(line.get("source_id") == line["asked_for"] for line in inside)
    assert [line["message"] for line in after] == ["Source fetch failed."] * 3
    assert all("source_id" not in line for line in after)
