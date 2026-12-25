"""Pairwise combination, boundary values and properties for digest selection.

Selection has six interacting inputs (style, spare places, pinned threads, voice
candidates, forum-only events, events led by one source). Their full product is in the
hundreds, so `allpairspy` covers every pair of values and each case is checked against
the rules stated in FR5.2, FR5.6 and FR4.2. The counting rules sit on small integers
(3 forum events, 2 per source, 30 % of the limit), so each has a test on both sides of
its boundary with the exact expected order. Hypothesis then checks the invariants that
must hold for any ranking.
"""

import math
from collections import Counter
from datetime import timedelta

import pytest
from allpairspy import AllPairs
from hypothesis import given
from hypothesis import strategies as st

from app import settings
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import DigestStyle
from app.models import Engagement
from app.models import ItemKind
from app.models import RankedEvent
from app.models import Topic
from app.pipeline import select
from tests.unit.pipeline.builders import NOON
from tests.unit.pipeline.builders import event_with_items
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item
from tests.unit.pipeline.builders import thread

BUDGETS = {DigestStyle.BRIEF: 10, DigestStyle.BALANCED: 15, DigestStyle.DEEP: 20}


def report(name: str, *, source: str | None = None, score: float = 0.5) -> RankedEvent:
    """A media report; each one comes from its own source unless told otherwise."""

    return ranked_event(
        name, [stored_item(name, source_id=source or f"src-{name}")], score=score
    )


def voice(name: str) -> RankedEvent:
    return ranked_event(
        name, [stored_item(name, source_id=f"src-{name}", kind=ItemKind.COMMENTARY)]
    )


def forum(name: str) -> RankedEvent:
    return ranked_event(
        name, [stored_item(name, source_id=f"src-{name}", kind=ItemKind.DISCUSSION)]
    )


def pinned(name: str) -> RankedEvent:
    return ranked_event(
        name,
        [stored_item(name, source_id=f"src-{name}")],
        in_thread=thread(name, pinned=True),
    )


def chosen(
    ranked: list[RankedEvent],
    *,
    style: DigestStyle = DigestStyle.BRIEF,
    spare: int = 0,
    sent: set[str] | None = None,
    pinned_ids: set[str] | None = None,
) -> list[DigestEventPlacement]:
    return select.select_for_digest(
        ranked,
        style=style,
        already_sent_item_ids=sent or set(),
        pinned_thread_ids=pinned_ids or set(),
        spare=spare,
    )


def names(placements: list[DigestEventPlacement]) -> list[str]:
    return [entry.event.id.removeprefix("evt-") for entry in placements]


def has_voice(entry: DigestEventPlacement) -> bool:
    wanted = set(entry.item_ids)

    return any(
        item.kind is ItemKind.COMMENTARY
        for item in entry.event.items
        if item.id in wanted
    )


class TestSettingsUnderTest:
    """The expected values below are worked out from these settings."""

    def test_the_settings_the_tests_assume(self) -> None:
        assert settings.DIGEST_EVENTS_PER_CATEGORY == {
            "brief": 10,
            "balanced": 15,
            "deep": 20,
        }

        assert settings.INDIVIDUAL_VOICE_MIN_SHARE == 0.3
        assert settings.COMMUNITY_EVENTS_PER_CATEGORY == 3
        assert settings.EVENTS_PER_SOURCE_PER_CATEGORY == 2
        assert settings.MIN_RECOMMENDATION_SCORE == 0.05
        assert settings.FOLLOW_UP_MIN_NEW_ITEMS == 2


