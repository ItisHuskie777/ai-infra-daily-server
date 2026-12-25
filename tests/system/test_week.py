"""A simulated week of hourly runs, the way the scheduler calls the service. FR7.1,
FR2.2 and FR4.1 are statements about many runs in a row, so the test steps a clock
through 168 hours, feeds new items every day, lets one source fail on some days and
one email fail on another, and checks the invariants after every run."""

from collections.abc import AsyncGenerator
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest
import pytest_asyncio

from app.models import RunStatus
from app.pipeline.run import RunOutcome
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page
from tests.system.conftest import digests
from tests.system.conftest import lease_holders
from tests.system.conftest import sent_items
from tests.system.conftest import unfinished_runs

_MONDAY = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
_DAYS = 7
_BETA_DOWN = {2, 5}
_EMAIL_DOWN_AT_EIGHT = 3
_LONG_STORY = "launch"


class _Week:
    """What the week produced: the outcome of every hourly run, by day and hour."""

    __slots__ = ("outcomes", "world")

    def __init__(self, world: World) -> None:
        self.world = world
        self.outcomes: dict[tuple[int, int], RunOutcome] = {}

    def sent_at(self, day: int) -> list[int]:
        return [
            hour
            for (run_day, hour), outcome in self.outcomes.items()
            if run_day == day and outcome.status is RunStatus.SENT
        ]


async def _simulate() -> _Week:
    world = await build_world(start=_MONDAY)
    week = _Week(world)

    for day in range(_DAYS):
        for hour in range(24):
            world.clock.set(_MONDAY + timedelta(days=day, hours=hour))

            if hour == 6:
                # The day's news arrives before the delivery hour: two reports of
                # the story that runs all week, and stories of the day.
                world.new_items("alpha", 1, story=_LONG_STORY)
                world.new_items("gamma", 1, story=_LONG_STORY)
                world.new_items("alpha", 2)
                world.new_items("gamma", 1)

                if day in _BETA_DOWN:
                    world.adapter.explode("beta")
                else:
                    world.adapter.clear("beta")
                    world.new_items("beta", 2)

            if hour == 8 and day == _EMAIL_DOWN_AT_EIGHT:
                world.email.fail_next(1)

            week.outcomes[(day, hour)] = await world.run()

            assert await lease_holders(world) == [], (day, hour)
            assert await unfinished_runs(world) == 0, (day, hour)
            pairs = await sent_items(world)
            assert len({item for _digest, item in pairs}) == len(pairs), (day, hour)

    return week


# The week is simulated once and every test reads it, so the fixture and the tests
# share one event loop: the database connection belongs to the loop that opened it.
pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def week() -> AsyncGenerator[_Week]:
    simulated = await _simulate()

    yield simulated

    await simulated.world.close()


@pytest.mark.requirement("FR7.1")
class TestOneDigestADay:
    async def test_every_day_gets_exactly_one_email(self, week: _Week) -> None:
        stored = await digests(week.world)

        assert len(week.world.email.delivered) == _DAYS

        assert [digest.date for digest in stored] == [
            f"2026-11-{2 + day:02d}" for day in range(_DAYS)
        ]

        assert {digest.delivery_status for digest in stored} == {"sent"}
        assert week.world.email.delivered_keys == [digest.id for digest in stored]

    async def test_the_email_goes_out_at_the_first_run_from_the_delivery_hour_on(
        self, week: _Week
    ) -> None:
        for day in range(_DAYS):
            expected = [9] if day == _EMAIL_DOWN_AT_EIGHT else [8]
            assert week.sent_at(day) == expected, day

    async def test_every_other_run_is_skipped_for_the_right_reason(
        self, week: _Week
    ) -> None:
        for (day, hour), outcome in week.outcomes.items():
            sent_hour = 9 if day == _EMAIL_DOWN_AT_EIGHT else 8

            if hour < 8:
                assert outcome.reason == "before_delivery_hour", (day, hour)
            elif hour > sent_hour:  # smell: the hours between are asserted below
                assert outcome.reason == "already_sent_today", (day, hour)

        failed = week.outcomes[(_EMAIL_DOWN_AT_EIGHT, 8)]
        resent = week.outcomes[(_EMAIL_DOWN_AT_EIGHT, 9)]
        assert failed.status is RunStatus.FAILED
        assert resent.digest_id == failed.digest_id


