"""Several delivery workers on one server, each with connections of its own."""

import asyncio
from collections import Counter
from collections.abc import AsyncGenerator
from datetime import timedelta

import asyncpg
import pytest

from app import settings
from app.adapters import postgres
from app.adapters.email import EmailError
from app.adapters.postgres import PostgresDatabase
from app.delivery import batches
from app.delivery import sending
from app.delivery._common import DeliveryContext
from app.delivery.digests import DigestLoop
from app.delivery.editions import Editions
from app.delivery.enqueue import Enqueuer
from app.delivery.figures import FiguresLoop
from app.delivery.outbox import OutboxLoop
from app.delivery.pace import Breaker
from app.repositories import EditionControl
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.deliveries import DeliveryPins
from app.result import OnSuccess
from tests.fakes import delivery
from tests.fakes import stores
from tests.fakes.delivery import DeliveryWorld

pytestmark = pytest.mark.postgres

_WORKERS = 6


@pytest.fixture(autouse=True)
def quick_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 10_000.0)
    monkeypatch.setattr(settings, "EMAIL_REQUESTS_PER_SECOND", 10_000.0)
    monkeypatch.setattr(settings, "DELIVERY_WORKERS", 1)
    monkeypatch.setattr(settings, "CANARY_PERCENT", 0.0)


@pytest.fixture
async def world(postgres_url: str) -> AsyncGenerator[DeliveryWorld]:
    built = await delivery.create_world(delivery.postgres(postgres_url))

    yield built

    await built.close()
    await built.database.close()


async def _claim(
    world: DeliveryWorld, worker: str, *, limit: int = 100
) -> list[ClaimedDelivery]:
    ctx = world.rival(worker)
    now = await world.database.now()

    return await ctx.deliveries.claim(
        worker,
        limit=limit,
        seconds=180,
        max_attempts=5,
        regular_due_by=now,
        canary_due_by=now,
        canary_bound="",
    )


async def test_workers_that_queue_together_make_one_delivery_a_user(
    world: DeliveryWorld,
) -> None:
    await world.add_users(300)
    enqueuers = [Enqueuer(world.rival(f"worker-{n}")) for n in range(_WORKERS)]

    made = await asyncio.gather(*(enqueuer.tick() for enqueuer in enqueuers))

    assert sum(made) == 300
    assert len(await world.states()) == 300


async def test_workers_that_claim_together_never_get_the_same_delivery(
    world: DeliveryWorld,
) -> None:
    await world.add_users(200)
    await world.enqueue()

    claimed = await asyncio.gather(
        *(_claim(world, f"worker-{n}", limit=50) for n in range(_WORKERS))
    )

    ids = [entry.id for entries in claimed for entry in entries]
    assert len(ids) == len(set(ids)) == 200


async def test_workers_that_do_everything_together_send_one_digest_each(
    world: DeliveryWorld,
) -> None:
    await world.add_users(300)
    await world.add_edition()
    contexts = [world.rival(f"worker-{n}") for n in range(_WORKERS)]

    world.email.batches.script(
        EmailError.THROTTLED, EmailError.TIMEOUT, EmailError.TRANSIENT
    )

    world.email.batches.lose_reply()

    for _ in range(5):
        await asyncio.gather(*(Enqueuer(ctx).tick() for ctx in contexts))
        await asyncio.gather(*(world.deliver(ctx) for ctx in contexts))
        await world.advance(minutes=6)

    assert set((await world.states()).values()) == {"sent"}
    assert len(world.recipients) == 300
    assert set(Counter(world.recipients).values()) == {1}


