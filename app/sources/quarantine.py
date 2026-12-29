from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta

from app import settings
from app.repositories import SourceRead
from app.sources._common import BREACHES

# Below this many, "most of them" says nothing.
_FEWEST_OF_MANY = 3


def _by_source(reads: Sequence[SourceRead]) -> dict[str, list[SourceRead]]:
    of: dict[str, list[SourceRead]] = {}

    for read in reads:
        of.setdefault(read.source_id, []).append(read)

    return of


def resting(reads: Sequence[SourceRead], *, now: datetime) -> dict[str, datetime]:
    """Which sources are not read now, and since when. `reads` has the last two of each
    source, newest first. One breach can be an accident of the machine; a source that
    breaks its limits twice in a row rests for some hours."""

    rest = timedelta(hours=settings.SOURCE_QUARANTINE_HOURS)

    return {
        source_id: last_two[0].started_at
        for source_id, last_two in _by_source(reads).items()
        if len(last_two) > 1
        and all(read.error in BREACHES for read in last_two)
        and now - last_two[0].started_at < rest
    }


def is_our_fault(errors: Sequence[str | None]) -> bool:
    """True when most sources that were read in one run broke a limit. They have no
    author in common, so the cause is the machine or the service."""

    broke = sum(error in BREACHES for error in errors)

    return broke >= _FEWEST_OF_MANY and broke * 2 > len(errors)
