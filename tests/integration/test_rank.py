"""Ranking sits on the model seam (QA5, FR5.1). Fault injection at the scripted model
covers every way a reply can be missing or partly wrong, and the score cache is tested
as a small state machine: scored by the model, reused, invalidated. The batch size is
tested at its boundary."""

from datetime import timedelta

import pytest

from app import settings
from app.adapters.llm import LlmError
from app.content import editorial
from app.models import Engagement
from app.models import EventWithItems
from app.models import RankedEvent
from app.models import SourceCategory
from app.models import SourceItem
from app.models import Topic
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import Reply
from tests.fakes.llm import score_every_event
from tests.fakes.world import World
from tests.integration.conftest import make_event

_LONG = "Body text long enough to count as a real report. " * 6


def _item(
    world: World,
    source: str,
    slug: str,
    *,
    title: str | None = None,
    hours_old: float = 1,
) -> SourceItem:
    return make_item(
        source,
        slug,
        title=title,
        text=_LONG,
        published_at=world.clock.now() - timedelta(hours=hours_old),
    )


async def _events(world: World, count: int) -> list[EventWithItems]:
    events: list[EventWithItems] = []

    for index in range(count):
        event_id = f"evt-{index:032x}"
        await make_event(world, event_id, [_item(world, "alpha", f"p{index}")])
        found = await world.ctx.events.find_by_id(event_id)
        assert not is_error(found)
        events.append(found)

    return events


async def _rank(world: World) -> list[RankedEvent]:
    """Every event the world has, best first."""

    sources = {source.id: source for source in await world.ctx.sources.list_all()}

    return [
        entry.event
        for entry in await editorial.score_window(world.ctx, sources, withdrawn=())
    ]


def _sheet(scores: dict[str, float], topics: tuple[str, ...] = ("models",)) -> Reply:
    return {
        "scores": [
            {
                "event_id": event_id,
                "relevance": relevance,
                "rationale": f"because {event_id[-2:]}",
                "topics": list(topics),
            }
            for event_id, relevance in scores.items()
        ]
    }


