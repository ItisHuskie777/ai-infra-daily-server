"""When a source that broke the limits of its process is left alone."""

from datetime import timedelta

import pytest

from app import settings
from app.repositories import SourceRead
from app.sources import quarantine
from app.sources._common import BREACHES
from tests.fakes.world import START

pytestmark = pytest.mark.requirement("FR1.5")

_REST = timedelta(hours=settings.SOURCE_QUARANTINE_HOURS)


def _rests(*errors: str | None, ago: timedelta = timedelta(hours=1)) -> bool:
    """`errors` are those of the last reads, newest first and an hour apart."""

    reads = [
        SourceRead(
            source_id="alpha",
            started_at=START - ago - timedelta(hours=place),
            error=error,
        )
        for place, error in enumerate(errors)
    ]

    return "alpha" in quarantine.resting(reads, now=START)


class TestResting:
    @pytest.mark.parametrize("breach", sorted(BREACHES))
    def test_the_second_breach_in_a_row_counts_and_the_first_does_not(
        self, breach: str
    ) -> None:
        assert not _rests(breach)
        assert _rests(breach, "crashed")

    @pytest.mark.parametrize("other", [None, "fetch_failed", "parse_failed"])
    def test_a_read_that_broke_nothing_ends_the_row(self, other: str | None) -> None:
        assert not _rests("crashed", other)
        assert not _rests(other, "crashed")

    def test_the_rest_has_an_end(self) -> None:
        second = timedelta(seconds=1)

        assert _rests("crashed", "crashed", ago=_REST - second)
        assert not _rests("crashed", "crashed", ago=_REST)


class TestOurFault:
    @pytest.mark.parametrize(
        ("broke", "well", "is_ours"),
        [(3, 2, True), (3, 3, False), (2, 0, False), (47, 0, True), (0, 0, False)],
    )
    def test_most_sources_of_a_run_and_at_least_three(
        self, broke: int, well: int, *, is_ours: bool
    ) -> None:
        errors = ["crashed"] * broke + [None] * well

        assert quarantine.is_our_fault(errors) is is_ours

    def test_an_error_that_is_no_breach_does_not_count(self) -> None:
        assert not quarantine.is_our_fault(["fetch_failed"] * 40)
