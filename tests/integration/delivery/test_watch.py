import asyncio
import math
from datetime import timedelta

import pytest

from app import keys
from app import mail_budgets
from app import metrics
from app import settings
from app.content_figures import ContentFigures
from app.content_figures import ContentOutcome
from app.delivery import watch
from app.delivery.figures import FiguresLoop
from app.mail_budgets import MailBudget
from app.repositories.content_runs import ContentRunRepository
from app.repositories.email_events import EmailEventRepository
from app.repositories.email_events import EmailEventType
from app.repositories.rate_limits import RateLimitRepository
from app.timestamps import to_iso
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted
from tests.instrumentation import logs

_DIGEST = "news.example.org"
_ACCOUNT = "mail.example.org"


async def _send(world: DeliveryWorld, count: int, *, name: str = "mail") -> None:
    """Digests that one batch has just sent, written straight to the tables."""

    now = to_iso(await world.database.now())

    await world.database.execute(
        "INSERT INTO send_batches (id, state, attempts, created_at, finished_at, "
        "available_at) VALUES (?, 'sent', 1, ?, ?, ?)",
        (name, now, now, now),
    )

    await world.database.execute_many(
        "INSERT INTO users (id, email, status, timezone, delivery_hour, digest_style, "
        "jitter_slot, created_at, updated_at) "
        "VALUES (?, ?, 'active', 'UTC', 8, 'balanced', 0, ?, ?)",
        [
            (f"{name}-{index}", f"{name}-{index}@example.org", now, now)
            for index in range(count)
        ],
    )

    await world.database.execute_many(
        "INSERT INTO deliveries (id, user_id, local_date, state, batch_id, due_at, "
        "expires_at, available_at, created_at) "
        "VALUES (?, ?, '2026-12-07', 'sent', ?, ?, ?, ?, ?)",
        [
            (f"{name}-{index}:d", f"{name}-{index}", name, now, now, now, now)
            for index in range(count)
        ],
    )


async def _queue_account_mail(
    world: DeliveryWorld, count: int, *, is_before_rotation: bool = False
) -> None:
    hour = (await world.database.now()).replace(minute=0, second=0, microsecond=0)
    ring = world.context().keyrings.rate_limit
    name = mail_budgets.bucket(*mail_budgets.of_all_mail(MailBudget.SIGN_UP))

    await RateLimitRepository(world.database).add(
        keys.mac(ring[int(is_before_rotation)], name),
        window=hour,
        amount=count,
    )


async def _report(
    world: DeliveryWorld,
    type_: EmailEventType,
    count: int,
    *,
    sender: str = _DIGEST,
    sent: timedelta = timedelta(),
    first: int = 0,
) -> None:
    """Events that arrive now, about mails sent some time ago."""

    now = await world.database.now()

    for index in range(first, first + count):
        await EmailEventRepository(world.database).add(
            f"{type_}-{sender}-{index}",
            provider_event_id=f"{type_}-{sender}-{index}",
            user_id=None,
            delivery_id=None,
            message_id=f"message-{sender}-{index}",
            type_=type_,
            mail_sent_at=now - sent,
            sender_domain=sender,
        )


async def _flags(world: DeliveryWorld) -> set[str]:
    return {
        state.flag.value
        for state in await world.context().flags.list_all()
        if state.is_set
    }