class TestSectionFor:
    @pytest.mark.requirement("FR5.6")
    @pytest.mark.parametrize(
        ("topic", "section"),
        [
            (Topic.MODELS, DigestSection.MODELS),
            (Topic.OPEN_SOURCE, DigestSection.MODELS),
            (Topic.TRAINING, DigestSection.MODELS),
            (Topic.RESEARCH, DigestSection.RESEARCH),
            (Topic.INFERENCE, DigestSection.INFRASTRUCTURE),
            (Topic.HARDWARE, DigestSection.INFRASTRUCTURE),
            (Topic.AGENTS, DigestSection.AGENTS),
            (Topic.TOOLING, DigestSection.AGENTS),
            (Topic.BUSINESS, DigestSection.BUSINESS),
            (Topic.PRODUCTS, DigestSection.BUSINESS),
            (Topic.POLICY, DigestSection.POLICY),
        ],
    )
    def test_each_topic_has_its_category(
        self, topic: Topic, section: DigestSection
    ) -> None:
        assert select.section_for([topic]) is section

    @pytest.mark.requirement("FR5.6")
    def test_every_topic_is_mapped(self) -> None:
        for topic in Topic:
            assert select.section_for([topic]) in DigestSection

    @pytest.mark.requirement("FR5.6")
    def test_no_topic_goes_to_other(self) -> None:
        assert select.section_for([]) is DigestSection.OTHER

    @pytest.mark.requirement("FR5.6")
    def test_the_first_topic_decides(self) -> None:
        assert select.section_for([Topic.POLICY, Topic.MODELS]) is DigestSection.POLICY
        assert select.section_for([Topic.MODELS, Topic.POLICY]) is DigestSection.MODELS


class TestTitleKey:
    @pytest.mark.parametrize(
        ("title", "key"),
        [
            ("GPT-6 Launches!", "gpt6launches"),
            ("  gpt 6   launches ", "gpt6launches"),
            ("", ""),
            ("?!...", ""),
            ("模型发布：新版本", "模型发布新版本"),  # noqa: RUF001
            ("Café Ünï 9", "caféünï9"),
        ],
    )
    def test_keeps_letters_and_digits_in_lower_case(self, title: str, key: str) -> None:
        assert select.title_key(title) == key

    @given(st.text())
    def test_is_idempotent_and_alphanumeric(self, title: str) -> None:
        key = select.title_key(title)

        assert select.title_key(key) == key
        assert all(character.isalnum() for character in key)


@pytest.mark.requirement("FR2.2")
class TestFreshEvents:
    def test_an_event_with_nothing_sent_is_kept_whole(self) -> None:
        event = event_with_items("a", [stored_item("a1"), stored_item("a2")])

        assert select.fresh_events([event], set(), set()) == [event]

    def test_an_event_with_everything_sent_is_dropped(self) -> None:
        items = [stored_item("a1"), stored_item("a2")]
        event = event_with_items("a", items)

        assert select.fresh_events([event], {item.id for item in items}, set()) == []

    def test_one_new_repost_does_not_bring_a_sent_story_back(self) -> None:
        old = stored_item("old")
        new = stored_item("new", kind=ItemKind.DISCUSSION)
        event = event_with_items("a", [old, new])

        assert select.fresh_events([event], {old.id}, set()) == []

    def test_one_new_commentary_does_not_bring_a_sent_story_back(self) -> None:
        old = stored_item("old")
        new = stored_item("new", kind=ItemKind.COMMENTARY)
        event = event_with_items("a", [old, new])

        assert select.fresh_events([event], {old.id}, set()) == []

    def test_two_new_items_bring_a_sent_story_back_with_only_the_new_ones(
        self,
    ) -> None:
        old = stored_item("old")

        new = [
            stored_item("n1", kind=ItemKind.DISCUSSION),
            stored_item("n2", kind=ItemKind.COMMENTARY),
        ]

        event = event_with_items("a", [old, *new])

        fresh = select.fresh_events([event], {old.id}, set())

        assert [entry.id for entry in fresh] == ["evt-a"]
        assert fresh[0].items == tuple(new)

    @pytest.mark.parametrize("kind", [ItemKind.PRIMARY, ItemKind.MEDIA])
    def test_one_new_report_brings_a_sent_story_back(self, kind: ItemKind) -> None:
        old = stored_item("old")
        new = stored_item("new", kind=kind)
        event = event_with_items("a", [old, new])

        fresh = select.fresh_events([event], {old.id}, set())

        assert [entry.items for entry in fresh] == [(new,)]

    def test_an_item_whose_headline_was_sent_counts_as_sent(self) -> None:
        repost = stored_item("r", title="GPT-6 launches")
        event = event_with_items("a", [repost])

        assert select.fresh_events([event], set(), {"gpt6launches"}) == []

    def test_a_single_new_discussion_of_an_unsent_event_is_kept(self) -> None:
        only = stored_item("only", kind=ItemKind.DISCUSSION)
        event = event_with_items("a", [only])

        assert select.fresh_events([event], set(), set()) == [event]

    def test_order_of_events_is_kept(self) -> None:
        events = [event_with_items(name, [stored_item(name)]) for name in "cab"]

        fresh = select.fresh_events(events, set(), set())

        assert [event.id for event in fresh] == ["evt-c", "evt-a", "evt-b"]

    @given(
        sizes=st.lists(st.integers(1, 4), min_size=0, max_size=6),
        data=st.data(),
    )
    def test_no_sent_item_survives_and_no_event_is_empty(
        self, sizes: list[int], data: st.DataObject
    ) -> None:
        events = [
            event_with_items(
                f"e{index}",
                [
                    stored_item(
                        f"e{index}-{member}",
                        kind=data.draw(st.sampled_from(list(ItemKind))),
                    )
                    for member in range(size)
                ],
            )
            for index, size in enumerate(sizes)
        ]

        every_id = [item.id for event in events for item in event.items]

        sent = (
            set(data.draw(st.lists(st.sampled_from(every_id), unique=True)))
            if every_id
            else set()
        )

        fresh = select.fresh_events(events, sent, set())

        originals = {event.id: event for event in events}

        for event in fresh:
            assert len(event.items) > 0
            assert all(item.id not in sent for item in event.items)
            assert set(event.items) <= set(originals[event.id].items)


