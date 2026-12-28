from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from typing import NamedTuple

import numpy

from app import settings
from app.models import DigestEventPlacement
from app.pipeline import _items
from app.pipeline import addresses
from app.repositories.events import ToldEvent
from app.vectors import Vector

_PAPERS = "\x00papers"


class ClosePair(NamedTuple):
    earlier: ToldEvent
    later: ToldEvent
    # Close enough to be one story, for where the two come from.
    is_alike: bool
    earlier_is_current: bool
    later_is_current: bool


def told_by(
    placements: Sequence[DigestEventPlacement], vectors: Mapping[str, Vector]
) -> list[ToldEvent]:
    """The entries of this edition as those of earlier ones are read from the store."""

    told: list[ToldEvent] = []

    for placement in placements:
        vector = vectors.get(placement.event.id)

        if vector is None:
            continue

        items = _items.chosen_items(placement)
        reports = [i for i in items if i.kind in _items.REPORT_KINDS] or items
        times = [item.published_at for item in reports]

        told.append(
            ToldEvent(
                event_id=placement.event.id,
                vector=vector,
                source_ids=addresses.coverage(items),
                first_report_at=min(times),
                last_report_at=max(times),
            )
        )

    return told


def _origin(event: ToldEvent, paper_sources: Set[str]) -> str | None:
    """The one source of the event, all paper feeds being one, or None."""

    origins = {
        _PAPERS if source_id in paper_sources else source_id
        for source_id in event.source_ids
    }

    return origins.pop() if len(origins) == 1 else None


def find(
    current: Sequence[ToldEvent],
    earlier: Sequence[ToldEvent],
    *,
    paper_sources: Set[str],
) -> Iterator[ClosePair]:
    """The entries close enough to stand for each other, each pair once, and with them
    the events of earlier editions. Two papers, or two posts of one source, are alike in
    their manner; they have to be closer than that to be one story."""

    if len(current) == 0:
        return

    own = {event.event_id for event in current}
    others = [*current, *(event for event in earlier if event.event_id not in own)]

    close = (
        numpy.stack([event.vector for event in current])
        @ numpy.stack([event.vector for event in others]).T
    )

    origins = [_origin(event, paper_sources) for event in others]

    for row, column in numpy.argwhere(
        close >= settings.REDUNDANCY_SIMILARITY_THRESHOLD
    ):
        # An entry meets each other entry twice, and itself once.
        if column <= row:
            continue

        has_one_origin = origins[row] is not None and origins[row] == origins[column]

        first, second = sorted(
            (row, column),
            key=lambda at: (others[at].first_report_at, others[at].event_id),
        )

        yield ClosePair(
            earlier=others[first],
            later=others[second],
            is_alike=not has_one_origin
            or bool(close[row, column] >= settings.SAME_ORIGIN_SIMILARITY_THRESHOLD),
            earlier_is_current=bool(first < len(current)),
            later_is_current=bool(second < len(current)),
        )
