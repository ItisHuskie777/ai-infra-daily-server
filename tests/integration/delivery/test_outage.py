"""What an outage leaves behind, and what may still be sent after it."""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest

from app import settings
from app.delivery import sending
from app.delivery.digests import DigestLoop
from app.delivery.outbox import OutboxLoop
from app.repositories.deliveries import MAX_LOST_CLAIMS
from app.repositories.edition_reader import EditionReader
from app.repositories.outbox_sending import OutboxSendingRepository
from app.repositories.send_batches import SendBatchRepository
from app.repositories.suppressions import SuppressionReason
from app.repositories.suppressions import SuppressionRepository
from app.timestamps import to_iso
from tests.fakes import delivery
from tests.fakes.delivery import DeliveryWorld
from tests.instrumentation import logs

_LIFE_OF_A_CLAIM = timedelta(minutes=4)


async def _ready(world: DeliveryWorld, count: int) -> None:
    await world.add_users(count)
    await world.add_edition()
    await world.enqueue()


async def _set_attempts(world: DeliveryWorld, count: int) -> None:
    await world.database.execute("UPDATE deliveries SET attempts = ?", (count,))


async def _claim(world: DeliveryWorld) -> list[str]:
    now = await world.database.now()

    claimed = await world.context().deliveries.claim(
        "dying",
        limit=9,
        seconds=180,
        max_attempts=settings.MAX_DELIVERY_ATTEMPTS,
        regular_due_by=now,
        canary_due_by=now,
        canary_bound="",
    )

    return [one.user_id for one in claimed]


async def _claim_and_die(world: DeliveryWorld) -> list[str]:
    claimed = await _claim(world)
    await world.advance(seconds=_LIFE_OF_A_CLAIM.total_seconds())

    return claimed


