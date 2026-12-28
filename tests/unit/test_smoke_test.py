"""The parts of the smoke test that can be wrong without a database."""

import os
import subprocess
import sys
import zoneinfo
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest

from app import metrics
from scripts import smoke_test


@pytest.mark.parametrize("hour", range(24))
def test_the_reader_is_always_in_the_hour_after_noon(hour: int) -> None:
    now = datetime(2026, 12, 25, hour, 59, tzinfo=UTC)

    zone = zoneinfo.ZoneInfo(smoke_test.noon_zone(now))

    assert now.astimezone(zone).hour == 12


@pytest.mark.parametrize("command", ["serve", "deliver"])
def test_a_process_gets_what_its_command_requires(command: str) -> None:
    given = smoke_test.environments(
        api_url="postgresql://aid_api@127.0.0.1/aid",
        app_url="postgresql://aid_app@127.0.0.1/aid",
        provider_url="http://127.0.0.1:8025",
    )

    checked = subprocess.run(
        [
            Path(sys.executable).parent / "aid",
            "config",
            "check",
            "--allow-examples",
            "--command",
            command,
        ],
        env={"PATH": os.environ["PATH"], **given[command]},
        check=False,
        capture_output=True,
        text=True,
    )

    assert (checked.returncode, checked.stdout) == (0, f"{command}: ok\n")


class TestMetrics:
    def test_the_registry_has_every_metric(self) -> None:
        assert smoke_test.missing_metrics(metrics.render().decode()) == []

    def test_a_metric_that_is_not_served_is_named(self) -> None:
        exposed = metrics.render().decode().replace("aid_flag", "aid_other")

        assert smoke_test.missing_metrics(exposed) == ["aid_flag"]

    def test_only_sent_deliveries_are_counted(self) -> None:
        exposed = (
            'aid_deliveries_total{state="queued"} 5.0\n'
            'aid_deliveries_total{state="sent"} 1.0\n'
        )

        assert smoke_test.sent_count(exposed) == 1


def test_an_edition_passes_the_gate_and_fills_every_section() -> None:
    rows = smoke_test.entry_rows("edition-1", datetime.now(UTC))

    assert len(rows) >= 20
    assert len({row[4] for row in rows}) == 7
    assert all('"url":"https://example.org/stories/' in str(row[10]) for row in rows)
