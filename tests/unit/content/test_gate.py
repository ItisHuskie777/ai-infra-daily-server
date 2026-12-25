import pytest

from app import settings
from app.content.gate import EditionQuality
from app.content.gate import GateReason
from app.content.gate import refusals

_ENTRIES = settings.EDITION_MIN_ENTRIES


def _quality(
    entries: int = _ENTRIES, *, sections: int = 3, failed: int = 0, heuristic: int = 0
) -> EditionQuality:
    return EditionQuality(
        entries=entries,
        sections=sections,
        summaries_failed=failed,
        heuristic=heuristic,
    )


@pytest.mark.parametrize(
    ("quality", "recent", "expected"),
    [
        (_quality(), [], ()),
        (_quality(_ENTRIES - 1), [], (GateReason.TOO_FEW_ENTRIES,)),
        (_quality(sections=2), [], (GateReason.TOO_FEW_SECTIONS,)),
        # Half of the median, once three editions make one.
        (_quality(), [_ENTRIES * 2] * 3, ()),
        (_quality(), [_ENTRIES * 2 + 2] * 3, (GateReason.FAR_BELOW_MEDIAN,)),
        (_quality(), [_ENTRIES * 9] * 2, ()),
        # Of 100 entries of the pool, 20 without a text are let through.
        (_quality(80, failed=20), [], ()),
        (_quality(79, failed=21), [], (GateReason.TOO_MANY_FAILED_SUMMARIES,)),
        (_quality(100, heuristic=50), [], ()),
        (_quality(100, heuristic=51), [], (GateReason.TOO_MANY_SCORED_WITHOUT_MODEL,)),
        (
            _quality(0, sections=0),
            [],
            (GateReason.TOO_FEW_ENTRIES, GateReason.TOO_FEW_SECTIONS),
        ),
    ],
)
def test_an_edition_is_refused_just_past_each_limit(
    quality: EditionQuality, recent: list[int], expected: tuple[GateReason, ...]
) -> None:
    assert refusals(quality, recent_entry_counts=recent) == expected
