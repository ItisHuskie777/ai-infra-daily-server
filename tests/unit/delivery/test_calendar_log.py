"""The record of a timezone the system does not know: the reader's digest arrives at the
hour of UTC then, and the warning is the only place that says why."""

from datetime import UTC

import pytest

from app.delivery import calendar
from tests.instrumentation import logs


def test_an_unknown_timezone_is_named_when_utc_is_used_instead(
    caplog: pytest.LogCaptureFixture,
) -> None:
    zone = calendar._zone_for("Mars/Olympus_Mons")

    assert zone is UTC

    assert logs.interface_record(caplog, "Unknown timezone; using UTC.") == {
        "timezone": "Mars/Olympus_Mons"
    }


def test_a_known_timezone_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    calendar._zone_for("Europe/London")

    assert logs.interface_records(caplog, "Unknown timezone; using UTC.") == []
