"""Category partition and boundary values for the delivery schedule.

`should_send_now` has three inputs that each split into a few classes: the last sent
date, the local hour against the delivery hour, and the time zone. Every combination
is small enough to list, and the comparisons sit exactly on the hour, so each boundary
is tested on both sides. Properties then check the same rules over arbitrary moments
and zones.
"""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.models import DigestStyle
from app.models import Profile
from app.pipeline import schedule

pytestmark = pytest.mark.requirement("FR7.1")

ZONES = ("UTC", "Asia/Shanghai", "America/Los_Angeles", "Europe/London")
DELIVERY_HOUR = 8


def profile(timezone: str = "UTC", delivery_hour: int = DELIVERY_HOUR) -> Profile:
    return Profile(
        email="owner@example.org",
        timezone=timezone,
        delivery_hour=delivery_hour,
        digest_style=DigestStyle.BALANCED,
    )


def local(zone: str, hour: int, minute: int = 0) -> datetime:
    """10 November 2026 at the given wall-clock time of `zone`."""

    return datetime(2026, 11, 10, hour, minute, tzinfo=ZoneInfo(zone))


class TestShouldSendNowPartitions:
    @pytest.mark.parametrize("zone", ZONES)
    @pytest.mark.parametrize(
        ("last_sent", "hour", "minute", "send", "reason"),
        [
            (None, 7, 59, False, "before_delivery_hour"),
            (None, 8, 0, True, "due"),
            (None, 9, 0, True, "due"),
            ("2026-11-09", 7, 59, False, "before_delivery_hour"),
            ("2026-11-09", 8, 0, True, "due"),
            ("2026-11-09", 9, 0, True, "due"),
            ("2026-11-10", 7, 59, False, "already_sent_today"),
            ("2026-11-10", 8, 0, False, "already_sent_today"),
            ("2026-11-10", 9, 0, False, "already_sent_today"),
        ],
    )
    def test_last_sent_date_by_hour_by_zone(
        self,
        *,
        zone: str,
        last_sent: str | None,
        hour: int,
        minute: int,
        send: bool,
        reason: str,
    ) -> None:
        now = local(zone, hour, minute).astimezone(UTC)

        decision = schedule.should_send_now(
            profile(zone), now, last_sent_date=last_sent
        )

        assert decision == schedule.ScheduleDecision(
            send=send, local_date="2026-11-10", reason=reason
        )

    def test_the_local_date_differs_from_the_utc_date_east_of_greenwich(self) -> None:
        # 23:30 UTC on the 9th is 07:30 on the 10th in Shanghai.
        now = datetime(2026, 11, 9, 23, 30, tzinfo=UTC)

        decision = schedule.should_send_now(
            profile("Asia/Shanghai"), now, last_sent_date="2026-11-09"
        )

        assert decision.local_date == "2026-11-10"
        assert decision.reason == "before_delivery_hour"

    def test_the_local_date_differs_from_the_utc_date_west_of_greenwich(self) -> None:
        # 03:00 UTC on the 10th is 19:00 on the 9th in Los Angeles.
        now = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)

        decision = schedule.should_send_now(
            profile("America/Los_Angeles"), now, last_sent_date="2026-11-09"
        )

        assert decision.local_date == "2026-11-09"
        assert decision.reason == "already_sent_today"

    def test_a_date_sent_in_the_future_does_not_block_today(self) -> None:
        decision = schedule.should_send_now(
            profile(), local("UTC", 9), last_sent_date="2026-11-11"
        )

        assert decision.send is True


class TestDeliveryHourEdges:
    def test_hour_zero_is_due_from_the_first_minute_of_the_day(self) -> None:
        decision = schedule.should_send_now(
            profile(delivery_hour=0), local("UTC", 0, 0), last_sent_date=None
        )

        assert decision.send is True

    @pytest.mark.parametrize(("hour", "send"), [(22, False), (23, True)])
    def test_hour_twenty_three_is_due_only_in_the_last_hour(
        self, hour: int, send: bool
    ) -> None:
        decision = schedule.should_send_now(
            profile(delivery_hour=23), local("UTC", hour, 59), last_sent_date=None
        )

        assert decision.send is send


