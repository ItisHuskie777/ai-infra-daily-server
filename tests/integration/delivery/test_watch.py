import asyncio
import math

import pytest

from app import metrics
from app import settings
from app.content_figures import ContentFigures
from app.content_figures import ContentOutcome
from app.delivery import watch
from app.delivery.figures import FiguresLoop
from app.repositories.content_runs import ContentRunRepository
from app.repositories.system_flags import SystemFlag
from app.timestamps import to_iso
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted
from tests.instrumentation import logs


async def _send_many(world: DeliveryWorld, count: int) -> None:
    """Readers who were sent a digest just now, written straight to the tables."""

    await world.add_users(count)
    now = to_iso(await world.database.now())

    await world.database.execute(
        "INSERT INTO send_batches (id, state, attempts, created_at, finished_at, "
        "available_at) VALUES ('batch', 'sent', 1, ?, ?, ?)",
        (now, now, now),
    )

    await world.database.execute(
        "INSERT INTO deliveries (id, user_id, local_date, state, batch_id, due_at, "
        "expires_at, available_at, created_at, finished_at) "
        "SELECT id || ':2026-12-07', id, '2026-12-07', 'sent', 'batch', ?, ?, ?, ?, ? "
        "FROM users",
        (now, now, now, now, now),
    )


async def _report(world: DeliveryWorld, type_: str, count: int) -> None:
    now = to_iso(await world.database.now())

    await world.database.execute_many(
        "INSERT INTO email_events (id, provider_event_id, user_id, delivery_id, type, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                f"{type_}-{now}-{index}",
                f"{type_}-{now}-{index}",
                f"user-{index:04}",
                f"user-{index:04}:2026-12-07",
                type_,
                now,
            )
            for index in range(count)
        ],
    )


class TestAutoPause:
    @pytest.mark.parametrize(
        ("type_", "allowed"), [("hard_bounce", 50), ("complaint", 3)]
    )
    async def test_the_digests_pause_above_the_ratio(
        self,
        world: DeliveryWorld,
        caplog: pytest.LogCaptureFixture,
        type_: str,
        allowed: int,
    ) -> None:
        await _send_many(world, 60)
        ctx = world.context()
        await _report(world, type_, allowed)
        at_the_limit = await watch.pause_if_unwelcome(ctx)
        await world.advance(seconds=1)
        await _report(world, type_, allowed + 1)

        above = await watch.pause_if_unwelcome(ctx)
        again = await watch.pause_if_unwelcome(ctx)

        assert (at_the_limit, above, again) == (False, True, False)
        assert await ctx.flags.is_set(SystemFlag.DELIVERY_PAUSED)

        logged = logs.interface_record(
            caplog, "Digests paused: too many bounces or complaints."
        )

        assert logged["sends"] == 60
        assert max(logged["bounces"], logged["complaints"]) == allowed + 1

    async def test_a_report_that_came_before_the_message_id_counts(
        self, world: DeliveryWorld
    ) -> None:
        await _send_many(world, 60)
        await _report(world, "complaint", 10)

        await world.database.execute(
            "UPDATE deliveries SET provider_message_id = 'msg-' || user_id"
        )

        await world.database.execute(
            "UPDATE email_events SET delivery_id = NULL, "
            "provider_message_id = 'msg-' || user_id"
        )

        assert await watch.pause_if_unwelcome(world.context())

    async def test_a_report_on_an_account_mail_is_not_one_on_a_digest(
        self, world: DeliveryWorld
    ) -> None:
        await _send_many(world, 60)
        await _report(world, "complaint", 10)

        await world.database.execute(
            "UPDATE email_events SET delivery_id = NULL, provider_message_id = 'login'"
        )

        assert not await watch.pause_if_unwelcome(world.context())

    async def test_an_operator_who_resumes_is_not_overruled_by_old_reports(
        self, world: DeliveryWorld
    ) -> None:
        await _send_many(world, 60)
        await _report(world, "complaint", 10)
        ctx = world.context()
        await watch.pause_if_unwelcome(ctx)
        await world.advance(minutes=1)
        await world.pause(is_set=False)

        assert not await watch.pause_if_unwelcome(ctx)
        assert not await ctx.flags.is_set(SystemFlag.DELIVERY_PAUSED)


