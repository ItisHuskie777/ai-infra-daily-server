"""State machine for sequences of pipeline runs with faults between them (FR7.1,
FR2.2, QA3, S1).

FR2.2 and FR7.1 are statements about every sequence of runs, and the interesting
sequences have a failure in the middle: the provider refuses, the provider accepts and
the answer is lost, a database write fails, the run is cancelled, the process dies at
some write. No single-input test design reaches "the email was accepted, the process
died before the send was recorded, the next run must send the same digest again and the
owner must still get one email".

Rules that are events of model M3 are checked against the model table. The fault rules
have no predicted state; the invariants I1 to I5 must hold after every one of them."""

import asyncio
from datetime import datetime
from datetime import timedelta

import pytest
from hypothesis import strategies as st
from hypothesis import target
from hypothesis.stateful import invariant
from hypothesis.stateful import rule

from app import settings
from app.pipeline import schedule
from tests.fakes.database import InjectedFault
from tests.fakes.database import ProcessKilled
from tests.instrumentation import invariants
from tests.instrumentation.recorder import RECORDER
from tests.model.drivers import DeliveryDriver
from tests.models import delivery
from tests.models import walks
from tests.stateful.runner import AsyncMachine
from tests.stateful.runner import machine_settings

_MODEL_EVENTS = st.sampled_from(delivery.MODEL.events)
_FAULTS = st.sampled_from(["fail", "cancel", "kill"])
# A sent run makes about 60 writes; a fault past the last write of a run does nothing.
_WRITES = st.integers(min_value=1, max_value=70)
_WANTED_PAIRS = walks.pair_labels(delivery.MODEL)
_LEASE = timedelta(minutes=settings.RUN_LEASE_MINUTES + 1)


