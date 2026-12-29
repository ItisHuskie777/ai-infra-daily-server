from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from collections.abc import Set
from typing import NamedTuple

import numpy

from app import settings
from app.content import report_times
from app.models import DigestEventPlacement
from app.models import ItemKind
from app.models import StoredItem
from app.pipeline import _items
from app.pipeline import addresses
from app.repositories.events import Report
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


def reports_of(items: Sequence[StoredItem]) -> tuple[Report, ...]:
    reports = [item for item in items if item.kind in _items.REPORT_KINDS] or items

    return tuple(
        Report(
            source_id=item.source_id,
            published_at=item.published_at,
            first_seen_at=item.first_seen_at,
            is_by_owner=item.kind is ItemKind.PRIMARY,
        )
        for item in reports
    )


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

        told.append(
            ToldEvent(
                event_id=placement.event.id,
                vector=vector,
                created_at=placement.event.created_at,
                source_ids=addresses.coverage(items),
                reports=reports_of(items),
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


def places_of(
    current: Sequence[ToldEvent], earlier: Sequence[ToldEvent]
) -> dict[str, report_times.Place]:
    """By event, for the order of the parts of a story. An event that was told keeps the
    place it had then, whatever its entry holds today."""

    return {
        event.event_id: report_times.place_of(event) for event in (*current, *earlier)
    }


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
    places = places_of(current, earlier)
    order = [places[event.event_id] for event in others]

    for row, column in numpy.argwhere(
        close >= settings.REDUNDANCY_SIMILARITY_THRESHOLD
    ):
        # An entry meets each other entry twice, and itself once.
        if column <= row:
            continue

        has_one_origin = origins[row] is not None and origins[row] == origins[column]
        first, second = sorted((row, column), key=lambda at: order[at])

        yield ClosePair(
            earlier=others[first],
            later=others[second],
            is_alike=not has_one_origin
            or bool(close[row, column] >= settings.SAME_ORIGIN_SIMILARITY_THRESHOLD),
            earlier_is_current=bool(first < len(current)),
            later_is_current=bool(second < len(current)),
        )
