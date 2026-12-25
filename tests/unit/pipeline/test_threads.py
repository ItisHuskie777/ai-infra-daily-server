"""Boundary values and properties for the pure parts of thread linking.

`matches_pinned_query` needs two keyword hits, or one when the query has a single
keyword, so queries of 0, 1, 2 and 3 keywords are tested with 0, 1 and 2 hits.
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
from tests.unit.pipeline.builders import thread

LONDON = ZoneInfo("Europe/London")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def event_at(moment: datetime) -> Event:
    return Event(
        id="evt-a",
        thread_id=None,
        title="An event",
        created_at=moment,
        updated_at=moment,
        centroid_item_id=None,
    )


@pytest.mark.requirement("FR4.2")
class TestMatchesPinnedQuery:
    @pytest.mark.parametrize(
        ("query", "text", "matches"),
        [
            ("", "anything at all", False),
            ("  , ,  ", "anything at all", False),
            ("gpt-6", "OpenAI ships GPT-6 today", True),
            ("gpt-6", "OpenAI ships GPT-5 today", False),
            ("export controls", "New export controls on chips", True),
            ("export controls", "New export rules on chips", False),
            ("export controls", "Nothing related", False),
            ("h200 export controls", "H200 export paused", True),
            ("h200 export controls", "Controls tighten on the H200", True),
            ("h200 export controls", "The H200 ships", False),
            ("h200 export controls", "Nothing related", False),
            ("h200,export  controls", "export CONTROLS", True),
            ("Export Controls", "export controls", True),
        ],
    )
    def test_two_hits_are_needed_or_the_only_keyword(
        self, query: str, text: str, matches: bool
    ) -> None:
        assert threads.matches_pinned_query(query, text) is matches

    def test_a_keyword_matches_inside_a_longer_word(self) -> None:
        assert threads.matches_pinned_query("port", "exports rise") is True

    @given(
        keywords=st.lists(
            st.text("abcdefgh", min_size=4, max_size=6), min_size=1, max_size=5
        )
    )
    def test_a_text_holding_every_keyword_matches(self, keywords: list[str]) -> None:
        assert threads.matches_pinned_query(" ".join(keywords), " ".join(keywords))

    @given(query=st.text(max_size=30))
    def test_the_empty_text_matches_nothing(self, query: str) -> None:
        assert threads.matches_pinned_query(query, "") is False


class TestPinnedQueryFor:
    def test_takes_the_distinctive_words_of_the_title(self) -> None:
        assert (
            threads.pinned_query_for("OpenAI announces the GPT-6 launch with agents")
            == "openai launch agents"
        )

    def test_a_title_without_distinctive_words_gives_an_empty_query(self) -> None:
        assert threads.pinned_query_for("What is this?") == ""

    def test_a_thread_matches_its_own_title_when_the_query_is_not_empty(self) -> None:
        title = "Nvidia export controls tighten again"

        assert threads.matches_pinned_query(threads.pinned_query_for(title), title)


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
        story = thread("a", last_seen_at=seen, pinned=True, title="Kept title")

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
