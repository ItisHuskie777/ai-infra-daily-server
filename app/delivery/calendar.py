from datetime import UTC
from datetime import date as date_type
from datetime import datetime
from datetime import timedelta
from typing import NamedTuple

from app.pipeline import schedule


class DueDay(NamedTuple):
    # The day the digest is for, in the reader's timezone.
    local_date: str
    due_at: datetime


def due_at(local_date: date_type, *, timezone: str, hour: int) -> datetime:
    """The first moment at which a clock in the timezone has reached the hour. An hour
    that a change to summer time leaves out begins when the clocks move; one that comes
    twice counts the first time."""

    local = datetime(
        local_date.year,
        local_date.month,
        local_date.day,
        hour,
        tzinfo=schedule.zone_for(timezone),
    )

    return local.astimezone(UTC)


def due_days(
    now: datetime, *, timezone: str, hour: int, lead: timedelta, cutoff: timedelta
) -> list[DueDay]:
    """The days whose digest may be made now: from `lead` before the hour until
    `cutoff` after it. The window can begin on the day before the one it is for and end
    on the day after. This is the only place that turns a time into a local date."""

    today = now.astimezone(schedule.zone_for(timezone)).date()
    days = (today + timedelta(days=offset) for offset in (-1, 0, 1))

    return [
        DueDay(local_date=day.isoformat(), due_at=due)
        for day in days
        if (due := due_at(day, timezone=timezone, hour=hour)) - lead
        <= now
        < due + cutoff
    ]
