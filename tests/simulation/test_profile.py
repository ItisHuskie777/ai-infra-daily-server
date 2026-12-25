"""The profile is the condition every number of the campaign holds under, so what a
variant changes and what a loaded file replaces is pinned here."""

import dataclasses
import json
from pathlib import Path

import pytest

from tests.simulation import profile
from tests.simulation.profile import BASE


class TestVariants:
    def test_times_ten_raises_one_rate_and_no_other(self) -> None:
        raised = BASE.times_ten("email_refused")

        assert raised.email_refused == pytest.approx(BASE.email_refused * 10)
        assert dataclasses.replace(raised, email_refused=BASE.email_refused) == BASE

    def test_a_raised_rate_stops_at_the_cap(self) -> None:
        high = dataclasses.replace(BASE, source_error=0.2)

        assert high.times_ten("source_error").source_error == profile.RATE_CAP

    def test_there_is_one_variant_per_fault_rate_and_one_with_all(self) -> None:
        variants = profile.variants(BASE)

        assert list(variants) == [
            "base",
            *(f"{field} x10" for field in profile.FAULT_RATES),
            "all x10",
        ]

        assert variants["base"] == BASE

    def test_all_together_raises_every_fault_rate(self) -> None:
        raised = profile.all_times_ten(BASE)

        for field in profile.FAULT_RATES:
            assert getattr(raised, field) == pytest.approx(getattr(BASE, field) * 10)

        assert raised.outage_continues == BASE.outage_continues
        assert raised.link_followed == BASE.link_followed

    def test_every_probability_of_the_profile_is_a_fault_rate_or_explained(
        self,
    ) -> None:
        # A rate added to the profile must be raised by the sensitivity runs, or be
        # named here as something that is not a fault.
        not_faults = {
            "outage_continues",
            "items_per_source_per_day",
            "story_repeated",
            "link_followed",
            "delivery_hour_as_deployed",
        }

        floats = {
            field.name
            for field in dataclasses.fields(BASE)
            if isinstance(getattr(BASE, field.name), float)
        }

        assert floats == set(profile.FAULT_RATES) | not_faults


class TestLoading:
    def test_a_profile_survives_json(self, tmp_path: Path) -> None:
        changed = dataclasses.replace(BASE, email_refused=0.123, sources=("one", "two"))
        path = tmp_path / "profile.json"
        path.write_text(json.dumps(profile.as_mapping(changed)), encoding="utf-8")

        assert profile.load(path) == changed

    def test_a_field_left_out_keeps_its_assumption(self) -> None:
        loaded = profile.from_mapping({"write_fails": 0.5})

        assert loaded == dataclasses.replace(BASE, write_fails=0.5)

    def test_the_output_of_the_database_script_is_read_from_its_profile_key(
        self,
    ) -> None:
        loaded = profile.from_mapping(
            {"rates": {"anything": 1}, "profile": {"hour_missed": 0.25}}
        )

        assert loaded == dataclasses.replace(BASE, hour_missed=0.25)

    def test_an_unknown_field_is_refused(self) -> None:
        with pytest.raises(AssertionError, match="email_refusals"):
            profile.from_mapping({"email_refusals": 0.1})
