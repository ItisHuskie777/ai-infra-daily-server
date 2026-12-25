"""Simulated weeks: that a week is a function of its seed, that weeks drawn from the
profile break no invariant, that the simulation does to the service what its plan
says, and that its checks do fail when the service is broken on purpose.

The campaign of 3,000 weeks is run by `scripts/simulate.py`; the tests here are the
part of it that every push repeats."""

import dataclasses
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.models import DeliveryStatus
from app.pipeline import run
from app.pipeline import schedule
from app.pipeline.schedule import ScheduleDecision
from app.repositories.digests import DigestRepository
from app.repositories.items import ItemRepository
from app.repositories.runs import RunRepository
from tests.simulation import plan as plans
from tests.simulation import profile
from tests.simulation.plan import Click
from tests.simulation.plan import HourPlan
from tests.simulation.plan import NewItem
from tests.simulation.plan import WeekPlan
from tests.simulation.profile import BASE
from tests.simulation.week import WeekResult
from tests.simulation.week import run_plan
from tests.simulation.week import simulate_week

# A Monday in winter: London is on UTC.
_MONDAY = datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
_SOURCES = ("alpha", "beta", "gamma")
_NEWS_AT = 6
_DELIVERY_HOUR = 8


def _at(day: int, hour: int) -> int:
    return day * 24 + hour


def _plan(
    days: int,
    *faults: HourPlan,
    start: datetime = _MONDAY,
    timezone: str = "Europe/London",
    delivery_hour: int = _DELIVERY_HOUR,
) -> WeekPlan:
    """A week written by hand: three new stories arrive at 06:00 every day, and
    nothing fails except in the hours given."""

    changed = {fault.index: fault for fault in faults}
    hours: list[HourPlan] = []

    for index in range(days * 24):
        hour = changed.get(index, HourPlan(index=index))

        if index % 24 == _NEWS_AT:
            news = tuple(
                NewItem(source=source, slug=slug, story=slug)
                for source in _SOURCES
                for slug in [f"post-{index:03d}-{source}"]
            )

            hour = dataclasses.replace(hour, new_items=news)

        hours.append(hour)

    return WeekPlan(
        seed=0,
        start=start,
        timezone=timezone,
        delivery_hour=delivery_hour,
        sources=_SOURCES,
        feed_length=8,
        hours=tuple(hours),
    )


def _rules(result: WeekResult) -> set[str]:
    return {violation.rule for violation in result.violations}


class TestDeterminism:
    async def test_the_same_seed_gives_the_same_week_twice(self) -> None:
        # Seed 0 has two runs at once, a killed process and a failing source.
        first = await simulate_week(0)
        second = await simulate_week(0)

        assert first == second
        assert first.faults_met["write_killed"] == 1
        assert first.faults_met["runs_overlap"] == 1

    async def test_different_seeds_give_different_weeks(self) -> None:
        first = await simulate_week(1, days=2)
        second = await simulate_week(2, days=2)

        assert first.fingerprint != second.fingerprint

    async def test_a_plan_carried_out_twice_leaves_the_same_state(self) -> None:
        plan = plans.draw_week(3, profile.all_times_ten(BASE), days=3)

        assert await run_plan(plan) == await run_plan(plan)


@pytest.mark.requirement("FR7.1")
@pytest.mark.requirement("FR2.2")
@pytest.mark.requirement("QA3")
@pytest.mark.requirement("S1")
class TestWeeksFromTheProfile:
    @pytest.mark.parametrize("seed", range(4))
    async def test_a_week_breaks_no_invariant(self, seed: int) -> None:
        result = await simulate_week(seed)

        assert result.violations == ()
        assert result.model_disagreements == ()
        assert result.hours_run + result.outcomes.get("missed", 0) == 168

    @pytest.mark.slow
    @pytest.mark.parametrize("seed", range(4, 16))
    async def test_more_weeks_break_no_invariant(self, seed: int) -> None:
        result = await simulate_week(seed)

        assert result.violations == ()
        assert result.model_disagreements == ()

    @pytest.mark.slow
    @pytest.mark.parametrize("seed", range(8))
    async def test_weeks_with_every_fault_ten_times_as_likely_break_none(
        self, seed: int
    ) -> None:
        result = await simulate_week(seed, profile.all_times_ten(BASE))

        assert result.violations == ()
        assert result.model_disagreements == ()


