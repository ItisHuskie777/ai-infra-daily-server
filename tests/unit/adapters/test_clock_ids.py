"""Example tests for the two smallest adapters, the system clock and the id source.

Both have a single behaviour; the tests state the contract the rest of the service
relies on: time is aware and in UTC, and ids are distinct.
"""

import uuid
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app.adapters import clock
from app.adapters import ids
from app.adapters.clock import SystemClock
from app.adapters.ids import RandomIds


class TestSystemClock:
    def test_now_is_aware_utc_and_close_to_the_real_time(self) -> None:
        before = datetime.now(tz=UTC)

        now = clock.default().now()

        assert now.tzinfo is UTC
        assert before <= now <= before + timedelta(seconds=5)

    def test_the_default_is_the_system_clock(self) -> None:
        assert isinstance(clock.default(), SystemClock)


class TestRandomIds:
    def test_an_id_is_a_canonical_uuid4(self) -> None:
        value = ids.default().new()

        parsed = uuid.UUID(value)

        assert str(parsed) == value
        assert parsed.version == 4

    def test_a_thousand_ids_are_distinct(self) -> None:
        source = RandomIds()

        assert len({source.new() for _ in range(1000)}) == 1000
