from datetime import UTC
from datetime import date as date_type
from datetime import datetime
from datetime import timedelta
from datetime import tzinfo
from typing import NamedTuple
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from app import logging

logger = logging.get_logger(__name__)


class DueDay(NamedTuple):
    # The day the digest is for, in the reader's timezone.
    local_date: str
    due_at: datetime


def _zone_for(timezone: str) -> tzinfo:
    try:
        return ZoneInfo(timezone)
    except ZoneInfoNotFoundError, ValueError:
        # NOTE: zoneinfo has no non-raising lookup. A zone that a newer release of the
        # timezone data dropped must not stop the deliveries of everybody else.
        logger.warning("Unknown timezone; using UTC.", extra={"timezone": timezone})

        return UTC


def due_at(local_date: date_type, *, timezone: str, hour: int) -> datetime:
    """The first moment at which a clock in the timezone has reached the hour. An hour
    that a change to summer time leaves out begins when the clocks move; one that comes
    twice counts the first time."""

    local = datetime(
        local_date.year,
        local_date.month,
        local_date.day,
        hour,
        tzinfo=_zone_for(timezone),
    )

    return local.astimezone(UTC)


def due_days(
    now: datetime, *, timezone: str, hour: int, lead: timedelta, cutoff: timedelta
) -> list[DueDay]:
    """The days whose digest may be made now: from `lead` before the hour until
    `cutoff` after it. The window can begin on the day before the one it is for and end
    on the day after. This is the only place that turns a time into a local date."""

    today = now.astimezone(_zone_for(timezone)).date()
    days = (today + timedelta(days=offset) for offset in (-1, 0, 1))

    return [
        DueDay(local_date=day.isoformat(), due_at=due)
        for day in days
        if (due := due_at(day, timezone=timezone, hour=hour)) - lead
        <= now
        < due + cutoff
    ]