@pytest.mark.requirement("FR7.1")
class TestWrittenWeeks:
    """Weeks whose outcome can be worked out by hand, to check that the simulation
    applies its plan and counts what happened."""

    async def test_a_quiet_week_sends_one_digest_a_day_at_the_delivery_hour(
        self,
    ) -> None:
        result = await run_plan(_plan(3))

        assert result.violations == ()

        assert result.outcomes == {
            "sent": 3,
            "skipped: already_sent_today": 3 * 15,
            "skipped: before_delivery_hour": 3 * 8,
        }

        assert (result.digests_sent, result.digests_delivered) == (3, 3)
        assert (result.days, result.days_without_digest) == (3, {})
        assert result.faults_met == {}
        assert result.failed_runs == 0

    async def test_a_quiet_week_walks_the_plain_cycle_of_each_model(self) -> None:
        result = await run_plan(_plan(2))

        assert result.model_disagreements == ()

        assert set(result.transitions) >= {
            "delivery :: not_due --run_ok--> not_due",
            "delivery :: not_due --reach_hour--> due",
            "delivery :: due --run_ok--> sent",
            "delivery :: sent --run_ok--> sent",
            "delivery :: sent --next_day--> not_due",
            "lease :: free --acquire_a--> live_a",
            "lease :: live_a --release_a--> free",
            "lease :: free --acquire_b--> live_b",
            "run_record :: absent --start--> running",
            "run_record :: running --advance--> running",
            "run_record :: running --finish_sent--> sent",
            "run_record :: sent --abandon--> sent",
        }

        assert result.transitions["delivery :: due --run_ok--> sent"] == 2

    async def test_three_refused_sends_use_the_day_up(self) -> None:
        refused = [
            HourPlan(index=_at(0, hour), email=plans.EMAIL_REFUSED)
            for hour in (8, 9, 10)
        ]

        result = await run_plan(_plan(2, *refused))

        assert result.violations == ()
        assert result.outcomes["failed"] == 3
        assert result.outcomes["skipped: delivery attempts used up today"] == 13
        assert result.days_without_digest == {"three failed runs": 1}
        assert result.faults_met == {"email_refused": 3}
        assert (result.digests_sent, result.failed_runs) == (1, 3)

        assert (
            "delivery :: failed_2 --run_email_fails--> exhausted" in result.transitions
        )

    async def test_a_refusal_before_the_delivery_hour_is_drawn_and_not_met(
        self,
    ) -> None:
        result = await run_plan(
            _plan(1, HourPlan(index=_at(0, 3), email=plans.EMAIL_REFUSED))
        )

        assert result.faults_drawn == {"email_refused": 1}
        assert result.faults_met == {}
        assert result.digests_sent == 1

    async def test_a_lost_answer_on_the_last_attempt_is_the_documented_exception(
        self,
    ) -> None:
        # The provider accepts the digest at the third attempt and the answer is
        # lost. The service records a failure, so the next day's digest carries the
        # same items again. This is the one case the inbox check leaves out
        # (`README.md`, Limitations), and the week reports that it used it.
        hours = [
            HourPlan(index=_at(0, 8), email=plans.EMAIL_REFUSED),
            HourPlan(index=_at(0, 9), email=plans.EMAIL_REFUSED),
            HourPlan(index=_at(0, 10), email=plans.EMAIL_REPLY_LOST),
        ]

        result = await run_plan(_plan(2, *hours))

        assert result.violations == ()
        assert result.deliveries_unknown == 1
        assert (result.digests_sent, result.digests_delivered) == (1, 2)
        assert result.days_without_digest == {}

    async def test_a_lost_answer_before_the_last_attempt_is_sent_again_unseen(
        self,
    ) -> None:
        result = await run_plan(
            _plan(1, HourPlan(index=_at(0, 8), email=plans.EMAIL_REPLY_LOST))
        )

        assert result.violations == ()
        assert result.deliveries_unknown == 0
        assert (result.digests_sent, result.digests_delivered) == (1, 1)
        assert result.outcomes["failed"] == 1

    async def test_a_day_with_no_run_from_the_delivery_hour_on_is_counted_as_such(
        self,
    ) -> None:
        missed = [HourPlan(index=_at(0, hour), missed=True) for hour in range(8, 24)]

        result = await run_plan(_plan(2, *missed))

        assert result.violations == ()
        assert result.outcomes["missed"] == 16
        assert result.days_without_digest == {"no run from the delivery hour on": 1}

    async def test_of_two_runs_at_once_one_is_refused_the_lease(self) -> None:
        result = await run_plan(_plan(1, HourPlan(index=_at(0, 8), overlap=True)))

        assert result.violations == ()
        assert result.model_disagreements == ()
        assert result.outcomes["sent"] == 1
        assert result.outcomes["skipped: another run is in progress"] == 1
        assert result.digests_delivered == 1

        assert {
            "lease :: live_a --acquire_b--> live_a",
            "lease :: live_b --acquire_a--> live_b",
        } & set(result.transitions)

    @pytest.mark.requirement("FR1.5")
    async def test_failing_sources_do_not_stop_the_digest(self) -> None:
        failing = HourPlan(
            index=_at(0, 8),
            source_faults=(
                ("alpha", plans.SOURCE_ERROR),
                ("beta", plans.SOURCE_RAISES),
            ),
        )

        result = await run_plan(_plan(1, failing))

        assert result.violations == ()
        assert result.outcomes["sent"] == 1
        assert result.faults_met == {"source_error": 1, "source_raises": 1}

    async def test_with_every_source_down_the_next_hour_sends(self) -> None:
        down = HourPlan(
            index=_at(0, 8),
            source_faults=tuple((source, plans.SOURCE_TIMEOUT) for source in _SOURCES),
        )

        result = await run_plan(_plan(1, down))

        assert result.violations == ()
        assert result.outcomes["skipped: nothing new to send"] == 1
        assert result.outcomes["sent"] == 1
        assert result.faults_met == {"source_timeout": 3}

    async def test_a_model_outage_fails_the_run_and_the_next_hour_sends(self) -> None:
        result = await run_plan(_plan(1, HourPlan(index=_at(0, 8), llm_outage=True)))

        assert result.violations == ()
        assert result.outcomes["failed"] == 1
        assert result.outcomes["sent"] == 1
        assert result.faults_met == {"llm_outage": 1}

    @pytest.mark.parametrize("kind", ["quiz", "more", "less", "mute"])
    @pytest.mark.requirement("FR7.2")
    async def test_the_owner_follows_a_link_of_the_digest(self, kind: str) -> None:
        click = HourPlan(index=_at(0, 12), click=Click(kind=kind, pick=0.5))
        again = HourPlan(index=_at(0, 13), click=Click(kind=kind, pick=0.5))

        result = await run_plan(_plan(2, click, again))

        assert result.violations == ()
        assert result.links_followed == {kind: 2}
        assert result.digests_sent == 2

    async def test_a_link_before_any_digest_is_not_followed(self) -> None:
        click = HourPlan(index=_at(0, 2), click=Click(kind="quiz", pick=0.5))

        result = await run_plan(_plan(1, click))

        assert result.links_followed == {}