async def test_a_day_without_workers_doubles_no_digest(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two workers with full hands die before they store an answer. When they are back,
    the provider has forgotten every key."""

    await world.add_users(800)
    await world.add_edition()
    await world.enqueue()
    contexts = [world.rival(f"worker-{n}") for n in range(2)]

    with monkeypatch.context() as patched:
        delivery.lose_outcomes(patched)
        await asyncio.gather(*(world.deliver(ctx) for ctx in contexts))

    accepted = len(world.recipients)
    await world.advance(hours=25)
    world.email.batches.forget_keys()

    await asyncio.gather(*(world.deliver(ctx) for ctx in contexts))

    assert accepted == len(world.recipients) == 800
    assert len(await world.batches()) == 8
    assert set((await world.states()).values()) == {"unknown"}


async def test_a_machine_that_vanished_with_a_lock_stops_nobody_for_long(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server ends the silent transaction. Until then the others fail at the lock,
    and no digest pays for that."""

    limits = {"idle_in_transaction_session_timeout": "3s", "lock_timeout": "50ms"}
    monkeypatch.setattr(postgres, "_SESSION", postgres._SESSION | limits)
    monkeypatch.setattr(settings, "MAX_DELIVERY_ATTEMPTS", 2)
    await world.add_users(30)
    await world.add_edition()
    await world.enqueue()
    vanished, healthy = world.rival("vanished"), world.rival("healthy")
    loop = DigestLoop(healthy, asyncio.Event())
    is_locked, is_silent, is_found = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def vanish() -> None:
        async with vanished.database.atomic():
            await vanished.editions.lock_published("edition")
            is_locked.set()

            # Until it falls silent, the server has no reason to end it.
            while not is_silent.is_set():
                await vanished.database.fetch_one("SELECT 1")

            await is_found.wait()

    silent = asyncio.create_task(vanish())
    await is_locked.wait()
    failures = 0

    async with asyncio.timeout(60):
        while len(world.recipients) < 30:
            try:
                await loop.step()
            except asyncpg.LockNotAvailableError:
                failures += 1

            await loop.finish()

            if failures > settings.MAX_DELIVERY_ATTEMPTS:
                is_silent.set()

    is_found.set()

    with pytest.raises((asyncpg.PostgresError, asyncpg.InterfaceError)):
        await silent

    assert failures > settings.MAX_DELIVERY_ATTEMPTS
    assert set((await world.states()).values()) == {"sent"}
    # The pool of the vanished one has a new connection for whoever asks next.
    assert await vanished.editions.unpublished_events("edition") == frozenset()


async def test_a_worker_that_lost_its_claim_changes_nothing(
    world: DeliveryWorld,
) -> None:
    await world.add_user("ann")
    await world.add_edition()
    await world.enqueue()
    slow = await _claim(world, "slow")
    await world.advance(minutes=4)
    (taken,) = await _claim(world, "quick")
    before = await world.delivery("ann")
    ctx = world.rival("slow")

    pins = DeliveryPins(
        edition_id="edition",
        placements_json="[]",
        subject="Late",
        link_kid="kid",
        link_expires_at=slow[0].due_at,
        render_version="1",
    )

    stored = await ctx.deliveries.store_builds([(slow[0], pins)], seconds=180)
    ended = await ctx.deliveries.end(slow, state="failed", error="late")
    released = await ctx.deliveries.release(slow, delay_seconds=0)
    queued = await ctx.deliveries.requeue(slow)
    batched = await ctx.deliveries.put_in_batch(slow, "batch")

    assert [list(ids) for ids in (stored, ended, released, queued, batched)] == [[]] * 5
    assert await world.delivery("ann") == before
    assert taken.epoch == slow[0].epoch + 1


async def test_a_worker_that_lost_its_batch_changes_nothing(
    world: DeliveryWorld,
) -> None:
    """The slow worker gets its answer after another one took the batch over."""

    await world.add_user("ann")
    await world.add_edition()
    await world.enqueue()
    world.email.batches.script(EmailError.TIMEOUT)
    await world.deliver()
    await world.advance(minutes=6)
    slow, quick = world.rival("slow"), world.rival("quick")
    start = delivery.MORNING

    (held,) = await slow.batches.claim(
        "slow", limit=1, seconds=180, created_after=start - sending.KEY_LIFETIME
    )

    opened = await batches.reopen(
        slow, held, Editions(slow), now=await world.database.now()
    )

    await world.advance(minutes=4)

    (taken,) = await quick.batches.claim(
        "quick", limit=1, seconds=180, created_after=start - sending.KEY_LIFETIME
    )

    late = await batches.reopen(
        slow, held, Editions(slow), now=await world.database.now()
    )

    assert late is None
    assert opened is not None
    before = await world.batches()

    await sending.Sender(slow, Breaker()).send(opened)

    assert await world.batches() == before
    assert (await world.delivery("ann"))["state"] == "sending"

    again = await batches.reopen(
        quick, taken, Editions(quick), now=await world.database.now()
    )

    assert again is not None
    await sending.Sender(quick, Breaker()).send(again)
    assert (await world.delivery("ann"))["state"] == "sent"
    assert world.recipients == ["ann"]


async def test_an_unsubscribe_and_a_batch_never_pass_each_other(
    world: DeliveryWorld,
) -> None:
    """Whichever comes first counts: a reader whose unsubscribe was stored before the
    batch gets nothing, and the state always tells which it was."""

    users = await world.add_users(40)
    await world.add_edition()
    await world.enqueue()
    ctx = world.rival("worker")
    other = world.rival("accounts").database

    async def unsubscribe(user: str) -> None:
        async with other.atomic():
            await other.execute(
                "UPDATE users SET status = 'unsubscribed' WHERE id = ?", (user,)
            )

            await other.execute(
                "UPDATE deliveries SET state = 'cancelled' WHERE user_id = ? "
                "AND state IN ('queued', 'claimed', 'built')",
                (user,),
            )

    async def unsubscribe_all() -> None:
        for user in users:
            await unsubscribe(user)

    await asyncio.gather(world.deliver(ctx), unsubscribe_all())
    await world.advance(minutes=1)
    await world.deliver(ctx)

    states = await world.states()
    sent = [id.partition(":")[0] for id, state in states.items() if state == "sent"]
    assert set(states.values()) <= {"sent", "cancelled"}
    assert world.recipients == sorted(sent)


async def _settle(world: DeliveryWorld, *workers: DeliveryContext) -> None:
    for _ in range(4):
        await world.advance(minutes=6)
        await asyncio.gather(*(world.deliver(ctx) for ctx in workers))


@pytest.mark.parametrize("was_accepted", [True, False])
@pytest.mark.parametrize("action", ["revoke", "unpublish_event", "hold"])
async def test_repeats_and_an_operator_and_leaving_readers_double_nothing(
    world: DeliveryWorld,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    *,
    was_accepted: bool,
) -> None:
    """Every batch may have been accepted. While two workers ask again, the edition is
    withdrawn and readers go."""

    monkeypatch.setattr(settings, "EMAIL_BATCH_MAX_BYTES", 150_000)
    users = await world.add_users(60)
    await world.add_edition("old", age=timedelta(hours=2), first=50)
    await world.add_edition()
    await world.enqueue()
    first, second = world.rival("first"), world.rival("second")
    operator = world.rival("operator").database

    if was_accepted:
        world.email.batches.lose_reply(100)
    else:
        world.email.batches.script(*[EmailError.TIMEOUT] * 100)

    for _ in range(20):
        await world.deliver(first)
        await world.advance(minutes=6)

        if "built" not in (await world.states()).values():
            break

    world.email.batches._outcomes.clear()
    at_first = list(world.recipients)

    async def withdraw() -> None:
        async with operator.atomic():
            target = "event-3" if action == "unpublish_event" else "edition"
            await getattr(EditionControl(operator), action)(target)

    async def leave() -> None:
        for user in users[::7]:
            async with operator.atomic():
                await operator.execute(
                    "UPDATE users SET status = 'unsubscribed' WHERE id = ?", (user,)
                )

    await asyncio.gather(
        world.deliver(first), world.deliver(second), withdraw(), leave()
    )

    if action == "hold":
        async with operator.atomic():
            await EditionControl(operator).release("edition")

    await _settle(world, first, second)

    assert set(Counter(world.recipients).values()) <= {1}
    assert set(at_first) <= set(world.recipients)
    assert set((await world.states()).values()) <= {"sent", "unknown", "cancelled"}


@pytest.mark.parametrize("is_repeat", [False, True], ids=["half", "repeat"])
async def test_a_batch_waits_for_a_reader_who_is_being_changed(
    world: DeliveryWorld, *, is_repeat: bool
) -> None:
    """Nobody can say yet whether they stay, so the digest is neither sent nor ended."""

    world.email = delivery.PickyEmail(*([] if is_repeat else ["ben"]))
    await world.add_user("ann")
    await world.add_user("ben")
    await world.add_edition()
    await world.enqueue()

    if is_repeat:
        world.email.batches.script(EmailError.TRANSIENT)

    loop = DigestLoop(world.context(), asyncio.Event())
    await loop.step()
    await loop.finish()
    await world.advance(minutes=1)
    asked = len(world.email.batches.attempts)
    other = world.rival("web")

    async with other.database.atomic():
        await other.database.execute(
            "UPDATE users SET canary = canary WHERE id = 'ann'"
        )

        await delivery.drain(loop)
        during = await world.delivery("ann")

    assert during["state"] == "sending"
    assert len(world.email.batches.attempts) == asked

    await world.advance(minutes=2)
    await delivery.drain(loop)

    assert "ann" in world.recipients


async def test_a_hold_and_a_batch_never_pass_each_other(world: DeliveryWorld) -> None:
    await world.add_users(60)
    await world.add_edition("old", age=timedelta(hours=2), first=50)
    await world.add_edition()
    await world.enqueue()
    ctx = world.rival("worker")
    operator = world.rival("operator").database

    async def hold() -> OnSuccess[None]:
        async with operator.atomic():
            return await EditionControl(operator).hold("edition")

    _, held = await asyncio.gather(world.deliver(ctx), hold())
    asked = len(world.email.batches.attempts)

    from_held = {
        str(row["batch_id"])
        for row in await world.database.fetch_all(
            "SELECT batch_id FROM deliveries WHERE edition_id = 'edition'"
        )
    }

    await world.advance(minutes=1)
    await world.deliver(ctx)

    assert held is None
    assert len(world.recipients) == len(set(world.recipients)) == 60

    later = {
        attempt.idempotency_key for attempt in world.email.batches.attempts[asked:]
    }

    assert later.isdisjoint(from_held)


async def test_the_daily_cap_holds_for_workers_that_batch_together(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DELIVERY_DAILY_CAP", 100)
    monkeypatch.setattr(settings, "EMAIL_BATCH_MAX_BYTES", 200_000)
    await world.add_users(150)
    await world.add_edition()
    await world.enqueue()

    await asyncio.gather(
        *(world.deliver(world.rival(f"worker-{n}")) for n in range(_WORKERS))
    )

    assert len(world.recipients) == 100


async def test_workers_share_the_outbox_without_a_second_mail(
    world: DeliveryWorld,
) -> None:
    for number in range(60):
        await world.add_mail(f"mail-{number}")

    loops = [OutboxLoop(world.rival(f"worker-{n}"), asyncio.Event()) for n in range(4)]

    async def drain(loop: OutboxLoop) -> None:
        while await loop.step():
            pass

    await asyncio.gather(*(drain(loop) for loop in loops))

    assert len(world.recipients) == len(set(world.recipients)) == 60


async def test_a_worker_that_lost_its_mail_changes_nothing(
    world: DeliveryWorld,
) -> None:
    await world.add_mail("ann")
    slow, quick = world.rival("slow"), world.rival("quick")
    (held,) = await slow.outbox.claim("slow", limit=1, seconds=60)
    await world.advance(minutes=2)
    (taken,) = await quick.outbox.claim("quick", limit=1, seconds=60)

    assert not await slow.outbox.remove(held)
    assert not await slow.outbox.fail(held)
    assert not await slow.outbox.release(held, delay_seconds=0)
    assert await quick.outbox.remove(taken)


async def test_the_rights_of_the_service_role_are_enough(
    world: DeliveryWorld, postgres_url: str
) -> None:
    name = postgres_url.rpartition("/")[2]
    database = PostgresDatabase(stores.address_of(postgres_url, name, role="aid_app"))
    await world.add_users(2)
    await world.add_edition()
    await world.add_mail("reader")
    ctx = world.context("worker", database=database)

    await Enqueuer(ctx).tick()
    await delivery.drain(DigestLoop(ctx, asyncio.Event()))
    await OutboxLoop(ctx, asyncio.Event()).step()
    await FiguresLoop(ctx, asyncio.Event()).refresh()

    async with database.atomic():
        result = await EditionControl(database).hold("edition")

    await database.close()

    assert world.recipients == ["reader", "user-0000", "user-0001"]
    assert result is None
