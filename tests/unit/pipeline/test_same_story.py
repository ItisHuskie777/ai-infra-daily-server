import pytest

from app import settings
from app.pipeline import same_story
from app.vectors import Vector
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit

_ALIKE = {f"a{number}": unit(0) for number in range(8)}
_VECTORS: dict[str, Vector] = {**_ALIKE, "b": unit(2), "c": unit(3)}


class TestPlausibleGroups:
    @pytest.mark.parametrize(
        ("group", "kept"),
        [
            (["a0", "a1"], (("a0", "a1"),)),
            (["b", "a0", "a1"], (("a0", "a1"),)),
            (["a0", "b"], ()),
            (["b", "c", "a0"], ()),
            (["a0", "a0"], ()),
            (["a0", "without-vector"], ()),
            ([], ()),
        ],
    )
    def test_only_members_that_are_alike_stay_together(
        self, group: list[str], kept: tuple[tuple[str, ...], ...]
    ) -> None:
        assert same_story.plausible_groups([group], _VECTORS) == kept

    def test_a_group_over_the_limit_is_refused_whole(self) -> None:
        largest = list(_ALIKE)[: same_story.MAX_GROUP_SIZE]
        too_large = list(_ALIKE)[: same_story.MAX_GROUP_SIZE + 1]

        assert same_story.plausible_groups([largest], _VECTORS) == (tuple(largest),)
        assert same_story.plausible_groups([too_large], _VECTORS) == ()

    @pytest.mark.parametrize(("distance", "count"), [(-0.005, 0), (0.005, 1)])
    def test_the_threshold_is_that_of_a_repeated_story(
        self, distance: float, count: int
    ) -> None:
        near = planted(settings.REDUNDANCY_SIMILARITY_THRESHOLD + distance)

        found = same_story.plausible_groups([["x", "y"]], {"x": unit(0), "y": near})

        assert len(found) == count