class TestItemOrderInsideAnEvent:
    def test_reports_lead_then_engagement_then_age(self) -> None:
        quiet = stored_item("quiet", kind=ItemKind.MEDIA)

        loud = stored_item(
            "loud", kind=ItemKind.MEDIA, engagement=Engagement(likes=5, comments=1)
        )

        older = stored_item(
            "older", kind=ItemKind.DISCUSSION, published_at=NOON - timedelta(hours=2)
        )

        newer = stored_item("newer", kind=ItemKind.DISCUSSION)
        primary = stored_item("primary", kind=ItemKind.PRIMARY)
        comment = stored_item("comment", kind=ItemKind.COMMENTARY)
        event = ranked_event("a", [newer, comment, quiet, older, loud, primary])

        [entry] = chosen([event])

        assert entry.item_ids == tuple(
            item.id for item in (primary, loud, quiet, comment, older, newer)
        )


@pytest.mark.requirement("FR2.2")
class TestAlreadySentItems:
    def test_sent_items_are_left_out_of_the_placement(self) -> None:
        old, new = stored_item("old"), stored_item("new")

        [entry] = chosen([ranked_event("a", [old, new])], sent={old.id})

        assert entry.item_ids == (new.id,)

    def test_an_event_with_nothing_new_is_dropped(self) -> None:
        old = stored_item("old")

        assert chosen([ranked_event("a", [old]), report("b")], sent={old.id}) == [
            placement(report("b"))
        ]


class TestMinimumScore:
    def test_the_minimum_score_is_kept_and_anything_below_is_dropped(self) -> None:
        ranked = [report("at", score=0.05), report("below", score=0.0499)]

        assert names(chosen(ranked)) == ["at"]


@pytest.mark.requirement("FR5.6")
class TestCategoryBudget:
    @pytest.mark.parametrize("style", list(DigestStyle))
    @pytest.mark.parametrize("spare", [0, 4])
    def test_a_category_takes_budget_plus_spare_in_rank_order(
        self, style: DigestStyle, spare: int
    ) -> None:
        limit = BUDGETS[style] + spare
        ranked = [report(f"r{index:02d}") for index in range(limit + 3)]

        placements = chosen(ranked, style=style, spare=spare)

        assert names(placements) == [f"r{index:02d}" for index in range(limit)]
        assert [entry.position for entry in placements] == list(range(limit))

    def test_one_full_category_takes_nothing_from_another(self) -> None:
        models = [report(f"m{index:02d}") for index in range(12)]

        policy = [
            ranked_event(f"p{index}", topics=[Topic.POLICY]) for index in range(2)
        ]

        # The policy events rank below every model event.
        placements = chosen([*models, *policy])

        by_section = Counter(entry.section for entry in placements)

        assert by_section == {DigestSection.MODELS: 10, DigestSection.POLICY: 2}

        assert [
            entry.position
            for entry in placements
            if entry.section is DigestSection.POLICY
        ] == [0, 1]

    def test_a_category_with_less_news_shows_what_it_has(self) -> None:
        assert names(chosen([report("a"), report("b")])) == ["a", "b"]

    def test_no_events_gives_no_placements(self) -> None:
        assert chosen([]) == []


