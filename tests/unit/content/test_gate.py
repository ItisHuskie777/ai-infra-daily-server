import pytest

from app import settings
from app.content.gate import EditionQuality
from app.content.gate import GateReason
from app.content.gate import is_far_below
from app.content.gate import refusals
from app.repositories.editions import EditionSize

_ENTRIES = settings.EDITION_MIN_ENTRIES


def _quality(
    entries: int = _ENTRIES,
    *,
    sections: int = 3,
    failed: int = 0,
    heuristic: int = 0,
    items: int | None = None,
    sources_failed: int = 0,
) -> EditionQuality:
    """Two items to an entry and 100 sources, when nothing is said."""

    return EditionQuality(
        entries=entries,
        sections=sections,
        summaries_failed=failed,
        heuristic=heuristic,
        items=entries * 2 if items is None else items,
        sources_read=100,
        sources_failed=sources_failed,
    )


def _sizes(entries: int, count: int = 3) -> list[EditionSize]:
    return [EditionSize(entries=entries, items=entries * 2)] * count


@pytest.mark.parametrize(
    ("quality", "expected"),
    [
        (_quality(), ()),
        (_quality(_ENTRIES - 1), (GateReason.TOO_FEW_ENTRIES,)),
        (_quality(sections=2), (GateReason.TOO_FEW_SECTIONS,)),
        # Of 100 entries of the pool, 20 without a text are let through.
        (_quality(80, failed=20), ()),
        (_quality(79, failed=21), (GateReason.TOO_MANY_FAILED_SUMMARIES,)),
        (_quality(100, heuristic=50), ()),
        (_quality(100, heuristic=51), (GateReason.TOO_MANY_SCORED_WITHOUT_MODEL,)),
        (
            _quality(0, sections=0),
            (GateReason.TOO_FEW_ENTRIES, GateReason.TOO_FEW_SECTIONS),
        ),
    ],
)
def test_an_edition_is_refused_just_past_each_limit(
    quality: EditionQuality, expected: tuple[GateReason, ...]
) -> None:
    assert refusals(quality, recent=[]) == expected


class TestSmallEditions:
    def test_a_quiet_week_is_published(self) -> None:
        """A quarter of the usual entries, out of a quarter of the usual items."""

        quality = _quality(100)

        assert is_far_below(quality, _sizes(400))
        assert refusals(quality, recent=_sizes(400)) == ()

    @pytest.mark.parametrize(
        "quality",
        [
            # A third of the sources could not be read.
            _quality(100, sources_failed=33),
            # As many items as ever, and few entries came of them.
            _quality(100, items=800),
        ],
    )
    def test_one_that_a_broken_run_made_is_refused(
        self, quality: EditionQuality
    ) -> None:
        assert refusals(quality, recent=_sizes(400)) == (GateReason.FAR_BELOW_MEDIAN,)

    def test_the_same_faults_do_not_stop_an_edition_of_the_usual_size(self) -> None:
        assert refusals(_quality(300, sources_failed=33), recent=_sizes(400)) == ()

    def test_half_of_the_median_of_three_editions_is_the_limit(self) -> None:
        broken = _quality(100, sources_failed=33)

        assert refusals(broken, recent=_sizes(200)) == ()
        assert refusals(broken, recent=_sizes(202)) != ()
        assert refusals(broken, recent=_sizes(900, count=2)) == ()

    def test_what_stays_small_becomes_the_normal_size(self) -> None:
        broken = _quality(100, sources_failed=33)

        assert refusals(broken, recent=[*_sizes(400, 4), *_sizes(100, 4)]) != ()
        assert refusals(broken, recent=[*_sizes(400, 4), *_sizes(100, 5)]) == ()
