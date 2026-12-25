"""The editor's plan, group by group.

Written after mutation analysis of `edit.apply_plan`: replacing the `continue` that
skips an unusable group by `break` survived, because no test had a usable group after
an unusable one. A sloppy first group must not cost the groups behind it."""

import pytest

from app.models import DigestEventPlacement
from app.pipeline import edit
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
from tests.unit.pipeline.builders import stored_item

pytestmark = pytest.mark.requirement("QA5")


def _placements(count: int) -> list[DigestEventPlacement]:
    return [
        placement(
            ranked_event(
                f"e{index}",
                [stored_item(f"e{index}", source_id=f"src-{index}")],
                score=1.0 - index / 10,
            ),
            position=index,
        )
        for index in range(count)
    ]


def _names(placements: list[DigestEventPlacement]) -> list[str]:
    return [entry.event.id for entry in placements]


class TestGroupsAfterASkippedGroup:
    def test_a_group_of_one_does_not_stop_the_next_group(self) -> None:
        merged = edit.apply_plan(_placements(4), [[0], [1, 2]], [])

        assert _names(merged) == ["evt-e0", "evt-e1", "evt-e3"]
        assert len(merged[1].item_ids) == 2

    def test_an_out_of_range_group_does_not_stop_the_next_group(self) -> None:
        merged = edit.apply_plan(_placements(4), [[7, 9], [2, 3]], [])

        assert _names(merged) == ["evt-e0", "evt-e1", "evt-e2"]
        assert len(merged[2].item_ids) == 2

    def test_a_group_that_reuses_a_merged_story_does_not_stop_the_next_group(
        self,
    ) -> None:
        merged = edit.apply_plan(_placements(5), [[0, 1], [0, 2], [3, 4]], [])

        assert _names(merged) == ["evt-e0", "evt-e2", "evt-e3"]
        assert len(merged[0].item_ids) == 2
        assert len(merged[2].item_ids) == 2

    def test_the_story_kept_from_a_group_is_the_one_with_the_highest_score(
        self,
    ) -> None:
        merged = edit.apply_plan(_placements(3), [[2, 1]], [])

        assert _names(merged) == ["evt-e0", "evt-e1"]
