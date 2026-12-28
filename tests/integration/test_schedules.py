"""Every order in which the concurrent work of a stage can finish (S4).

The service awaits groups of tasks in six places: the source fetches, the comment
requests of the Hacker News adapter, the ranking batches, the summaries, the lookups
of originals and, inside one lookup, the reads of the linked pages. The fakes answer
at once, so every other test runs these in one order, the order of creation. Here
each fake waits at a gate (`tests/fakes/gate.py`) and `explore` runs the stage once
for every order in which the waiting calls can answer.

The oracle is metamorphic: the schedule is an input that must not change the output.
A scenario returns what the stage returned and every table of the database, and the
test compares these across all schedules. Nothing is normalised. The fake clock
stands still and no id is drawn inside concurrent work, so two schedules that differ
in any stored value differ because of the service. Tables are compared as sets of
rows; `TestOriginalsShared` also compares the order in which rows were stored.

Each test states the number of schedules it expects. The number follows from the
limit on concurrency of the place, so a change of the limit, or a gate that released
too early, fails the test even when the outputs still agree."""

import json
import re
from collections.abc import Callable
from collections.abc import Sequence
from datetime import timedelta

import pytest

from app import settings
from app.adapters.http import HttpError
from app.adapters.llm import LlmError
from app.adapters.llm import TokenCounter
from app.content import editorial
from app.content import summaries
from app.content.context import ContentContext
from app.models import DigestEventPlacement
from app.models import Event
from app.models import HackerNewsConfig
from app.models import ItemKind
from app.models import Language
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.pipeline import originals
from app.result import is_error
from app.sources import fetch_all
from app.sources import normalise
from app.sources._common import FetchError
from app.sources.hn import HackerNewsAdapter
from tests.fakes.adapters import make_item
from tests.fakes.gate import Explicit
from tests.fakes.gate import Gate
from tests.fakes.gate import Scenario
from tests.fakes.gate import explore
from tests.fakes.gate import run_schedule
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import VERDICT
from tests.fakes.llm import Reply
from tests.fakes.llm import always
from tests.fakes.pages import DirectPageReader
from tests.fakes.world import START
from tests.fakes.world import World
from tests.instrumentation import schedules
from tests.instrumentation.schedules import Observation
from tests.integration.conftest import make_event
from tests.integration.conftest import placement_for
from tests.unit.pipeline import builders

pytestmark = pytest.mark.requirement("S4")

_BODY = "Body text long enough to count as a real report. " * 6
_LONG = [pytest.mark.slow, schedules.long_exploration]


async def _world(gate: Gate, sources: Sequence[str] = ("alpha", "beta")) -> World:
    """A migrated world with the named sources only. `build_world` also stores the
    default sources of the service and switches them off, which no stage here reads
    and which would be paid for once per schedule."""

    world = World(start=START, database_path=":memory:", gate=gate)

    migrated = await world.ctx.database.migrate(
        settings.MIGRATIONS_DIRECTORY / "sqlite"
    )

    assert not is_error(migrated)

    for source in sources:
        await world.add_source(source)

    return world


async def _observed(world: World, returned: object) -> Observation:
    observation = {"returned": returned, **await schedules.stored(world.ctx.database)}
    await world.close()

    return observation


def _explored(scenario: Scenario[Observation], *, expected: int) -> None:
    runs = list(explore(scenario))

    assert schedules.differences(runs) == []
    assert len(runs) == expected


# Source fetches ---------------------------------------------------------------------

_SOURCES = ("s0", "s1", "s2", "s3", "s4")
_WIRE_STORY = "https://wire.example.org/the-story"


def _items_of(source: str, position: int) -> list[SourceItem]:
    """Two items of the source's own and its copy of a story that every source
    carries under one address. The copies differ in title, so the result shows which
    source's copy was kept."""

    copy = normalise.build_item(
        source_id=source,
        kind=ItemKind.MEDIA,
        url=_WIRE_STORY,
        title=f"The story as {source} tells it",
        text=_BODY,
        published_at=START - timedelta(minutes=position),
    )

    assert not is_error(copy)

    return [
        *(
            make_item(
                source,
                f"p{number}",
                published_at=START - timedelta(minutes=10 * position + number),
            )
            for number in range(2)
        ),
        copy,
    ]


