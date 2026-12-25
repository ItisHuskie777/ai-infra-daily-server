"""The record of a timezone the system does not know.

The profile is edited by the owner. A misspelt zone does not stop the digest: the
schedule falls back to UTC, and the email then arrives at the wrong hour. The
warning is the only place that says why."""

from datetime import UTC

import pytest

from app.pipeline import schedule
from tests.instrumentation import logs


def test_an_unknown_timezone_is_named_when_utc_is_used_instead(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zone = schedule.zone_for("Mars/Olympus_Mons")

    assert zone is UTC

    assert logs.interface_record(caplog, "Unknown timezone; using UTC.") == {
        "timezone": "Mars/Olympus_Mons"
    }


def test_a_known_timezone_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    schedule.zone_for("Europe/London")

    assert logs.interface_records(caplog, "Unknown timezone; using UTC.") == []
