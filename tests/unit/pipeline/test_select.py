"""The parts of the selection that the edition is stocked by: the category of an event,
the order of its items, and the best events of each category with their share of
individual voices (FR5.2). What one reader gets is in
`tests/unit/delivery/test_choice.py`."""

import math
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import settings
from app.models import DigestEventPlacement
from app.models import DigestSection
from app.models import Engagement
from app.models import ItemKind
from app.models import RankedEvent
from app.models import Topic
from app.pipeline import select
from tests.unit.pipeline.builders import NOON
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item


def report(name: str) -> RankedEvent:
    return ranked_event(name, [stored_item(name, source_id=f"src-{name}")])


def voice(name: str) -> RankedEvent:
    return ranked_event(
        name, [stored_item(name, source_id=f"src-{name}", kind=ItemKind.COMMENTARY)]
    )


def best(ranked: list[RankedEvent], *, limit: int = 10) -> list[DigestEventPlacement]:
    """Every event of these tests is in one category."""

    (placements,) = select.best_of_sections(ranked, limit=limit).values()

    return placements


def names(placements: list[DigestEventPlacement]) -> list[str]:
    return [entry.event.id.removeprefix("evt-") for entry in placements]


def has_voice(entry: DigestEventPlacement) -> bool:
    return any(item.kind is ItemKind.COMMENTARY for item in entry.event.items)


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

        [entry] = best([event])

        assert entry.item_ids == tuple(
            item.id for item in (primary, loud, quiet, comment, older, newer)
        )


class TestReordered:
    def test_only_the_items_of_the_entry_are_put_in_order(self) -> None:
        voice_item = stored_item("voice", kind=ItemKind.COMMENTARY)
        media = stored_item("media", kind=ItemKind.MEDIA)
        left_out = stored_item("primary", kind=ItemKind.PRIMARY)

        entry = placement(
            ranked_event("a", [voice_item, media, left_out]),
            item_ids=[voice_item.id, media.id],
        )

        assert select.reordered(entry).item_ids == (media.id, voice_item.id)


@pytest.mark.requirement("FR5.2")
class TestVoiceShare:
    """With a limit of 10 the minimum is ceil(0.3 * 10) = 3 voice events."""

    def test_voice_events_below_the_cut_replace_the_lowest_reports(self) -> None:
        reports = [report(f"r{index}") for index in range(10)]
        voices = [voice(f"v{index}") for index in range(4)]

        placements = best([*reports, *voices])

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

        placements = best(ranked)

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

        assert names(best(ranked)) == [
            "v0",
            "v1",
            "v2",
            *(f"r{index}" for index in range(7)),
        ]

    def test_fewer_voice_events_than_the_share_are_all_taken(self) -> None:
        ranked = [*(report(f"r{index}") for index in range(10)), voice("v0")]

        placements = best(ranked)

        assert names(placements)[-1] == "v0"
        assert sum(has_voice(entry) for entry in placements) == 1

    def test_no_voice_events_leaves_the_ranking_alone(self) -> None:
        ranked = [report(f"r{index:02d}") for index in range(12)]

        assert names(best(ranked)) == [f"r{index:02d}" for index in range(10)]

    @pytest.mark.parametrize(
        ("limit", "minimum"), [(1, 1), (3, 1), (4, 2), (10, 3), (15, 5), (60, 18)]
    )
    def test_the_minimum_is_the_share_of_the_limit_rounded_up(
        self, limit: int, minimum: int
    ) -> None:
        ranked = [
            *(report(f"r{index:02d}") for index in range(limit)),
            *(voice(f"v{index:02d}") for index in range(limit)),
        ]

        placements = best(ranked, limit=limit)

        assert len(placements) == limit
        assert sum(has_voice(entry) for entry in placements) == minimum


@st.composite
def rankings(draw: st.DrawFn) -> list[RankedEvent]:
    kinds = st.lists(st.sampled_from(list(ItemKind)), min_size=1, max_size=3)
    topics = st.sampled_from([(), (Topic.MODELS,), (Topic.POLICY, Topic.MODELS)])

    return [
        ranked_event(
            f"e{index}",
            [
                stored_item(f"e{index}-{member}", kind=kind)
                for member, kind in enumerate(draw(kinds))
            ],
            topics=draw(topics),
        )
        for index in range(draw(st.integers(0, 40)))
    ]


class TestSelectionProperties:
    @pytest.mark.requirement("FR5.6")
    @given(ranked=rankings(), limit=st.integers(1, 20))
    def test_invariants_of_any_stock(
        self, ranked: list[RankedEvent], limit: int
    ) -> None:
        stock = select.best_of_sections(ranked, limit=limit)

        for section in DigestSection:
            candidates = [
                event for event in ranked if select.section_for(event.topics) is section
            ]

            entries = stock.get(section, [])
            order = iter(event.id for event in candidates)
            voices = sum(has_voice(entry) for entry in entries)

            available = sum(
                any(item.kind is ItemKind.COMMENTARY for item in event.items)
                for event in candidates
            )

            assert len(entries) == min(limit, len(candidates))
            assert all(entry.section is section for entry in entries)
            assert all(entry.event.id in order for entry in entries)

            assert voices >= min(
                available, math.ceil(limit * settings.INDIVIDUAL_VOICE_MIN_SHARE)
            )
