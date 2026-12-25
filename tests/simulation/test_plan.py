"""The plan of a week is the whole of its randomness, so the claim that weeks are
independent draws from the stated profile rests on these properties: a plan is a
function of its seed, it reads no other source of chance, and the faults in it come
at the rates the profile states."""

import dataclasses
import math
import random
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.simulation import plan as plans
from tests.simulation.plan import draw_week
from tests.simulation.profile import BASE

_PLANS = 300


@pytest.fixture(scope="module")
def drawn() -> list[plans.WeekPlan]:
    return [draw_week(seed, BASE) for seed in range(_PLANS)]


def _share_is_plausible(count: int, trials: int, rate: float) -> bool:
    """Whether the count is within 3.3 standard deviations of what the stated rate
    gives, which a correct generator misses once in a thousand samples. The seeds
    are fixed, so the answer is the same on every run; the wide margin keeps the
    choice of seeds from deciding it."""

    spread = math.sqrt(trials * rate * (1 - rate))

    return abs(count - trials * rate) <= 3.3 * spread


class TestDeterminism:
    def test_the_same_seed_gives_the_same_plan(self) -> None:
        assert draw_week(7, BASE) == draw_week(7, BASE)

    def test_different_seeds_give_different_plans(self) -> None:
        assert draw_week(7, BASE) != draw_week(8, BASE)

    def test_the_global_generator_is_neither_read_nor_moved(self) -> None:
        random.seed(1)
        first = draw_week(7, BASE)
        state = random.getstate()
        random.seed(2)
        second = draw_week(7, BASE)

        assert first == second
        random.seed(1)
        assert random.getstate() == state

    def test_a_week_is_168_hours_in_order(self) -> None:
        plan = draw_week(3, BASE)

        assert [hour.index for hour in plan.hours] == list(range(168))

    def test_more_days_give_more_hours(self) -> None:
        assert len(draw_week(3, BASE, days=2).hours) == 48


class TestTheWeekDrawn:
    def test_every_week_starts_at_a_local_monday_midnight(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        for plan in drawn:
            local = plan.start.astimezone(ZoneInfo(plan.timezone))

            assert (local.weekday(), local.hour, local.minute) == (0, 0, 0), plan.seed
            assert local.year == BASE.year

    def test_both_london_clock_change_weeks_come_up(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        # A week with a clock change is an hour shorter or longer than 168 hours.
        lengths = set()

        for plan in drawn:
            zone = ZoneInfo(plan.timezone)
            local = plan.start.astimezone(zone)
            next_monday = (local + timedelta(days=7)).replace(tzinfo=zone)

            if plan.timezone == "Europe/London":
                lengths.add((next_monday - plan.start) // timedelta(hours=1))

        assert lengths == {167, 168, 169}

    def test_time_zones_come_at_their_weights(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        for timezone, weight in BASE.timezones:
            count = sum(plan.timezone == timezone for plan in drawn)

            assert _share_is_plausible(count, _PLANS, weight), timezone

    def test_half_the_weeks_use_the_deployed_delivery_hour(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        # Hour 8 is drawn as deployed with 0.5 and as one of 24 with the rest.
        count = sum(plan.delivery_hour == 8 for plan in drawn)

        assert _share_is_plausible(count, _PLANS, 0.5 + 0.5 / 24)
        assert {plan.delivery_hour for plan in drawn} == set(range(24))


class TestRates:
    def test_hourly_faults_come_at_the_stated_rates(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        hours = [hour for plan in drawn for hour in plan.hours]

        for name, rate, count in (
            ("hour_missed", BASE.hour_missed, sum(hour.missed for hour in hours)),
            ("runs_overlap", BASE.runs_overlap, sum(hour.overlap for hour in hours)),
            (
                "link_followed",
                BASE.link_followed,
                sum(hour.click is not None for hour in hours),
            ),
        ):
            assert _share_is_plausible(count, len(hours), rate), name

    def test_an_outage_holds_at_its_stationary_share(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        # A two-state chain that starts an outage with p and keeps it with c is in
        # the outage for p / (1 - c + p) of the hours. Hours of one outage are not
        # independent, so the share is compared with a wide margin, not an interval.
        hours = [hour for plan in drawn for hour in plan.hours]
        refused = sum(hour.email == plans.EMAIL_REFUSED for hour in hours)
        expected = BASE.email_refused / (1 - BASE.outage_continues + BASE.email_refused)

        assert refused / len(hours) == pytest.approx(expected, rel=0.15)

    def test_a_write_fault_falls_on_each_write_with_the_stated_rate(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        # The position of the first failing write is geometric: it is among the
        # first hundred with probability 1 - (1 - rate)^100.
        hours = [hour for plan in drawn for hour in plan.hours]

        early = sum(
            hour.write_fails_at is not None and hour.write_fails_at <= 100
            for hour in hours
        )

        assert _share_is_plausible(early, len(hours), 1 - (1 - BASE.write_fails) ** 100)

    def test_new_items_come_at_the_stated_rate(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        items = sum(len(hour.new_items) for plan in drawn for hour in plan.hours)
        expected = _PLANS * 7 * len(BASE.sources) * BASE.items_per_source_per_day

        assert items == pytest.approx(expected, rel=0.03)

    def test_a_fifth_of_the_items_repeat_a_story(
        self, drawn: list[plans.WeekPlan]
    ) -> None:
        items = [
            item for plan in drawn for hour in plan.hours for item in hour.new_items
        ]

        repeats = sum(item.story != item.slug for item in items)

        # The first item of a week has no story to repeat, so the share is a
        # little under the rate.
        assert repeats / len(items) == pytest.approx(BASE.story_repeated, abs=0.01)

    def test_a_rate_of_zero_draws_no_fault(self) -> None:
        quiet = dataclasses.replace(BASE, **dict.fromkeys(_RATES_AND_OWNER, 0.0))

        plan = draw_week(5, quiet)

        assert not any(hour.has_fault or hour.click for hour in plan.hours)

    def test_a_rate_of_one_draws_the_fault_every_hour(self) -> None:
        plan = draw_week(
            5, dataclasses.replace(BASE, hour_missed=1.0, write_killed=1.0)
        )

        assert all(hour.missed for hour in plan.hours)
        assert all(hour.write_killed_at == 1 for hour in plan.hours)

    def test_an_outage_that_always_continues_never_ends(self) -> None:
        plan = draw_week(5, dataclasses.replace(BASE, outage_continues=1.0))
        refused = [hour.email == plans.EMAIL_REFUSED for hour in plan.hours]

        assert any(refused)
        assert refused[refused.index(True) :] == [True] * (168 - refused.index(True))


class TestCuttingAPlanDown:
    def test_faults_are_kept_only_in_the_named_hours(self) -> None:
        plan = draw_week(0, dataclasses.replace(BASE, hour_missed=0.5))
        kept = [hour.index for hour in plan.hours if hour.has_fault][:2]

        cut = plan.without_faults_except(*kept)

        assert [hour.index for hour in cut.hours if hour.has_fault] == kept

        assert [hour.new_items for hour in cut.hours] == [
            hour.new_items for hour in plan.hours
        ]


_RATES_AND_OWNER = (
    "source_error",
    "source_raises",
    "source_timeout",
    "email_refused",
    "email_reply_lost",
    "llm_outage",
    "llm_reply_invalid",
    "llm_call_error",
    "write_fails",
    "write_cancelled",
    "write_killed",
    "hour_missed",
    "runs_overlap",
    "link_followed",
)