class TestUnknownZone:
    @pytest.mark.parametrize("zone", ["Mars/Olympus", "", "../etc/passwd", "UTC+25"])
    def test_an_unknown_zone_is_read_as_utc(self, zone: str) -> None:
        assert schedule.zone_for(zone) is UTC

    def test_an_unknown_zone_still_delivers_on_utc_time(self) -> None:
        before = schedule.should_send_now(
            profile("Mars/Olympus"), local("UTC", 7, 59), last_sent_date=None
        )

        due = schedule.should_send_now(
            profile("Mars/Olympus"), local("UTC", 8, 0), last_sent_date=None
        )

        assert (before.send, due.send) == (False, True)
        assert due.local_date == "2026-11-10"

    def test_is_known_timezone(self) -> None:
        assert schedule.is_known_timezone("Europe/London") is True
        assert schedule.is_known_timezone("Mars/Olympus") is False
        assert schedule.is_known_timezone("") is False


class TestLondonClockChanges:
    """In 2026 London moves to summer time on 29 March (01:00 becomes 02:00) and back
    on 25 October (02:00 becomes 01:00)."""

    def test_spring_forward_a_skipped_delivery_hour_is_caught_up(self) -> None:
        # Delivery hour 1 does not exist on 29 March: 00:59 GMT is followed by 02:00.
        owner = profile("Europe/London", delivery_hour=1)
        before = datetime(2026, 3, 29, 0, 59, tzinfo=UTC)
        after = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)

        assert (
            schedule.should_send_now(owner, before, last_sent_date=None).send is False
        )

        caught_up = schedule.should_send_now(owner, after, last_sent_date=None)
        assert caught_up.send is True
        assert caught_up.local_date == "2026-03-29"

    def test_spring_forward_delivery_at_eight_follows_summer_time(self) -> None:
        owner = profile("Europe/London")

        at_0659_utc = datetime(2026, 3, 29, 6, 59, tzinfo=UTC)
        at_0700_utc = datetime(2026, 3, 29, 7, 0, tzinfo=UTC)

        assert (
            schedule.should_send_now(owner, at_0659_utc, last_sent_date=None).send
            is False
        )

        assert (
            schedule.should_send_now(owner, at_0700_utc, last_sent_date=None).send
            is True
        )

    def test_fall_back_the_repeated_hour_does_not_send_twice(self) -> None:
        # 01:30 happens twice on 25 October: at 00:30 UTC and at 01:30 UTC.
        owner = profile("Europe/London", delivery_hour=1)
        first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
        second = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)

        sent = schedule.should_send_now(owner, first, last_sent_date=None)
        again = schedule.should_send_now(owner, second, last_sent_date=sent.local_date)

        assert sent.send is True
        assert again.send is False
        assert again.reason == "already_sent_today"

    def test_fall_back_delivery_at_eight_follows_winter_time(self) -> None:
        owner = profile("Europe/London")

        at_0759_utc = datetime(2026, 10, 25, 7, 59, tzinfo=UTC)
        at_0800_utc = datetime(2026, 10, 25, 8, 0, tzinfo=UTC)

        assert (
            schedule.should_send_now(owner, at_0759_utc, last_sent_date=None).send
            is False
        )

        assert (
            schedule.should_send_now(owner, at_0800_utc, last_sent_date=None).send
            is True
        )

    @pytest.mark.parametrize(
        ("now", "start"),
        [
            # A 23-hour day: midnight is still GMT.
            (datetime(2026, 3, 29, 12, 0, tzinfo=UTC), datetime(2026, 3, 29, 0, 0)),
            # A 25-hour day: midnight is still summer time, 23:00 UTC the day before.
            (datetime(2026, 10, 25, 12, 0, tzinfo=UTC), datetime(2026, 10, 24, 23, 0)),
            (datetime(2026, 7, 1, 0, 30, tzinfo=UTC), datetime(2026, 6, 30, 23, 0)),
        ],
    )
    def test_start_of_local_day_on_and_around_the_changes(
        self, now: datetime, start: datetime
    ) -> None:
        found = schedule.start_of_local_day("Europe/London", now)

        assert found.astimezone(UTC) == start.replace(tzinfo=UTC)

        assert (found.hour, found.minute, found.second, found.microsecond) == (
            0,
            0,
            0,
            0,
        )