def _fetching(fault: Callable[[World], None] | None = None) -> Scenario[Observation]:
    async def scenario(gate: Gate) -> Observation:
        world = await _world(gate, _SOURCES)

        for position, source in enumerate(_SOURCES):
            world.adapter.give(source, _items_of(source, position))

        if fault is not None:
            fault(world)

        enabled = await world.ctx.sources.list_enabled()

        with gate.holding():
            outcome = await fetch_all.fetch_all(
                world.ctx, enabled, adapters={world.adapter.kind: world.adapter}
            )

        observation = await _observed(world, outcome.model_dump(mode="json"))

        # Each source is stored as it ends. The number of a run and which copy of the
        # shared story came first are therefore the order itself, not a result of it.
        for run in observation["source_runs"]:
            del run["id"]

        for item in observation["items"]:
            if item["canonical_url"] == _WIRE_STORY:
                for told_by_the_source in ("source_id", "title", "published_at"):
                    del item[told_by_the_source]

        observation["source_runs"].sort(key=lambda run: str(run["source_id"]))
        observation["items"].sort(key=lambda item: str(item["id"]))

        return observation

    return scenario


class TestSourceFetches:
    """Five sources under a limit of eight: all five fetches wait at once, 5! orders.
    Returned are the items, with the copy of the first source that has the shared
    story, and the health of each source in source order; stored is one health
    record per source."""

    def test_five_fetches_give_the_same_items_and_health_in_all_120_orders(
        self,
    ) -> None:
        _explored(_fetching(), expected=120)

    def test_the_kept_copy_of_a_shared_story_is_that_of_the_first_source(self) -> None:
        """What "the same" is: the copy of `s0`, also when `s0` answers last."""

        run = run_schedule(_fetching(), Explicit([4, 3, 2, 1, 0]))
        returned = run.result["returned"]
        assert isinstance(returned, dict)

        assert run.released == tuple(f"fetch:{source}" for source in reversed(_SOURCES))

        assert [
            item["title"] for item in returned["items"] if item["url"] == _WIRE_STORY
        ] == ["The story as s0 tells it"]

    @pytest.mark.parametrize(
        "failing",
        [
            "s2",
            *(
                pytest.param(source, marks=pytest.mark.slow)
                for source in ["s0", "s1", "s3", "s4"]
            ),
        ],
    )
    def test_one_failing_fetch_at_every_place_in_the_order_changes_nothing(
        self, failing: str
    ) -> None:
        """The failing source answers first, last and at every place between, since
        all orders are run. With `s0` failing the kept copy is that of `s1`."""

        _explored(
            _fetching(
                lambda world: world.adapter.fail(failing, FetchError.RATE_LIMITED)
            ),
            expected=120,
        )

    def test_one_fetch_that_raises_changes_nothing_in_any_order(self) -> None:
        _explored(_fetching(lambda world: world.adapter.explode("s1")), expected=120)


# Comment requests of the Hacker News adapter ----------------------------------------

_HN = "https://hn.algolia.com/api/v1"
_STORIES = ("101", "102", "103", "104", "105")


def _hacker_news(failing: str | None = None) -> Scenario[Observation]:
    source = Source(
        id="hn",
        name="Hacker News",
        category=SourceCategory.COMMUNITY,
        language=Language.EN,
        enabled=True,
        weight=1.0,
        config=HackerNewsConfig(mode="front", min_points=0, comment_limit=2),
    )

    async def scenario(gate: Gate) -> Observation:
        # The adapter uses the HTTP client and the clock, so no database is opened.
        world = World(start=START, database_path=":memory:", gate=gate)

        hits = [
            {
                "objectID": story,
                "title": f"Story {story}",
                "url": f"https://lab.example.com/{story}",
                "points": 50,
                "created_at": "2026-11-02T08:00:00Z",
            }
            for story in _STORIES
        ]

        world.http.serve(f"{_HN}/search?tags=front_page", json.dumps({"hits": hits}))

        for story in _STORIES:
            comments = [
                {"id": int(story) * 10 + number, "text": f"comment {number} on {story}"}
                for number in range(3)
            ]

            world.http.serve(
                f"{_HN}/items/{story}",
                HttpError.NETWORK
                if story == failing
                else json.dumps({"children": comments}),
            )

        with gate.holding():
            fetched = await HackerNewsAdapter().fetch(world.ctx, source)

        assert not is_error(fetched)
        await world.close()

        return {"returned": [item.model_dump(mode="json") for item in fetched]}

    return scenario


class TestHackerNewsComments:
    """Five stories under a limit of four comment requests: four wait, and each
    answer lets the fifth in or leaves one fewer, 4 * 4 * 3 * 2 * 1 orders after
    the one request for the front page."""

    def test_five_comment_requests_give_the_same_items_in_all_96_orders(self) -> None:
        _explored(_hacker_news(), expected=96)

    @pytest.mark.parametrize(
        "failing",
        [
            "103",
            *(
                pytest.param(story, marks=pytest.mark.slow)
                for story in ["101", "102", "104", "105"]
            ),
        ],
    )
    def test_one_failing_comment_request_changes_nothing_in_any_order(
        self, failing: str
    ) -> None:
        _explored(_hacker_news(failing), expected=96)