@pytest.mark.requirement("FR7.1")
class TestClockChanges:
    async def test_the_hour_the_spring_change_skips_is_caught_up(self) -> None:
        # On 29 March 2026 London goes from 01:00 to 02:00, so a delivery hour of 1
        # does not exist that Sunday. The week is 167 hours long; the 168th run
        # falls on the next Monday, before the hour.
        start = datetime(2026, 3, 23, tzinfo=ZoneInfo("Europe/London")).astimezone(UTC)

        result = await run_plan(_plan(7, start=start, delivery_hour=1))

        assert result.violations == ()
        assert (result.days, result.days_without_digest) == (7, {})
        assert result.digests_sent == 7

    async def test_the_long_sunday_of_the_autumn_change_gets_one_digest(self) -> None:
        # On 25 October 2026 the hour from 01:00 to 02:00 comes twice. 168 hours
        # end an hour before that Sunday does, so six days lie whole in the week.
        start = datetime(2026, 10, 19, tzinfo=ZoneInfo("Europe/London")).astimezone(UTC)

        result = await run_plan(_plan(7, start=start, delivery_hour=1))

        assert result.violations == ()
        assert result.days == 6
        assert result.digests_sent == 7

    async def test_a_zone_half_an_hour_off_sends_in_its_own_morning(self) -> None:
        start = datetime(2026, 6, 1, tzinfo=ZoneInfo("Asia/Kolkata")).astimezone(UTC)

        result = await run_plan(_plan(2, start=start, timezone="Asia/Kolkata"))

        assert result.violations == ()
        assert result.outcomes["skipped: before_delivery_hour"] == 2 * 8
        assert result.digests_sent == 2