@pytest.mark.requirement("FR2.2")
@pytest.mark.requirement("QA3")
class TestNothingSentTwice:
    async def test_no_item_is_in_two_sent_digests(self, week: _Week) -> None:
        pairs = await sent_items(week.world)

        assert len(pairs) == len({item for _digest, item in pairs})
        assert len({digest for digest, _item in pairs}) == _DAYS

    async def test_every_item_fetched_was_sent_once(self, week: _Week) -> None:
        rows = await week.world.database.fetch_all("SELECT id FROM items")
        stored = sorted(str(row["id"]) for row in rows)

        assert sorted(item for _digest, item in await sent_items(week.world)) == stored
        assert len(stored) == _DAYS * 5 + (_DAYS - len(_BETA_DOWN)) * 2

    async def test_no_headline_appears_in_two_emails(self, week: _Week) -> None:
        rows = await week.world.database.fetch_all(
            "SELECT i.title AS title FROM digest_events de, "
            "json_each(de.item_ids_json) AS listed JOIN items i ON i.id = listed.value"
        )

        titles = [str(row["title"]) for row in rows]

        assert len(titles) == len(set(titles))


@pytest.mark.requirement("FR4.1")
class TestStoryOfSeveralDays:
    async def test_the_running_story_carries_its_day_number(self, week: _Week) -> None:
        emails = week.world.email.delivered

        assert "of this story" not in emails[0].html

        for day in range(1, _DAYS):
            assert f"Day {day + 1} of this story" in emails[day].html, day
            assert emails[day].html.count("of this story") == 1, day

    async def test_the_running_story_is_one_thread(self, week: _Week) -> None:
        rows = await week.world.database.fetch_all(
            "SELECT day_count FROM threads WHERE day_count > 1"
        )

        assert rows == [{"day_count": _DAYS}]


@pytest.mark.requirement("FR1.5")
@pytest.mark.requirement("QA2")
class TestFailingSourceInTheWeek:
    async def test_the_failed_source_is_named_only_on_the_days_it_failed(
        self, week: _Week
    ) -> None:
        for day, email in enumerate(week.world.email.delivered):
            named = "<li>Source beta: fetch_failed</li>" in email.html

            assert named is (day in _BETA_DOWN), day

            assert ("All 3 sources were read." in email.html) is (
                day not in _BETA_DOWN
            ), day

    async def test_every_run_that_fetched_recorded_every_source(
        self, week: _Week
    ) -> None:
        rows = await week.world.database.fetch_all(
            "SELECT source_id, COUNT(*) AS runs, SUM(ok) AS healthy "
            "FROM source_runs GROUP BY source_id ORDER BY source_id"
        )

        # One fetching run a day; the resend after the failed email fetches nothing.
        assert rows == [
            {"source_id": "alpha", "runs": _DAYS, "healthy": _DAYS},
            {"source_id": "beta", "runs": _DAYS, "healthy": _DAYS - len(_BETA_DOWN)},
            {"source_id": "gamma", "runs": _DAYS, "healthy": _DAYS},
        ]


@pytest.mark.requirement("QR4")
class TestTheOwnerCanReadEveryEmail:
    """The seven emails of the week differ in what they carry: the first has no
    running story, two have a failed source in the footer, and the questions at the
    foot change with the day."""

    async def test_the_html_part_of_every_email_passes_the_checks(
        self, week: _Week
    ) -> None:
        emails = week.world.email.delivered

        assert len(emails) == _DAYS

        for day, email in enumerate(emails):
            assert accessibility.problems(email.html) == [], day

    async def test_the_text_part_of_every_email_has_its_headlines_and_links(
        self, week: _Week
    ) -> None:
        for day, email in enumerate(week.world.email.delivered):
            page = Page(email.html)

            assert accessibility.text_part_problems(page, email.text) == [], day
            assert f"Day {day + 1} of this story" in email.text or day == 0