class TestVariety:
    def test_three_forum_only_events_lead_and_the_fourth_moves_back(self) -> None:
        ranked = [forum("f1"), forum("f2"), forum("f3"), forum("f4"), report("r1")]

        assert names(chosen(ranked)) == ["f1", "f2", "f3", "r1", "f4"]

    def test_three_forum_only_events_are_not_reordered(self) -> None:
        ranked = [forum("f1"), forum("f2"), forum("f3"), report("r1")]

        assert names(chosen(ranked)) == ["f1", "f2", "f3", "r1"]

    def test_overflow_forum_events_never_push_out_a_report(self) -> None:
        forums = [forum(f"f{index:02d}") for index in range(12)]
        reports = [report(f"r{index}") for index in range(3)]

        placements = chosen([*forums, *reports])

        assert names(placements) == [
            "f00",
            "f01",
            "f02",
            "r0",
            "r1",
            "r2",
            "f03",
            "f04",
            "f05",
            "f06",
        ]

    def test_an_event_with_one_report_is_not_forum_only(self) -> None:
        mixed = [
            ranked_event(
                f"x{index}",
                [
                    stored_item(
                        f"x{index}d", source_id=f"d{index}", kind=ItemKind.DISCUSSION
                    ),
                    stored_item(f"x{index}m", source_id=f"m{index}"),
                ],
            )
            for index in range(5)
        ]

        assert names(chosen([*mixed, report("r")])) == [
            "x0",
            "x1",
            "x2",
            "x3",
            "x4",
            "r",
        ]

    def test_two_events_led_by_one_source_stay_and_the_third_moves_back(self) -> None:
        ranked = [
            report("a1", source="alpha"),
            report("a2", source="alpha"),
            report("a3", source="alpha"),
            report("b1", source="beta"),
        ]

        assert names(chosen(ranked)) == ["a1", "a2", "b1", "a3"]

    def test_two_events_led_by_one_source_are_not_reordered(self) -> None:
        ranked = [
            report("a1", source="alpha"),
            report("a2", source="alpha"),
            report("b1", source="beta"),
        ]

        assert names(chosen(ranked)) == ["a1", "a2", "b1"]

    def test_the_leading_item_decides_the_source(self) -> None:
        # Each event leads with its primary item, from a source of its own; the
        # shared source only supplies discussion.
        ranked = [
            ranked_event(
                f"e{index}",
                [
                    stored_item(
                        f"e{index}d", source_id="shared", kind=ItemKind.DISCUSSION
                    ),
                    stored_item(
                        f"e{index}p", source_id=f"own{index}", kind=ItemKind.PRIMARY
                    ),
                ],
            )
            for index in range(4)
        ]

        assert names(chosen(ranked)) == ["e0", "e1", "e2", "e3"]

    def test_variety_is_counted_per_category(self) -> None:
        models = [forum(f"m{index}") for index in range(3)]

        policy = [
            ranked_event(
                f"p{index}",
                [
                    stored_item(
                        f"p{index}", source_id=f"p{index}", kind=ItemKind.DISCUSSION
                    )
                ],
                topics=[Topic.POLICY],
            )
            for index in range(3)
        ]

        placements = chosen([*models, *policy, report("r")])

        assert names(placements) == ["m0", "m1", "m2", "r", "p0", "p1", "p2"]