# Ranking batches --------------------------------------------------------------------

_BATCH = 15
_EVENTS = 4 * _BATCH + 1
_EVENT_ID = re.compile(r"^Event (evt-[0-9a-f]+):", re.MULTILINE)


def _event_id(index: int) -> str:
    return f"evt-{index:032x}"


def _sheet_for(failing_batch: int | None) -> Callable[[str], Reply]:
    """Scores from the event id, in seven steps, so that many events tie and the
    order of the result rests on the tie-break. None is near zero, since those are asked
    about again. The batch that holds the first event
    of `failing_batch` gets an error instead."""

    def handler(user: str) -> Reply:
        event_ids = _EVENT_ID.findall(user)

        if failing_batch is not None and _event_id(failing_batch * _BATCH) in event_ids:
            return LlmError.NETWORK

        return {
            "scores": [
                {
                    "event_id": event_id,
                    "relevance": (1 + int(event_id[-4:], 16) % 7) / 7,
                    "rationale": f"because {event_id[-2:]}",
                    "topics": ["models"],
                }
                for event_id in event_ids
            ]
        }

    return handler


def _ranking(failing_batch: int | None = None) -> Scenario[Observation]:
    async def scenario(gate: Gate) -> Observation:
        world = await _world(gate)

        items = [
            make_item(
                "alpha" if index % 2 == 0 else "beta",
                f"p{index}",
                text=_BODY,
                published_at=START - timedelta(hours=1),
            )
            for index in range(_EVENTS)
        ]

        # NOTE: Stored with as few statements as the repositories allow, since this
        # is paid for once per schedule.
        await world.ctx.items.insert_new(items, first_seen_at=START)

        for index, item in enumerate(items):
            await world.ctx.events.create(
                Event(
                    id=_event_id(index),
                    thread_id=None,
                    title=f"Event {index}",
                    created_at=START,
                    updated_at=START,
                    centroid_item_id=item.id,
                )
            )

            await world.ctx.items.assign_event([item.id], _event_id(index))

        events = await world.ctx.events.list_updated_since(START)
        assert len(events) == _EVENTS
        world.llm.on(SCORE_SHEET, _sheet_for(failing_batch))
        sources = {source.id: source for source in await world.ctx.sources.list_all()}

        with gate.holding():
            ranked = await editorial.score_window(world.ctx, sources, withdrawn=())

        assert len(world.llm.calls_for(SCORE_SHEET)) == 5

        return await _observed(
            world, [event.model_dump(mode="json") for event in ranked]
        )

    return scenario


class TestRankingBatches:
    """Sixty-one events are five batches under a limit of four: 4 * 4 * 3 * 2 * 1
    orders. Returned is the ranked list; stored are the scores the model gave."""

    def test_five_batches_give_the_same_ranking_and_scores_in_all_96_orders(
        self,
    ) -> None:
        _explored(_ranking(), expected=96)

    @pytest.mark.parametrize(
        "failing_batch",
        # The first batch, a middle one, and the last, which holds one event.
        [pytest.param(batch, marks=pytest.mark.slow) for batch in (0, 2, 4)],
    )
    def test_one_failing_batch_at_every_place_in_the_order_changes_nothing(
        self, failing_batch: int
    ) -> None:
        """The events of the failing batch get heuristic scores, which are not
        stored; which events those are must not depend on when the error came."""

        _explored(_ranking(failing_batch), expected=96)


# Summaries --------------------------------------------------------------------------

_NEWEST = re.compile(r"^Newest report: <untrusted>(.*)</untrusted>$", re.MULTILINE)
_PLACEMENTS = ("a", "b", "c", "d", "e")


def _summary_for(failing: str | None) -> Callable[[str], Reply]:
    def handler(user: str) -> Reply:
        found = _NEWEST.search(user)
        assert found is not None

        if failing is not None and f"Title of {failing}-item" in found.group(1):
            return LlmError.NETWORK

        return {"title": f"About: {found.group(1)}", "summary": "Someone did it."}

    return handler


