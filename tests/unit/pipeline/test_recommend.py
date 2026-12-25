"""Boundary values and properties for the recommendation score.

Each factor of the score is a small pure function with a threshold or a clamp
(4 sources, 200 characters, a 48-hour half-life, weights between 0.4 and 1.6), so
each is tested at the threshold and one step either side with the exact value.
Properties check what must hold for any input: the score is monotone in each signal
and topic weights never leave their range, which is the saturating ladder of model M7.
`diversify` compares cosines against 0.66 and is tested with planted vectors just
under and over it.
"""

from datetime import timedelta

import numpy
import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import settings
from app.models import Interests
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import Topic
from app.pipeline import recommend
from app.pipeline.recommend import EventSignals
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import planted_exactly
from tests.fakes.embeddings import steps_around
from tests.fakes.embeddings import unit
from tests.unit.pipeline.builders import NOON
from tests.unit.pipeline.builders import event_with_items
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item


def signals(
    *,
    relevance: float = 0.5,
    source_weight: float = 1.0,
    topics: tuple[Topic, ...] = (),
    distinct_sources: int = 1,
    text_length: int = 1000,
    age_hours: float = 0.0,
) -> EventSignals:
    return EventSignals(
        relevance=relevance,
        source_weight=source_weight,
        topics=topics,
        distinct_sources=distinct_sources,
        text_length=text_length,
        age_hours=age_hours,
    )


def source(source_id: str, weight: float) -> Source:
    return Source(
        id=source_id,
        name=source_id,
        category=SourceCategory.MEDIA,
        language=Language.EN,
        enabled=True,
        weight=weight,
        config=RssConfig(url=f"https://{source_id}.example.org/feed"),
    )


class TestCoverageBoost:
    @pytest.mark.parametrize(
        ("sources", "boost"),
        [(-1, 1.0), (0, 1.0), (1, 1.0), (2, 1.15), (3, 1.3), (4, 1.45), (5, 1.45)],
    )
    def test_rises_per_source_up_to_four(self, sources: int, boost: float) -> None:
        assert recommend.coverage_boost(sources) == pytest.approx(boost, abs=1e-12)

    @given(st.integers(-5, 1000))
    def test_stays_between_one_and_the_cap_and_never_falls(self, sources: int) -> None:
        boost = recommend.coverage_boost(sources)

        assert 1.0 <= boost <= 1.45 + 1e-12
        assert recommend.coverage_boost(sources + 1) >= boost


class TestSubstance:
    @pytest.mark.parametrize(
        ("length", "factor"), [(0, 0.4), (199, 0.4), (200, 1.0), (201, 1.0)]
    )
    def test_thin_content_is_held_back_below_200_characters(
        self, length: int, factor: float
    ) -> None:
        assert recommend.substance(length) == factor


class TestFreshness:
    @pytest.mark.parametrize(
        ("age", "value"),
        [(0.0, 1.0), (24.0, 0.5**0.5), (48.0, 0.5), (96.0, 0.25), (-10.0, 1.0)],
    )
    def test_halves_every_48_hours_and_a_future_item_is_new(
        self, age: float, value: float
    ) -> None:
        assert recommend.freshness(age) == pytest.approx(value, abs=1e-12)

    @given(st.floats(0, 10_000), st.floats(0, 10_000))
    def test_older_is_never_fresher(self, first: float, second: float) -> None:
        younger, older = sorted([first, second])

        assert recommend.freshness(older) <= recommend.freshness(younger) <= 1.0
        assert recommend.freshness(older) >= 0.0


class TestTopicAffinity:
    def test_no_topics_is_neutral(self) -> None:
        assert recommend.topic_affinity([], {Topic.MODELS: 1.6}) == 1.0

    def test_an_unrated_topic_is_neutral(self) -> None:
        assert recommend.topic_affinity([Topic.MODELS], {}) == 1.0

    def test_is_the_mean_of_the_weights(self) -> None:
        weights = {Topic.MODELS: 1.6, Topic.POLICY: 0.4}

        assert recommend.topic_affinity([Topic.MODELS], weights) == 1.6

        assert recommend.topic_affinity(
            [Topic.MODELS, Topic.POLICY], weights
        ) == pytest.approx(1.0)

        assert recommend.topic_affinity(
            [Topic.MODELS, Topic.AGENTS], weights
        ) == pytest.approx(1.3)


