"""Example tests for the two helpers every later stage uses to read an event's items:
the engagement total and the items a placement picked. Both are short total functions,
so the cases are the classes of their inputs (missing parts, none picked, all picked).
"""

from app.models import Engagement
from app.models import ItemKind
from app.pipeline import _items
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item


class TestEngagementValue:
    def test_no_engagement_is_zero(self) -> None:
        assert _items.engagement_value(stored_item("a")) == 0

    def test_missing_counts_are_zero(self) -> None:
        item = stored_item("a", engagement=Engagement(likes=3))

        assert _items.engagement_value(item) == 3

    def test_all_four_counts_are_added(self) -> None:
        item = stored_item(
            "a", engagement=Engagement(likes=1, score=20, comments=300, shares=4000)
        )

        assert _items.engagement_value(item) == 4321


class TestChosenItems:
    def test_only_the_picked_items_in_event_order(self) -> None:
        first, second, third = (stored_item(name) for name in "abc")

        entry = placement(
            ranked_event("e", [first, second, third]), item_ids=[third.id, first.id]
        )

        assert _items.chosen_items(entry) == [first, third]

    def test_every_item_when_none_of_the_picked_is_left(self) -> None:
        first, second = stored_item("a"), stored_item("b")
        entry = placement(ranked_event("e", [first, second]), item_ids=["gone"])

        assert _items.chosen_items(entry) == [first, second]

    def test_no_items_at_all(self) -> None:
        entry = placement(ranked_event("e", []), item_ids=[])

        assert _items.chosen_items(entry) == []


class TestKindTables:
    def test_reports_come_before_voices(self) -> None:
        ordered = sorted(ItemKind, key=lambda kind: _items.KIND_ORDER[kind])

        assert ordered == [
            ItemKind.PRIMARY,
            ItemKind.MEDIA,
            ItemKind.COMMENTARY,
            ItemKind.DISCUSSION,
        ]

        assert frozenset({ItemKind.PRIMARY, ItemKind.MEDIA}) == _items.REPORT_KINDS
