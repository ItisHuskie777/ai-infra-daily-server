"""Which of two events that are alike is the later part of the story."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app.content import close_pairs
from app.repositories.events import Report
from app.repositories.events import ToldEvent
from tests.fakes.embeddings import planted

_MONDAY = datetime(2026, 12, 14, 6, tzinfo=UTC)


def _event(
    event_id: str, *, seen: list[int], first_told: int | None = None, axis: int = 1
) -> ToldEvent:
    """Made with the first report, each by a source of its own in the hour given."""

    hours = [_MONDAY + timedelta(hours=hour) for hour in seen]

    return ToldEvent(
        event_id=event_id,
        vector=planted(0.9, other=axis),
        created_at=hours[0],
        source_ids=frozenset(f"{event_id}-{place}" for place in range(len(seen))),
        reports=tuple(
            Report(
                source_id=f"{event_id}-{place}",
                published_at=at,
                first_seen_at=at,
                is_by_owner=False,
            )
            for place, at in enumerate(hours)
        ),
        first_told_at=(
            None if first_told is None else _MONDAY + timedelta(hours=first_told)
        ),
    )


@pytest.mark.parametrize(
    ("seen", "first_told", "later"),
    [
        # A note, and nobody has been told of it.
        ([0], None, "story"),
        ([0, 20, 21, 22], None, "note"),
        # One report more is not what makes the event.
        ([0, 1, 20], None, "story"),
        # Told when it was a note: what came after it does not move it.
        ([0, 20, 21, 22], 1, "story"),
        # Told first with the reports.
        ([0, 20, 21, 22], 23, "note"),
    ],
)
def test_an_event_is_as_late_as_the_reports_it_was_first_told_with(
    seen: list[int], first_told: int | None, later: str
) -> None:
    story = _event("story", seen=[5], first_told=6, axis=2)
    stored = _event("note", seen=seen, first_told=first_told)
    # The entry of today does not know when its event was told.
    entry = stored._replace(first_told_at=None)

    (pair,) = close_pairs.find(
        [entry],
        [story, *([] if first_told is None else [stored])],
        paper_sources=frozenset(),
    )

    assert pair.later.event_id == later