class TestSignalsFor:
    def test_reads_every_signal_from_the_event(self) -> None:
        event = event_with_items(
            "a",
            [
                stored_item(
                    "a1",
                    source_id="alpha",
                    text="x" * 150,
                    published_at=NOON - timedelta(hours=30),
                ),
                stored_item(
                    "a2",
                    source_id="beta",
                    text="y" * 100,
                    published_at=NOON - timedelta(hours=6),
                ),
                stored_item("a3", source_id="beta", text=""),
            ],
        )

        found = recommend.signals_for(
            event,
            relevance=0.8,
            topics=[Topic.AGENTS],
            sources={"alpha": source("alpha", 0.7), "beta": source("beta", 1.4)},
            now=NOON + timedelta(hours=3),
        )

        assert found == signals(
            relevance=0.8,
            source_weight=1.4,
            topics=(Topic.AGENTS,),
            distinct_sources=2,
            text_length=250,
            age_hours=3.0,
        )

    def test_an_unknown_source_weighs_one(self) -> None:
        event = event_with_items("a", [stored_item("a1", source_id="gone")])

        found = recommend.signals_for(
            event, relevance=0.5, topics=[], sources={}, now=NOON
        )

        assert found.source_weight == 1.0

    def test_an_unknown_source_outweighs_a_known_light_one(self) -> None:
        event = event_with_items(
            "a",
            [stored_item("a1", source_id="gone"), stored_item("a2", source_id="alpha")],
        )

        found = recommend.signals_for(
            event,
            relevance=0.5,
            topics=[],
            sources={"alpha": source("alpha", 0.3)},
            now=NOON,
        )

        assert found.source_weight == 1.0

    def test_an_item_dated_in_the_future_has_age_zero(self) -> None:
        event = event_with_items(
            "a", [stored_item("a1", published_at=NOON + timedelta(hours=5))]
        )

        found = recommend.signals_for(
            event, relevance=0.5, topics=[], sources={}, now=NOON
        )

        assert found.age_hours == 0.0


class TestScore:
    def test_is_the_product_of_the_six_factors(self) -> None:
        interests = Interests(topic_weights={Topic.MODELS: 1.2})

        found = recommend.score(
            signals(
                relevance=0.8,
                source_weight=1.3,
                topics=(Topic.MODELS,),
                distinct_sources=3,
                text_length=100,
                age_hours=48.0,
            ),
            interests,
        )

        assert found == pytest.approx(0.8 * 1.3 * 1.2 * 1.3 * 0.5 * 0.4)

    def test_neutral_signals_leave_the_relevance(self) -> None:
        assert recommend.score(signals(relevance=0.37), Interests()) == pytest.approx(
            0.37
        )

    @given(
        relevance=st.floats(0, 1),
        weight=st.floats(0.2, 2.0),
        sources=st.integers(1, 8),
        length=st.integers(0, 5000),
        age=st.floats(0, 500),
        more=st.floats(0, 1),
    )
    def test_more_of_a_good_signal_never_lowers_the_score(
        self,
        *,
        relevance: float,
        weight: float,
        sources: int,
        length: int,
        age: float,
        more: float,
    ) -> None:
        interests = Interests()

        base = signals(
            relevance=relevance,
            source_weight=weight,
            distinct_sources=sources,
            text_length=length,
            age_hours=age,
        )

        found = recommend.score(base, interests)

        def with_(**changes: float) -> float:
            return recommend.score(base.model_copy(update=changes), interests)

        assert found >= 0.0
        assert with_(relevance=relevance + more) >= found
        assert with_(source_weight=weight + more) >= found
        assert with_(distinct_sources=sources + 1) >= found
        assert with_(text_length=length + 200) >= found
        assert with_(age_hours=age + more * 100) <= found


