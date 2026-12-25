"""The records a run leaves for the operator: how it ended, what was sent, and why
nothing was.

The `runs` table keeps one row per run that started, and nothing for a run the
schedule, the lease or a missing address stopped before that. The log is the only
place that says why such a run did nothing, so each of these records is part of the
interface (`tests/contracts/log_records.py`): its level, its message and its fields
are asserted here, one test per record."""

import asyncio
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app.adapters.email import EmailError
from app.models import DigestStyle
from app.models import Profile
from tests.fakes.database import InjectedFault
from tests.fakes.llm import SUMMARY
from tests.fakes.world import World
from tests.instrumentation import logs
from tests.models import run_record
from tests.system.conftest import digests

_HOUR = timedelta(hours=1)
_FINISHED = "Pipeline run finished."


@pytest.fixture(autouse=True)
def capture_from_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="app")


class TestHowARunEnded:
    async def test_a_sent_run_names_the_digest_and_the_providers_message(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)

        outcome = await world.run()

        assert outcome.digest_id is not None

        assert logs.interface_record(caplog, "Digest sent.") == {
            "digest_id": outcome.digest_id,
            "message_id": f"msg-{outcome.digest_id}",
        }

        assert logs.interface_record(caplog, _FINISHED) == {
            "outcome": "sent",
            "reason": "sent",
        }

    async def test_a_run_with_nothing_new_finishes_as_skipped_with_the_reason(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        await world.run()

        assert logs.interface_record(caplog, "Pipeline run finished.") == {
            "outcome": "skipped",
            "reason": "nothing new to send",
        }

        assert logs.interface_records(caplog, "Digest sent.") == []

    async def test_a_failed_delivery_is_an_error_that_carries_the_email_error(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next(1, EmailError.REJECTED)

        await world.run()

        assert logs.interface_record(caplog, "Digest delivery failed.") == {
            "error": "rejected"
        }

        assert logs.interface_records(caplog, "Digest sent.") == []

    async def test_a_dry_run_names_the_digest_it_built_and_did_not_store(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)

        outcome = await world.run(dry_run=True)

        # The run took the first id and the digest the second.
        assert logs.interface_record(caplog, "Dry run: digest built, not sent.") == {
            "digest_id": "id-0002"
        }

        assert logs.interface_record(caplog, _FINISHED) == {
            "outcome": "dry_run",
            "reason": "dry run",
        }

        assert outcome.digest_id is None
        assert await digests(world) == []

    async def test_a_cancelled_run_is_a_warning(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)
        world.database.cancel_at(5)

        with pytest.raises(asyncio.CancelledError):
            await world.run()

        assert logs.interface_record(caplog, "Pipeline run cancelled.") == {}
        assert logs.interface_records(caplog, _FINISHED) == []

    async def test_a_crashed_run_is_an_error_with_the_traceback_of_the_cause(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)
        world.database.fail_at(5)

        with pytest.raises(InjectedFault):
            await world.run()

        assert logs.interface_record(caplog, "Pipeline run crashed.") == {}
        (record,) = logs.records(caplog, "Pipeline run crashed.")
        assert record.exc_info is not None
        assert record.exc_info[0] is InjectedFault
        assert logs.interface_records(caplog, _FINISHED) == []


class TestAFailedRunEndsWithAnError:
    """The operator who filters the log at warning level, or asks for errors only,
    must still see that a run failed and why."""

    async def test_a_run_whose_summaries_all_failed(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 3)
        world.llm.fail(SUMMARY)

        await world.run()

        assert logs.interface_record(caplog, "Pipeline run failed.") == {
            "reason": "all_summaries_failed"
        }

        assert logs.interface_records(caplog, _FINISHED) == []

    async def test_a_run_whose_delivery_failed(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_next(1, EmailError.REJECTED)

        await world.run()

        assert logs.interface_record(caplog, "Pipeline run failed.") == {
            "reason": "rejected"
        }

        assert logs.interface_records(caplog, _FINISHED) == []

    async def test_a_dry_run_that_failed(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The `runs` table records it as a dry run, so that it does not use up the
        day's attempts. The log still says that it failed."""

        world.new_items("alpha", 3)
        world.llm.fail(SUMMARY)

        await world.run(dry_run=True)

        assert logs.interface_record(caplog, "Pipeline run failed.") == {
            "reason": "all_summaries_failed"
        }

        assert logs.interface_records(caplog, _FINISHED) == []


class TestWhyNothingWasSent:
    @pytest.mark.parametrize(
        ("hour", "sent_before", "reason"),
        [(7, False, "before_delivery_hour"), (10, True, "already_sent_today")],
    )
    async def test_a_run_the_schedule_skips_says_which_rule_skipped_it(
        self,
        world: World,
        caplog: pytest.LogCaptureFixture,
        hour: int,
        sent_before: bool,
        reason: str,
    ) -> None:
        world.new_items("alpha", 2)

        if sent_before:
            await world.run()
            caplog.clear()

        world.clock.set(datetime(2026, 11, 2, hour, 0, tzinfo=UTC))

        await world.run()

        assert logs.interface_record(caplog, "Run skipped by schedule.") == {
            "reason": reason
        }

        assert logs.interface_records(caplog, _FINISHED) == []

    @pytest.mark.parametrize("force", [False, True])
    async def test_a_run_without_a_delivery_address_is_refused_with_a_warning(
        self, world: World, caplog: pytest.LogCaptureFixture, force: bool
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

        await world.run(force=force)

        assert (
            logs.interface_record(caplog, "Run refused: no delivery email configured.")
            == {}
        )

    async def test_the_run_after_the_third_failure_says_how_many_failed(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        world.new_items("alpha", 2)
        world.email.fail_always()

        for _ in range(3):
            await world.run()
            world.clock.advance(_HOUR)

        caplog.clear()

        await world.run()

        assert logs.interface_record(
            caplog, "Run skipped: today's delivery attempts are used up."
        ) == {"failures": 3}

        assert logs.interface_records(caplog, "Digest delivery failed.") == []

    async def test_a_run_that_finds_the_lease_taken_says_so(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        await world.ctx.runs.acquire_lease(
            "another-run", now=world.clock.now(), duration=_HOUR
        )

        world.new_items("alpha", 2)

        await world.run()

        assert (
            logs.interface_record(caplog, "Run skipped: another run holds the lease.")
            == {}
        )

        assert world.email.attempts == []

    async def test_a_stored_digest_that_is_sent_again_is_named_as_in_other_records(
        self, world: World, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A search of the log for one `digest_id` must find the resend too."""

        world.new_items("alpha", 2)
        world.email.fail_next(1)
        failed = await world.run()
        world.clock.advance(_HOUR)
        caplog.clear()

        await world.run()

        assert logs.interface_record(
            caplog, "Resending today's undelivered digest."
        ) == {"digest_id": failed.digest_id}

        assert logs.interface_record(caplog, "Digest sent.") == {
            "digest_id": failed.digest_id,
            "message_id": f"msg-{failed.digest_id}",
        }


@pytest.mark.requirement("QA1")
async def test_a_stage_record_has_the_stage_and_its_seconds_to_four_decimals(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.new_items("alpha", 2)

    await world.run()

    stages = logs.interface_records(caplog, "Stage finished.")
    assert [stage["stage"] for stage in stages] == list(run_record.STAGES)

    for stage in stages:
        seconds = stage["seconds"]
        assert isinstance(seconds, float)
        assert 0.0 <= seconds < 5.0
        assert round(seconds, 4) == seconds


class TestEveryLineOfARunCarriesItsId:
    """`docs/deployment.md` tells the operator that every line of a run carries its
    `run_id`. The id is added by the formatter from a scoped context, so the lines
    are read as the formatter writes them."""

    async def test_a_sent_run_with_a_failing_source(self, world: World) -> None:
        world.new_items("alpha", 2)
        world.new_items("beta", 2)
        world.adapter.fail("gamma")

        with logs.json_lines() as lines:
            await world.run()

        assert len(lines) > len(run_record.STAGES)
        assert {line.get("run_id") for line in lines} == {"id-0001"}
        assert "Source fetch failed." in {line["message"] for line in lines}

    async def test_a_run_whose_summaries_fail_side_by_side(self, world: World) -> None:
        world.new_items("alpha", 3)
        world.llm.fail(SUMMARY)

        with logs.json_lines() as lines:
            await world.run()

        failed = [line for line in lines if line["message"] == "Event summary failed."]
        assert len(failed) == 3
        assert {line.get("run_id") for line in lines} == {"id-0001"}

    async def test_a_run_the_schedule_skips(self, world: World) -> None:
        world.clock.set(datetime(2026, 11, 2, 7, 0, tzinfo=UTC))

        with logs.json_lines() as lines:
            await world.run()

        assert [(line["message"], line.get("run_id")) for line in lines] == [
            ("Run skipped by schedule.", "id-0001"),
            ("Invariants checked.", "id-0001"),
        ]

    async def test_two_runs_do_not_share_an_id(self, world: World) -> None:
        world.new_items("alpha", 2)

        with logs.json_lines() as lines:
            await world.run()
            world.clock.advance(_HOUR)
            await world.run()

        # The second run writes two lines: why it was skipped, and its invariant check.
        assert [line.get("run_id") for line in lines].count("id-0001") == len(lines) - 2
        assert len({line["run_id"] for line in lines[-2:]} - {"id-0001"}) == 1

        assert [line["message"] for line in lines[-2:]] == [
            "Run skipped by schedule.",
            "Invariants checked.",
        ]