@pytest.mark.requirement("S1")
@pytest.mark.requirement("FR7.1")
class TestFaultAtEveryWrite:
    """The profile puts a database fault at any write with a small probability. Here
    one is put at each write of the first sending run in turn."""

    @staticmethod
    async def _with_fault_at(position: int, kind: str) -> WeekResult:
        fault = HourPlan(index=_at(0, 8), **{kind: position})  # type: ignore[arg-type]  # One of the three positions, all `int | None`.

        return await run_plan(_plan(2, fault))

    @pytest.mark.parametrize("kind", ["write_fails_at", "write_killed_at"])
    @pytest.mark.parametrize("position", [1, 2, 3, 4, 30])
    async def test_the_day_still_gets_its_one_digest(
        self, kind: str, position: int
    ) -> None:
        result = await self._with_fault_at(position, kind)

        assert result.violations == ()
        assert result.faults_met == {kind.removesuffix("_at"): 1}
        assert (result.digests_delivered, result.days_without_digest) == (2, {})

    @pytest.mark.slow
    @pytest.mark.parametrize(
        "kind", ["write_fails_at", "write_cancelled_at", "write_killed_at"]
    )
    async def test_at_every_write_of_a_sending_run(self, kind: str) -> None:
        met = kind.removesuffix("_at")
        position = 0
        killed_after_send = 0

        while True:
            position += 1
            result = await self._with_fault_at(position, kind)

            if met not in result.faults_met:
                break

            assert result.violations == (), position
            assert result.model_disagreements == (), position
            assert result.digests_delivered == 2, position

            killed_after_send += (
                "delivery :: due --kill_after_send--> failed_1" in result.transitions
            )

        # A sending run over three new items makes some forty writes, and exactly
        # one of them is the record of the send.
        assert position > 30
        assert killed_after_send == (kind == "write_killed_at")