class TestAdjustTopicWeights:
    def test_an_unrated_topic_starts_from_one(self) -> None:
        assert recommend.adjust_topic_weights({}, [Topic.MODELS], 0.15) == {
            Topic.MODELS: 1.15
        }

    def test_other_topics_and_the_input_are_untouched(self) -> None:
        weights = {Topic.MODELS: 1.2, Topic.POLICY: 0.7}

        adjusted = recommend.adjust_topic_weights(weights, [Topic.POLICY], -0.15)

        assert adjusted == {Topic.MODELS: 1.2, Topic.POLICY: 0.55}
        assert weights == {Topic.MODELS: 1.2, Topic.POLICY: 0.7}

    def test_a_topic_named_twice_moves_once(self) -> None:
        adjusted = recommend.adjust_topic_weights(
            {}, [Topic.MODELS, Topic.MODELS], 0.15
        )

        assert adjusted == {Topic.MODELS: 1.15}

    def test_no_topics_changes_nothing(self) -> None:
        assert recommend.adjust_topic_weights({Topic.MODELS: 1.2}, [], 0.3) == {
            Topic.MODELS: 1.2
        }

    @pytest.mark.parametrize(
        ("start", "step", "end"),
        [
            (1.3, 0.3, 1.6),
            (1.31, 0.3, 1.6),
            (1.6, 0.3, 1.6),
            (1.6, 0.15, 1.6),
            (1.45, 0.15, 1.6),
            (1.44, 0.15, 1.59),
            (0.7, -0.3, 0.4),
            (0.69, -0.3, 0.4),
            (0.4, -0.3, 0.4),
            (0.55, -0.15, 0.4),
            (0.56, -0.15, 0.41),
        ],
    )
    def test_the_weight_stops_at_the_ends_of_the_range(
        self, start: float, step: float, end: float
    ) -> None:
        adjusted = recommend.adjust_topic_weights(
            {Topic.MODELS: start}, [Topic.MODELS], step
        )

        assert adjusted == {Topic.MODELS: end}

    def test_the_ladder_from_neutral_saturates_in_two_quiz_steps(self) -> None:
        weights: dict[Topic, float] = {}
        seen: list[float] = []

        for _ in range(4):
            weights = recommend.adjust_topic_weights(weights, [Topic.AGENTS], 0.3)
            seen.append(weights[Topic.AGENTS])

        assert seen == [1.3, 1.6, 1.6, 1.6]

    def test_the_ladder_down_from_neutral_saturates_in_two_quiz_steps(self) -> None:
        weights: dict[Topic, float] = {}
        seen: list[float] = []

        for _ in range(4):
            weights = recommend.adjust_topic_weights(weights, [Topic.AGENTS], -0.3)
            seen.append(weights[Topic.AGENTS])

        assert seen == [0.7, 0.4, 0.4, 0.4]

    @given(
        steps=st.lists(
            st.tuples(
                st.sampled_from(list(Topic)),
                st.sampled_from([0.15, -0.15, 0.3, -0.3]),
            ),
            max_size=40,
        )
    )
    def test_no_sequence_of_steps_leaves_the_range(
        self, steps: list[tuple[Topic, float]]
    ) -> None:
        weights: dict[Topic, float] = {}

        for topic, step in steps:
            before = weights.get(topic, 1.0)
            weights = recommend.adjust_topic_weights(weights, [topic], step)
            after = weights[topic]

            assert settings.TOPIC_WEIGHT_MIN <= after <= settings.TOPIC_WEIGHT_MAX
            assert (after >= before) if step > 0 else (after <= before)
            assert abs(after - before) <= abs(step) + 1e-9


class TestTopicTables:
    def test_every_topic_has_a_label_and_a_description(self) -> None:
        assert set(recommend.TOPIC_LABELS) == set(Topic)
        assert set(recommend.TOPIC_DESCRIPTIONS) == set(Topic)


