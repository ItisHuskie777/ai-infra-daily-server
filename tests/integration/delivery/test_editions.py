"""What an operator, or a bad entry, does to an edition that is being delivered."""

from datetime import timedelta

import pytest

from app.adapters.email import EmailError
from app.repositories import EditionControl
from app.repositories import EditionControlError
from app.result import OnSuccess
from tests.fakes.delivery import DATE
from tests.fakes.delivery import DeliveryWorld
from tests.instrumentation import logs


async def _built(world: DeliveryWorld, *users: str) -> None:
    """Digests that were built and wait after a throttled batch."""

    for user in users:
        await world.add_user(user)

    await world.add_edition("old", age=timedelta(hours=2), first=50)
    await world.add_edition()
    await world.enqueue()
    world.email.batches.script(EmailError.THROTTLED)
    await world.deliver()
    assert set((await world.states()).values()) == {"built"}


async def _control(world: DeliveryWorld, action: str, *ids: str) -> OnSuccess[None]:
    async with world.database.atomic():
        return await getattr(EditionControl(world.database), action)(*ids)


async def _event_ids(world: DeliveryWorld, user: str) -> str:
    return str((await world.delivery(user))["placements_json"])


class TestWithdrawal:
    @pytest.mark.parametrize("action", ["hold", "revoke"])
    async def test_built_digests_are_made_again_from_the_edition_before(
        self, world: DeliveryWorld, action: str
    ) -> None:
        await _built(world, "ann")

        result = await _control(world, action, "edition")
        taken_back = await world.delivery("ann")
        await world.deliver()

        assert result is None
        assert taken_back["state"] == "queued"

        assert (
            taken_back["edition_id"],
            taken_back["placements_json"],
            taken_back["subject"],
            taken_back["link_kid"],
            taken_back["attempts"],
        ) == (None, None, None, None, 0)

        assert (await world.delivery("ann"))["edition_id"] == "old"
        assert world.recipients == ["ann"]

    async def test_an_event_taken_out_is_in_no_later_digest(
        self, world: DeliveryWorld
    ) -> None:
        await _built(world, "ann")
        assert '"event-3"' in await _event_ids(world, "ann")

        result = await _control(world, "unpublish_event", "edition", "event-3")

        await world.deliver()

        assert result is None
        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"]) == ("sent", "edition")
        assert '"event-3"' not in str(ann["placements_json"])
        (message,) = world.email.batches.delivered
        assert "stories/3<" not in message.html
        assert "stories/3\n" not in message.text

    async def test_a_batch_that_may_be_accepted_keeps_its_bytes(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition()
        await world.enqueue()
        world.email.batches.lose_reply()
        await world.deliver()

        await _control(world, "revoke", "edition")
        await world.advance(minutes=6)
        await world.deliver()

        first, second = world.email.batches.attempts
        assert first == second
        assert (await world.delivery("ann"))["state"] == "sent"

    async def test_a_released_edition_is_sent_again(self, world: DeliveryWorld) -> None:
        await world.add_user("ann")
        await world.add_edition()
        await _control(world, "hold", "edition")
        await world.morning()
        held = await world.states()

        result = await _control(world, "release", "edition")
        await world.deliver()

        assert result is None
        assert held == {f"ann:{DATE}": "queued"}
        assert world.recipients == ["ann"]

    async def test_what_does_not_apply_is_refused(self, world: DeliveryWorld) -> None:
        await world.add_edition()

        assert (
            await _control(world, "release", "edition")
            is EditionControlError.WRONG_STATE
        )

        assert await _control(world, "hold", "other") is EditionControlError.NOT_FOUND
        assert await _control(world, "revoke", "edition") is None

        assert (
            await _control(world, "hold", "edition") is EditionControlError.WRONG_STATE
        )

        assert (
            await _control(world, "release", "edition")
            is EditionControlError.WRONG_STATE
        )

        assert (
            await _control(world, "unpublish_event", "edition", "event-99")
            is EditionControlError.NOT_FOUND
        )


class TestFragments:
    async def test_an_edition_with_foreign_markup_is_passed_over(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        await world.add_users(2)
        await world.add_edition("old", age=timedelta(hours=2), first=50)
        await world.add_edition("bad", html="<script>alert(1)</script>")

        await world.morning()

        assert (await world.delivery("user-0000"))["edition_id"] == "old"
        assert world.recipients == ["user-0000", "user-0001"]

        logged = logs.interface_record(
            caplog, "Edition refused: an entry is not what an entry may be."
        )

        assert (logged["edition_id"], logged["event_id"]) == ("bad", "event-0")
