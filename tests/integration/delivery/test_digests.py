import asyncio
import json

import pytest

from app import metrics
from app import settings
from app.delivery.digests import DigestLoop
from app.models import ItemKind
from tests.fakes import delivery
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted
from tests.instrumentation import logs


async def _placed(world: DeliveryWorld, user: str, date: str) -> set[str]:
    row = await world.delivery(user, date)

    return {entry[0] for entry in json.loads(str(row["placements_json"]))}


class TestMorning:
    async def test_every_active_reader_gets_one_digest(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_users(3)
        await world.add_user("gone", status="unsubscribed")
        await world.add_edition()

        await world.morning()
        await world.morning()

        assert world.recipients == ["user-0000", "user-0001", "user-0002"]
        sent = await world.delivery("user-0001")
        assert sent["state"] == "sent"
        assert sent["edition_id"] == "edition"
        assert str(sent["provider_message_id"]).startswith("msg-")
        assert sent["subject"] == "AI Infra Daily: Story 0"
        assert [batch["state"] for batch in await world.batches()] == ["sent"]

    async def test_an_answer_goes_to_a_person_and_none_is_automatic(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition()

        await world.morning()

        (message,) = world.email.batches.delivered
        assert message.reply_to == settings.SUPPORT_EMAIL
        named = dict(message.headers)
        assert named["X-Auto-Response-Suppress"] == "OOF, AutoReply"
        assert "List-Unsubscribe" in named

    async def test_a_worker_that_waits_for_its_rate_does_not_look_stalled(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DIGEST_SENDS_PER_SECOND", 0.01)
        monkeypatch.setattr(metrics.LAST_TICK_TIMESTAMP, "_last", 0.0)
        await world.add_user("ann")
        await world.add_edition()
        await world.enqueue()
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.5, stop.set)

        await DigestLoop(world.context(), stop).step()

        assert world.recipients == []
        assert metrics.LAST_TICK_TIMESTAMP.last_set > 0

    async def test_the_placements_name_event_summary_section_and_position(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=8)

        await world.morning()

        stored = json.loads(str((await world.delivery("ann"))["placements_json"]))

        assert stored[:3] == [
            ["event-0", "item-0", "models", 0, "top", 0],
            ["event-1", "item-1", "research", 1, "top", 1],
            ["event-2", "item-2", "infrastructure", 2, "top", 2],
        ]

    async def test_no_batch_is_above_the_limits_of_the_provider(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await world.add_users(105)
        await world.add_edition(entries=2)
        await world.morning()
        by_count = [len(attempt.messages) for attempt in world.email.batches.attempts]
        size = len(world.email.batches.delivered[0].model_dump_json())
        monkeypatch.setattr(settings, "EMAIL_BATCH_MAX_BYTES", size * 5 // 2)
        await world.advance(days=1)
        await world.add_edition("next", first=100, entries=2)

        await world.morning()

        by_size = [
            len(attempt.messages) for attempt in world.email.batches.attempts[2:]
        ]

        assert sorted(by_count) == [5, 100]
        assert max(by_size) == 2
        assert sum(by_size) == 105


class TestWhatWasReceived:
    async def test_an_edition_without_news_for_a_reader_is_skipped(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition()
        await world.morning()
        await world.advance(days=1)
        await world.add_edition("same")
        await world.add_user("new")

        await world.morning()

        skipped = await world.delivery("ann", "2026-12-08")
        assert (skipped["state"], skipped["error"]) == ("skipped", "nothing_new")
        assert world.recipients == ["ann", "new"]

    async def test_a_story_told_by_another_event_yesterday_is_not_sent_again(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=3)
        await world.morning()
        await world.advance(days=1)

        await world.add_edition(
            "next", first=10, entries=3, pairs=[("event-1", "event-11")]
        )

        await world.morning()

        sent = await _placed(world, "ann", "2026-12-08")
        assert sent == {"event-10", "event-12"}

    @pytest.mark.parametrize(
        ("pair", "is_sent"),
        [(("event-1", "event-11"), True), (("event-11", "event-1"), False)],
        ids=["the-new-turn", "what-came-before-it"],
    )
    async def test_a_story_that_has_continued_goes_on_and_not_back(
        self, world: DeliveryWorld, pair: tuple[str, str], *, is_sent: bool
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=3)
        await world.morning()
        await world.advance(days=1)
        await world.add_edition("next", first=10, entries=3, pairs=[pair])
        await world.database.execute("UPDATE edition_pairs SET relation = 'continued'")

        await world.morning()

        sent = await _placed(world, "ann", "2026-12-08")
        assert ("event-11" in sent) is is_sent

    async def test_an_edition_whose_time_cannot_be_read_stops_nobody(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=3)
        await world.add_edition("far", first=10, entries=3)

        await world.database.execute(
            "UPDATE editions SET released_at = '10266-01-01T00:00:00.000000Z' "
            "WHERE id = 'far'"
        )

        await world.morning()

        assert world.recipients == ["ann"]

    async def test_a_story_comes_back_only_with_enough_that_is_new(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=3)
        await world.morning()
        await world.advance(days=1)
        now = await world.database.now()

        await world.add_edition(
            "next",
            custom=[
                delivery.signals(0, published_at=now, kinds=kinds)
                for kinds in (
                    {"item-0": ItemKind.MEDIA, "post": ItemKind.DISCUSSION},
                    {"item-1": ItemKind.MEDIA, "report": ItemKind.PRIMARY},
                    {
                        "item-2": ItemKind.MEDIA,
                        "one": ItemKind.DISCUSSION,
                        "two": ItemKind.COMMENTARY,
                    },
                )
            ],
        )

        # The headline of a story that was written again is another one.
        await world.database.execute(
            "UPDATE edition_entries SET title_key = title_key || 'again' "
            "WHERE edition_id = 'next'"
        )

        await world.morning()

        assert await _placed(world, "ann", "2026-12-08") == {"event-1", "event-2"}

    @pytest.mark.parametrize("state", ["sending", "sent", "unknown"])
    async def test_a_digest_that_may_have_arrived_counts_as_received(
        self, world: DeliveryWorld, state: str
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=3)
        await world.morning()
        await world.advance(days=1)
        await world.add_edition("next", first=1, entries=4)
        await world.enqueue()

        await world.database.execute(
            "UPDATE deliveries SET state = ? WHERE local_date = '2026-12-07'", (state,)
        )

        ctx = world.context()

        received = await ctx.deliveries.received(["ann"], first_date="2026-12-01")

        assert [user for user, _ in received] == ["ann"]

    async def test_a_digest_that_failed_does_not_count_as_received(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=3)
        await world.morning()
        await world.database.execute("UPDATE deliveries SET state = 'failed'")
        await world.advance(days=1)
        await world.add_edition("next", entries=3)

        await world.morning()

        assert await _placed(world, "ann", "2026-12-08") == {
            "event-0",
            "event-1",
            "event-2",
        }

    async def test_a_story_whose_summary_is_no_longer_stored_stays_received(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(entries=2)
        await world.morning()
        await world.database.execute("DELETE FROM event_summaries")
        await world.advance(days=1)
        await world.add_edition("next", entries=3)

        await world.morning()

        assert await _placed(world, "ann", "2026-12-08") == {"event-2"}


class TestDailyCap:
    async def test_no_more_than_the_cap_goes_out_in_a_day(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DELIVERY_DAILY_CAP", 3)
        before = counted("aid_delivery_deferred_total", reason="daily_cap")
        await world.add_users(5)
        await world.add_edition()

        await world.morning()
        await world.advance(minutes=1)
        await world.deliver()
        await world.deliver()

        assert len(world.recipients) == 3
        assert counted("aid_delivery_deferred_total", reason="daily_cap") - before == 2

        waiting = [
            state for state in (await world.states()).values() if state != "sent"
        ]

        assert waiting == ["built", "built"]

        assert await world.database.fetch_all(
            "SELECT DISTINCT error FROM deliveries WHERE state = 'built'"
        ) == [{"error": "daily_cap"}]

    async def test_the_day_of_the_cap_is_a_whole_day(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DELIVERY_DAILY_CAP", 3)

        for index, hour in enumerate((8, 8, 12, 12, 12)):
            await world.add_user(f"user-{index}", hour=hour)

        await world.add_edition()
        await world.morning()
        await world.advance(hours=4)
        await world.add_edition("noon", first=100)
        await world.morning()
        first_day = len(world.recipients)
        await world.advance(days=1)
        await world.add_edition("next", first=200)

        await world.morning()

        assert first_day == 3
        assert len(world.recipients) == 6


class TestFailuresOfTheWorker:
    async def test_a_digest_that_cannot_be_built_costs_only_its_reader(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(settings, "MAX_DELIVERY_ATTEMPTS", 2)
        await world.add_user("ann")
        await world.add_user("bad", interests={"topic_weights": {"models": "heavy"}})
        await world.add_edition()

        await world.morning()
        first = await world.delivery("bad")

        for _ in range(3):
            await world.advance(minutes=3)
            await world.deliver()

        last = await world.delivery("bad")
        assert world.recipients == ["ann"]
        assert (first["state"], first["attempts"]) == ("queued", 1)
        assert (last["state"], last["error"]) == ("failed", "too_many_attempts")
        logged = logs.interface_records(caplog, "A digest could not be built.")
        assert {entry["delivery_id"] for entry in logged} == {"bad:2026-12-07"}

    async def test_the_loop_goes_on_after_the_database_failed(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await world.add_user("ann")
        await world.add_edition()
        await world.enqueue()
        ctx = world.context()
        stop = asyncio.Event()
        loop = DigestLoop(ctx, stop)
        real = loop.step
        steps = 0

        async def failing_once() -> bool:
            nonlocal steps
            steps += 1

            if steps == 1:
                return bool(1 / 0)

            if world.recipients == ["ann"]:
                stop.set()

            return await real()

        monkeypatch.setattr(DigestLoop, "step", lambda _: failing_once())

        async with asyncio.timeout(20):
            await loop.run()

        assert world.recipients == ["ann"]
        logs.interface_record(caplog, "The delivery loop failed; trying again.")


async def test_no_story_comes_back_within_the_days_of_the_lookback(
    world: DeliveryWorld,
) -> None:
    await world.add_user("ann")
    await world.add_edition("first")
    await world.morning()
    await world.advance(days=settings.REPEAT_LOOKBACK_DAYS)
    await world.add_edition("second", entries=24)

    await world.morning()

    first, second = (message.html for message in world.email.batches.delivered)
    told = {number for number in range(24) if f">Story {number}<" in first}
    retold = {number for number in range(24) if f">Story {number}<" in second}
    assert told
    assert retold
    assert told.isdisjoint(retold)