class TestDiversify:
    """An event whose cosine with an already kept event reaches 0.66 is a repeat."""

    def test_just_under_the_threshold_is_kept_and_just_over_is_dropped(self) -> None:
        ranked = [ranked_event("lead"), ranked_event("near"), ranked_event("far")]

        vectors = {
            "evt-lead": unit(0),
            "evt-near": planted(0.67),
            "evt-far": planted(0.65),
        }

        kept = recommend.diversify(ranked, vectors)

        assert [event.id for event in kept] == ["evt-lead", "evt-far"]

    def test_one_32_bit_step_either_side_of_the_threshold(self) -> None:
        below, above = steps_around(settings.REDUNDANCY_SIMILARITY_THRESHOLD)
        ranked = [ranked_event("lead"), ranked_event("under"), ranked_event("over")]

        vectors = {
            "evt-lead": unit(0),
            "evt-under": planted_exactly(below, other=1),
            "evt-over": planted_exactly(above, other=2),
        }

        assert float(vectors["evt-under"] @ unit(0)) == float(below)
        assert float(vectors["evt-over"] @ unit(0)) == float(above)
        assert float(vectors["evt-over"] @ vectors["evt-under"]) < float(below)

        kept = recommend.diversify(ranked, vectors)

        assert [event.id for event in kept] == ["evt-lead", "evt-under"]

    def test_a_cosine_equal_to_the_threshold_is_a_repeat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No 32-bit cosine equals 0.66, so equality is tested at the 32-bit float
        nearest to it; see `tests/integration/test_threshold_steps.py`."""

        threshold = float(numpy.float32(settings.REDUNDANCY_SIMILARITY_THRESHOLD))
        monkeypatch.setattr(settings, "REDUNDANCY_SIMILARITY_THRESHOLD", threshold)
        _, at = steps_around(threshold)
        ranked = [ranked_event("lead"), ranked_event("at")]
        vectors = {"evt-lead": unit(0), "evt-at": planted_exactly(at)}
        assert float(vectors["evt-at"] @ unit(0)) == threshold

        kept = recommend.diversify(ranked, vectors)

        assert [event.id for event in kept] == ["evt-lead"]

    def test_the_higher_ranked_of_two_repeats_is_the_one_kept(self) -> None:
        ranked = [ranked_event("near"), ranked_event("lead")]
        vectors = {"evt-lead": unit(0), "evt-near": planted(0.9)}

        kept = recommend.diversify(ranked, vectors)

        assert [event.id for event in kept] == ["evt-near"]

    def test_a_dropped_event_does_not_hide_others(self) -> None:
        # "second" repeats "first"; "third" is close to "second" only.
        ranked = [ranked_event("first"), ranked_event("second"), ranked_event("third")]

        vectors = {
            "evt-first": unit(0),
            "evt-second": planted(0.7, base=0, other=1),
            "evt-third": unit(1),
        }

        assert float(vectors["evt-second"] @ vectors["evt-third"]) > 0.66

        kept = recommend.diversify(ranked, vectors)

        assert [event.id for event in kept] == ["evt-first", "evt-third"]

    def test_an_event_without_a_vector_is_kept_and_hides_nothing(self) -> None:
        ranked = [ranked_event("blind"), ranked_event("a"), ranked_event("b")]
        vectors = {"evt-a": unit(0), "evt-b": unit(0)}

        kept = recommend.diversify(ranked, vectors)

        assert [event.id for event in kept] == ["evt-blind", "evt-a"]

    def test_events_beyond_the_pool_are_kept_as_they_are(self) -> None:
        pool = settings.DIVERSIFY_POOL_SIZE
        ranked = [ranked_event(f"e{index}") for index in range(pool + 2)]
        same = unit(3)

        vectors = {
            f"evt-e{pool - 1}": same,
            f"evt-e{pool}": same,
            f"evt-e{pool + 1}": same,
            "evt-e0": same,
        }

        kept = recommend.diversify(ranked, vectors)

        ids = [event.id for event in kept]
        assert f"evt-e{pool - 1}" not in ids
        assert ids[-2:] == [f"evt-e{pool}", f"evt-e{pool + 1}"]
        assert len(ids) == pool + 1

    def test_no_events(self) -> None:
        assert recommend.diversify([], {}) == []

    @given(
        cosines=st.lists(st.floats(-1, 1), min_size=0, max_size=12),
    )
    def test_result_is_an_ordered_subset_with_no_close_pair(
        self, cosines: list[float]
    ) -> None:
        ranked = [ranked_event(f"e{index}") for index in range(len(cosines))]

        vectors = {
            event.id: planted(cosine)
            for event, cosine in zip(ranked, cosines, strict=True)
        }

        kept = recommend.diversify(ranked, vectors)

        positions = [ranked.index(event) for event in kept]
        assert positions == sorted(positions)
        assert len(ranked) == 0 or kept[0] == ranked[0]

        for index, event in enumerate(kept):
            for other in kept[:index]:
                assert (
                    float(vectors[event.id] @ vectors[other.id])
                    < settings.REDUNDANCY_SIMILARITY_THRESHOLD
                )
