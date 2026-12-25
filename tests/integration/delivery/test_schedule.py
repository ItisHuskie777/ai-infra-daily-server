"""When a digest is made, and that a day never brings two."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.delivery.enqueue import Enqueuer
from app.timestamps import to_iso
from tests.fakes.delivery import DATE
from tests.fakes.delivery import MORNING
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted


async def _day(
    world: DeliveryWorld, start: datetime, *, hours: int, minutes: int = 20
) -> None:
    """The worker at work every few minutes, with a fresh edition each hour."""

    for step in range(hours * 60 // minutes):
        await world.set_time(start + timedelta(minutes=step * minutes))

        if step % (60 // minutes) == 0:
            first = 100 + step * 10
            await world.add_edition(f"edition-{first}", first=first, entries=2)

        await world.morning()


async def _dates(world: DeliveryWorld, user: str) -> list[tuple[str, str]]:
    rows = await world.database.fetch_all(
        "SELECT local_date, due_at FROM deliveries WHERE user_id = ? "
        "AND state = 'sent' ORDER BY local_date",
        (user,),
    )

    return [(str(row["local_date"]), str(row["due_at"])[:16]) for row in rows]


class TestDue:
    async def test_a_digest_is_queued_from_its_hour_until_the_cutoff(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("early", hour=8)
        await world.add_user("later", hour=9)
        await world.add_user("over", hour=1)
        await world.add_user("tokyo", timezone="Asia/Tokyo", hour=17)

        made = await world.enqueue()

        assert made == 2
        assert set(await world.states()) == {f"early:{DATE}", f"tokyo:{DATE}"}
        early = await world.delivery("early")
        assert early["due_at"] == to_iso(MORNING)
        assert early["expires_at"] == to_iso(MORNING + timedelta(hours=6))

    async def test_a_tick_can_run_again_and_again(self, world: DeliveryWorld) -> None:
        await world.add_users(3)
        enqueuer = Enqueuer(world.context())

        made = [await enqueuer.tick() for _ in range(3)]
        await world.advance(minutes=6)
        made.append(await enqueuer.tick())
        by_another = await world.enqueue()

        assert [*made, by_another] == [3, 0, 0, 0, 0]

    async def test_a_user_who_joins_within_the_window_is_found_later(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        enqueuer = Enqueuer(world.context())
        await enqueuer.tick()
        await enqueuer.tick()
        await world.add_user("ben")

        await world.advance(minutes=6)

        assert await enqueuer.tick() == 1

    async def test_the_due_times_are_spread_over_the_jitter(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("first", jitter=0)
        await world.add_user("last", jitter=14)
        await world.add_user("around", jitter=16)

        await world.enqueue()

        assert [
            (await world.delivery(user))["due_at"]
            for user in ("first", "last", "around")
        ] == [to_iso(MORNING + timedelta(minutes=minutes)) for minutes in (0, 14, 1)]

    async def test_nothing_is_queued_or_sent_while_delivery_is_paused(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition()
        await world.enqueue()
        await world.add_user("ben")
        await world.pause()

        made = await world.enqueue()
        await world.deliver()

        assert made == 0
        assert await world.states() == {f"ann:{DATE}": "queued"}
        assert world.recipients == []


class TestOneDigestADay:
    @pytest.mark.parametrize(
        ("night", "timezone", "hour", "due"),
        [
            # The clocks go from 01:00 to 02:00, so 01:00 begins at 02:00.
            (datetime(2027, 3, 28, tzinfo=UTC), "Europe/London", 1, "2027-03-28T01:00"),
            # They go back from 02:00 to 01:00, so 01:00 comes twice.
            (
                datetime(2026, 10, 24, 22, tzinfo=UTC),
                "Europe/London",
                1,
                "2026-10-25T00:00",
            ),
            (
                datetime(2027, 3, 14, 4, tzinfo=UTC),
                "America/New_York",
                2,
                "2027-03-14T07:00",
            ),
        ],
        ids=["left-out", "twice", "left-out-new-york"],
    )
    async def test_a_change_of_the_clocks_gives_one_digest(
        self,
        world: DeliveryWorld,
        night: datetime,
        timezone: str,
        hour: int,
        due: str,
    ) -> None:
        await world.set_time(night)
        await world.add_user("ann", timezone=timezone, hour=hour)

        await _day(world, night, hours=8)

        assert await _dates(world, "ann") == [(due[:10], due)]
        assert world.recipients == ["ann"]

    @pytest.mark.parametrize(
        ("timezone", "hour"),
        [
            ("Pacific/Auckland", 8),
            ("Pacific/Kiritimati", 0),
            ("America/Los_Angeles", 8),
            ("Europe/London", 9),
            ("Europe/London", 23),
        ],
    )
    async def test_a_move_after_the_digest_brings_no_second_one_soon(
        self, world: DeliveryWorld, timezone: str, hour: int
    ) -> None:
        await world.add_user("ann")
        await world.add_edition()
        await world.morning()

        await world.database.execute(
            "UPDATE users SET timezone = ?, delivery_hour = ? WHERE id = 'ann'",
            (timezone, hour),
        )

        await _day(world, MORNING + timedelta(minutes=20), hours=12, minutes=60)

        assert world.recipients == ["ann"]

    async def test_a_move_while_a_digest_is_open_makes_no_second_one(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.enqueue()

        await world.database.execute(
            "UPDATE users SET timezone = 'Pacific/Kiritimati', delivery_hour = 22 "
            "WHERE id = 'ann'"
        )

        made = await world.enqueue()

        assert made == 0
        assert len(await world.states()) == 1

    async def test_two_digests_that_were_queued_all_the_same_become_one(
        self, world: DeliveryWorld
    ) -> None:
        """Two workers can read the old and the new timezone at the same moment."""

        await world.add_user("ann")
        await world.add_edition()
        await world.enqueue()

        await world.database.execute(
            "INSERT INTO deliveries (id, user_id, local_date, state, due_at, "
            "expires_at, available_at, created_at) SELECT 'ann:2026-12-08', user_id, "
            "'2026-12-08', state, due_at, expires_at, available_at, created_at "
            "FROM deliveries"
        )

        for _ in range(3):
            await world.deliver()
            await world.advance(minutes=1)

        assert world.recipients == ["ann"]
        assert sorted((await world.states()).values()) == ["cancelled", "sent"]


class TestCanaries:
    async def test_the_canary_group_leads_and_gets_the_edition_that_is_on_hold(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_edition("yesterday", age=timedelta(hours=2), first=50)
        await world.add_edition("today", age=timedelta(minutes=5))
        await world.set_time(MORNING - timedelta(minutes=30))
        await world.add_user("canary", canary=True, jitter=9)
        await world.add_user("other")
        await world.add_user("late", jitter=14)

        await world.database.execute(
            "UPDATE editions SET released_at = ? WHERE id = 'today'",
            (to_iso(MORNING + timedelta(minutes=10)),),
        )

        await world.morning()
        first = world.recipients
        await world.set_time(MORNING)
        await world.morning()
        await world.set_time(MORNING + timedelta(minutes=14))
        await world.morning()

        assert first == ["canary"]
        canary = await world.delivery("canary")
        assert canary["due_at"] == to_iso(MORNING - timedelta(minutes=30))
        assert canary["edition_id"] == "today"
        assert (await world.delivery("other"))["edition_id"] == "yesterday"
        assert (await world.delivery("late"))["edition_id"] == "today"

    async def test_a_share_of_all_users_are_canaries(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for number in range(256):
            await world.add_user(f"user-{number * 256:04x}")

        await world.set_time(MORNING - timedelta(minutes=30))
        counts: list[int] = []

        for percent in (0.0, 25.0, 100.0):
            monkeypatch.setattr(settings, "CANARY_PERCENT", percent)
            await world.database.execute("DELETE FROM deliveries")
            counts.append(await world.enqueue())

        assert counts == [0, 64, 256]


class TestStaleEdition:
    async def test_a_long_deferral_uses_no_attempts_and_ends_with_the_stale_edition(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(age=timedelta(hours=7))
        await world.enqueue()
        before = counted("aid_delivery_deferred_total", reason="stale_edition")
        attempts: list[object] = []

        for _ in range(11):
            await world.deliver()
            attempts.append((await world.delivery("ann"))["attempts"])
            await world.advance(minutes=5)

        waited = world.recipients
        await world.advance(minutes=6)
        await world.deliver()

        assert set(attempts) == {0}
        assert waited == []
        assert world.recipients == ["ann"]

        assert counted("aid_delivery_deferred_total", reason="stale_edition") == (
            before + 1
        )

    async def test_a_fresh_edition_ends_the_wait(self, world: DeliveryWorld) -> None:
        await world.add_user("ann")
        await world.add_edition("old", age=timedelta(hours=7))
        await world.morning()
        await world.add_edition("new", first=50)

        await world.deliver()

        assert (await world.delivery("ann"))["edition_id"] == "new"

    async def test_an_edition_that_is_too_old_is_never_sent(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition(age=timedelta(hours=25))
        await world.morning()
        await world.advance(hours=5)
        await world.deliver()
        waiting = await world.delivery("ann")
        await world.advance(hours=1, minutes=1)

        await world.deliver()

        assert (waiting["state"], waiting["attempts"]) == ("queued", 0)
        assert (await world.delivery("ann"))["state"] == "expired"
        assert world.recipients == []
