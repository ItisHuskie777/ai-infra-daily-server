"""A source is read by a process of its own. These tests start real processes: the
worker of the service, with an adapter in it that a hostile feed has taken over
(`tests/fakes/source_worker.py`), or a server on this machine that sends what the
probes of a review sent."""

import asyncio
import contextlib
import gzip
import os
import re
import signal
import subprocess
import sys
import time
import tracemalloc
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import override
from xml.sax.saxutils import escape

import pytest

from app import settings
from app.content import source_policy
from app.context import StageContext
from app.models import ItemKind
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.models import SourceKind
from app.models import XConfig
from app.result import OnSuccess
from app.sources import fetch_all
from app.sources import normalise
from app.sources._common import FetchError
from app.sources.isolated import IsolatedAdapter
from tests.fakes import source_worker
from tests.fakes.adapters import ScriptedAdapter
from tests.fakes.adapters import make_item
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.unit.sources.conftest import make_source

pytestmark = [pytest.mark.requirement("FR1.5"), pytest.mark.requirement("QA2")]

# The worker of the tests is found through the working directory.
_ENVIRONMENT = {**settings.SOURCE_PROCESS_ENVIRONMENT, "PYTHONPATH": str(Path.cwd())}


def _isolated() -> IsolatedAdapter:
    return IsolatedAdapter("rss", credentials={}, command=source_worker.COMMAND)


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SOURCE_PROCESS_ENVIRONMENT", _ENVIRONMENT)


async def _fetch(world: World, *source_ids: str) -> fetch_all.FetchOutcome:
    sources = [await world.add_source(source_id) for source_id in source_ids]

    return await fetch_all.fetch_all(world.ctx, sources, adapters={"rss": _isolated()})


async def _runs(world: World) -> dict[str, tuple[object, object]]:
    rows = await world.database.fetch_all(
        "SELECT source_id, ok, error FROM source_runs"
    )

    return {str(row["source_id"]): (row["ok"], row["error"]) for row in rows}


def _processes() -> list[tuple[int, int, int]]:
    """The id, the parent and the group of each process that has not ended."""

    found: list[tuple[int, int, int]] = []

    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            state, parent, group = stat.read_text().rpartition(")")[2].split()[:3]
        except OSError:
            continue

        if state != "Z":
            found.append((int(stat.parent.name), int(parent), int(group)))

    return found


def _is_alive(group: int) -> bool:
    return any(of == group for _, _, of in _processes())


def _descendants_of(root: int) -> set[int]:
    parents = {pid: parent for pid, parent, _ in _processes()}
    found = {root}

    while more := {pid for pid, parent in parents.items() if parent in found} - found:
        found |= more

    return found - {root}


