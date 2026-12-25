"""The Hypothesis profiles must mean the same on a developer's machine and on a CI
runner. Hypothesis changes its own defaults when a `CI` environment variable exists,
and a profile that leaves a setting out inherits the default, so each profile is
checked for the settings the tests rely on."""

import pytest
from hypothesis import settings


def test_the_fast_profile_replays_the_same_cases() -> None:
    fast = settings.get_profile("fast")

    assert fast.derandomize is True
    assert fast.max_examples == 50


@pytest.mark.parametrize(("profile", "cases"), [("ci", 200), ("nightly", 2000)])
def test_the_exploring_profiles_draw_new_cases_and_keep_failures(
    profile: str, cases: int
) -> None:
    exploring = settings.get_profile(profile)

    assert exploring.derandomize is False
    assert exploring.database is not None
    assert exploring.max_examples == cases


def test_the_nightly_profile_runs_long_state_machines() -> None:
    assert settings.get_profile("nightly").stateful_step_count == 50