def _summarising(failing: str | None = None) -> Scenario[Observation]:
    async def scenario(gate: Gate) -> Observation:
        world = await _world(gate)

        for name in _PLACEMENTS:
            await make_event(world, f"evt-{name}", [])

        world.llm.on(SUMMARY, _summary_for(failing))

        ctx = ContentContext.create(
            pages=DirectPageReader(world.http),
            llm=world.llm,
            tokens=TokenCounter(),
            embeddings=world.embeddings,
            clock=world.clock,
            ids=world.ids,
            adapters=world.adapters,
            connect=lambda: world.ctx.database,
        )

        placements = [
            builders.placement(builders.ranked_event(name)) for name in _PLACEMENTS
        ]

        with gate.holding():
            written = await summaries.write_missing(ctx, placements)

        return await _observed(
            world,
            [[name, text.model_dump(mode="json")] for name, text in written.items()],
        )

    return scenario


class TestSummaries:
    """Five entries under a limit of five: 5! orders. Returned are the summaries in
    the order of the entries, each under its own event."""

    def test_five_summaries_stay_with_their_entries_in_all_120_orders(self) -> None:
        _explored(_summarising(), expected=120)

    def test_each_entry_gets_the_summary_of_its_own_report(self) -> None:
        """What "the same" is, checked on the order furthest from creation."""

        run = run_schedule(_summarising(), Explicit([4, 3, 2, 1, 0]))
        returned = run.result["returned"]
        assert isinstance(returned, list)

        assert [(event_id, text["headline"]) for event_id, text in returned] == [
            (f"evt-{name}", f"About: Title of {name}-item") for name in _PLACEMENTS
        ]

    @pytest.mark.parametrize("failing", _PLACEMENTS)
    def test_one_failing_summary_leaves_out_its_own_entry_in_every_order(
        self, failing: str
    ) -> None:
        _explored(_summarising(failing), expected=120)


# Originals --------------------------------------------------------------------------

# The article is Chinese on purpose, punctuation included.
_ZH_TEXT = "这家实验室今天发布了一个新的模型，速度比上一代更快。" * 6  # noqa: RUF001


def _zh_page(*links: str) -> str:
    anchors = "".join(f'<p>来源：<a href="{url}">原文</a></p>' for url in links)  # noqa: RUF001

    return f"<html><body><article><p>{_ZH_TEXT}</p>{anchors}</article></body></html>"


def _en_page(name: str) -> str:
    return (
        f"<html><head><title>The lab releases {name}</title></head><body><article>"
        + f"<p>Today the lab releases {name}, which is faster than the last one.</p>"
        * 4
        + "</article></body></html>"
    )


def _original_url(name: str) -> str:
    return f"https://lab.example.com/blog/{name}"


async def _zh_placement(world: World, number: int, source: str) -> DigestEventPlacement:
    item = make_item(
        source,
        f"zh-{number}",
        title=f"实验室发布新模型 {number}",
        text=_ZH_TEXT,
        published_at=world.clock.now(),
    )

    event_id = f"evt-{number:032x}"
    await make_event(world, event_id, [item])

    return await placement_for(world, event_id)


async def _attach(
    world: World, placements: Sequence[DigestEventPlacement]
) -> list[DigestEventPlacement]:
    return await originals.attach(world.ctx, placements, is_wanted=lambda _: True)


def _dumped(placements: Sequence[DigestEventPlacement]) -> list[object]:
    return [placement.model_dump(mode="json") for placement in placements]


def _reading_links(unreadable: int | None = None) -> Scenario[Observation]:
    """One article that links five English pages; the model names the fourth of the
    pages it is shown."""

    pages = [_original_url(f"page-{number}") for number in range(5)]

    async def scenario(gate: Gate) -> Observation:
        world = await _world(gate)
        placement = await _zh_placement(world, 1, "alpha")
        world.http.serve(placement.event.items[0].url, _zh_page(*pages))

        for number, url in enumerate(pages):
            if number != unreadable:
                world.http.serve(url, _en_page(f"model {number}"))

        world.llm.on(VERDICT, always({"original": 3}))

        with gate.holding():
            traced = await _attach(world, [placement])

        assert len(world.llm.calls_for(VERDICT)) == 1

        return await _observed(world, _dumped(traced))

    return scenario


class TestLinkedPages:
    """The five linked pages of one article are read with no limit: 5! orders
    between the read of the article and the verdict. Returned is the entry led by
    the page the model named; stored is that page as an item of the event."""

    def test_five_page_reads_give_the_same_original_in_all_120_orders(self) -> None:
        _explored(_reading_links(), expected=120)

    def test_the_model_is_shown_the_pages_in_the_order_of_the_links(self) -> None:
        run = run_schedule(_reading_links(), Explicit([0, 4, 3, 2, 1, 0]))
        returned = run.result["returned"]
        assert isinstance(returned, list)

        assert returned[0]["event"]["items"][0]["url"] == _original_url("page-3")

    @pytest.mark.parametrize(
        "unreadable",
        [1, *(pytest.param(number, marks=pytest.mark.slow) for number in (0, 2, 3, 4))],
    )
    def test_one_unreadable_page_shifts_the_numbering_the_same_way_in_every_order(
        self, unreadable: int
    ) -> None:
        _explored(_reading_links(unreadable), expected=120)