@pytest.mark.requirement("FR5.2")
class TestVoiceShare:
    """With a limit of 10 the minimum is ceil(0.3 * 10) = 3 voice events."""

    def test_voice_events_below_the_cut_replace_the_lowest_reports(self) -> None:
        reports = [report(f"r{index}") for index in range(10)]
        voices = [voice(f"v{index}") for index in range(4)]

        placements = chosen([*reports, *voices])

        assert names(placements) == [
            "r0",
            "r1",
            "r2",
            "r3",
            "r4",
            "r5",
            "r6",
            "v0",
            "v1",
            "v2",
        ]

    def test_only_the_missing_number_is_swapped_in(self) -> None:
        ranked = [
            voice("v0"),
            voice("v1"),
            *(report(f"r{index}") for index in range(8)),
            voice("v2"),
            voice("v3"),
        ]

        placements = chosen(ranked)

        assert names(placements) == [
            "v0",
            "v1",
            "r0",
            "r1",
            "r2",
            "r3",
            "r4",
            "r5",
            "r6",
            "v2",
        ]

    def test_nothing_is_swapped_when_the_share_is_met(self) -> None:
        ranked = [
            voice("v0"),
            voice("v1"),
            voice("v2"),
            *(report(f"r{index}") for index in range(7)),
            voice("v3"),
        ]

        assert names(chosen(ranked)) == [
            "v0",
            "v1",
            "v2",
            *(f"r{index}" for index in range(7)),
        ]

    def test_fewer_voice_events_than_the_share_are_all_taken(self) -> None:
        ranked = [*(report(f"r{index}") for index in range(10)), voice("v0")]

        placements = chosen(ranked)

        assert names(placements)[-1] == "v0"
        assert sum(has_voice(entry) for entry in placements) == 1

    def test_no_voice_events_leaves_the_ranking_alone(self) -> None:
        ranked = [report(f"r{index:02d}") for index in range(12)]

        assert names(chosen(ranked)) == [f"r{index:02d}" for index in range(10)]

    @pytest.mark.parametrize(
        ("style", "spare", "minimum"),
        [
            (DigestStyle.BRIEF, 0, 3),
            (DigestStyle.BRIEF, 4, 5),
            (DigestStyle.BALANCED, 0, 5),
            (DigestStyle.BALANCED, 4, 6),
            (DigestStyle.DEEP, 0, 6),
            (DigestStyle.DEEP, 4, 8),
        ],
    )
    def test_the_minimum_is_the_share_of_the_limit_rounded_up(
        self, style: DigestStyle, spare: int, minimum: int
    ) -> None:
        limit = BUDGETS[style] + spare

        ranked = [
            *(report(f"r{index:02d}") for index in range(limit)),
            *(voice(f"v{index:02d}") for index in range(limit)),
        ]

        placements = chosen(ranked, style=style, spare=spare)

        assert len(placements) == limit
        assert sum(has_voice(entry) for entry in placements) == minimum

    def test_a_sent_commentary_item_does_not_count_as_voice(self) -> None:
        sent_voice = stored_item("sv", kind=ItemKind.COMMENTARY)
        mixed = ranked_event("m0", [stored_item("m0"), sent_voice])
        ranked = [*(report(f"r{index}") for index in range(10)), mixed, voice("v0")]

        placements = chosen(ranked, sent={sent_voice.id})

        assert "m0" not in names(placements)
        assert "v0" in names(placements)

    def test_the_share_still_holds_after_the_cut_to_the_budget(self) -> None:
        ranked = [
            *(report(f"r{index:02d}") for index in range(19)),
            *(voice(f"v{index}") for index in range(6)),
        ]

        selected = chosen(
            ranked,
            style=DigestStyle.BALANCED,
            spare=settings.EDITOR_SPARE_PER_CATEGORY,
        )

        final = select.trim_to_budget(selected, style=DigestStyle.BALANCED)

        assert len(final) == 15
        assert sum(has_voice(entry) for entry in final) >= math.ceil(15 * 0.3)