class TestBatchesThatAreOver:
    @pytest.mark.parametrize("hours", [7, 25])
    async def test_none_is_asked_for_however_many_there_are(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch, hours: int
    ) -> None:
        """After 7 hours no digest is in time, and after 25 the provider would take the
        key for a new one."""

        monkeypatch.setattr(settings, "EMAIL_BATCH_MAX_BYTES", 1)
        await _ready(world, 9)

        with monkeypatch.context() as patched:
            delivery.lose_outcomes(patched)
            await world.deliver()

        accepted = len(world.email.batches.attempts)
        await world.advance(hours=hours)
        world.email.batches.forget_keys()

        await world.deliver()

        assert accepted == len(world.email.batches.attempts) == 9
        assert set((await world.states()).values()) == {"unknown"}

    async def test_each_open_batch_is_for_exactly_one_of_the_two_claims(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A batch can grow too old between two sweeps, so `claim` looks for itself."""

        monkeypatch.setattr(settings, "EMAIL_BATCH_MAX_BYTES", 1)
        await _ready(world, 3)

        with monkeypatch.context() as patched:
            delivery.lose_outcomes(patched)
            await world.deliver()

        await world.advance(seconds=_LIFE_OF_A_CLAIM.total_seconds())
        now = await world.database.now()
        fresh = (await world.delivery("user-0000"))["batch_id"]
        old = (await world.delivery("user-0001"))["batch_id"]
        late = (await world.delivery("user-0002"))["batch_id"]
        oldest = now - sending.KEY_LIFETIME

        await world.database.execute(
            "UPDATE send_batches SET created_at = ? WHERE id = ?",
            (to_iso(oldest), old),
        )

        await world.database.execute(
            "UPDATE deliveries SET expires_at = ? WHERE batch_id = ?",
            (to_iso(now), late),
        )

        batches = world.context().batches

        claimed = await batches.claim("a", limit=9, seconds=180, created_after=oldest)
        size = await batches.next_size(created_after=oldest)

        over = await batches.claim_unresolved(
            "b", limit=9, seconds=180, created_by=oldest
        )

        assert [batch.id for batch in claimed] == [fresh]
        assert size == 0
        assert {batch.id for batch in over} == {old, late}

    async def test_a_sweep_that_failed_is_made_again_before_anything_is_sent(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _ready(world, 1)

        with monkeypatch.context() as patched:
            delivery.lose_outcomes(patched)
            await world.deliver()

        await world.advance(hours=25)
        ctx = world.context(timings=replace(delivery.QUICK, sweep=3_600))
        loop = DigestLoop(ctx, asyncio.Event())

        async def failing(*_: object, **__: object) -> object:
            return 1 / 0

        with monkeypatch.context() as patched:
            patched.setattr(SendBatchRepository, "claim_unresolved", failing)

            with pytest.raises(ZeroDivisionError):
                await loop.step()

        await delivery.drain(loop)

        assert len(world.email.batches.attempts) == 1
        assert set((await world.states()).values()) == {"unknown"}


class TestAttempts:
    async def test_a_digest_past_its_time_is_not_claimed_between_two_sweeps(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, 1)
        await world.advance(hours=settings.DELIVERY_CUTOFF_HOURS)

        assert await _claim(world) == []

    async def test_an_outage_that_takes_two_claims_ends_no_digest(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, 1)
        await _set_attempts(world, settings.MAX_DELIVERY_ATTEMPTS - 1)

        for _ in range(2):
            assert await _claim_and_die(world) == ["user-0000"]

        held = await world.delivery("user-0000")
        await world.deliver()

        assert held["attempts"] == settings.MAX_DELIVERY_ATTEMPTS
        assert world.recipients == ["user-0000"]
        assert (await world.delivery("user-0000"))["lost_claims"] == 2

    async def test_a_digest_that_loses_every_claim_ends_when_the_last_ran_out(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, 1)

        for _ in range(MAX_LOST_CLAIMS):
            assert await _claim_and_die(world) == ["user-0000"]

        assert await _claim_and_die(world) == []
        await world.deliver()

        ended = await world.delivery("user-0000")
        assert (ended["state"], ended["error"]) == ("failed", "lost_claims")
        assert (ended["claimed_by"], ended["lost_claims"]) == (None, MAX_LOST_CLAIMS)
        assert world.recipients == []

    async def test_the_last_claim_is_left_alone_while_it_lasts(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, 1)

        for _ in range(MAX_LOST_CLAIMS - 1):
            await _claim_and_die(world)

        assert await _claim(world) == ["user-0000"]
        await world.deliver()

        assert (await world.delivery("user-0000"))["state"] == "claimed"

    async def test_an_outage_leaves_the_digests_it_met_in_one_batch_with_the_others(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, 5)
        met = await _claim_and_die(world)
        await world.add_user("new")
        await world.enqueue()

        assert sorted(await _claim(world)) == sorted([*met, "new"])

    async def test_a_digest_with_two_lost_claims_is_alone_in_the_next_ones(
        self, world: DeliveryWorld
    ) -> None:
        """Also after it was given back, since it may still be what killed the
        worker."""

        await _ready(world, 2)

        for _ in range(2):
            assert await _claim_and_die(world) == ["user-0000", "user-0001"]

        await world.add_user("new")
        await world.enqueue()

        first, second, third = [await _claim(world) for _ in range(3)]

        await world.database.execute(
            "UPDATE deliveries SET state = 'queued', claimed_by = NULL, "
            "available_at = app_now()"
        )

        again = await _claim(world)

        assert [len(claimed) for claimed in (first, second, again)] == [1, 1, 1]
        assert sorted(first + second) == ["user-0000", "user-0001"]
        assert third == ["new"]
        assert again[0] in first + second

    async def test_a_digest_that_ends_by_its_lost_claims_is_named_in_the_log(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An outage can end many at once, so not all of them are."""

        await _ready(world, 25)

        await world.database.execute(
            "UPDATE deliveries SET state = 'claimed', claimed_by = 'dead', "
            "lost_claims = ?, available_at = app_now()",
            (MAX_LOST_CLAIMS - 1,),
        )

        await world.advance(seconds=1)
        await world.deliver()

        logged = logs.interface_record(
            caplog, "Digests ended because their workers were lost every time."
        )

        named = logged["deliveries"]
        assert isinstance(named, list)
        assert (logged["count"], len(named)) == (25, 20)
        assert named[0] == (await world.delivery("user-0000"))["id"]

    async def test_a_step_that_fails_gives_its_claims_back_uncounted(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _ready(world, 2)
        loop = DigestLoop(world.context(), asyncio.Event())

        async def failing(*_: object, **__: object) -> bool:
            return bool(1 / 0)

        with monkeypatch.context() as patched:
            patched.setattr(EditionReader, "lock_published", failing)

            with pytest.raises(ZeroDivisionError):
                await loop.step()

        given_back = await world.delivery("user-0000")
        await world.advance(seconds=1)
        await delivery.drain(loop)

        assert (given_back["state"], given_back["claimed_by"]) == ("built", None)
        assert given_back["attempts"] == 0
        assert world.recipients == ["user-0000", "user-0001"]

    async def test_a_mail_that_fails_does_not_hold_up_the_others(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await world.add_mail("ann")
        await world.add_mail("ben")
        loop = OutboxLoop(world.context(), asyncio.Event())

        async def failing(*_: object, **__: object) -> bool:
            return bool(1 / 0)

        with monkeypatch.context() as patched:
            patched.setattr(OutboxSendingRepository, "remove", failing)

            with pytest.raises(ZeroDivisionError):
                await loop.step()

        rows = await world.database.fetch_all("SELECT claimed_by FROM outbox")

        while await loop.step():
            pass

        assert [row["claimed_by"] for row in rows] == [None, None]
        assert world.recipients == ["ann", "ben"]


class TestRequeueing:
    async def test_the_failed_digests_of_a_day_go_out_after_all(
        self, world: DeliveryWorld
    ) -> None:
        """After a fault of this service, and never one that may have arrived."""

        users = ("built", "failed", "gone", "late", "other-day", "unknown")

        for user in users:
            await world.add_user(user)

        await world.add_edition()
        await world.enqueue()

        await world.database.execute(
            "UPDATE deliveries SET state = 'failed', error = 'build_failed', "
            "attempts = 5, lost_claims = 2, finished_at = app_now()"
        )

        for sql in (
            "UPDATE deliveries SET state = 'unknown' WHERE user_id = 'unknown'",
            "UPDATE deliveries SET state = 'built' WHERE user_id = 'built'",
            "UPDATE deliveries SET expires_at = app_now() WHERE user_id = 'late'",
            "UPDATE deliveries SET local_date = '2026-12-06' "
            "WHERE user_id = 'other-day'",
            "UPDATE users SET status = 'unsubscribed' WHERE id = 'gone'",
        ):
            await world.database.execute(sql)

        async with world.database.atomic():
            count = await world.context().deliveries.requeue_failed(delivery.DATE)

        queued = await world.delivery("failed")
        await world.deliver()

        assert count == 2
        assert (queued["attempts"], queued["lost_claims"]) == (0, 0)
        assert (queued["error"], queued["finished_at"]) == (None, None)
        assert "failed" in world.recipients
        assert {"gone", "late", "other-day", "unknown"}.isdisjoint(world.recipients)
        assert (await world.delivery("gone"))["state"] == "cancelled"

    async def test_suppressions_of_one_reason_and_time_are_lifted(
        self, world: DeliveryWorld
    ) -> None:
        suppressions = SuppressionRepository(world.database)
        await suppressions.add("before", SuppressionReason.INVALID_ADDRESS)
        await world.advance(minutes=10)
        since = await world.database.now()
        await suppressions.add("wrong", SuppressionReason.INVALID_ADDRESS)
        await suppressions.add("complaint", SuppressionReason.COMPLAINT)
        await world.advance(minutes=10)
        until = await world.database.now()
        await suppressions.add("after", SuppressionReason.INVALID_ADDRESS)

        lifted = await suppressions.lift(
            SuppressionReason.INVALID_ADDRESS, since=since, until=until
        )

        rows = await world.database.fetch_all("SELECT email_hmac FROM suppressions")
        assert lifted == 1
        assert {row["email_hmac"] for row in rows} == {"before", "complaint", "after"}


class TestTheRate:
    async def test_no_request_is_made_before_the_provider_allows_another(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whatever the rate of messages: small batches meet this limit first."""

        monkeypatch.setattr(settings, "EMAIL_REQUESTS_PER_SECOND", 0.01)
        await _ready(world, 2)
        await world.add_mail("login")
        ctx = world.context()
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)

        await asyncio.gather(DigestLoop(ctx, stop).step(), OutboxLoop(ctx, stop).step())

        assert world.email.batches.attempts == []
        assert set((await world.states()).values()) == {"built"}

    async def test_one_request_at_a_time_asks_whether_the_provider_is_back(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "EMAIL_BATCH_MAX_BYTES", 1)
        await _ready(world, 6)
        stop = asyncio.Event()
        loop = DigestLoop(world.context(), stop)

        for _ in range(3):
            loop._breaker.failed(now=-100, asked_at=-100)

        is_answered = asyncio.Event()
        real = world.email.send_batch
        asked = 0

        async def slow(*args: object, **kwargs: object) -> object:
            nonlocal asked
            asked += 1
            await is_answered.wait()

            return await real(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(world.email, "send_batch", slow)
        step = asyncio.create_task(loop.step())
        await asyncio.wait({step}, timeout=0.5)
        asked_while_probing = asked
        is_answered.set()
        await step
        await loop.finish()

        assert asked_while_probing == 1
        assert asked > 1

    async def test_a_half_that_waited_for_the_rate_was_never_asked_for(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The worker is stopped while it waits, and the readers leave."""

        await _ready(world, 4)
        world.email = delivery.PickyEmail("user-0000")
        loop = DigestLoop(world.context(), asyncio.Event())
        await loop.step()
        await loop.finish()

        async def stopped(*_: object) -> bool:
            return False

        with monkeypatch.context() as patched:
            patched.setattr(DigestLoop, "_wait_for_turn", stopped)
            await loop.step()

        states = [batch["state"] for batch in await world.batches()]
        await world.database.execute("UPDATE users SET status = 'unsubscribed'")

        await world.deliver()

        assert sorted(map(str, states)) == ["failed", "pending", "pending"]
        assert world.recipients == []
        assert set((await world.states()).values()) == {"cancelled"}
