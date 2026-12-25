"""Boundary values and properties for the pure parts of thread linking.

`touch_thread` decides "a new day of the story" from two local dates, so the cases
sit either side of local midnight in zones where the local and the UTC date differ.
"""

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.models import Event
from app.models import Thread
from app.pipeline import threads
from tests.unit.pipeline.builders import NOON

LONDON = ZoneInfo("Europe/London")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def thread(
    name: str,
    *,
    day_count: int = 1,
    last_seen_at: datetime = NOON,
    title: str = "A thread",
) -> Thread:
    return Thread(
        id=f"thr-{name}",
        title=title,
        first_seen_at=last_seen_at,
        last_seen_at=last_seen_at,
        day_count=day_count,
    )


def event_at(moment: datetime) -> Event:
    return Event(
        id="evt-a",
        thread_id=None,
        title="An event",
        created_at=moment,
        updated_at=moment,
        centroid_item_id=None,
    )


class TestIdsAndWindows:
    def test_thread_id_for(self) -> None:
        assert threads.thread_id_for("evt-0123abcd") == "thr-0123abcd"
        assert threads.thread_id_for("0123abcd") == "thr-0123abcd"
        assert threads.thread_id_for("evt-evt-1") == "thr-evt-1"

    def test_inactive_since_is_seven_days_back(self) -> None:
        now = datetime(2026, 11, 10, 9, 30, tzinfo=UTC)

        assert threads.inactive_since(now) == datetime(2026, 11, 3, 9, 30, tzinfo=UTC)


@pytest.mark.requirement("FR4.1")
class TestTouchThread:
    def test_an_event_on_the_same_local_day_adds_no_day(self) -> None:
        seen = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
        story = thread("a", last_seen_at=seen, day_count=2)

        touched = threads.touch_thread(
            story, event_at(seen + timedelta(hours=14, minutes=59)), zone=UTC
        )

        assert touched.day_count == 2
        assert touched.last_seen_at == seen + timedelta(hours=14, minutes=59)

    def test_an_event_after_local_midnight_adds_one_day(self) -> None:
        seen = datetime(2026, 11, 2, 23, 59, tzinfo=UTC)
        story = thread("a", last_seen_at=seen, day_count=2)

        touched = threads.touch_thread(
            story, event_at(seen + timedelta(minutes=1)), zone=UTC
        )

        assert touched.day_count == 3
        assert touched.last_seen_at == datetime(2026, 11, 3, 0, 0, tzinfo=UTC)

    def test_london_summer_midnight_is_an_hour_before_utc_midnight(self) -> None:
        # 22:30 and 23:30 UTC on 1 July are 23:30 and 00:30 in London.
        seen = datetime(2026, 7, 1, 22, 30, tzinfo=UTC)
        story = thread("a", last_seen_at=seen)
        event = event_at(datetime(2026, 7, 1, 23, 30, tzinfo=UTC))

        assert threads.touch_thread(story, event, zone=LONDON).day_count == 2
        assert threads.touch_thread(story, event, zone=UTC).day_count == 1

    def test_a_new_utc_date_inside_one_shanghai_day_adds_no_day(self) -> None:
        # 23:00 UTC on the 2nd and 01:00 UTC on the 3rd are both 3 November there.
        seen = datetime(2026, 11, 2, 23, 0, tzinfo=UTC)
        story = thread("a", last_seen_at=seen)
        event = event_at(datetime(2026, 11, 3, 1, 0, tzinfo=UTC))

        assert threads.touch_thread(story, event, zone=SHANGHAI).day_count == 1
        assert threads.touch_thread(story, event, zone=UTC).day_count == 2

    def test_a_gap_of_several_days_adds_one_day(self) -> None:
        seen = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
        story = thread("a", last_seen_at=seen, day_count=1)

        touched = threads.touch_thread(
            story, event_at(seen + timedelta(days=4)), zone=UTC
        )

        assert touched.day_count == 2

    def test_only_the_last_seen_time_and_the_day_count_change(self) -> None:
        seen = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
        story = thread("a", last_seen_at=seen, title="Kept title")

        touched = threads.touch_thread(
            story, event_at(seen + timedelta(days=1)), zone=UTC
        )

        assert touched == story.model_copy(
            update={"last_seen_at": seen + timedelta(days=1), "day_count": 2}
        )

    def test_an_older_event_on_the_same_day_keeps_the_last_seen_time(self) -> None:
        seen = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
        story = thread("a", last_seen_at=seen, day_count=2)

        touched = threads.touch_thread(
            story, event_at(seen - timedelta(hours=3)), zone=UTC
        )

        assert touched == story

    def test_relinking_an_older_event_adds_no_day(self) -> None:
        seen = datetime(2026, 11, 5, 9, 0, tzinfo=UTC)
        story = thread("a", last_seen_at=seen, day_count=3)

        touched = threads.touch_thread(
            story, event_at(seen - timedelta(days=2)), zone=UTC
        )

        assert touched.last_seen_at == seen
        assert touched.day_count == 3

    @given(
        seen=st.datetimes(
            min_value=datetime(2024, 1, 1),
            max_value=datetime(2030, 1, 1),
            timezones=st.just(UTC),
        ),
        gaps=st.lists(
            st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=3)),
            max_size=12,
        ),
        zone=st.sampled_from([UTC, LONDON, SHANGHAI]),
    )
    def test_the_day_count_is_the_number_of_local_dates_with_an_event(
        self, seen: datetime, gaps: list[timedelta], zone: ZoneInfo
    ) -> None:
        story: Thread = thread("a", last_seen_at=seen, day_count=1)
        dates = {seen.astimezone(zone).date()}
        moment = seen

        for gap in gaps:
            moment += gap
            story = threads.touch_thread(story, event_at(moment), zone=zone)
            dates.add(moment.astimezone(zone).date())

        assert story.day_count == len(dates)
        assert story.last_seen_at == moment