@pytest.mark.requirement("FR4.2")
class TestPinnedThreads:
    def test_a_pinned_thread_below_the_cut_is_kept(self) -> None:
        ranked = [*(report(f"r{index:02d}") for index in range(12)), pinned("p")]

        placements = chosen(ranked)

        assert names(placements) == [*(f"r{index:02d}" for index in range(9)), "p"]

    def test_a_thread_named_in_the_pinned_ids_is_kept(self) -> None:
        followed = ranked_event(
            "p", [stored_item("p", source_id="src-p")], in_thread=thread("p")
        )

        ranked = [*(report(f"r{index:02d}") for index in range(12)), followed]

        assert "p" not in names(chosen(ranked))
        assert names(chosen(ranked, pinned_ids={"thr-p"}))[-1] == "p"

    def test_an_event_without_a_thread_is_never_pinned(self) -> None:
        ranked = [*(report(f"r{index:02d}") for index in range(12)), report("z")]

        assert "z" not in names(chosen(ranked, pinned_ids={"thr-z"}))

    def test_more_pinned_threads_than_the_limit_are_all_kept(self) -> None:
        ranked = [
            report("top"),
            *(pinned(f"p{index:02d}") for index in range(12)),
        ]

        placements = chosen(ranked)

        assert names(placements) == [f"p{index:02d}" for index in range(12)]

    def test_exactly_the_limit_of_pinned_threads_leaves_no_other_place(self) -> None:
        ranked = [report("top"), *(pinned(f"p{index:02d}") for index in range(10))]

        assert names(chosen(ranked)) == [f"p{index:02d}" for index in range(10)]

    def test_a_pinned_voice_event_counts_towards_the_share(self) -> None:
        pinned_voice = ranked_event(
            "pv",
            [stored_item("pv", source_id="src-pv", kind=ItemKind.COMMENTARY)],
            in_thread=thread("pv", pinned=True),
        )

        ranked = [
            pinned_voice,
            *(report(f"r{index:02d}") for index in range(10)),
            *(voice(f"v{index}") for index in range(3)),
        ]

        placements = chosen(ranked)

        assert names(placements) == [
            "pv",
            *(f"r{index:02d}" for index in range(7)),
            "v0",
            "v1",
        ]

    def test_a_pinned_thread_survives_the_cut_to_the_budget(self) -> None:
        ranked = [*(report(f"r{index:02d}") for index in range(30)), pinned("p")]

        selected = chosen(
            ranked,
            style=DigestStyle.BALANCED,
            spare=settings.EDITOR_SPARE_PER_CATEGORY,
        )

        assert "p" in names(selected)

        final = select.trim_to_budget(selected, style=DigestStyle.BALANCED)

        assert "p" in names(final)


@pytest.mark.requirement("FR5.6")
class TestTrimToBudget:
    @pytest.mark.parametrize("style", list(DigestStyle))
    def test_cuts_each_category_at_the_budget(self, style: DigestStyle) -> None:
        budget = BUDGETS[style]
        ranked = [report(f"r{index:02d}") for index in range(budget + 4)]
        selected = chosen(ranked, style=style, spare=4)
        assert len(selected) == budget + 4

        trimmed = select.trim_to_budget(selected, style=style)

        assert trimmed == selected[:budget]

    def test_exactly_the_budget_is_left_alone(self) -> None:
        selected = chosen([report(f"r{index}") for index in range(10)])

        assert select.trim_to_budget(selected, style=DigestStyle.BRIEF) == selected

    def test_positions_are_renumbered_after_entries_were_removed(self) -> None:
        selected = chosen([report(f"r{index}") for index in range(5)])
        thinned = [selected[0], selected[2], selected[4]]

        trimmed = select.trim_to_budget(thinned, style=DigestStyle.BRIEF)

        assert names(trimmed) == ["r0", "r2", "r4"]
        assert [entry.position for entry in trimmed] == [0, 1, 2]

    def test_categories_are_counted_separately(self) -> None:
        models = [placement(report(f"m{index:02d}")) for index in range(11)]

        policy = [
            placement(report(f"p{index:02d}"), section=DigestSection.POLICY)
            for index in range(11)
        ]

        mixed = [entry for pair in zip(models, policy, strict=True) for entry in pair]

        trimmed = select.trim_to_budget(mixed, style=DigestStyle.BRIEF)

        assert Counter(entry.section for entry in trimmed) == {
            DigestSection.MODELS: 10,
            DigestSection.POLICY: 10,
        }

        assert "m10" not in names(trimmed)
        assert "p10" not in names(trimmed)

    def test_empty_stays_empty(self) -> None:
        assert select.trim_to_budget([], style=DigestStyle.DEEP) == []


PAIRWISE_PARAMETERS = [
    list(DigestStyle),
    [0, 4],
    ["none", "two", "over_limit"],
    ["none", "below_share", "plenty"],
    [2, 3, 5],
    [1, 2, 4],
]


def pairwise_ranking(
    *,
    style: DigestStyle,
    spare: int,
    pinned_case: str,
    voice_case: str,
    forum_count: int,
    same_source_count: int,
) -> list[RankedEvent]:
    """One category. Reports fill the limit, forum-only and same-source events sit at
    the top of the ranking where the variety rule sees them, voice and pinned events
    sit below the cut."""

    limit = BUDGETS[style] + spare
    pinned_count = {"none": 0, "two": 2, "over_limit": limit + 2}[pinned_case]
    voice_count = {"none": 0, "below_share": 2, "plenty": limit}[voice_case]

    return [
        *(forum(f"forum{index}") for index in range(forum_count)),
        *(
            report(f"same{index}", source="shared")
            for index in range(same_source_count)
        ),
        *(report(f"report{index:02d}") for index in range(limit)),
        *(voice(f"voice{index:02d}") for index in range(voice_count)),
        *(pinned(f"pinned{index:02d}") for index in range(pinned_count)),
    ]


