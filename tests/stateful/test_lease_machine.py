"""State machine for the run lease (S1) with times as numbers.

The transition tests of model M1 use one `expire` event. This machine draws the clock
steps from values around the 90 minute lease, including exactly 90, and three holders.
A plain Python model of the lease predicts every answer of `acquire_lease`, and the
row in the database must equal the model after every step."""

from datetime import datetime
from datetime import timedelta

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import invariant
from hypothesis.stateful import rule

from app import settings
from app.repositories._common import to_iso
from tests.stateful.runner import AsyncMachine
from tests.stateful.runner import machine_settings

_HOLDERS = st.sampled_from(["run-a", "run-b", "run-c"])
_STEPS = st.sampled_from([0, 1, 30, 89, 90, 91, 180, 181]).map(
    lambda minutes: timedelta(minutes=minutes)
) | st.sampled_from([timedelta(seconds=1), timedelta(microseconds=1)])
_DURATION = timedelta(minutes=settings.RUN_LEASE_MINUTES)


class LeaseMachine(AsyncMachine):
    name = "lease"

    def __init__(self) -> None:
        super().__init__()
        self.holder: str | None = None
        self.expires_at: datetime | None = None

    def _is_live(self) -> bool:
        return self.expires_at is not None and self.expires_at >= self.world.clock.now()

    @rule(holder=_HOLDERS)
    def acquire(self, holder: str) -> None:
        self.steps += 1
        now = self.world.clock.now()
        keeps = self._is_live()
        expected = not keeps or self.holder == holder

        granted = self.do(
            self.world.ctx.runs.acquire_lease(holder, now=now, duration=_DURATION)
        )

        assert granted is expected

        if not keeps:
            self.holder = holder
            self.expires_at = now + _DURATION

    @rule(holder=_HOLDERS)
    def release(self, holder: str) -> None:
        self.steps += 1
        self.do(self.world.ctx.runs.release_lease(holder))

        if self.holder == holder:
            self.holder = None
            self.expires_at = None

    @rule(step=_STEPS)
    def advance(self, step: timedelta) -> None:
        self.steps += 1
        self.world.clock.advance(step)

    @invariant()
    def the_table_equals_the_model(self) -> None:
        rows = self.do(
            self.world.database.fetch_all("SELECT holder, expires_at FROM run_lease")
        )

        if self.holder is None or self.expires_at is None:
            assert rows == []
        else:
            assert rows == [
                {"holder": self.holder, "expires_at": to_iso(self.expires_at)}
            ]

    @invariant()
    def at_most_one_holder(self) -> None:
        row = self.do(
            self.world.database.fetch_one("SELECT COUNT(*) AS leases FROM run_lease")
        )

        assert row is not None
        assert int(str(row["leases"])) <= 1


LeaseMachine.TestCase.settings = machine_settings(fast_examples=50, fast_steps=30)


@pytest.mark.requirement("S1")
@pytest.mark.model("lease")
class TestLeaseMachine(LeaseMachine.TestCase):  # type: ignore[misc, name-defined]
    pass