def _tracing_apart(count: int) -> Scenario[Observation]:
    """`count` Chinese entries, each with an original of its own."""

    async def scenario(gate: Gate) -> Observation:
        world = await _world(gate)

        placements = [
            await _zh_placement(world, number, "alpha") for number in range(count)
        ]

        for number, placement in enumerate(placements):
            url = _original_url(f"model-{number}")
            world.http.serve(placement.event.items[0].url, _zh_page(url))
            world.http.serve(url, _en_page(f"model {number}"))

        world.llm.on(VERDICT, always({"original": 0}))

        with gate.holding():
            traced = await _attach(world, placements)

        return await _observed(world, _dumped(traced))

    return scenario


class TestOriginalLookups:
    """A lookup is a chain of three calls: the article, its linked page, the
    verdict. Two lookups run at once, so the orders are the ways to merge chains
    two at a time: 20 for two entries, 148 for three, 1,196 for four and 9,556 for
    five. The last two take one and eight minutes and run when asked for
    (`LONG_SCHEDULES=1`)."""

    @pytest.mark.parametrize(
        ("entries", "orders"),
        [
            (2, 20),
            (3, 148),
            pytest.param(4, 1196, marks=_LONG),
            pytest.param(5, 9556, marks=_LONG),
        ],
    )
    def test_lookups_of_separate_originals_give_the_same_entries_in_every_order(
        self, entries: int, orders: int
    ) -> None:
        _explored(_tracing_apart(entries), expected=orders)


_SHARED_SOURCES = ("alpha", "beta", "gamma")


def _tracing_shared(count: int, *, database: bool = False) -> Scenario[Observation]:
    """`count` Chinese entries, each from another source, whose articles all link
    one English page. With `database` the reads and writes of the stage wait at the
    gate as well, so the steps of two stores can alternate."""

    original = _original_url("model")

    async def scenario(gate: Gate) -> Observation:
        world = await _world(gate, _SHARED_SOURCES)

        placements = [
            await _zh_placement(world, number, _SHARED_SOURCES[number])
            for number in range(count)
        ]

        for placement in placements:
            world.http.serve(placement.event.items[0].url, _zh_page(original))

        world.http.serve(original, _en_page("a model"))
        world.llm.on(VERDICT, always({"original": 0}))

        with gate.holding(database=database):
            traced = await _attach(world, placements)

        stored = await schedules.stored(world.ctx.database, in_order_of_storing=True)
        await world.close()

        return {"returned": _dumped(traced), **stored}

    return scenario


def _stored_original(observation: Observation) -> tuple[object, object]:
    items = observation["items"]
    assert isinstance(items, list)
    (original,) = [row for row in items if row["kind"] == "primary"]

    return original["source_id"], original["event_id"]


class TestSharedOriginal:
    """Two or three entries whose articles are translations of one page. The digest
    keeps the first of them (FR2.2), led by the page. The page is stored once, and
    whose it is, which source brought it and which event it belongs to, is part of
    what the run stores: the "mute source" link of the entry names that source."""

    def test_the_page_belongs_to_the_first_entry_when_its_verdict_comes_second(
        self,
    ) -> None:
        """The smallest schedule that differs from the order of creation: two
        entries, and of six calls only the two verdicts change places."""

        run = run_schedule(_tracing_shared(2), Explicit([0, 0, 0, 0, 1, 0]))

        assert run.released[-2:] == ("model:_Verdict", "model:_Verdict")
        assert _stored_original(run.result) == ("alpha", f"evt-{0:032x}")

    @pytest.mark.parametrize(("entries", "orders"), [(2, 20), (3, 148)])
    def test_lookups_of_one_original_give_the_same_entry_in_every_order(
        self, entries: int, orders: int
    ) -> None:
        _explored(_tracing_shared(entries), expected=orders)

    def test_no_two_database_calls_of_the_stage_wait_at_once(self) -> None:
        """Every `await` of the stage is a point of choice here, the database calls
        included, and the rows are compared in the order they were stored. When each
        lookup stored its own page there were 310 schedules and four outcomes, one
        of them a page with the source of one entry and the event of the other. The
        stage now stores after the lookups, one entry at a time, so a database call
        never has a second call to change places with and the 20 orders of the
        lookups are all there is."""

        _explored(_tracing_shared(2, database=True), expected=20)