async def _finish_run(
    world: DeliveryWorld, id: str, outcome: str, detail: str | None
) -> None:
    now = to_iso(await world.database.now())

    await world.database.execute(
        "INSERT INTO runs (id, kind, started_at, finished_at, stage, outcome, "
        "detail) VALUES (?, 'content', ?, ?, 'publish', ?, ?)",
        (id, now, now, outcome, detail),
    )


async def _finish_maintenance(world: DeliveryWorld, id: str, outcome: str) -> None:
    now = to_iso(await world.database.now())

    await world.database.execute(
        "INSERT INTO runs (id, kind, started_at, finished_at, stage, outcome) "
        "VALUES (?, 'maintain', ?, ?, 'audit_log', ?)",
        (id, now, now, outcome),
    )


class TestFigures:
    async def test_the_gauges_show_what_is_in_the_database(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_users(3)
        await world.add_edition()
        await world.enqueue()
        await world.add_mail("ann")
        await world.pause()
        await world.advance(minutes=2)

        await FiguresLoop(world.context(), asyncio.Event()).refresh()

        depth = "aid_delivery_queue_depth"
        assert counted(depth, state="queued") == 3
        assert counted(depth, state="sending") == 0

        assert counted("aid_delivery_oldest_queued_seconds") == pytest.approx(
            120, abs=5
        )

        assert counted("aid_outbox_depth") == 1
        assert counted("aid_outbox_oldest_seconds") == pytest.approx(120, abs=5)
        assert counted("aid_edition_entries") == 21
        assert counted("aid_edition_age_seconds") == pytest.approx(47 * 60, abs=5)
        assert counted("aid_flag", name="delivery_paused") == 1
        assert counted("aid_flag", name="signup_paused") == 0

    async def test_without_an_edition_its_age_is_infinite(
        self, world: DeliveryWorld
    ) -> None:
        await FiguresLoop(world.context(), asyncio.Event()).refresh()

        assert counted("aid_edition_age_seconds") == math.inf
        assert counted("aid_edition_entries") == 0

    async def test_the_age_of_the_maintenance_is_that_of_the_last_success(
        self, world: DeliveryWorld
    ) -> None:
        await _finish_maintenance(world, "good", "succeeded")
        await world.advance(hours=24)
        await _finish_maintenance(world, "bad", "failed")
        await world.advance(hours=27)

        await FiguresLoop(world.context(), asyncio.Event()).refresh()

        assert counted("aid_maintenance_age_seconds") == pytest.approx(
            51 * 3_600, abs=5
        )

    async def test_without_a_success_the_age_counts_from_the_installation(
        self, world: DeliveryWorld
    ) -> None:
        installed = await world.database.now()

        await world.database.execute(
            "UPDATE schema_migrations SET applied_at = ?",
            (
                installed.strftime("%Y-%m-%d %H:%M:%S")
                if world.database.dialect.name == "sqlite"
                else installed,
            ),
        )

        loop = FiguresLoop(world.context(), asyncio.Event())
        await world.advance(hours=20)
        await loop.refresh()
        first_day = counted("aid_maintenance_age_seconds")
        await _finish_maintenance(world, "bad", "failed")
        await world.advance(hours=31)

        await loop.refresh()

        assert first_day == pytest.approx(20 * 3_600, abs=5)

        assert counted("aid_maintenance_age_seconds") == pytest.approx(
            51 * 3_600, abs=5
        )

    async def test_a_content_run_is_exported_once_with_its_figures(
        self, world: DeliveryWorld
    ) -> None:
        figures = ContentFigures(
            outcome=ContentOutcome.PUBLISHED,
            stage_seconds={"fetch": 12.5},
            llm_calls={"score": {"ok": 7}},
            llm_tokens={"prompt": 900},
            fallback_ratio=0.25,
            keywords_not_admitted=4,
            entries=120,
        )

        await _finish_run(world, "before", "published", figures.model_dump_json())
        loop = FiguresLoop(world.context(), asyncio.Event())
        await world.advance(seconds=1)
        await loop.refresh()
        published = counted("aid_content_runs_total", outcome="published")

        tokens = sum(
            float(line.split()[-1])
            for line in metrics.render().decode().splitlines()
            if line.startswith("aid_llm_tokens_total{")
        )

        await world.advance(seconds=1)
        await _finish_run(world, "after", "published", figures.model_dump_json())

        await loop.refresh()
        await loop.refresh()

        assert counted("aid_content_runs_total", outcome="published") == published + 1

        after = sum(
            float(line.split()[-1])
            for line in metrics.render().decode().splitlines()
            if line.startswith("aid_llm_tokens_total{")
        )

        assert after == tokens + 900
        assert counted("aid_llm_fallback_ratio") == 0.25
        assert counted("aid_keywords_not_admitted") == 4

        assert counted("aid_last_content_success_timestamp_seconds") == pytest.approx(
            (await world.database.now()).timestamp(), abs=5
        )

    async def test_a_cap_that_holds_digests_back_is_shown_as_such(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await world.add_users(3)
        await world.add_edition()
        await world.enqueue()
        monkeypatch.setattr(settings, "DELIVERY_DAILY_CAP", 1)
        loop = FiguresLoop(world.context(), asyncio.Event())
        await loop.refresh()
        before = counted("aid_delivery_held_by_cap")
        await world.deliver()
        await world.advance(minutes=21)
        await world.deliver()

        await loop.refresh()

        assert len(world.recipients) == 1
        assert (before, counted("aid_delivery_held_by_cap")) == (0, 1)
        assert counted("aid_delivery_oldest_queued_seconds") > 1_200

    async def test_a_cap_that_is_used_up_with_nobody_waiting_holds_nothing(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await world.add_users(2)
        await world.add_edition()
        monkeypatch.setattr(settings, "DELIVERY_DAILY_CAP", 2)
        await world.morning()

        await FiguresLoop(world.context(), asyncio.Event()).refresh()

        assert len(world.recipients) == 2
        assert counted("aid_delivery_held_by_cap") == 0

    async def test_a_run_that_lost_its_lease_to_another_is_exported_as_that(
        self, world: DeliveryWorld
    ) -> None:
        runs = ContentRunRepository(world.database)
        loop = FiguresLoop(world.context(), asyncio.Event())
        await loop.refresh()
        lost = counted("aid_lease_lost_total", name="content")
        await runs.start("slow")
        await world.advance(seconds=1)
        await runs.abandon_unfinished()
        await runs.start("next")
        await loop.refresh()
        await world.advance(seconds=1)

        await runs.finish(
            "slow", ContentFigures(outcome=ContentOutcome.LEASE_LOST), edition_id=None
        )

        await loop.refresh()
        await loop.refresh()

        assert counted("aid_lease_lost_total", name="content") == lost + 1

        assert await world.database.fetch_all(
            "SELECT id, outcome FROM runs ORDER BY id"
        ) == [{"id": "next", "outcome": None}, {"id": "slow", "outcome": "failed"}]

    async def test_a_run_without_figures_counts_by_its_outcome(
        self, world: DeliveryWorld
    ) -> None:
        loop = FiguresLoop(world.context(), asyncio.Event())
        await loop.refresh()
        before = counted("aid_content_runs_total", outcome="crashed")
        await world.advance(seconds=1)
        await _finish_run(world, "one", "crashed", None)
        await _finish_run(world, "two", "crashed", '{"other": 1}')

        await loop.refresh()

        assert counted("aid_content_runs_total", outcome="crashed") == before + 2

    async def test_the_loop_goes_on_after_the_database_failed(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        stop = asyncio.Event()
        calls = 0

        async def failing_once(_: FiguresLoop) -> float:
            nonlocal calls
            calls += 1

            if calls == 1:
                return 1 / 0

            stop.set()

            return 0

        monkeypatch.setattr(FiguresLoop, "refresh", failing_once)

        async with asyncio.timeout(20):
            await FiguresLoop(world.context(), stop).run()

        assert calls == 2
        logs.interface_record(caplog, "The figures could not be read; trying again.")
