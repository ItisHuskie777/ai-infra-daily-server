"""Ranking sits on the model seam (QA5, FR5.1). Fault injection at the scripted model
covers every way a reply can be missing or partly wrong, and the score cache is tested
as a small state machine: scored by the model, reused, invalidated. The batch size is
tested at its boundary."""

from datetime import timedelta

import pytest

from app.adapters.llm import LlmError
from app.models import Engagement
from app.models import EventWithItems
from app.models import Interests
from app.models import SourceCategory
from app.models import SourceItem
from app.models import Thread
from app.models import Topic
from app.pipeline import rank
from app.result import is_error
from tests.fakes.adapters import make_item
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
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
    author: str | None = None,
) -> SourceItem:
    return make_item(
        source,
        slug,
        title=title,
        text=_LONG,
        author=author,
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


async def _rank(
    world: World, events: list[EventWithItems], interests: Interests | None = None
) -> list[rank.RankedEvent]:
    return await rank.rank_events(
        world.ctx,
        interests or Interests(),
        await world.ctx.sources.list_all(),
        events,
    )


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

        ranked = await _rank(world, events)

        assert len(ranked) == 2
        assert all(event.rationale.startswith("Heuristic score") for event in ranked)
        assert await world.ctx.events.scores([event.id for event in events]) == {}

    async def test_after_the_model_recovers_the_events_are_scored_by_it(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        world.llm.fail(SCORE_SHEET)
        await _rank(world, events)
        world.llm.on(SCORE_SHEET, score_every_event(0.9))

        ranked = await _rank(world, events)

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

        ranked = {event.id: event for event in await _rank(world, events)}

        assert ranked[missing].rationale.startswith("Heuristic score")
        assert ranked[events[0].id].rationale == f"because {events[0].id[-2:]}"
        stored = await world.ctx.events.scores([event.id for event in events])
        assert sorted(stored) == sorted(e.id for e in events if e.id != missing)

    async def test_a_score_for_an_unknown_event_is_ignored(self, world: World) -> None:
        events = await _events(world, 1)

        world.llm.on(
            SCORE_SHEET, lambda _user: _sheet({events[0].id: 0.5, "evt-ghost": 1.0})
        )

        ranked = await _rank(world, events)

        assert [event.id for event in ranked] == [events[0].id]

    @pytest.mark.parametrize(("given", "clamped"), [(1.7, 1.0), (-0.4, 0.0)])
    async def test_a_relevance_outside_the_range_is_clamped(
        self, world: World, given: float, clamped: float
    ) -> None:
        events = await _events(world, 1)
        world.llm.on(SCORE_SHEET, lambda _user: _sheet({events[0].id: given}))

        await _rank(world, events)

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

        ranked = await _rank(world, events)

        assert ranked[0].topics == (Topic.AGENTS, Topic.HARDWARE)


@pytest.mark.requirement("FR5.1")
class TestScoreCache:
    async def test_an_unchanged_event_is_not_sent_to_the_model_again(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        first = await _rank(world, events)

        world.llm.fail(SCORE_SHEET)
        second = await _rank(world, events)

        assert len(world.llm.calls_for(SCORE_SHEET)) == 1

        assert [(e.id, e.rationale, e.topics) for e in second] == [
            (e.id, e.rationale, e.topics) for e in first
        ]

    async def test_an_event_that_gained_an_item_is_scored_again(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        await _rank(world, events)
        extra = _item(world, "beta", "extra")
        await world.ctx.items.insert_new([extra], first_seen_at=world.clock.now())
        await world.ctx.items.assign_event([extra.id], events[0].id)
        grown = await world.ctx.events.find_by_id(events[0].id)
        assert not is_error(grown)

        await _rank(world, [grown, events[1]])

        calls = world.llm.calls_for(SCORE_SHEET)
        assert len(calls) == 2
        assert f"Event {events[0].id}:" in calls[1].user
        assert f"Event {events[1].id}:" not in calls[1].user

    async def test_a_profile_change_the_model_sees_scores_everything_again(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        await _rank(world, events)

        await _rank(world, events, Interests(keywords_include=("vllm",)))

        assert len(world.llm.calls_for(SCORE_SHEET)) == 2

    async def test_topic_weights_do_not_invalidate_the_scores(
        self, world: World
    ) -> None:
        events = await _events(world, 2)
        plain = await _rank(world, events)

        weighted = await _rank(
            world, events, Interests(topic_weights={Topic.MODELS: 1.6})
        )

        assert len(world.llm.calls_for(SCORE_SHEET)) == 1

        assert weighted[0].relevance_score == pytest.approx(
            plain[0].relevance_score * 1.6
        )


class TestBatches:
    @pytest.mark.parametrize(("events", "calls"), [(1, 1), (15, 1), (16, 2), (31, 3)])
    async def test_fifteen_events_go_into_one_request(
        self, world: World, events: int, calls: int
    ) -> None:
        # Distinct vectors, so no event is held back as a repeat of another.
        made = await _events(world, events)

        await world.ctx.items.store_embeddings(
            [(event.items[0].id, unit(index)) for index, event in enumerate(made)]
        )

        ranked = await _rank(world, made)

        assert len(world.llm.calls_for(SCORE_SHEET)) == calls
        assert len(ranked) == events

    async def test_nothing_to_rank_makes_no_request(self, world: World) -> None:
        assert await _rank(world, []) == []
        assert world.llm.calls == []


@pytest.mark.requirement("FR5.1")
class TestWhatIsRanked:
    async def test_items_of_a_blocked_source_are_removed(self, world: World) -> None:
        mixed = [_item(world, "alpha", "a"), _item(world, "beta", "b")]
        await make_event(world, "evt-a0", mixed)
        await make_event(world, "evt-a1", [_item(world, "beta", "only")])

        events = [
            found
            for event_id in ("evt-a0", "evt-a1")
            if not is_error(found := await world.ctx.events.find_by_id(event_id))
        ]

        ranked = await _rank(world, events, Interests(blocked_sources=("Source BETA",)))

        assert [event.id for event in ranked] == ["evt-a0"]
        assert [item.source_id for item in ranked[0].items] == ["alpha"]
        assert "evt-a1:" not in world.llm.calls_for(SCORE_SHEET)[0].user

    async def test_a_source_can_be_blocked_by_id(self, world: World) -> None:
        await make_event(world, "evt-a1", [_item(world, "beta", "only")])
        found = await world.ctx.events.find_by_id("evt-a1")
        assert not is_error(found)

        assert await _rank(world, [found], Interests(blocked_sources=("beta",))) == []
        assert world.llm.calls == []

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

        ranked = await _rank(world, [found])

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

        ranked = await _rank(world, [found])

        assert [event.topics for event in ranked] == [(Topic.MODELS,)]

    async def test_the_thread_of_an_event_is_attached(self, world: World) -> None:
        event = await make_event(world, "evt-0a", [_item(world, "alpha", "a")])

        thread = Thread(
            id="thr-a",
            title="T",
            first_seen_at=world.clock.now(),
            last_seen_at=world.clock.now(),
            day_count=3,
            pinned=False,
            pinned_query=None,
        )

        await world.ctx.threads.create(thread)
        await world.ctx.events.update(event.model_copy(update={"thread_id": "thr-a"}))
        await make_event(world, "evt-0b", [_item(world, "beta", "b")])

        events = [
            found
            for event_id in ("evt-0a", "evt-0b")
            if not is_error(found := await world.ctx.events.find_by_id(event_id))
        ]

        ranked = {event.id: event for event in await _rank(world, events)}

        assert ranked["evt-0a"].thread == thread
        assert ranked["evt-0b"].thread is None


class TestOrder:
    async def test_events_are_ordered_by_recommendation_score(
        self, world: World
    ) -> None:
        events = await _events(world, 3)
        relevance = {events[0].id: 0.2, events[1].id: 0.9, events[2].id: 0.5}
        world.llm.on(SCORE_SHEET, lambda _user: _sheet(relevance))

        ranked = await _rank(world, events)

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

        ranked = await _rank(world, [found])

        # relevance 0.8, source weight 1.5, one source, 48 hours old (half life).
        assert ranked[0].relevance_score == pytest.approx(0.8 * 1.5 * 0.5)

    async def test_a_tie_goes_to_the_event_updated_last_and_then_to_the_id(
        self, world: World
    ) -> None:
        now = world.clock.now()
        published = now - timedelta(hours=1)

        for event_id, updated in (
            ("evt-0b", now),
            ("evt-0a", now),
            ("evt-0c", now + timedelta(minutes=1)),
        ):
            item = make_item("alpha", event_id, text=_LONG, published_at=published)
            await make_event(world, event_id, [item], at=updated)

        events = [
            found
            for event_id in ("evt-0b", "evt-0a", "evt-0c")
            if not is_error(found := await world.ctx.events.find_by_id(event_id))
        ]

        ranked = await _rank(world, events)

        assert [event.id for event in ranked] == ["evt-0c", "evt-0a", "evt-0b"]

    @pytest.mark.requirement("FR5.5")
    @pytest.mark.parametrize(("cosine", "kept"), [(0.655, 2), (0.665, 1)])
    async def test_a_lower_ranked_near_copy_is_held_back(
        self, world: World, cosine: float, kept: int
    ) -> None:
        events = await _events(world, 2)

        await world.ctx.items.store_embeddings(
            [
                (events[0].items[0].id, unit(0)),
                (events[1].items[0].id, planted(cosine)),
            ]
        )

        world.llm.on(
            SCORE_SHEET, lambda _user: _sheet({events[0].id: 0.9, events[1].id: 0.4})
        )

        ranked = await _rank(world, events)

        assert [event.id for event in ranked] == [e.id for e in events[:kept]]


class TestHeuristic:
    async def test_keywords_authors_and_engagement_raise_the_heuristic_score(
        self, world: World
    ) -> None:
        plain = _item(world, "alpha", "plain", title="Nothing of note", hours_old=0)

        matching = _item(
            world,
            "beta",
            "match",
            title="A vllm release with faster inference",
            author="Ada",
            hours_old=0,
        ).model_copy(update={"engagement": Engagement(likes=99)})

        avoided = _item(
            world, "gamma", "avoid", title="Celebrity gossip roundup", hours_old=0
        )

        await make_event(world, "evt-a4", [plain], title=plain.title)
        await make_event(world, "evt-a5", [matching], title=matching.title)
        await make_event(world, "evt-a6", [avoided], title=avoided.title)

        events = [
            found
            for event_id in ("evt-a4", "evt-a5", "evt-a6")
            if not is_error(found := await world.ctx.events.find_by_id(event_id))
        ]

        world.llm.fail(SCORE_SHEET)

        interests = Interests(
            keywords_include=("vllm",),
            keywords_exclude=("gossip",),
            followed_authors=("ada",),
        )

        ranked = {event.id: event for event in await _rank(world, events, interests)}

        # base 0.3; one match 0.15; followed author 0.2; log10(1 + 99) = 2 decades.
        assert ranked["evt-a5"].relevance_score == pytest.approx(0.3 + 0.15 + 0.2 + 0.2)
        assert ranked["evt-a4"].relevance_score == pytest.approx(0.3)
        assert ranked["evt-a6"].relevance_score == pytest.approx(0.05)
        # "inference" and "vllm" outnumber "release", so inference leads.
        assert ranked["evt-a5"].topics == (Topic.INFERENCE, Topic.MODELS)

        assert ranked["evt-a5"].rationale == (
            "Heuristic score (model unavailable): 1 keyword matches, "
            "0 excluded keywords, engagement 99."
        )

        assert ranked["evt-a4"].topics == ()
