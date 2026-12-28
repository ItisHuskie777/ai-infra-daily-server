"""What a claim of a digest or a batch promises, asked of the repositories: a worker may
stop between any two statements, and then no loop is there to make up for it."""

from datetime import timedelta

import pytest

from app import settings
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.deliveries import DeliveryPins
from app.repositories.send_batches import SendBatch
from tests.fakes.delivery import DeliveryWorld

_SECONDS = 180


async def _ready(world: DeliveryWorld) -> None:
    await world.add_user("ann")
    await world.add_edition()
    await world.enqueue()


async def _claim(world: DeliveryWorld) -> ClaimedDelivery:
    now = await world.database.now()

    (claimed,) = await world.context().deliveries.claim(
        "worker",
        limit=9,
        seconds=_SECONDS,
        max_attempts=settings.MAX_DELIVERY_ATTEMPTS,
        regular_due_by=now,
        canary_due_by=now,
        canary_bound="",
    )

    return claimed


async def _build(world: DeliveryWorld, claimed: ClaimedDelivery) -> None:
    pins = DeliveryPins(
        edition_id="edition",
        placements_json="[]",
        subject="News",
        link_kid="k1",
        link_expires_at=await world.database.now() + timedelta(days=9),
        render_version=1,
    )

    stored = await world.context().deliveries.store_builds(
        [(claimed, pins)], seconds=_SECONDS
    )

    assert stored == [claimed.id]


async def _claim_batch(world: DeliveryWorld) -> SendBatch:
    (batch,) = await world.context().batches.claim(
        "worker",
        limit=9,
        seconds=_SECONDS,
        created_after=await world.database.now() - timedelta(hours=1),
    )

    return batch


async def _add_batch(world: DeliveryWorld, id: str, *, state: str) -> None:
    """With the digest of Ann in it."""

    await world.context().batches.create_pending([id])

    await world.database.execute(
        "UPDATE deliveries SET batch_id = ?, state = ?", (id, state)
    )


class TestDigest:
    async def test_a_worker_cannot_use_a_claim_that_it_has_lost_to_itself(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world)
        lost = await _claim(world)
        await world.advance(seconds=_SECONDS + 1)
        await _claim(world)

        ended = await world.context().deliveries.end(
            [lost], state="cancelled", error=None
        )

        assert ended == []
        assert (await world.delivery("ann"))["state"] == "claimed"

    async def test_a_build_renews_the_claim(self, world: DeliveryWorld) -> None:
        await _ready(world)
        claimed = await _claim(world)
        before = await world.delivery("ann")
        await world.advance(seconds=_SECONDS / 2)

        await _build(world, claimed)

        after = await world.delivery("ann")
        assert str(after["available_at"]) > str(before["available_at"])

    async def test_a_reader_who_leaves_ends_a_digest_that_is_built(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world)
        await _build(world, await _claim(world))

        assert await world.context().deliveries.cancel_open("ann") == 1
        assert (await world.delivery("ann"))["state"] == "cancelled"

    async def test_a_digest_that_is_built_again_has_used_no_attempt(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world)
        await _build(world, await _claim(world))
        built = await world.delivery("ann")

        await world.context().deliveries.take_back_built(["edition"])

        taken = await world.delivery("ann")
        assert (built["attempts"], taken["attempts"]) == (1, 0)
        assert (taken["state"], taken["claimed_by"]) == ("queued", None)

    async def test_a_digest_that_ran_out_of_time_keeps_the_reason_for_its_delay(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world)
        await world.database.execute("UPDATE deliveries SET error = 'throttled'")
        await world.advance(hours=settings.DELIVERY_CUTOFF_HOURS)

        (ended,) = await world.context().deliveries.end_overdue(
            max_attempts=settings.MAX_DELIVERY_ATTEMPTS, limit=9
        )

        assert (ended.state, ended.error) == ("expired", "throttled")


class TestBatch:
    async def test_a_worker_cannot_use_a_claim_that_it_has_lost_to_itself(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world)
        await _add_batch(world, "batch", state="sending")
        lost = await _claim_batch(world)
        await world.advance(seconds=_SECONDS + 1)
        held = await _claim_batch(world)
        batches = world.context().batches

        assert not await batches.finish(lost, state="sent", error=None)
        assert await batches.finish(held, state="sent", error=None)

    async def test_the_bytes_of_the_first_request_are_kept(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world)
        await _add_batch(world, "batch", state="sending")
        batches = world.context().batches

        for payload in (b"first", b"second"):
            batch = await _claim_batch(world)

            await batches.retry_later(
                batch, payload=payload, delay_seconds=0, error="transient"
            )

        assert (await _claim_batch(world)).payload == b"first"

    @pytest.mark.parametrize(
        ("state", "count"), [("sending", 1), ("sent", 1), ("unknown", 1), ("failed", 0)]
    )
    async def test_the_cap_counts_what_the_provider_may_have(
        self, world: DeliveryWorld, state: str, count: int
    ) -> None:
        await _ready(world)
        await _add_batch(world, "batch", state=state)
        made_at = await world.database.now()
        batches = world.context().batches

        assert await batches.messages_since(made_at - timedelta(minutes=1)) == count
        assert await batches.messages_since(made_at + timedelta(minutes=1)) == 0