class TestPairwiseCombinations:
    @pytest.mark.requirement("FR5.2")
    @pytest.mark.requirement("FR5.6")
    @pytest.mark.requirement("FR4.2")
    @pytest.mark.parametrize(
        ("style", "spare", "pinned_case", "voice_case", "forums", "same_source"),
        [tuple(case) for case in AllPairs(PAIRWISE_PARAMETERS)],
    )
    def test_every_pair_of_selection_inputs(
        self,
        *,
        style: DigestStyle,
        spare: int,
        pinned_case: str,
        voice_case: str,
        forums: int,
        same_source: int,
    ) -> None:
        limit = BUDGETS[style] + spare

        ranked = pairwise_ranking(
            style=style,
            spare=spare,
            pinned_case=pinned_case,
            voice_case=voice_case,
            forum_count=forums,
            same_source_count=same_source,
        )

        pinned_total = sum(event.thread is not None for event in ranked)

        voice_total = sum(
            event.items[0].kind is ItemKind.COMMENTARY for event in ranked
        )

        placements = chosen(ranked, style=style, spare=spare)
        picked = names(placements)

        # FR5.6: the limit holds unless pinned threads alone exceed it.
        assert len(placements) == max(limit, pinned_total)
        assert [entry.position for entry in placements] == list(range(len(picked)))
        assert len(set(picked)) == len(picked)
        # FR4.2: every pinned thread is in.
        assert sum(name.startswith("pinned") for name in picked) == pinned_total
        # FR5.2: the share is met when enough voice events exist and places are left.
        places_for_others = max(0, limit - pinned_total)
        expected_voice = min(math.ceil(limit * 0.3), voice_total, places_for_others)
        assert sum(has_voice(entry) for entry in placements) == expected_voice

        # Variety: forum-only events past the third and events of one source past
        # the second come after everything else that was selected.
        overflow = {f"forum{index}" for index in range(3, forums)} | {
            f"same{index}" for index in range(2, same_source)
        }

        flags = [name in overflow for name in picked]
        assert flags == sorted(flags)

        # Preferred events keep their rank order.
        preferred = [
            name
            for name in picked
            if name in {"forum0", "forum1", "forum2", "same0", "same1"}
        ]

        assert preferred == sorted(preferred, key=lambda name: (name[0] != "f", name))


@st.composite
def rankings(draw: st.DrawFn) -> tuple[list[RankedEvent], set[str], set[str]]:
    # With at most 40 events no section ever held more than its limit in the cases of
    # a push, so the cut was never part of this property. One case in four is large.
    count = draw(st.one_of(*[st.integers(0, 40)] * 3, st.integers(60, 100)))
    events: list[RankedEvent] = []
    sent: set[str] = set()

    for index in range(count):
        kinds = draw(st.lists(st.sampled_from(list(ItemKind)), min_size=1, max_size=3))

        items = [
            stored_item(
                f"e{index}-{member}",
                source_id=draw(st.sampled_from(["alpha", "beta", "gamma", "delta"])),
                kind=kind,
            )
            for member, kind in enumerate(kinds)
        ]

        sent.update(item.id for item in items if draw(st.integers(0, 4)) == 0)

        in_thread = draw(
            st.sampled_from([None, "plain", "pinned", "listed"]),
        )

        events.append(
            ranked_event(
                f"e{index}",
                items,
                score=draw(st.sampled_from([0.0, 0.04, 0.05, 0.3, 0.9])),
                topics=draw(
                    st.sampled_from([(), (Topic.MODELS,), (Topic.POLICY, Topic.MODELS)])
                ),
                in_thread=None
                if in_thread is None
                else thread(f"e{index}", pinned=in_thread == "pinned"),
            )
        )

    listed = {
        event.thread.id
        for event in events
        if event.thread is not None and draw(st.booleans())
    }

    return events, sent, listed


styles = st.sampled_from(list(DigestStyle))