class DeliveryMachine(AsyncMachine):
    name = "delivery"

    def __init__(self) -> None:
        super().__init__()
        self.driver = DeliveryDriver(self.world)
        self.do(self.driver.prepare())
        self.state = delivery.MODEL.initial
        self.forced_today = 0
        self.day = self._day_start()
        # Set once a digest the provider accepted is left unrecorded past its own day.
        # From then on the service cannot know the items reached the owner.
        self.delivery_unknown_for_good = False
        self.last_run_was_killed = False
        RECORDER.start(delivery.MODEL.name, id(self))

    def _day_start(self) -> datetime:
        return schedule.start_of_local_day(settings.TIMEZONE, self.world.clock.now())

    def _new_day_check(self) -> None:
        if self._day_start() != self.day:
            self.day = self._day_start()
            self.forced_today = 0

    @rule(event=_MODEL_EVENTS)
    def model_event(self, event: str) -> None:
        self.steps += 1
        step = delivery.MODEL.step(self.state, event)

        if event == delivery.FORCE_OK:
            self._new_day_check()
            self.forced_today += 1

        day_before = self._day_start()
        output = self.do(self.driver.apply(event))

        # The model describes one day. A kill late in the evening is followed by a
        # wait of 91 minutes that ends on the next day, where nothing is due yet.
        crossed_midnight = (
            event != delivery.NEXT_DAY and self._day_start() != day_before
        )

        expected = delivery.NOT_DUE if crossed_midnight else step.target

        self._new_day_check()
        reached = self.do(self.driver.state())
        assert reached == expected, f"{step.label}: the service is in {reached!r}"

        if step.output is not None:
            assert output == step.output, f"{step.label}: the service said {output!r}"

        self.state = reached
        self.last_run_was_killed = output == delivery.OUT_KILLED

        if crossed_midnight:
            RECORDER.start(delivery.MODEL.name, id(self))
        else:
            RECORDER.record(delivery.MODEL.name, step, id(self))

    @rule(fault=_FAULTS, nth=_WRITES)
    def run_with_a_fault_at_the_nth_write(self, fault: str, nth: int) -> None:
        """A run in which one database write fails, is cancelled, or is the last thing
        the process does."""

        self.steps += 1
        world = self.world
        world.email.recover()
        world.new_items("alpha", 2)
        world.new_items("beta", 1)

        arm = {
            "fail": world.database.fail_at,
            "cancel": world.database.cancel_at,
            "kill": world.database.kill_at,
        }[fault]

        arm(nth)
        killed = False

        try:
            self.do(world.run())
        except InjectedFault, asyncio.CancelledError:
            pass
        except ProcessKilled:
            killed = True

        world.database.revive()
        self.last_run_was_killed = killed
        self._wait_out_a_lease_left_behind()
        self.state = self.do(self.driver.state())
        RECORDER.start(delivery.MODEL.name, id(self))

    @rule()
    def run_whose_send_is_accepted_and_the_answer_lost(self) -> None:
        self.steps += 1
        self.world.email.recover()
        self.world.new_items("gamma", 2)
        self.world.email.lose_reply()

        self.do(self.world.run())

        self.world.email.recover()
        self.last_run_was_killed = False
        self.state = self.do(self.driver.state())
        RECORDER.start(delivery.MODEL.name, id(self))

    @rule(hours=st.integers(min_value=1, max_value=5))
    def hours_pass(self, hours: int) -> None:
        self.steps += 1
        self.world.clock.advance(timedelta(hours=hours))
        self._new_day_check()
        self.state = self.do(self.driver.state())
        RECORDER.start(delivery.MODEL.name, id(self))

    def teardown(self) -> None:
        # Steers the search toward runs that add pairs of model transitions nothing
        # has covered yet. Hypothesis takes one value per run, so it is given here.
        target(
            -float(RECORDER.uncovered_pairs(delivery.MODEL.name, _WANTED_PAIRS)),
            label="pairs of model M3 still to cover",
        )

        super().teardown()

    def _wait_out_a_lease_left_behind(self) -> None:
        """A fault at the write that frees the lease, or a kill anywhere, leaves the
        lease held. Nothing runs until it has run out, so the clock moves there."""

        left = self.do(invariants.lease_left_behind(self.world.ctx))

        if left:
            self.world.clock.advance(_LEASE)
            self._new_day_check()

    def _note_deliveries_the_service_cannot_know_of(self) -> None:
        rows = self.do(
            self.world.database.fetch_all(
                "SELECT id, date FROM digests WHERE delivery_status != 'sent'"
            )
        )

        today = self.world.clock.now().astimezone(schedule.zone_for(settings.TIMEZONE))
        delivered = set(self.world.email.delivered_keys)

        for row in rows:
            if str(row["id"]) in delivered and str(row["date"]) < f"{today:%Y-%m-%d}":
                self.delivery_unknown_for_good = True

    @invariant()
    def i1_a_digest_recorded_as_sent_was_delivered_once(self) -> None:
        assert (
            self.do(
                invariants.sent_without_email(self.world.database, self.world.email)
            )
            == []
        )

    @invariant()
    def i2_no_item_is_in_two_sent_digests(self) -> None:
        assert self.do(invariants.items_sent_twice(self.world.ctx)) == []

    @invariant()
    def i2_no_item_reaches_the_owner_twice(self) -> None:
        self._note_deliveries_the_service_cannot_know_of()

        if not self.delivery_unknown_for_good:
            assert (
                self.do(
                    invariants.items_delivered_twice(
                        self.world.database, self.world.email
                    )
                )
                == []
            )

    @invariant()
    def i3_no_live_lease_is_left(self) -> None:
        assert (
            self.do(invariants.live_lease(self.world.ctx, self.world.clock.now())) == []
        )

    @invariant()
    def i4_only_a_killed_run_is_left_open(self) -> None:
        open_runs = self.do(invariants.unfinished_runs(self.world.ctx))

        assert len(open_runs) <= 1

    @invariant()
    def i5_at_most_three_failed_runs_a_day(self) -> None:
        assert (
            self.do(
                invariants.too_many_attempts(
                    self.world.ctx, self.day, forced_runs=self.forced_today
                )
            )
            == []
        )


DeliveryMachine.TestCase.settings = machine_settings(fast_examples=15, fast_steps=12)


@pytest.mark.requirement("FR7.1")
@pytest.mark.requirement("FR2.2")
@pytest.mark.requirement("QA3")
@pytest.mark.requirement("S1")
@pytest.mark.model("delivery")
class TestDeliveryMachine(DeliveryMachine.TestCase):  # type: ignore[misc, name-defined]
    pass
