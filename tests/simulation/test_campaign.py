"""The campaign runner turns weeks into the numbers that are reported, so its
arithmetic is checked on weeks small enough to add up by hand, and one week is made in
a worker process to see that it is the week made here."""

import dataclasses
from collections import Counter

import pytest

from scripts import simulate
from scripts import stats
from tests.simulation.profile import BASE
from tests.simulation.week import simulate_week


def _week(**fields: object) -> simulate.Week:
    return {
        "seed": 0,
        "timezone": "Europe/London",
        "start": "2026-11-02T00:00:00+00:00",
        "days": 7,
        "days_without_digest": {},
        "digests_delivered": 7,
        "failed_runs": 0,
        "deliveries_unknown": 0,
        "violations": [],
        **fields,
    }


class TestAvailability:
    def test_days_without_a_digest_are_added_over_weeks_and_reasons(self) -> None:
        weeks = [
            _week(),
            _week(days_without_digest={"three failed runs": 1}),
            _week(days=6, days_without_digest={"three failed runs": 1, "other": 1}),
        ]

        days, without, low, high = simulate.availability(weeks)

        assert (days, without) == (20, 3)
        assert (low, high) == stats.wilson_interval(17, 20)

    def test_a_sensitivity_row_is_per_week(self) -> None:
        weeks = [
            _week(failed_runs=3, digests_delivered=6),
            _week(failed_runs=0, digests_delivered=7),
        ]

        row = simulate.sensitivity_row("email_refused x10", weeks)

        assert row["weeks"] == 2
        assert row["digests_per_week"] == 6.5
        assert row["failed_runs_per_week"] == 1.5
        assert row["weeks_with_a_violation"] == 0
        assert row["upper_bound"] == stats.clopper_pearson_upper(0, 2)
        assert row["violations"] == []

    def test_a_week_with_several_violations_is_one_failed_week(self) -> None:
        broken = _week(
            seed=41,
            violations=[
                {"seed": 41, "hour": 9, "rule": "I3", "detail": "lease left"},
                {"seed": 41, "hour": 10, "rule": "I3", "detail": "lease left"},
            ],
        )

        row = simulate.sensitivity_row("base", [_week(), broken, _week()])

        assert row["weeks_with_a_violation"] == 1
        assert row["upper_bound"] == stats.clopper_pearson_upper(1, 3)

        assert row["violations"] == [
            "- seed 41, hour 9, I3: lease left (2 in the week)"
        ]


class TestBoundLines:
    def test_no_failure_in_3000_weeks(self) -> None:
        text = "\n".join(simulate.bound_lines(0, 3000))

        assert "(Clopper-Pearson) | 0.0998% |" in text
        assert "| Rule of three, 3 / n | 0.1000% |" in text
        assert "next 52 weeks break none, uniform prior, Beta(1, 1) | 98.30% |" in text

    def test_the_rule_of_three_is_not_quoted_once_a_week_has_failed(self) -> None:
        text = "\n".join(simulate.bound_lines(1, 3000))

        assert "Rule of three" not in text
        assert "| 0.1580% |" in text


class TestCoverageLines:
    def test_only_transitions_of_the_models_are_counted(self) -> None:
        transitions = Counter(
            {
                "lease :: free --acquire_a--> live_a": 5,
                "lease :: not a transition": 1,
            }
        )

        pairs = Counter(
            {"lease :: free --acquire_a--> live_a :: live_a --release_a--> free": 5}
        )

        lines = simulate.coverage_lines(transitions, pairs)

        assert "| lease | 25 | 1 (4%) | 125 | 1 (1%) |" in lines
        assert "- lease :: live_a --release_a--> free" in lines
        assert "- lease :: free --acquire_a--> live_a" not in lines


class TestClockChange:
    @pytest.mark.parametrize(
        ("timezone", "start", "changes"),
        [
            ("Europe/London", "2026-03-23T00:00:00+00:00", True),
            ("Europe/London", "2026-10-18T23:00:00+00:00", True),
            ("Europe/London", "2026-11-02T00:00:00+00:00", False),
            ("Asia/Shanghai", "2026-03-22T16:00:00+00:00", False),
        ],
    )
    def test_a_week_with_a_clock_change_is_not_168_hours_long(
        self, timezone: str, start: str, *, changes: bool
    ) -> None:
        week = _week(timezone=timezone, start=start)

        assert simulate._has_clock_change(week) is changes


@pytest.mark.slow
class TestWorkerProcesses:
    async def test_a_week_made_in_a_worker_is_the_week_made_here(self) -> None:
        # The campaign and a replay run in different processes; the replay is only
        # evidence if the week does not depend on the process it was made in.
        made, _seconds = simulate.run_weeks(BASE, range(2), processes=2)

        assert made == [
            dataclasses.asdict(await simulate_week(seed, BASE)) for seed in range(2)
        ]