class TestTheChecksCanFail:
    """Each check is shown a service broken in the way it exists to catch. A check
    that passes here would pass on anything."""

    async def test_i2_sees_an_item_sent_twice(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def nothing_sent(_self: object, _ids: Sequence[str]) -> set[str]:
            return set()

        async def no_titles(_self: object, _since: datetime) -> list[str]:
            return []

        monkeypatch.setattr(ItemRepository, "filter_already_sent", nothing_sent)
        monkeypatch.setattr(ItemRepository, "sent_titles_since", no_titles)

        result = await run_plan(_plan(2))

        assert {"I2", "I2 inbox"} <= _rules(result)
        assert result.violations[0].hour == _at(1, 8)

    async def test_i3_sees_a_lease_that_is_not_freed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def keep(_self: object, _holder: str) -> None:
            return None

        monkeypatch.setattr(RunRepository, "release_lease", keep)

        result = await run_plan(_plan(1))

        assert _rules(result) >= {"I3"}
        assert result.violations[0].hour == 0

    async def test_i4_sees_a_run_that_is_never_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def leave_open(_self: object, _run_id: str, **_fields: object) -> None:
            return None

        async def abandon_nothing(_self: object, **_fields: object) -> None:
            return None

        monkeypatch.setattr(RunRepository, "finish", leave_open)
        monkeypatch.setattr(RunRepository, "abandon_unfinished", abandon_nothing)

        result = await run_plan(_plan(1))

        assert "I4" in _rules(result)
        assert result.violations[0].hour == _at(0, 8)

    async def test_i1_sees_a_digest_recorded_as_sent_that_never_went_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        record = DigestRepository.set_delivery_status

        async def always_sent(
            self: DigestRepository,
            digest_id: str,
            _status: DeliveryStatus,
            _error: str | None,
        ) -> None:
            await record(self, digest_id, DeliveryStatus.SENT, None)

        monkeypatch.setattr(DigestRepository, "set_delivery_status", always_sent)
        refused = HourPlan(index=_at(0, 8), email=plans.EMAIL_REFUSED)

        result = await run_plan(_plan(1, refused))

        assert "I1" in _rules(result)

    async def test_i5_sees_a_fourth_failed_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def none_failed(_self: object, _since: datetime) -> int:
            return 0

        monkeypatch.setattr(RunRepository, "count_failed_since", none_failed)

        refused = [
            HourPlan(index=_at(0, hour), email=plans.EMAIL_REFUSED)
            for hour in range(8, 13)
        ]

        result = await run_plan(_plan(1, *refused))

        assert {"I5", "FR7.1 when due"} <= _rules(result)
        assert result.violations[0].hour == _at(0, 11)

    async def test_fr7_1_sees_a_second_digest_on_one_day(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def never_sent(_self: object) -> str | None:
            return None

        monkeypatch.setattr(DigestRepository, "latest_sent_date", never_sent)

        later = HourPlan(
            index=_at(0, 12),
            new_items=(NewItem(source="alpha", slug="late", story="late"),),
        )

        result = await run_plan(_plan(1, later))

        assert {"FR7.1 one a day", "FR7.1 when due"} <= _rules(result)
        assert result.violations[0].hour == _at(0, 12)

    async def test_fr7_1_sees_a_due_digest_that_is_not_sent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def never_due(
            _profile: object, now: datetime, *, last_sent_date: str | None
        ) -> ScheduleDecision:
            return ScheduleDecision(
                send=False, local_date=f"{now:%Y-%m-%d}", reason="never"
            )

        monkeypatch.setattr(schedule, "should_send_now", never_due)

        result = await run_plan(_plan(1))

        assert _rules(result) == {"FR7.1 when due"}
        assert result.violations[0].hour == _at(0, 8)

        assert result.violations[0].detail == (
            "a digest was due and the run ended 'skipped: never'"
        )

    async def test_the_inbox_check_sees_a_second_digest_built_after_a_lost_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The exception for a lost answer covers a digest whose day is over. Within
        # its day the digest must be sent again under its own key; a service that
        # builds a new one instead is caught.
        async def build_anew(*_arguments: object, **_fields: object) -> None:
            return None

        monkeypatch.setattr(run, "_resend_undelivered", build_anew)
        lost = HourPlan(index=_at(0, 8), email=plans.EMAIL_REPLY_LOST)

        result = await run_plan(_plan(1, lost))

        assert {"I2 inbox", "FR7.1 one a day"} <= _rules(result)

    async def test_a_violation_names_its_seed_and_hour(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def keep(_self: object, _holder: str) -> None:
            return None

        monkeypatch.setattr(RunRepository, "release_lease", keep)

        result = await simulate_week(11, days=1)

        assert (result.violations[0].seed, result.violations[0].hour) == (11, 0)
        assert not result.clean