@pytest.mark.requirement("QA5")
class TestModelFailure:
    async def test_a_model_error_gives_heuristic_scores_that_are_not_stored(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        world.llm.fail(SCORE_SHEET, LlmError.INVALID_RESPONSE)

        ranked = await _rank(world)

        assert len(ranked) == 2
        assert all(event.rationale.startswith("Heuristic score") for event in ranked)
        assert await world.ctx.events.scores([event.id for event in events]) == {}

    async def test_after_the_model_recovers_the_events_are_scored_by_it(
        self, world: World
    ) -> None:
        await _events(world, 2)
        world.llm.fail(SCORE_SHEET)
        await _rank(world)
        world.llm.on(SCORE_SHEET, score_every_event(0.9))

        ranked = await _rank(world)

        assert [event.rationale for event in ranked] == ["scripted", "scripted"]
        assert len(world.llm.calls_for(SCORE_SHEET)) == 2

    async def test_an_event_the_sheet_leaves_out_falls_back_alone(
        self, world: World
    ) -> None:
        events = await _events(world, 3)
        missing = events[1].id

        world.llm.on(
            SCORE_SHEET,
            lambda _user: _sheet(
                {event.id: 0.8 for event in events if event.id != missing}
            ),
        )

        ranked = {event.id: event for event in await _rank(world)}

        assert ranked[missing].rationale.startswith("Heuristic score")
        assert ranked[events[0].id].rationale == f"because {events[0].id[-2:]}"
        stored = await world.ctx.events.scores([event.id for event in events])
        assert sorted(stored) == sorted(e.id for e in events if e.id != missing)

    async def test_a_score_for_an_unknown_event_is_ignored(self, world: World) -> None:
        events = await _events(world, 1)

        world.llm.on(
            SCORE_SHEET, lambda _user: _sheet({events[0].id: 0.5, "evt-ghost": 1.0})
        )

        ranked = await _rank(world)

        assert [event.id for event in ranked] == [events[0].id]

    @pytest.mark.parametrize(("given", "clamped"), [(1.7, 1.0), (-0.4, 0.0)])
    async def test_a_relevance_outside_the_range_is_clamped(
        self, world: World, given: float, clamped: float
    ) -> None:
        events = await _events(world, 1)
        world.llm.on(SCORE_SHEET, lambda _user: _sheet({events[0].id: given}))

        await _rank(world)

        stored = await world.ctx.events.scores([events[0].id])
        assert stored[events[0].id].relevance == clamped

    async def test_unknown_topic_tags_are_dropped_and_two_are_kept(
        self, world: World
    ) -> None:
        events = await _events(world, 1)

        world.llm.on(
            SCORE_SHEET,
            lambda _user: _sheet(
                {events[0].id: 0.5},
                topics=("gossip", " Agents ", "agents", "HARDWARE", "policy"),
            ),
        )

        ranked = await _rank(world)

        assert ranked[0].topics == (Topic.AGENTS, Topic.HARDWARE)


@pytest.mark.requirement("FR5.1")
class TestScoreCache:
    async def test_an_unchanged_event_is_not_sent_to_the_model_again(
        self, world: World
    ) -> None:
        await _events(world, 2)
        first = await _rank(world)

        world.llm.fail(SCORE_SHEET)
        second = await _rank(world)

        assert len(world.llm.calls_for(SCORE_SHEET)) == 1

        assert [(e.id, e.rationale, e.topics) for e in second] == [
            (e.id, e.rationale, e.topics) for e in first
        ]

    async def test_an_event_that_gained_an_item_is_scored_again(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        await _rank(world)
        extra = _item(world, "beta", "extra")
        await world.ctx.items.insert_new([extra], first_seen_at=world.clock.now())
        await world.ctx.items.assign_event([extra.id], events[0].id)
        grown = await world.ctx.events.find_by_id(events[0].id)
        assert not is_error(grown)

        await _rank(world)

        calls = world.llm.calls_for(SCORE_SHEET)
        assert len(calls) == 2
        assert f"Event {events[0].id}:" in calls[1].user
        assert f"Event {events[1].id}:" not in calls[1].user

    async def test_another_brief_scores_everything_again(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _events(world, 2)
        await _rank(world)
        monkeypatch.setattr(settings, "EDITORIAL_BRIEF", "A digest for gardeners.")

        await _rank(world)

        first, second = world.llm.calls_for(SCORE_SHEET)
        assert "gardeners" not in first.user
        assert "A digest for gardeners." in second.user


class TestBatches:
    @pytest.mark.parametrize(("events", "calls"), [(1, 1), (15, 1), (16, 2), (31, 3)])
    async def test_fifteen_events_go_into_one_request(
        self, world: World, events: int, calls: int
    ) -> None:
        await _events(world, events)

        ranked = await _rank(world)

        assert len(world.llm.calls_for(SCORE_SHEET)) == calls
        assert len(ranked) == events

    async def test_nothing_to_rank_makes_no_request(self, world: World) -> None:
        assert await _rank(world) == []
        assert world.llm.calls == []


@pytest.mark.requirement("FR5.1")
class TestWhatIsRanked:
    @pytest.fixture(autouse=True)
    def with_a_research_field(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "RESEARCH_FIELD", "software testing")

    @pytest.mark.parametrize(
        ("topics", "kept"),
        [
            (("models",), None),
            (("research",), (Topic.RESEARCH,)),
            (("agents", "research"), (Topic.RESEARCH, Topic.AGENTS)),
        ],
    )
    async def test_a_paper_only_event_needs_the_research_topic(
        self, world: World, topics: tuple[str, ...], kept: tuple[Topic, ...] | None
    ) -> None:
        await world.add_source("arxiv", category=SourceCategory.PAPER)
        await make_event(world, "evt-a2", [_item(world, "arxiv", "p")])
        found = await world.ctx.events.find_by_id("evt-a2")
        assert not is_error(found)
        world.llm.on(SCORE_SHEET, score_every_event(0.9, topics))

        ranked = await _rank(world)

        assert [event.topics for event in ranked] == ([] if kept is None else [kept])

    async def test_a_paper_that_the_media_also_report_keeps_its_topics(
        self, world: World
    ) -> None:
        await world.add_source("arxiv", category=SourceCategory.PAPER)

        await make_event(
            world, "evt-a3", [_item(world, "arxiv", "p"), _item(world, "alpha", "m")]
        )

        found = await world.ctx.events.find_by_id("evt-a3")
        assert not is_error(found)

        ranked = await _rank(world)

        assert [event.topics for event in ranked] == [(Topic.MODELS,)]


class TestOrder:
    async def test_events_are_ordered_by_recommendation_score(
        self, world: World
    ) -> None:
        events = await _events(world, 3)
        relevance = {events[0].id: 0.2, events[1].id: 0.9, events[2].id: 0.5}
        world.llm.on(SCORE_SHEET, lambda _user: _sheet(relevance))

        ranked = await _rank(world)

        assert [event.id for event in ranked] == [
            events[1].id,
            events[2].id,
            events[0].id,
        ]

        scores = [event.relevance_score for event in ranked]
        assert scores == sorted(scores, reverse=True)

    async def test_the_score_multiplies_relevance_weight_and_freshness(
        self, world: World
    ) -> None:
        await world.add_source("heavy", weight=1.5)
        await make_event(world, "evt-0a", [_item(world, "heavy", "a", hours_old=48)])
        found = await world.ctx.events.find_by_id("evt-0a")
        assert not is_error(found)
        world.llm.on(SCORE_SHEET, score_every_event(0.8))

        ranked = await _rank(world)

        # relevance 0.8, source weight 1.5, one source, 48 hours old (half life).
        assert ranked[0].relevance_score == pytest.approx(0.8 * 1.5 * 0.5)

    async def test_a_tie_goes_by_the_id(self, world: World) -> None:
        published = world.clock.now() - timedelta(hours=1)

        for event_id in ("evt-0b", "evt-0c", "evt-0a"):
            item = make_item("alpha", event_id, text=_LONG, published_at=published)
            await make_event(world, event_id, [item])

        ranked = await _rank(world)

        assert [event.id for event in ranked] == ["evt-0a", "evt-0b", "evt-0c"]


class TestHeuristic:
    async def test_engagement_raises_the_score_and_keywords_give_the_topics(
        self, world: World
    ) -> None:
        plain = _item(world, "alpha", "plain", title="Nothing of note", hours_old=0)

        popular = _item(
            world,
            "beta",
            "match",
            title="A vllm release with faster inference",
            hours_old=0,
        ).model_copy(update={"engagement": Engagement(likes=99)})

        await make_event(world, "evt-a4", [plain], title=plain.title)
        await make_event(world, "evt-a5", [popular], title=popular.title)
        world.llm.fail(SCORE_SHEET)

        ranked = {event.id: event for event in await _rank(world)}

        # base 0.3; log10(1 + 99) = 2 decades of 0.1.
        assert ranked["evt-a5"].relevance_score == pytest.approx(0.5)
        assert ranked["evt-a4"].relevance_score == pytest.approx(0.3)
        # "inference" and "vllm" outnumber "release", so inference leads.
        assert ranked["evt-a5"].topics == (Topic.INFERENCE, Topic.MODELS)
        assert ranked["evt-a4"].topics == ()

        assert ranked["evt-a5"].rationale == (
            "Heuristic score (model unavailable): engagement 99."
        )