class TestStartOfLocalDay:
    def test_at_midnight_exactly_the_day_starts_now(self) -> None:
        midnight = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)

        assert schedule.start_of_local_day("UTC", midnight) == midnight

    def test_one_microsecond_before_midnight_is_the_day_before(self) -> None:
        moment = datetime(2026, 11, 9, 23, 59, 59, 999_999, tzinfo=UTC)

        assert schedule.start_of_local_day("UTC", moment) == datetime(
            2026, 11, 9, tzinfo=UTC
        )

    def test_an_unknown_zone_uses_the_utc_day(self) -> None:
        moment = datetime(2026, 11, 10, 15, 0, tzinfo=UTC)

        assert schedule.start_of_local_day("Mars/Olympus", moment) == datetime(
            2026, 11, 10, tzinfo=UTC
        )


moments = st.datetimes(
    min_value=datetime(2020, 1, 1),
    max_value=datetime(2035, 12, 31),
    timezones=st.just(UTC),
)
zones = st.sampled_from(
    [*ZONES, "Australia/Lord_Howe", "Asia/Kathmandu", "Pacific/Kiritimati", "Nowhere"]
)
hours = st.integers(min_value=0, max_value=23)


class TestScheduleProperties:
    @given(now=moments, zone=zones, hour=hours, sent=st.booleans())
    def test_send_exactly_when_the_hour_is_reached_and_today_is_unsent(
        self, now: datetime, zone: str, hour: int, sent: bool
    ) -> None:
        wall = now.astimezone(schedule.zone_for(zone))
        today = wall.strftime("%Y-%m-%d")

        decision = schedule.should_send_now(
            profile(zone, hour), now, last_sent_date=today if sent else None
        )

        assert decision.local_date == today
        assert decision.send is (not sent and wall.hour >= hour)

    @given(now=moments, zone=zones, hour=hours)
    def test_once_due_a_day_stays_due_until_it_is_sent(
        self, now: datetime, zone: str, hour: int
    ) -> None:
        owner = profile(zone, hour)
        first = schedule.should_send_now(owner, now, last_sent_date=None)

        later = schedule.should_send_now(
            owner, now + timedelta(hours=1), last_sent_date=None
        )

        # smell: an implication; the gate checks that its body runs
        if first.send and later.local_date == first.local_date:
            assert later.send is True

    @given(now=moments, zone=zones, hour=hours)
    def test_a_sent_day_never_sends_again(
        self, now: datetime, zone: str, hour: int
    ) -> None:
        owner = profile(zone, hour)
        first = schedule.should_send_now(owner, now, last_sent_date=None)
        again = schedule.should_send_now(owner, now, last_sent_date=first.local_date)

        assert again.send is False
        assert again.reason == "already_sent_today"

    @given(now=moments, zone=zones)
    def test_the_day_start_is_local_midnight_at_most_25_hours_back(
        self, now: datetime, zone: str
    ) -> None:
        start = schedule.start_of_local_day(zone, now)
        wall = now.astimezone(schedule.zone_for(zone))

        assert start <= now
        assert now - start < timedelta(hours=25)
        assert start.date() == wall.date()
        assert (start.hour, start.minute, start.second) == (0, 0, 0)
