"""Every way a run can end, driven through `run_pipeline` over fakes: one test per
skip reason and per outcome (FR7.1), with the failures injected at the email adapter,
at the model and at the n-th database write. Two sweeps put a fault at every write of a
run in turn, and a third at every read, because the requirement "one digest a day,
never two" has to hold wherever the process stops."""

import asyncio
import contextlib
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app.adapters.email import EmailError
from app.adapters.llm import LlmError
from app.models import DeliveryStatus
from app.models import DigestStyle
from app.models import Profile
from app.models import RunStatus
from tests.fakes.database import InjectedFault
from tests.fakes.database import ProcessKilled
from tests.fakes.llm import PLAN
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import Reply
from tests.fakes.world import START
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.system.conftest import digests
from tests.system.conftest import lease_holders
from tests.system.conftest import runs
from tests.system.conftest import sent_items
from tests.system.conftest import unfinished_runs

_HOUR = timedelta(hours=1)


async def _no_trace(world: World) -> bool:
    """A run the schedule skipped leaves no run record, digest or email."""

    return (
        await runs(world) == []
        and await digests(world) == []
        and world.email.attempts == []
        and await lease_holders(world) == []
    )


@pytest.mark.requirement("FR7.1")
class TestSchedule:
    async def test_a_run_before_the_delivery_hour_sends_nothing(
        self, world: World
    ) -> None:
        world.clock.set(datetime(2026, 11, 2, 7, 59, tzinfo=UTC))
        world.new_items("alpha", 2)

        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (
            RunStatus.SKIPPED,
            "before_delivery_hour",
        )

        assert outcome.digest_id is None
        assert await _no_trace(world)
        assert world.adapter.fetched == []

    async def test_a_run_at_the_delivery_hour_sends(self, world: World) -> None:
        world.clock.set(datetime(2026, 11, 2, 8, 0, tzinfo=UTC))
        world.new_items("alpha", 2)

        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (RunStatus.SENT, "sent")
        assert world.email.delivered_keys == [outcome.digest_id]

    async def test_force_sends_before_the_delivery_hour(self, world: World) -> None:
        world.clock.set(datetime(2026, 11, 2, 3, 0, tzinfo=UTC))
        world.new_items("alpha", 2)

        outcome = await world.run(force=True)

        assert outcome.status is RunStatus.SENT
        stored = await digests(world)
        assert [(d.date, d.delivery_status) for d in stored] == [("2026-11-02", "sent")]

    async def test_after_the_digest_went_out_later_runs_do_nothing(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        await world.run()
        calls, fetched = len(world.llm.calls), len(world.adapter.fetched)
        world.clock.advance(_HOUR)
        world.new_items("alpha", 2)

        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (
            RunStatus.SKIPPED,
            "already_sent_today",
        )

        assert len(world.llm.calls) == calls
        assert len(world.adapter.fetched) == fetched
        assert len(await runs(world)) == 1
        assert len(world.email.attempts) == 1

    async def test_the_next_local_day_sends_what_arrived_since(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        first = await world.run()
        late = world.new_items("alpha", 2)
        world.clock.advance(timedelta(days=1))

        second = await world.run()

        assert second.status is RunStatus.SENT
        assert second.digest_id != first.digest_id
        pairs = await sent_items(world)

        assert sorted(item for digest, item in pairs if digest == second.digest_id) == (
            sorted(item.id for item in late)
        )

    @pytest.mark.parametrize("force", [False, True])
    async def test_without_a_delivery_address_nothing_is_built(
        self, world: World, force: bool
    ) -> None:
        await world.ctx.preferences.save_profile(
            Profile(
                email="",
                timezone="Europe/London",
                delivery_hour=8,
                digest_style=DigestStyle.BALANCED,
            ),
            now=world.clock.now(),
        )

        world.new_items("alpha", 2)

        outcome = await world.run(force=force)

        assert (outcome.status, outcome.reason) == (
            RunStatus.SKIPPED,
            "no delivery email configured",
        )

        assert await _no_trace(world)

    async def test_the_delivery_hour_is_the_owners_local_hour(
        self, world: World
    ) -> None:
        await world.ctx.preferences.save_profile(
            Profile(
                email="owner@example.org",
                timezone="Asia/Shanghai",
                delivery_hour=8,
                digest_style=DigestStyle.BALANCED,
            ),
            now=world.clock.now(),
        )

        # 23:59 UTC on Sunday is 07:59 on Monday in Shanghai.
        world.clock.set(datetime(2026, 11, 1, 23, 59, tzinfo=UTC))
        world.new_items("alpha", 2)

        early = await world.run()
        world.clock.advance(timedelta(minutes=1))
        due = await world.run()

        assert early.reason == "before_delivery_hour"
        assert due.status is RunStatus.SENT
        assert [d.date for d in await digests(world)] == ["2026-11-02"]


class TestNothingToSend:
    async def test_with_no_new_items_the_run_is_recorded_as_skipped(
        self, world: World
    ) -> None:
        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (
            RunStatus.SKIPPED,
            "nothing new to send",
        )

        recorded = await runs(world)

        assert [(run.outcome, run.stage, run.detail) for run in recorded] == [
            (RunStatus.SKIPPED, "originals", "nothing new to send")
        ]

        assert recorded[0].finished_at == START
        assert world.email.attempts == []
        assert await digests(world) == []
        assert await lease_holders(world) == []

    async def test_a_skipped_day_is_retried_the_next_hour(self, world: World) -> None:
        await world.run()
        world.clock.advance(_HOUR)
        world.new_items("beta", 1)

        outcome = await world.run()

        assert outcome.status is RunStatus.SENT


@pytest.mark.requirement("QA5")
class TestModelFailures:
    async def test_when_every_summary_fails_nothing_is_stored_or_sent(
        self, world: World
    ) -> None:
        world.new_items("alpha", 3)
        world.llm.fail(SUMMARY, LlmError.INVALID_RESPONSE)

        outcome = await world.run()

        assert (outcome.status, outcome.reason, outcome.digest_id) == (
            RunStatus.FAILED,
            "all_summaries_failed",
            None,
        )

        assert outcome.failed
        assert await digests(world) == []
        assert world.email.attempts == []
        recorded = await runs(world)

        assert [(run.outcome, run.stage) for run in recorded] == [
            (RunStatus.FAILED, "summarise")
        ]

    async def test_after_the_model_recovers_the_same_items_are_sent(
        self, world: World
    ) -> None:
        items = world.new_items("alpha", 3)
        world.llm.fail(SUMMARY)
        await world.run()
        world.llm.on(SUMMARY, lambda _user: {"title": "Back", "summary": "It works."})
        world.clock.advance(_HOUR)

        outcome = await world.run()

        assert outcome.status is RunStatus.SENT

        assert sorted(item for _digest, item in await sent_items(world)) == sorted(
            item.id for item in items
        )

    async def test_with_the_whole_model_down_the_run_fails_at_the_summaries(
        self, world: World
    ) -> None:
        world.new_items("alpha", 3)
        world.llm.fail_everything(LlmError.NETWORK)

        outcome = await world.run()

        # Ranking and the editor review fall back; a summary has no fallback.
        assert (outcome.status, outcome.reason) == (
            RunStatus.FAILED,
            "all_summaries_failed",
        )

        assert world.email.attempts == []

    async def test_ranking_and_review_down_still_send_a_digest(
        self, world: World
    ) -> None:
        items = world.new_items("alpha", 3)
        world.llm.fail(SCORE_SHEET, LlmError.RATE_LIMITED)
        world.llm.fail(PLAN, LlmError.INVALID_RESPONSE)

        outcome = await world.run()

        assert outcome.status is RunStatus.SENT
        assert len(await sent_items(world)) == len(items)

    async def test_an_event_whose_summary_is_invalid_is_left_for_the_next_digest(
        self, world: World
    ) -> None:
        good = world.new_items("alpha", 2)
        bad = world.new_items("beta", 1)[0]

        def summary(user: str) -> Reply:
            if bad.title in user:
                return {"title": "", "summary": "The title is missing."}

            return {"title": "A fine headline", "summary": "All in order."}

        world.llm.on(SUMMARY, summary)

        first = await world.run()

        assert first.status is RunStatus.SENT

        assert sorted(item for _digest, item in await sent_items(world)) == sorted(
            item.id for item in good
        )

        assert "The title is missing." not in world.email.delivered[0].html
        assert await world.ctx.items.filter_already_sent([bad.id]) == set()

        world.llm.on(SUMMARY, lambda _user: {"title": "Late", "summary": "Now fine."})
        world.clock.advance(timedelta(days=1))
        second = await world.run()

        assert second.status is RunStatus.SENT

        assert [
            item
            for digest, item in await sent_items(world)
            if digest == second.digest_id
        ] == [bad.id]


class TestDryRun:
    async def test_a_dry_run_returns_the_page_and_stores_and_sends_nothing(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)

        outcome = await world.run(dry_run=True)

        assert (outcome.status, outcome.reason, outcome.digest_id) == (
            RunStatus.DRY_RUN,
            "dry run",
            None,
        )

        assert outcome.preview_html is not None
        assert "A scripted headline" in outcome.preview_html
        assert await digests(world) == []
        assert world.email.attempts == []
        recorded = await runs(world)

        assert [(run.outcome, run.stage, run.digest_id) for run in recorded] == [
            (RunStatus.DRY_RUN, "compose", None)
        ]

        assert await lease_holders(world) == []

    async def test_a_dry_run_does_not_stand_in_for_the_days_digest(
        self, world: World
    ) -> None:
        items = world.new_items("alpha", 2)
        await world.run(dry_run=True)

        outcome = await world.run()

        assert outcome.status is RunStatus.SENT
        assert len(await sent_items(world)) == len(items)

    @pytest.mark.requirement("FR7.1")
    async def test_failed_dry_runs_do_not_use_up_the_days_attempts(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.llm.fail(SUMMARY)

        previews = [await world.run(dry_run=True) for _ in range(4)]

        assert [preview.status for preview in previews] == [RunStatus.FAILED] * 4
        assert [run.outcome for run in await runs(world)] == [RunStatus.DRY_RUN] * 4
        assert await world.ctx.runs.count_failed_since(START - timedelta(days=1)) == 0

        world.llm.on(SUMMARY, lambda _user: {"title": "Back", "summary": "It works."})

        assert (await world.run()).status is RunStatus.SENT

    async def test_a_dry_run_does_not_resend_an_undelivered_digest(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next(1)
        await world.run()

        outcome = await world.run(dry_run=True)

        assert outcome.status is RunStatus.DRY_RUN
        assert len(world.email.attempts) == 1
        assert [d.delivery_status for d in await digests(world)] == ["failed"]


@pytest.mark.requirement("FR7.1")
class TestDeliveryFailure:
    async def test_a_failed_send_keeps_the_digest_and_records_why(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next(1, EmailError.REJECTED)

        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (RunStatus.FAILED, "rejected")
        stored = await digests(world)

        assert [(d.id, d.delivery_status, d.delivery_error) for d in stored] == [
            (outcome.digest_id, DeliveryStatus.FAILED, "rejected")
        ]

        recorded = await runs(world)

        assert [(r.outcome, r.stage, r.digest_id, r.detail) for r in recorded] == [
            (RunStatus.FAILED, "deliver", outcome.digest_id, "rejected")
        ]

        assert await sent_items(world) == []
        assert world.email.delivered == []

    async def test_the_next_run_sends_the_same_digest_without_building_it_again(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next(1)
        failed = await world.run()
        calls, fetched = len(world.llm.calls), len(world.adapter.fetched)
        world.clock.advance(_HOUR)
        world.new_items("beta", 5)

        resent = await world.run()

        assert (resent.status, resent.digest_id) == (RunStatus.SENT, failed.digest_id)
        assert len(world.llm.calls) == calls
        assert len(world.adapter.fetched) == fetched
        assert world.email.delivered_keys == [failed.digest_id]
        assert world.email.attempts[0] == world.email.attempts[1]
        stored = await digests(world)

        assert [(d.delivery_status, d.delivery_error) for d in stored] == [
            (DeliveryStatus.SENT, None)
        ]

        assert [run.stage for run in await runs(world)] == ["deliver", "started"]

    @pytest.mark.requirement("FR2.2")
    async def test_a_send_whose_reply_was_lost_is_not_delivered_twice(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.email.lose_reply()
        first = await world.run()
        world.clock.advance(_HOUR)

        second = await world.run()

        assert (first.status, second.status) == (RunStatus.FAILED, RunStatus.SENT)
        assert len(world.email.attempts) == 2
        assert world.email.delivered_keys == [first.digest_id]

    async def test_after_three_failed_runs_the_day_is_given_up(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_always()
        outcomes = []

        for _ in range(5):
            outcomes.append(await world.run())
            world.clock.advance(_HOUR)

        assert [(o.status, o.reason) for o in outcomes] == [
            (RunStatus.FAILED, "network"),
            (RunStatus.FAILED, "network"),
            (RunStatus.FAILED, "network"),
            (RunStatus.SKIPPED, "delivery attempts used up today"),
            (RunStatus.SKIPPED, "delivery attempts used up today"),
        ]

        assert len(world.email.attempts) == 3
        assert len(await runs(world)) == 3
        assert len(await digests(world)) == 1

    async def test_force_tries_again_after_the_day_was_given_up(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next(3)

        for _ in range(3):
            await world.run()
            world.clock.advance(_HOUR)

        refused = await world.run()
        forced = await world.run(force=True)

        assert refused.reason == "delivery attempts used up today"
        assert forced.status is RunStatus.SENT
        assert len(world.email.delivered) == 1

    async def test_the_next_local_day_starts_with_fresh_attempts(
        self, world: World
    ) -> None:
        items = world.new_items("alpha", 2)
        world.email.fail_next(3)

        for _ in range(3):
            await world.run()
            world.clock.advance(_HOUR)

        world.clock.set(datetime(2026, 11, 3, 8, 0, tzinfo=UTC))
        outcome = await world.run()

        assert outcome.status is RunStatus.SENT
        stored = await digests(world)

        assert [(d.date, d.delivery_status) for d in stored] == [
            ("2026-11-02", DeliveryStatus.FAILED),
            ("2026-11-03", DeliveryStatus.SENT),
        ]

        # Yesterday's digest never went out, so its items are in today's.
        assert sorted(item for _digest, item in await sent_items(world)) == sorted(
            item.id for item in items
        )

    async def test_failures_late_yesterday_do_not_count_today(
        self, world: World
    ) -> None:
        world.clock.set(datetime(2026, 11, 2, 21, 0, tzinfo=UTC))
        world.new_items("alpha", 2)
        world.email.fail_next(3)

        for _ in range(3):
            await world.run()
            world.clock.advance(_HOUR)

        # 00:00 on Tuesday: before the delivery hour, and a new day for the count.
        midnight = await world.run()
        world.clock.set(datetime(2026, 11, 3, 8, 0, tzinfo=UTC))
        morning = await world.run()

        assert midnight.reason == "before_delivery_hour"
        assert morning.status is RunStatus.SENT


@pytest.mark.requirement("FR1.5")
@pytest.mark.requirement("QA2")
class TestFailingSources:
    async def test_the_digest_goes_out_and_names_the_sources_that_failed(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.adapter.explode("beta")
        world.adapter.fail("gamma")

        outcome = await world.run()

        assert outcome.status is RunStatus.SENT
        html = world.email.delivered[0].html
        assert "1 of 3 sources were read." in html
        assert "<li>Source beta: fetch_failed</li>" in html
        assert "<li>Source gamma: fetch_failed</li>" in html
        assert "Source alpha:" not in html
        stored = (await digests(world))[0]

        assert [(h.source_id, h.ok) for h in stored.health] == [
            ("alpha", True),
            ("beta", False),
            ("gamma", False),
        ]

    async def test_with_every_source_healthy_the_footer_says_so(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)

        await world.run()

        assert "All 3 sources were read." in world.email.delivered[0].html

    async def test_with_every_source_down_there_is_nothing_to_send(
        self, world: World
    ) -> None:
        for source in ("alpha", "beta", "gamma"):
            world.adapter.explode(source)

        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (
            RunStatus.SKIPPED,
            "nothing new to send",
        )


class TestCrashes:
    async def test_an_exception_in_a_stage_is_recorded_and_raised(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        # Writes 1 to 3 take the lease and open the run; the fourth sets the stage.
        world.database.fail_at(5)

        with pytest.raises(InjectedFault):
            await world.run()

        recorded = await runs(world)

        assert [(run.outcome, run.stage, run.digest_id) for run in recorded] == [
            (RunStatus.CRASHED, "seed", None)
        ]

        assert recorded[0].detail == "InjectedFault('write 5 failed')"
        assert recorded[0].finished_at == START
        assert await lease_holders(world) == []
        assert world.email.attempts == []

    @pytest.mark.requirement("FR7.1")
    async def test_a_crash_counts_as_one_of_the_days_attempts_and_is_retried(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.database.fail_at(5)

        with pytest.raises(InjectedFault):
            await world.run()

        world.clock.advance(_HOUR)
        outcome = await world.run()

        assert outcome.status is RunStatus.SENT
        assert await world.ctx.runs.count_failed_since(START) == 1

    async def test_a_cancelled_run_is_recorded_and_the_cancellation_raised(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.database.cancel_at(5)

        with pytest.raises(asyncio.CancelledError):
            await world.run()

        recorded = await runs(world)

        assert [(run.outcome, run.stage, run.detail) for run in recorded] == [
            (RunStatus.CANCELLED, "seed", None)
        ]

        assert await lease_holders(world) == []
        assert await world.ctx.runs.count_failed_since(START) == 0

    @pytest.mark.requirement("S1")
    async def test_a_killed_run_keeps_the_lease_until_it_expires(
        self, world: World
    ) -> None:
        world.new_items("alpha", 2)
        world.database.kill_at(8)

        with pytest.raises(ProcessKilled):
            await world.run()

        dead = (await runs(world))[0]
        assert dead.outcome is None
        assert await lease_holders(world) == [dead.id]

        world.database.revive()
        world.clock.advance(_HOUR)
        blocked = await world.run()
        world.clock.advance(timedelta(minutes=30))
        at_expiry = await world.run()
        world.clock.advance(timedelta(minutes=30))
        takeover = await world.run()

        assert (blocked.status, blocked.reason) == (
            RunStatus.SKIPPED,
            "another run is in progress",
        )

        # The lease expires 90 minutes after it was taken and is live until then.
        assert at_expiry.reason == "another run is in progress"
        assert takeover.status is RunStatus.SENT
        recorded = await runs(world)

        assert [run.outcome for run in recorded] == [
            RunStatus.ABANDONED,
            RunStatus.SENT,
        ]

        assert recorded[0].finished_at == START + timedelta(hours=2)
        assert len(world.email.delivered) == 1
        assert await lease_holders(world) == []
        assert await unfinished_runs(world) == 0

    @pytest.mark.requirement("S1")
    async def test_a_failed_read_while_taking_the_lease_leaves_no_lease(
        self, world: World
    ) -> None:
        """Taking the lease is a write and then a read of who holds it. If the read
        fails, the row is there and no run exists to release it, so every run of the
        next 90 minutes is refused by a run that never started."""

        world.new_items("alpha", 2)
        world.database.fail_read_on("SELECT holder FROM run_lease")

        with pytest.raises(InjectedFault):
            await world.run()

        assert await lease_holders(world) == []
        assert await runs(world) == []

        world.clock.advance(_HOUR)
        outcome = await world.run()

        assert outcome.status is RunStatus.SENT

    @pytest.mark.requirement("S1")
    async def test_of_two_runs_started_together_one_sends(self, world: World) -> None:
        world.new_items("alpha", 2)

        outcomes = await asyncio.gather(world.run(), world.run())

        assert sorted((o.status, o.reason) for o in outcomes) == [
            (RunStatus.SENT, "sent"),
            (RunStatus.SKIPPED, "another run is in progress"),
        ]

        assert len(world.email.attempts) == 1
        assert len(await runs(world)) == 1
        assert await lease_holders(world) == []


async def _clean_run() -> tuple[int, int]:
    """The writes and the reads of one run that sends a digest."""

    world = await build_world()
    world.new_items("alpha", 2)
    world.new_items("beta", 1)
    outcome = await world.run()
    assert outcome.status is RunStatus.SENT
    counts = (world.database.writes, world.database.reads)
    await world.close()

    return counts


async def _writes_of_a_clean_run() -> int:
    return (await _clean_run())[0]


async def _reads_of_a_clean_run() -> int:
    return (await _clean_run())[1]


async def _day_after_a_fault(nth: int, *, fault: str) -> tuple[int, int]:
    """A fault at the n-th write or read of the first run of the day, then three more
    hourly runs. However the first run ended, the day must end with one digest
    delivered. Returns how many faults were injected and how many emails were
    delivered, so the caller can see that every iteration did inject its fault."""

    world = await build_world()
    world.new_items("alpha", 2)
    world.new_items("beta", 1)

    {
        "kill": world.database.kill_at,
        "fail": world.database.fail_at,
        "read": world.database.fail_read_at,
    }[fault](nth)

    with contextlib.suppress(InjectedFault, ProcessKilled):
        await world.run()

    # The write sweeps cannot ask this at once: there the failing write may be the
    # release itself. No read stands between a run and letting go of its lease.
    if fault == "read":
        assert await lease_holders(world) == [], f"lease left by a read fault at {nth}"

    world.database.revive()

    for _ in range(3):
        world.clock.advance(_HOUR)
        await world.run()

    where = f"{fault} fault at {nth}"
    assert len(world.email.delivered) == 1, where
    pairs = await sent_items(world)
    assert len({item for _digest, item in pairs}) == len(pairs) == 3, where
    assert [d.delivery_status for d in await digests(world)] == ["sent"], where
    assert await lease_holders(world) == [], where
    assert await unfinished_runs(world) == 0, where
    result = (world.database.injected, len(world.email.delivered))
    await world.close()

    return result


@pytest.mark.requirement("FR7.1")
@pytest.mark.requirement("FR2.2")
class TestFaultAtEveryWrite:
    def test_a_failed_write_anywhere_still_ends_in_one_digest(self) -> None:
        async def sweep() -> list[tuple[int, int]]:
            total = await _writes_of_a_clean_run()

            return [
                await _day_after_a_fault(nth, fault="fail")
                for nth in range(1, total + 1)
            ]

        results = asyncio.run(sweep())

        assert len(results) > 20
        assert results == [(1, 1)] * len(results)

    def test_a_process_killed_at_any_write_still_ends_in_one_digest(self) -> None:
        async def sweep() -> list[tuple[int, int]]:
            total = await _writes_of_a_clean_run()

            return [
                await _day_after_a_fault(nth, fault="kill")
                for nth in range(1, total + 1)
            ]

        results = asyncio.run(sweep())

        assert len(results) > 20
        assert results == [(1, 1)] * len(results)

    def test_a_failed_read_anywhere_still_ends_in_one_digest(self) -> None:
        """The write sweeps leave every read alone. A read fails for the same reasons
        a write does (a locked file, a full disk under the journal), and it fails
        while the run is deciding something: whether a digest exists, which items were
        sent, whose lease this is."""

        async def sweep() -> list[tuple[int, int]]:
            total = await _reads_of_a_clean_run()

            return [
                await _day_after_a_fault(nth, fault="read")
                for nth in range(1, total + 1)
            ]

        results = asyncio.run(sweep())

        assert len(results) > 20
        assert results == [(1, 1)] * len(results)