class TestAutoPause:
    @pytest.mark.parametrize(
        ("type_", "sent", "allowed"),
        [
            (EmailEventType.HARD_BOUNCE, 1_000, 29),
            (EmailEventType.SOFT_BOUNCE, 1_000, 29),
            (EmailEventType.HARD_BOUNCE, 100, 4),
            (EmailEventType.COMPLAINT, 100, 1),
        ],
    )
    async def test_the_digests_pause_at_the_ratio_and_not_before(
        self,
        world: DeliveryWorld,
        caplog: pytest.LogCaptureFixture,
        type_: EmailEventType,
        sent: int,
        allowed: int,
    ) -> None:
        await _send(world, sent)
        ctx = world.context()
        await _report(world, type_, allowed)
        below = await watch.pause_if_unwelcome(ctx)
        await _report(world, type_, 1, first=allowed)

        at_the_limit = await watch.pause_if_unwelcome(ctx)
        again = await watch.pause_if_unwelcome(ctx)

        assert (below, at_the_limit, again) == (False, True, False)
        assert await _flags(world) == {"delivery_paused"}

        logged = logs.interface_record(
            caplog, "Mail paused: too many bounces or complaints."
        )

        assert logged["sends"] == sent
        assert max(logged["bounces"], logged["complaints"]) == allowed + 1

    async def test_events_that_come_an_hour_late_count_in_full(
        self, world: DeliveryWorld
    ) -> None:
        for number in range(5):
            await _send(world, 500, name=f"batch-{number}")
            await world.advance(seconds=30)

        await world.advance(hours=1)
        await _report(world, EmailEventType.HARD_BOUNCE, 75, sent=timedelta(hours=1))

        assert await watch.pause_if_unwelcome(world.context())

    async def test_the_healthy_mailing_of_yesterday_does_not_hide_a_bad_one(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 1_000, name="yesterday")
        await world.advance(hours=23, minutes=45)
        await _send(world, 100, name="today")
        await _report(world, EmailEventType.HARD_BOUNCE, 5)

        assert await watch.pause_if_unwelcome(world.context())

    async def test_a_mail_that_is_reported_twice_counts_once(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 100)
        await _report(world, EmailEventType.HARD_BOUNCE, 4)
        await _report(world, EmailEventType.SOFT_BOUNCE, 4)

        assert not await watch.pause_if_unwelcome(world.context())

    @pytest.mark.parametrize("is_reply_first", [False, True])
    async def test_automatic_replies_to_mails_that_arrived_pause_nothing(
        self, world: DeliveryWorld, *, is_reply_first: bool
    ) -> None:
        await _send(world, 100)
        order = (EmailEventType.SOFT_BOUNCE, EmailEventType.DELIVERED)

        for type_ in order if is_reply_first else order[::-1]:
            await _report(world, type_, 40)

        replies = await watch.pause_if_unwelcome(world.context())
        await _report(world, EmailEventType.HARD_BOUNCE, 5)

        assert not replies
        # A server can take a mail and find out later that nobody is there.
        assert await watch.pause_if_unwelcome(world.context())

    async def test_late_events_of_an_old_mailing_do_not_count_against_nothing(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 1_000)
        await world.advance(hours=14)
        await _report(world, EmailEventType.SOFT_BOUNCE, 10, sent=timedelta(hours=14))
        same_day = await watch.pause_if_unwelcome(world.context())
        await world.advance(hours=11)

        assert not same_day
        assert not await watch.pause_if_unwelcome(world.context())

    async def test_a_resumed_flag_stays_clear_whatever_comes_of_the_mails_before(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 100)
        await _report(world, EmailEventType.HARD_BOUNCE, 5)
        ctx = world.context()
        await watch.pause_if_unwelcome(ctx)
        await world.advance(minutes=30)
        await world.pause(is_set=False)
        await world.advance(minutes=5)

        await _report(
            world,
            EmailEventType.HARD_BOUNCE,
            50,
            sent=timedelta(minutes=35),
            first=5,
        )

        after_old_ones = await watch.pause_if_unwelcome(ctx)
        await _send(world, 100, name="after")
        await _report(world, EmailEventType.HARD_BOUNCE, 5, first=100)

        assert not after_old_ones
        assert await watch.pause_if_unwelcome(ctx)

    async def test_a_worker_does_not_overrule_an_operator_who_was_faster(
        self, world: DeliveryWorld
    ) -> None:
        flags = world.context().flags
        never = (await flags.list_all())[0]
        first = await flags.set_unless_changed(never, actor="worker")
        second = await flags.set_unless_changed(never, actor="rival")
        await world.advance(seconds=1)
        await world.pause(is_set=False)

        assert (first, second) == (True, False)
        assert not await flags.set_unless_changed(never, actor="rival")
        assert await _flags(world) == set()

    async def test_bounces_of_account_mail_pause_sign_up_and_not_the_digests(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 100)
        await _queue_account_mail(world, 100)
        await world.add_mail("waiting", kind="confirm")
        await world.add_mail("member", kind="login")
        await _report(world, EmailEventType.HARD_BOUNCE, 5, sender=_ACCOUNT)

        assert await watch.pause_if_unwelcome(world.context())

        left = await world.database.fetch_all("SELECT id FROM outbox")
        assert await _flags(world) == {"signup_paused"}
        assert left == [{"id": "member"}]

    async def test_a_few_invented_addresses_close_no_large_service(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 10_000)
        await _queue_account_mail(world, 20)
        await _report(world, EmailEventType.HARD_BOUNCE, 9, sender=_ACCOUNT)
        few = await watch.pause_if_unwelcome(world.context())
        await _report(world, EmailEventType.HARD_BOUNCE, 2, sender=_ACCOUNT, first=9)

        assert not few
        assert await watch.pause_if_unwelcome(world.context())

    async def test_a_few_complaints_pause_no_large_service(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 100)
        await _queue_account_mail(world, 30_000)
        await _report(world, EmailEventType.COMPLAINT, 3)
        few = await watch.pause_if_unwelcome(world.context())
        await _report(world, EmailEventType.COMPLAINT, 1, first=3)

        assert not few
        assert await watch.pause_if_unwelcome(world.context())

    async def test_the_account_mails_before_a_rotation_of_the_keys_count_as_sent(
        self, world: DeliveryWorld
    ) -> None:
        await _queue_account_mail(world, 100, is_before_rotation=True)
        await _queue_account_mail(world, 100)
        await _report(world, EmailEventType.HARD_BOUNCE, 5, sender=_ACCOUNT)

        assert not await watch.pause_if_unwelcome(world.context())

    async def test_an_account_mail_that_waits_does_not_count_as_sent(
        self, world: DeliveryWorld
    ) -> None:
        """A flood is queued faster than it is sent, and would hide its own bounces."""

        await _queue_account_mail(world, 200)

        for number in range(50):
            await world.add_mail(f"waiting-{number}")

        await _report(world, EmailEventType.HARD_BOUNCE, 5, sender=_ACCOUNT)

        assert await watch.pause_if_unwelcome(world.context())

    async def test_an_event_without_a_sender_counts_against_the_digests(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 100)
        await _report(world, EmailEventType.HARD_BOUNCE, 5, sender="")

        assert await watch.pause_if_unwelcome(world.context())
        assert await _flags(world) == {"delivery_paused"}

    async def test_the_level_is_half_before_it_is_whole(
        self, world: DeliveryWorld
    ) -> None:
        await _send(world, 100)
        await _report(world, EmailEventType.COMPLAINT, 1)

        await watch.pause_if_unwelcome(world.context())

        name = "aid_mail_unwelcome_level"
        assert counted(name, mail="digest", event="complaint") == 0.5
        assert counted(name, mail="digest", event="bounce") == 0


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