class TestSelectionProperties:
    @pytest.mark.requirement("FR2.2")
    @pytest.mark.requirement("FR5.6")
    @pytest.mark.requirement("FR4.2")
    @given(case=rankings(), style=styles, spare=st.integers(0, 4))
    def test_invariants_of_any_selection(
        self,
        case: tuple[list[RankedEvent], set[str], set[str]],
        style: DigestStyle,
        spare: int,
    ) -> None:
        ranked, sent, listed = case
        limit = BUDGETS[style] + spare

        placements = select.select_for_digest(
            ranked,
            style=style,
            already_sent_item_ids=sent,
            pinned_thread_ids=listed,
            spare=spare,
        )

        by_id = {event.id: event for event in ranked}
        rank = {event.id: index for index, event in enumerate(ranked)}
        picked = [entry.event.id for entry in placements]
        assert len(set(picked)) == len(picked)

        for entry in placements:
            source = by_id[entry.event.id]
            assert entry.event == source
            assert source.relevance_score >= settings.MIN_RECOMMENDATION_SCORE
            assert entry.section is select.section_for(source.topics)
            assert len(entry.item_ids) > 0

            assert set(entry.item_ids) == {
                item.id for item in source.items if item.id not in sent
            }

        def is_pinned(event: RankedEvent) -> bool:
            return event.thread is not None and (
                event.thread.pinned or event.thread.id in listed
            )

        eligible = [
            event
            for event in ranked
            if event.relevance_score >= settings.MIN_RECOMMENDATION_SCORE
            and any(item.id not in sent for item in event.items)
        ]

        for section in DigestSection:
            members = [entry for entry in placements if entry.section is section]

            candidates = [
                event
                for event in eligible
                if select.section_for(event.topics) is section
            ]

            pinned_here = [event for event in candidates if is_pinned(event)]

            assert [entry.position for entry in members] == list(range(len(members)))
            assert len(members) == min(len(candidates), max(limit, len(pinned_here)))

            assert {event.id for event in pinned_here} <= {
                entry.event.id for entry in members
            }

        # A category that fits within the limit comes out in rank order, complete.
        for section in DigestSection:
            candidates = [
                event.id
                for event in eligible
                if select.section_for(event.topics) is section
            ]

            if len(candidates) <= limit:  # smell: larger sections are cut, above
                members = {
                    entry.event.id for entry in placements if entry.section is section
                }

                assert members == set(candidates)

        assert all(event_id in rank for event_id in picked)

    @pytest.mark.requirement("FR5.6")
    @given(case=rankings(), style=styles, spare=st.integers(0, 4))
    def test_trim_is_within_budget_ordered_and_idempotent(
        self,
        case: tuple[list[RankedEvent], set[str], set[str]],
        style: DigestStyle,
        spare: int,
    ) -> None:
        ranked, sent, listed = case

        selected = select.select_for_digest(
            ranked,
            style=style,
            already_sent_item_ids=sent,
            pinned_thread_ids=listed,
            spare=spare,
        )

        trimmed = select.trim_to_budget(selected, style=style)

        assert select.trim_to_budget(trimmed, style=style) == trimmed
        kept = iter(entry.event.id for entry in selected)
        assert all(entry.event.id in kept for entry in trimmed)

        for section in DigestSection:
            before = [entry for entry in selected if entry.section is section]
            after = [entry for entry in trimmed if entry.section is section]

            # The cut is no longer a plain prefix: since the fix of D14 and D15 it
            # passes over pinned threads and the voices the share needs. This property
            # asserted a prefix until the first nightly run on GitHub found a case
            # with a voice ranked just outside the budget (2,000 cases; the 50 fixed
            # cases of the fast profile hold none).
            pinned = [
                entry.event.id
                for entry in before
                if entry.event.thread is not None and entry.event.thread.pinned
            ]

            kept_ids = [entry.event.id for entry in after]
            order = iter(entry.event.id for entry in before)

            assert all(event_id in order for event_id in kept_ids)
            assert set(pinned) <= set(kept_ids)
            assert len(after) == min(len(before), max(BUDGETS[style], len(pinned)))
            assert [entry.position for entry in after] == list(range(len(after)))

            # smell: an implication; the gate checks that its body runs
            if not pinned and not any(
                item.kind is ItemKind.COMMENTARY
                for entry in before
                for item in entry.event.items
            ):
                assert kept_ids == [
                    entry.event.id for entry in before[: BUDGETS[style]]
                ]
