from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.delivery import calendar

_HOUR = timedelta(hours=1)
_ZONES = (
    "Europe/London",
    "America/New_York",
    "Pacific/Kiritimati",
    "Pacific/Niue",
    "Australia/Lord_Howe",
    "Asia/Kathmandu",
)


@pytest.mark.parametrize(
    ("day", "timezone", "hour", "expected"),
    [
        (date(2026, 12, 7), "Europe/London", 8, datetime(2026, 12, 7, 8, tzinfo=UTC)),
        (date(2026, 7, 7), "Europe/London", 8, datetime(2026, 7, 7, 7, tzinfo=UTC)),
        # The clocks skip 01:00.
        (date(2027, 3, 28), "Europe/London", 1, datetime(2027, 3, 28, 1, tzinfo=UTC)),
        (date(2027, 3, 28), "Europe/London", 2, datetime(2027, 3, 28, 1, tzinfo=UTC)),
        # 01:00 comes twice, and the first one counts.
        (date(2026, 10, 25), "Europe/London", 1, datetime(2026, 10, 25, 0, tzinfo=UTC)),
        (date(2026, 10, 25), "Europe/London", 2, datetime(2026, 10, 25, 2, tzinfo=UTC)),
    ],
)
def test_the_hour_is_that_of_the_clock_on_the_wall(
    day: date, timezone: str, hour: int, expected: datetime
) -> None:
    assert calendar.due_at(day, timezone=timezone, hour=hour) == expected


def test_a_window_can_begin_on_the_day_before_and_end_on_the_day_after() -> None:
    lead, cutoff = timedelta(minutes=30), timedelta(hours=6)

    before = calendar.due_days(
        datetime(2026, 12, 6, 23, 40, tzinfo=UTC),
        timezone="Europe/London",
        hour=0,
        lead=lead,
        cutoff=cutoff,
    )

    after = calendar.due_days(
        datetime(2026, 12, 8, 4, 59, tzinfo=UTC),
        timezone="Europe/London",
        hour=23,
        lead=lead,
        cutoff=cutoff,
    )

    assert [day.local_date for day in [*before, *after]] == ["2026-12-07"] * 2


@given(
    now=st.datetimes(
        min_value=datetime(2026, 1, 1),
        max_value=datetime(2028, 1, 1),
        timezones=st.just(UTC),
    ),
    timezone=st.sampled_from(_ZONES),
    hour=st.integers(0, 23),
    cutoff=st.integers(1, 22),
)
def test_at_most_one_day_is_due_and_its_window_is_open(
    now: datetime, timezone: str, hour: int, cutoff: int
) -> None:
    days = calendar.due_days(
        now, timezone=timezone, hour=hour, lead=timedelta(0), cutoff=cutoff * _HOUR
    )

    assert len(days) <= 1
    assert all(day.due_at <= now < day.due_at + cutoff * _HOUR for day in days)
