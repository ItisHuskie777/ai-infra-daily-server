"""The cut of a category to its budget, case by case.

Written after mutation analysis: `select._cut` was new code from the fix of two
defects, and 24 of its mutants survived the tests that had found those defects. The
cases below fix the order in which entries leave a category: voices beyond the share
first, then reports, pinned threads never, and needed voices only when pinned threads
leave no other choice. The brief style is used: a budget of 10 and a share of 3."""

import pytest

from app.models import DigestEventPlacement
from app.models import DigestStyle
from app.models import ItemKind
from app.pipeline import select
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item
from tests.unit.pipeline.builders import thread

pytestmark = [pytest.mark.requirement("FR5.2"), pytest.mark.requirement("FR5.6")]


def _entry(name: str) -> DigestEventPlacement:
    """`r…` is a report, `v…` a voice and `p…` a report of a pinned thread."""

    kind = ItemKind.COMMENTARY if name.startswith("v") else ItemKind.MEDIA
    in_thread = thread(name, pinned=True) if name.startswith("p") else None

    return placement(
        ranked_event(
            name,
            [stored_item(name, source_id=f"src-{name}", kind=kind)],
            in_thread=in_thread,
        )
    )


def _cut(*names: str) -> list[str]:
    trimmed = select.trim_to_budget(
        [_entry(name) for name in names], style=DigestStyle.BRIEF
    )

    return [entry.event.id.removeprefix("evt-") for entry in trimmed]


def _numbered(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{index:02d}" for index in range(count)]


class TestCutToBudget:
    def test_voices_beyond_the_share_leave_before_any_report(self) -> None:
        kept = _cut(*_numbered("r", 8), *_numbered("v", 6))

        assert kept == [*_numbered("r", 7), "v00", "v01", "v02"]

    def test_a_needed_voice_at_the_end_stays_and_a_report_leaves(self) -> None:
        kept = _cut(*_numbered("r", 10), "v00")

        assert kept == [*_numbered("r", 9), "v00"]

    def test_needed_voices_in_the_middle_stay_where_they_are(self) -> None:
        kept = _cut("r00", "v00", "r01", "v01", "r02", "v02", *_numbered("x", 7))

        assert kept == ["r00", "v00", "r01", "v01", "r02", "v02", *_numbered("x", 4)]

    def test_pinned_threads_push_out_needed_voices_when_nothing_else_is_left(
        self,
    ) -> None:
        kept = _cut(*_numbered("p", 9), *_numbered("v", 4))

        assert kept == [*_numbered("p", 9), "v00"]

    def test_needed_voices_ahead_of_pinned_threads_leave_from_the_last_back(
        self,
    ) -> None:
        kept = _cut("v00", "v01", "v02", "v03", *_numbered("p", 9))

        assert kept == ["v00", *_numbered("p", 9)]

    def test_only_pinned_threads_may_take_a_category_past_its_budget(self) -> None:
        kept = _cut(*_numbered("p", 12))

        assert kept == _numbered("p", 12)

    def test_a_pinned_thread_at_the_front_stays_while_reports_leave(self) -> None:
        kept = _cut("p00", *_numbered("r", 12))

        assert kept == ["p00", *_numbered("r", 9)]

    def test_positions_are_renumbered_after_the_cut(self) -> None:
        trimmed = select.trim_to_budget(
            [_entry(name) for name in [*_numbered("r", 8), *_numbered("v", 6)]],
            style=DigestStyle.BRIEF,
        )

        assert [entry.position for entry in trimmed] == list(range(10))


class TestFreshEventsOrder:
    @pytest.mark.requirement("FR2.2")
    def test_an_event_with_nothing_new_does_not_hide_the_events_after_it(
        self,
    ) -> None:
        sent = stored_item("already-sent")
        fresh = stored_item("fresh")

        events = [
            ranked_event("old", [sent]),
            ranked_event("new", [fresh]),
        ]

        kept = select.fresh_events(events, {sent.id}, set())

        assert [event.id for event in kept] == ["evt-new"]

    @pytest.mark.requirement("FR2.2")
    def test_a_thin_follow_up_does_not_hide_the_events_after_it(self) -> None:
        """A story sent before that returns with one new discussion item is held back;
        the next event must still be looked at."""

        sent = stored_item("sent-report")
        repost = stored_item("one-new-comment", kind=ItemKind.DISCUSSION)
        fresh = stored_item("fresh")

        events = [
            ranked_event("follow-up", [sent, repost]),
            ranked_event("new", [fresh]),
        ]

        kept = select.fresh_events(events, {sent.id}, set())

        assert [event.id for event in kept] == ["evt-new"]


class TestDefaultSpare:
    def test_without_spare_a_category_gets_exactly_its_budget(self) -> None:
        ranked = [
            ranked_event(name, [stored_item(name, source_id=f"src-{name}")])
            for name in _numbered("r", 12)
        ]

        placements = select.select_for_digest(
            ranked,
            style=DigestStyle.BRIEF,
            already_sent_item_ids=set(),
            pinned_thread_ids=set(),
        )

        assert len(placements) == 10