class TestLimits:
    @pytest.mark.parametrize(
        ("source_id", "error"),
        [
            ("takes-memory", "out_of_memory"),
            ("floods", "too_much_output"),
            ("crashes", "crashed"),
        ],
    )
    async def test_a_source_that_breaks_a_limit_is_named_and_the_others_go_on(
        self, world: World, source_id: str, error: str
    ) -> None:
        async with _server(lambda: _feed("Kept", "Text.")) as port:
            healthy = await _served_source(world, "healthy", port)
            hostile = await world.add_source(source_id)

            outcome = await fetch_all.fetch_all(
                world.ctx, [hostile, healthy], adapters={"rss": _isolated()}
            )

        assert [item.title for item in outcome.items] == ["Kept"]
        assert await _runs(world) == {source_id: (0, error), "healthy": (1, None)}

    async def test_the_processor_time_of_a_blocked_loop_is_limited(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings,
            "SOURCE_PROCESS_ENVIRONMENT",
            {**_ENVIRONMENT, "TEST_CPU_SECONDS": "3"},
        )

        monkeypatch.setattr(settings, "SOURCE_DEADLINE_SECONDS", 30.0)

        await _fetch(world, "blocks-the-loop")

        assert await _runs(world) == {"blocks-the-loop": (0, "out_of_processor_time")}

    async def test_the_deadline_holds_when_the_loop_of_the_process_stands_still(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SOURCE_DEADLINE_SECONDS", 4.0)
        started = time.monotonic()

        await _fetch(world, "blocks-without-work", "leaves-a-child-behind")

        assert time.monotonic() - started < 15
        assert set((await _runs(world)).values()) == {(0, "fetch_failed")}
        assert _descendants_of(os.getpid()) == set()

    async def test_a_run_that_is_stopped_leaves_no_process(self, world: World) -> None:
        run = asyncio.create_task(_fetch(world, "leaves-a-child-behind"))
        deadline = time.monotonic() + 20

        # Real processes give no signal to wait for.
        while (  # noqa: ASYNC110
            len(_descendants_of(os.getpid())) < 2 and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.05)  # smell: waits for two real processes

        # An orphan gets another parent and stays in its group.
        (group,) = {os.getpgid(pid) for pid in _descendants_of(os.getpid())}
        run.cancel()

        with pytest.raises(asyncio.CancelledError):
            await run

        async with asyncio.timeout(10):
            while _is_alive(group):  # noqa: ASYNC110  # As above.
                await asyncio.sleep(0.01)  # smell: the system ends a killed process


class _CountingAdapter(ScriptedAdapter):
    """Holds every fetch until no other can start, and notes how many ran at once."""

    def __init__(self, kind: SourceKind) -> None:
        super().__init__(kind)
        self._running = 0
        self.most = 0

    @override
    async def fetch(
        self, ctx: StageContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        self._running += 1
        self.most = max(self.most, self._running)

        for _ in range(100):
            await asyncio.sleep(0)

        self._running -= 1

        return []


class TestPlaces:
    async def test_few_browsers_run_at_once_and_do_not_hold_up_the_rest(
        self, world: World
    ) -> None:
        """Two of them at their limits take more memory than all other sources."""

        browsers, others = _CountingAdapter("x"), _CountingAdapter("rss")

        with_browser = [
            make_source(XConfig(mode="user", handle="a")).model_copy(
                update={"id": f"x{number}"}
            )
            for number in range(10)
        ]

        await world.ctx.sources.seed(with_browser, now=world.clock.now())
        without = [await world.add_source(f"rss{number}") for number in range(10)]

        await fetch_all.fetch_all(
            world.ctx,
            [*with_browser, *without],
            adapters={"x": browsers, "rss": others},
        )

        assert browsers.most == settings.BROWSER_CONCURRENCY == 2

        assert (
            others.most
            == settings.SOURCE_FETCH_CONCURRENCY - settings.BROWSER_CONCURRENCY
        )


async def _hourly_runs(
    world: World, names: Sequence[str]
) -> Callable[[Sequence[str]], Awaitable[list[str | None]]]:
    """Each call is the run of the next hour, in which those named break a limit."""

    sources = [await world.add_source(name) for name in names]

    async def run(broken: Sequence[str]) -> list[str | None]:
        for name in names:
            world.adapter.clear(name)

        for name in broken:
            world.adapter.fail(name, FetchError.CRASHED)

        world.clock.advance(timedelta(hours=1))
        outcome = await fetch_all.fetch_all(world.ctx, sources, adapters=world.adapters)

        return [health.error for health in outcome.health]

    return run


class TestQuarantine:
    async def test_a_source_that_broke_a_limit_rests_and_is_then_tried_again(
        self, world: World
    ) -> None:
        source = await world.add_source("crashes")
        adapters = {"rss": _isolated()}
        errors: list[str | None] = []

        for hours in (0, 1, 1, settings.SOURCE_QUARANTINE_HOURS, 1):
            world.clock.advance(timedelta(hours=hours))
            outcome = await fetch_all.fetch_all(world.ctx, [source], adapters=adapters)
            errors.append(outcome.health[0].error)
            # The gate of an edition counts the sources that are not well.
            assert not outcome.health[0].ok

        assert errors == ["crashed", "crashed", "quarantined", "crashed", "quarantined"]

    async def test_nobody_rests_when_most_sources_broke_in_one_run(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A minute without memory on the machine once cost seven hours of news."""

        names = [f"s{number}" for number in range(5)]
        run = await _hourly_runs(world, names)

        # One of them is broken by itself as well, before and after.
        await run(names[:1])
        await run(names)

        assert logs.interface_record(
            caplog,
            "Most sources broke their limits in one run; none of them rests for it.",
        ) == {"read": 5}

        assert await run(names[:1]) == ["crashed", None, None, None, None]
        assert await run(names[:1]) == ["crashed", None, None, None, None]
        assert await run(()) == ["quarantined", None, None, None, None]

    async def test_sources_that_rest_do_not_count_as_read(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        names = [f"s{number}" for number in range(6)]
        run = await _hourly_runs(world, names)
        await run(names[:3])
        await run(names[:3])

        # Half of all, and every one that is asked.
        await run(names[3:])

        assert logs.interface_record(
            caplog,
            "Most sources broke their limits in one run; none of them rests for it.",
        ) == {"read": 3}

        # What was not read is not forgiven either.
        assert await run(()) == ["quarantined"] * 3 + [None] * 3

    async def test_a_source_that_only_failed_is_read_in_the_next_run(
        self, world: World
    ) -> None:
        source = await world.add_source("plain")
        world.adapter.explode("plain")
        await fetch_all.fetch_all(world.ctx, [source], adapters=world.adapters)
        world.adapter.clear("plain")

        outcome = await fetch_all.fetch_all(
            world.ctx, [source], adapters=world.adapters
        )

        assert outcome.health[0].ok


class TestClaims:
    @pytest.mark.parametrize("source_id", ["time-without-zone", "time-before-utc"])
    async def test_a_time_that_nothing_can_compare_is_a_process_taken_over(
        self, world: World, source_id: str
    ) -> None:
        """It ended the whole run, and the edition with it."""

        await _fetch(world, source_id)

        assert await _runs(world) == {source_id: (0, "crashed")}

    async def test_what_an_adapter_returns_is_checked_inside_its_boundary(
        self, world: World
    ) -> None:
        item = make_item("alpha", "p1", published_at=world.clock.now())
        naive = item.published_at.replace(tzinfo=None)
        odd = item.model_copy(update={"published_at": naive})
        world.adapter.give("alpha", [odd, item])

        await fetch_all.fetch_all(
            world.ctx,
            await world.ctx.sources.list_enabled(),
            adapters=world.adapters,
        )

        assert (await _runs(world))["alpha"] == (0, "fetch_failed")
        assert (await _runs(world))["beta"] == (1, None)

    async def test_an_answer_of_countless_small_things_takes_little_memory(
        self, world: World
    ) -> None:
        tracemalloc.start()

        try:
            await _fetch(world, "many-comments")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert await _runs(world) == {"many-comments": (0, "crashed")}
        # All of them as objects are some 170 MB.
        assert peak < 80_000_000


class TestOrphans:
    async def test_a_child_ends_with_a_parent_that_was_killed(self) -> None:
        """Nothing in the parent runs any more when the system takes it for memory."""

        parent = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.fakes.doomed_parent",
            env=_ENVIRONMENT,
            stderr=asyncio.subprocess.PIPE,
        )

        assert parent.stderr is not None

        try:
            async with asyncio.timeout(30):
                said = await parent.stderr.readuntil(b"reading in ")
                group = int(await parent.stderr.readline())
        finally:
            parent.kill()

        assert said.endswith(b"reading in ")
        await parent.wait()

        try:
            async with asyncio.timeout(10):
                while _is_alive(group):  # noqa: ASYNC110  # As above.
                    await asyncio.sleep(0.01)  # smell: the system ends the child
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)

    def test_a_process_that_left_its_group_ends_with_the_fetch(self) -> None:
        """In a process of its own, since the command makes it the parent of all
        orphans."""

        ran = subprocess.run(
            [sys.executable, "-m", "tests.fakes.orphan_keeper"],
            # The command wants the settings of the service, here those of the tests.
            env={**os.environ, **_ENVIRONMENT},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        assert ran.returncode == 0, ran.stderr
        said = re.match(r"left:(\d+)\n", ran.stdout)
        assert said is not None, ran.stdout
        left = int(said[1])
        survived = left in {pid for pid, _, _ in _processes()}

        if survived:
            os.kill(left, signal.SIGKILL)

        assert not survived
        assert ran.stdout.endswith("\nown:alive\n")


class TestWhatTheProcessCanReach:
    async def test_no_credential_is_in_its_environment_or_in_reach(
        self, world: World
    ) -> None:
        outcome = await _fetch(
            world, "reads-own-environment", "reads-environment-of-parent"
        )

        own, of_parent = (item.text for item in outcome.items)
        assert "PATH=" in own
        assert "canary" not in own
        assert of_parent == "refused"

    async def test_it_cannot_speak_for_another_source(self, world: World) -> None:
        outcome = await _fetch(world, "reads-environment-of-parent")

        (item,) = outcome.items
        assert item.source_id == "reads-environment-of-parent"
        assert item.kind is ItemKind.MEDIA

        assert item.id == normalise.item_id_for(
            "https://vendor.example.org/a", origin="reads-environment-of-parent"
        )

    async def test_the_command_of_the_service_starts_and_keeps_the_address_rule(
        self, world: World
    ) -> None:
        """The other tests start a worker of their own."""

        source = (await world.add_source("inside")).model_copy(
            update={"config": RssConfig(url="http://127.0.0.1/feed")}
        )

        adapter = IsolatedAdapter("rss", credentials={})

        assert await adapter.fetch(world.ctx, source) is FetchError.FETCH_FAILED

    def test_only_the_process_of_a_site_gets_the_credentials_for_it(self) -> None:
        given = {
            kind: set(source_policy._credentials_for(kind))
            for kind in source_policy.create_adapters()
        }

        assert {kind: names for kind, names in given.items() if names} == {
            "reddit": {"REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET"},
            "x": {"X_COOKIE"},
            "xiaohongshu": {"XIAOHONGSHU_COOKIE"},
        }

        assert "canary" not in str(settings.SOURCE_PROCESS_ENVIRONMENT)


def _feed(title: str, text: str) -> bytes:
    return (
        '<rss version="2.0"><channel><title>t</title><item>'
        f"<title>{escape(title)}</title><link>https://feed.example.org/a</link>"
        f"<description>{escape(text)}</description></item></channel></rss>"
    ).encode()


@asynccontextmanager
async def _server(
    body: Callable[[], bytes], *, coding: str = "identity"
) -> AsyncGenerator[int]:
    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        content = body()

        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: application/rss+xml\r\n"
            b"content-encoding: %s\r\ncontent-length: %d\r\nconnection: close\r\n\r\n"
            % (coding.encode(), len(content))
            + content
        )

        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)

    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


async def _served_source(world: World, source_id: str, port: int) -> Source:
    source = (await world.add_source(source_id)).model_copy(
        update={"config": RssConfig(url=f"http://{source_id}.example.org:{port}/")}
    )

    await world.ctx.sources.seed([source], now=world.clock.now())

    return source


class TestHostileFeeds:
    @pytest.mark.parametrize("opener", ["<!--", "<script>", "<", "<br ", "&lt;"])
    async def test_markup_that_is_never_closed_takes_no_time(
        self, world: World, opener: str
    ) -> None:
        markup = opener * (700_000 // len(opener))

        async with _server(lambda: _feed("Kept", markup)) as port:
            source = await _served_source(world, "hostile", port)

            outcome = await fetch_all.fetch_all(
                world.ctx, [source], adapters={"rss": _isolated()}
            )

        assert [item.title for item in outcome.items] == ["Kept"]

    async def test_a_stacked_archive_is_a_failed_source(self, world: World) -> None:
        body = gzip.compress(gzip.compress(bytes(50_000_000)))

        async with _server(lambda: body, coding="gzip, gzip") as port:
            source = await _served_source(world, "bomb", port)

            await fetch_all.fetch_all(
                world.ctx, [source], adapters={"rss": _isolated()}
            )

        assert await _runs(world) == {"bomb": (0, "fetch_failed")}


class TestPublicationTimes:
    async def test_an_article_from_the_future_is_from_now(self, world: World) -> None:
        now = world.clock.now()
        early = make_item("alpha", "p1", published_at=now + timedelta(hours=8))
        world.adapter.give("alpha", [early])

        await fetch_all.fetch_all(
            world.ctx,
            await world.ctx.sources.list_enabled(),
            adapters=world.adapters,
        )

        (item,) = await world.ctx.items.find_by_ids([early.id])
        assert item.published_at == now

    async def test_a_source_that_published_nothing_for_long_is_named(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        now = world.clock.now()

        for source_id, days in (("alpha", 59), ("beta", 61)):
            world.adapter.give(
                source_id,
                [make_item(source_id, "p", published_at=now - timedelta(days=days))],
            )

        outcome = await fetch_all.fetch_all(
            world.ctx,
            await world.ctx.sources.list_enabled(),
            adapters=world.adapters,
        )

        assert all(health.ok for health in outcome.health)

        assert logs.interface_record(
            caplog, "A source has published nothing for long."
        ) == {
            "source": "beta",
            "detail": f"newest item of {(now - timedelta(days=61)).date()}",
        }


class TestResultsAreStoredAsTheyCome:
    async def test_a_run_that_is_stopped_keeps_the_sources_that_were_done(
        self, world: World
    ) -> None:
        item = make_item("alpha", "p1", published_at=world.clock.now())
        world.adapter.give("alpha", [item])
        world.adapter.hang("beta", 600.0)
        sources = await world.ctx.sources.list_enabled()

        run = asyncio.create_task(
            fetch_all.fetch_all(world.ctx, sources, adapters=world.adapters)
        )

        async with asyncio.timeout(20):
            while len(await _runs(world)) < 2:  # noqa: ASYNC110  # As above.
                await asyncio.sleep(0.01)  # smell: the hanging source has no signal

        run.cancel()

        with pytest.raises(asyncio.CancelledError):
            await run

        assert await _runs(world) == {"alpha": (1, None), "gamma": (1, None)}
        stored = await world.ctx.items.find_by_ids([item.id])
        assert [kept.title for kept in stored] == [item.title]


async def test_a_vendor_and_a_discussion_that_named_its_page_first_are_both_kept(
    world: World,
) -> None:
    """Whoever names the address of an announcement first, the announcement is stored
    in the vendor's words, and the discussion beside it at the same address."""

    vendor = (await world.add_source("vendor")).model_copy(
        update={
            "category": SourceCategory.VENDOR,
            "config": RssConfig(url="https://vendor.example.org/feed"),
        }
    )

    address = "https://vendor.example.org/model"
    now = world.clock.now()

    def said_by(origin: str, source_id: str, kind: ItemKind, title: str) -> None:
        item = normalise.build_item(
            source_id=source_id,
            origin=origin,
            kind=kind,
            url=address,
            title=title,
            text="",
            published_at=now,
        )

        assert not isinstance(item, normalise.NormaliseError)
        world.adapter.give(source_id, [item])

    said_by("hn", "alpha", ItemKind.DISCUSSION, "Is this real?")
    said_by("beta", "beta", ItemKind.MEDIA, "A stranger's words")
    first = await world.ctx.sources.list_enabled()

    await fetch_all.fetch_all(
        world.ctx, [s for s in first if s.id != "vendor"], adapters=world.adapters
    )

    said_by("vendor", "vendor", ItemKind.PRIMARY, "The announcement")
    await fetch_all.fetch_all(world.ctx, [vendor], adapters=world.adapters)

    stored = await world.ctx.items.list_by_addresses([address])

    assert {(item.source_id, item.kind.value, item.title) for item in stored} == {
        ("alpha", "discussion", "Is this real?"),
        ("beta", "media", "A stranger's words"),
        ("vendor", "primary", "The announcement"),
    }
