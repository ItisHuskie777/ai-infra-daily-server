"""What becomes of a batch for every answer the provider can give."""

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Sequence
from datetime import timedelta

import pytest

from app import keys
from app import logging
from app import settings
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.adapters.email import SentBatch
from app.delivery import batches
from app.delivery.digests import DigestLoop
from app.delivery.sending import Sender
from app.repositories import EditionControl
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.deliveries import DeliveryPins
from app.repositories.deliveries import DeliveryRepository
from app.timestamps import to_iso
from tests.fakes import delivery
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import PickyEmail
from tests.fakes.delivery import counted
from tests.instrumentation import logs


async def _unsubscribe(world: DeliveryWorld, user: str) -> None:
    """As the accounts do it, in one transaction."""

    async with world.database.atomic():
        await world.database.execute(
            "UPDATE users SET status = 'unsubscribed' WHERE id = ?", (user,)
        )

        await world.database.execute(
            "UPDATE deliveries SET state = 'cancelled' WHERE user_id = ? "
            "AND state IN ('queued', 'claimed', 'built')",
            (user,),
        )


async def _ready(world: DeliveryWorld, *users: str) -> None:
    for user in users:
        await world.add_user(user)

    await world.add_edition()
    await world.enqueue()


class TestAccepted:
    async def test_a_batch_that_was_sent_is_named_in_the_log(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        """With `deliveries.batch_id` this says what became of one reader's digest."""

        caplog.set_level("INFO")
        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.TRANSIENT)

        await world.deliver()
        await world.advance(minutes=6)
        await world.deliver()

        logged = logs.interface_record(caplog, "Batch sent.")
        batch_id = (await world.delivery("ann"))["batch_id"]

        assert logged == {
            "batch_id": batch_id,
            "deliveries": 2,
            "unknown": 0,
            "attempts": 2,
        }

    async def test_a_line_of_the_mail_adapter_has_the_batch_in_it(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _ready(world, "ann")
        real = world.email.send_batch

        async def logging_one(
            messages: Sequence[EmailMessage], *, idempotency_key: str
        ) -> SentBatch | BatchFailure:
            logging.get_logger("app.adapters.email").info("Asked.")

            return await real(messages, idempotency_key=idempotency_key)

        monkeypatch.setattr(world.email, "send_batch", logging_one)

        with logs.json_lines() as lines:
            await world.deliver()

        asked = [line for line in lines if line["message"] == "Asked."]
        batch_id = (await world.delivery("ann"))["batch_id"]
        assert [line["batch_id"] for line in asked] == [batch_id]


class TestNotAccepted:
    @pytest.mark.parametrize(
        ("error", "reason"),
        [(EmailError.THROTTLED, "throttled"), (EmailError.QUOTA, "quota")],
    )
    async def test_the_batch_is_dissolved_and_an_unsubscribe_is_honoured(
        self, world: DeliveryWorld, error: EmailError, reason: str
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.script(BatchFailure(error=error, retry_after_seconds=30))
        before = counted("aid_delivery_deferred_total", reason=reason)

        await world.deliver()
        waiting = await world.delivery("ann")
        await _unsubscribe(world, "ben")
        await world.advance(seconds=20)
        await world.deliver()
        too_early = world.recipients
        await world.advance(seconds=20)
        await world.deliver()

        assert (waiting["state"], waiting["attempts"]) == ("built", 0)
        assert waiting["batch_id"] is None
        assert too_early == []
        assert world.recipients == ["ann"]
        assert (await world.delivery("ben"))["state"] == "cancelled"
        first, second = await world.batches()
        assert (first["state"], second["state"]) == ("dissolved", "sent")
        assert counted("aid_delivery_deferred_total", reason=reason) == before + 2

    async def test_a_connection_that_was_never_made_leaves_nothing_open(
        self, world: DeliveryWorld
    ) -> None:
        """Otherwise the batch would be bound to its key, and its edition, readers and
        rendering to the moment of an attempt that never left."""

        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.UNREACHABLE)

        await world.deliver()
        waiting = await world.delivery("ann")
        await _unsubscribe(world, "ben")
        await world.advance(minutes=1)
        await world.deliver()

        assert (waiting["state"], waiting["batch_id"]) == ("built", None)
        assert (waiting["attempts"], waiting["error"]) == (0, "unreachable")
        assert world.recipients == ["ann"]

    async def test_a_digest_whose_link_key_is_gone_is_built_again(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its row names the key of its links, and a repeat is rendered from the row."""

        await _ready(world, "ann")
        world.email.batches.script(EmailError.UNREACHABLE)
        await world.deliver()
        before = await world.delivery("ann")
        monkeypatch.setattr(settings, "SECRET_KEYS", ("another-key-" + "k" * 32,))
        await world.advance(minutes=6)

        await world.deliver()
        await world.advance(minutes=6)
        await world.deliver()

        after = await world.delivery("ann")
        assert world.recipients == ["ann"]
        assert before["link_kid"] is not None
        assert after["link_kid"] == delivery.keyrings().link[0].id

    async def test_an_account_deleted_while_the_batch_was_refused_ends_its_digest(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.THROTTLED)
        await world.deliver()

        await world.database.execute(
            "UPDATE users SET email = NULL, status = 'deleted' WHERE id = 'ben'"
        )

        await world.advance(minutes=1)
        await world.deliver()

        ben = await world.delivery("ben")
        assert (ben["state"], ben["error"]) == ("cancelled", "not_active")
        assert world.recipients == ["ann"]

    async def test_a_status_that_changed_alone_is_seen_when_the_batch_is_made(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann", "ben")

        world.email.batches.script(
            BatchFailure(error=EmailError.THROTTLED, retry_after_seconds=1)
        )

        await world.deliver()

        await world.database.execute(
            "UPDATE users SET status = 'suspended' WHERE id = 'ben'"
        )

        await world.advance(seconds=5)

        await world.deliver()

        assert world.recipients == ["ann"]
        ben = await world.delivery("ben")
        assert (ben["state"], ben["error"]) == ("cancelled", "not_active")

    async def test_a_key_that_is_refused_stops_sending_and_blames_nobody(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        await _ready(world, "ann", "ben")

        world.email.batches.script(
            BatchFailure(error=EmailError.NOT_AUTHORISED, status=403)
        )

        before = counted("aid_email_batches_total", outcome="not_authorised")

        loop = await world.deliver()
        await world.advance(minutes=6)
        again = await loop.step()

        assert not again
        assert len(world.email.batches.attempts) == 1
        assert counted("aid_breaker_open") == 1

        assert (
            counted("aid_email_batches_total", outcome="not_authorised") == before + 1
        )

        ann = await world.delivery("ann")
        assert (ann["state"], ann["attempts"]) == ("built", 0)

        assert (
            await world.database.fetch_all("SELECT email_hmac FROM suppressions") == []
        )

        logged = logs.interface_record(
            caplog, "The provider refuses this service; sending stops for a while."
        )

        assert logged["error"] is EmailError.NOT_AUTHORISED


class TestUnclear:
    async def test_a_repeat_sends_the_same_bytes_under_the_same_key(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.lose_reply()
        await world.deliver()
        kept = (await world.batches())[0]
        monkeypatch.setattr(settings, "COMPANY_ADDRESS", "Another address")
        await world.advance(minutes=6)

        await world.deliver()

        first, second = world.email.batches.attempts
        assert first == second
        assert world.recipients == ["ann", "ben"]
        assert kept["payload"] is not None
        (batch,) = await world.batches()
        assert (batch["state"], batch["payload"]) == ("sent", None)
        assert set((await world.states()).values()) == {"sent"}

    @pytest.mark.parametrize("has_payload", [True, False])
    async def test_a_reader_who_left_is_not_in_a_repeat(
        self, world: DeliveryWorld, *, has_payload: bool
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.TIMEOUT)
        await world.deliver()

        if not has_payload:
            await world.database.execute("UPDATE send_batches SET payload = NULL")

        await _unsubscribe(world, "ben")
        await world.advance(minutes=6)

        await world.deliver()

        first, second = world.email.batches.attempts
        assert first.idempotency_key == second.idempotency_key
        assert world.recipients == ["ann"]
        assert (await world.delivery("ann"))["state"] == "sent"
        assert (await world.delivery("ben"))["state"] == "unknown"

    @pytest.mark.parametrize("has_payload", [True, False])
    async def test_a_repeat_without_a_reader_brings_nobody_a_second_digest(
        self, world: DeliveryWorld, *, has_payload: bool
    ) -> None:
        """The first request was accepted, so the key makes the second a conflict."""

        await _ready(world, "ann", "ben")
        world.email.batches.lose_reply()
        await world.deliver()

        if not has_payload:
            await world.database.execute("UPDATE send_batches SET payload = NULL")

        await _unsubscribe(world, "ben")
        await world.advance(minutes=6)
        before = counted("aid_email_conflicts_total")

        for _ in range(3):
            await world.deliver()
            await world.advance(minutes=6)

        assert len(world.email.batches.attempts) == 2
        assert world.recipients == ["ann", "ben"]
        ann = await world.delivery("ann")
        assert (ann["state"], ann["error"]) == ("unknown", "reader_left")
        # It says that somebody left, not that this service renders badly.
        assert counted("aid_email_conflicts_total") == before

    async def test_a_reader_with_another_digest_since_stays_in_the_repeat(
        self, world: DeliveryWorld
    ) -> None:
        """Without this one the bytes would differ, and the key would be refused."""

        await _ready(world, "ann", "ben")
        world.email.batches.lose_reply()
        await world.deliver()
        now = to_iso(await world.database.now())

        await world.database.execute(
            "INSERT INTO deliveries (id, user_id, local_date, state, due_at, "
            "expires_at, available_at, created_at, finished_at) "
            "VALUES ('other', 'ann', '2026-12-08', 'sent', ?, ?, ?, ?, ?)",
            (now, now, now, now, now),
        )

        await world.advance(minutes=6)

        await world.deliver()

        first, second = world.email.batches.attempts
        assert first == second
        assert (await world.delivery("ann"))["state"] == "sent"

    async def test_a_batch_whose_readers_all_left_is_not_repeated(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann")
        world.email.batches.script(EmailError.TIMEOUT)
        await world.deliver()
        await _unsubscribe(world, "ann")
        await world.advance(minutes=6)

        await world.deliver()

        assert len(world.email.batches.attempts) == 1
        assert (await world.delivery("ann"))["state"] == "unknown"

    async def test_the_message_of_a_deleted_reader_is_forgotten_at_once(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.TIMEOUT)
        await world.deliver()
        await world.pause()
        (stored,) = await world.batches()

        await world.database.execute(
            "UPDATE users SET email = NULL, status = 'deleted' WHERE id = 'ben'"
        )

        await world.deliver()

        (kept,) = await world.batches()
        assert stored["payload"] is not None
        assert (kept["state"], kept["payload"]) == ("sending", None)

    async def test_a_worker_that_died_is_followed_by_the_same_bytes(
        self, world: DeliveryWorld
    ) -> None:
        """It stored no payload, so the messages are rendered again from the pins."""

        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.TRANSIENT)
        await world.deliver()
        await world.database.execute("UPDATE send_batches SET payload = NULL")
        await world.advance(minutes=6)
        await world.add_edition("newer", age=timedelta(0), first=50)

        await world.deliver()

        first, second = world.email.batches.attempts
        assert first == second
        assert world.recipients == ["ann", "ben"]

    async def test_a_new_link_key_between_two_attempts_changes_no_byte(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _ready(world, "ann")
        world.email.batches.script(EmailError.TRANSIENT)
        await world.deliver()
        await world.database.execute("UPDATE send_batches SET payload = NULL")

        monkeypatch.setattr(
            settings, "SECRET_KEYS", ("a-new-key-" + "k" * 32, *settings.SECRET_KEYS)
        )

        await world.advance(minutes=6)

        await world.deliver()

        first, second = world.email.batches.attempts
        assert first == second

    async def test_a_new_language_between_two_attempts_changes_no_byte(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann")
        await world.database.execute("UPDATE users SET language = 'zh'")
        world.email.batches.script(EmailError.TRANSIENT)
        await world.deliver()
        await world.database.execute("UPDATE send_batches SET payload = NULL")
        await world.database.execute("UPDATE users SET language = 'en'")
        await world.advance(minutes=6)

        await world.deliver()

        first, second = world.email.batches.attempts
        assert first == second
        assert 'lang="zh' in first.messages[0].html
        assert (await world.delivery("ann"))["language"] == "zh"

    async def test_a_batch_that_may_be_accepted_is_not_dissolved_by_a_throttle(
        self, world: DeliveryWorld
    ) -> None:
        """A new key after the lost answer would send everybody a second digest."""

        await _ready(world, "ann")
        world.email.batches.lose_reply()
        world.email.batches.script(EmailError.THROTTLED, EmailError.NOT_AUTHORISED)

        for _ in range(4):
            await world.deliver()
            await world.advance(minutes=6)

        keys = {attempt.idempotency_key for attempt in world.email.batches.attempts}
        assert len(world.email.batches.attempts) == 4
        assert len(keys) == 1
        assert world.recipients == ["ann"]
        assert (await world.delivery("ann"))["state"] == "sent"

    async def test_a_changed_rendering_of_an_accepted_batch_ends_unknown(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _ready(world, "ann")
        world.email.batches.lose_reply()
        await world.deliver()
        await world.database.execute("UPDATE send_batches SET payload = NULL")
        monkeypatch.setattr(settings, "COMPANY_ADDRESS", "Another address")
        await world.advance(minutes=6)
        before = counted("aid_email_conflicts_total")

        await world.deliver()
        await world.advance(minutes=30)
        await world.deliver()

        ann = await world.delivery("ann")
        assert (ann["state"], ann["error"]) == ("unknown", "conflict")
        assert world.recipients == ["ann"]
        assert len(world.email.batches.attempts) == 2
        assert counted("aid_email_conflicts_total") == before + 1

        logs.interface_record(
            caplog, "A batch is not rendered as it was the first time."
        )

        assert (
            logs.interface_record(caplog, "Batch ended without a known outcome.")[
                "error"
            ]
            == "conflict"
        )

    async def test_a_batch_without_an_answer_ends_unknown_when_its_time_is_over(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann")
        world.email.batches.script(*[EmailError.TIMEOUT] * 3)
        await world.deliver()
        await world.advance(hours=7)

        await world.deliver()
        await world.deliver()

        ann = await world.delivery("ann")
        assert (ann["state"], ann["error"]) == ("unknown", "too_late")
        assert len(world.email.batches.attempts) == 1
        (batch,) = await world.batches()
        assert (batch["state"], batch["payload"]) == ("unknown", None)

    async def test_a_key_is_not_used_for_longer_than_the_provider_knows_it(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "DELIVERY_CUTOFF_HOURS", 22)
        await _ready(world, "ann")
        world.email.batches.script(EmailError.TIMEOUT)
        await world.deliver()

        await world.database.execute(
            "UPDATE deliveries SET expires_at = '2026-12-31T00:00:00.000000Z'"
        )

        await world.advance(hours=23, minutes=1)

        await world.deliver()

        assert (await world.delivery("ann"))["state"] == "unknown"
        assert len(world.email.batches.attempts) == 1

    async def test_the_account_of_a_reader_can_go_before_the_repeat(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.script(EmailError.TRANSIENT)
        await world.deliver()
        await world.database.execute("UPDATE send_batches SET payload = NULL")

        await world.database.execute(
            "UPDATE users SET email = NULL, status = 'deleted' WHERE id = 'ben'"
        )

        await world.advance(minutes=6)

        await world.deliver()

        assert world.recipients == ["ann"]
        assert (await world.delivery("ann"))["state"] == "sent"
        ben = await world.delivery("ben")
        assert (ben["state"], ben["error"]) == ("unknown", "account_changed")

    async def test_a_result_that_cannot_be_stored_at_once_is_stored_later(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _ready(world, "ann")
        ctx = world.context()
        real = type(ctx.batches).finish
        failures = 2

        async def failing(*args: object, **kwargs: object) -> bool:
            nonlocal failures
            failures -= 1

            if failures >= 0:
                raise ConnectionResetError

            return await real(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(type(ctx.batches), "finish", failing)
        await world.deliver(ctx)

        assert (await world.delivery("ann"))["state"] == "sent"
        assert len(world.email.batches.attempts) == 1

        logged = logs.interface_records(
            caplog, "The outcome of a request could not be stored; trying again."
        )

        assert [entry["attempt"] for entry in logged] == [1, 2]

    async def test_a_commit_whose_answer_was_lost_is_not_made_twice(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _ready(world, "ann", "ben")
        ctx = world.context()
        real = Sender._sent
        calls = 0

        async def cut_off(self: Sender, *args: object) -> bool:
            nonlocal calls
            calls += 1
            changed = await real(self, *args)  # type: ignore[arg-type]

            if calls == 1:
                raise ConnectionResetError

            return changed

        monkeypatch.setattr(Sender, "_sent", cut_off)
        await world.deliver(ctx)
        await world.advance(minutes=4)
        await world.deliver(ctx)

        assert calls == 2
        assert len(world.email.batches.attempts) == 1
        assert world.recipients == ["ann", "ben"]
        assert set((await world.states()).values()) == {"sent"}

    async def test_a_database_that_stays_away_leads_to_a_repeat_under_the_same_key(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _ready(world, "ann")
        ctx = world.context()

        async def failing(*_: object, **__: object) -> bool:
            raise ConnectionResetError

        with monkeypatch.context() as patched:
            patched.setattr(type(ctx.batches), "finish", failing)
            await world.deliver(ctx)

        lost = (await world.delivery("ann"))["state"]
        await world.advance(minutes=4)
        await world.deliver()

        assert lost == "sending"
        assert (await world.delivery("ann"))["state"] == "sent"
        assert world.recipients == ["ann"]
        first, second = world.email.batches.attempts
        assert first == second

        logs.interface_record(
            caplog,
            "The outcome of a request is not stored; it will be asked for again.",
        )

    async def test_a_result_that_is_never_stored_leads_to_a_repeat(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await _ready(world, "ann")
        ctx = world.context()

        async def failing(*_: object, **__: object) -> bool:
            return bool(1 / 0)

        with monkeypatch.context() as patched:
            patched.setattr(type(ctx.batches), "finish", failing)
            await world.deliver(ctx)

        lost = (await world.delivery("ann"))["state"]
        await world.advance(minutes=4)
        await world.deliver()

        assert lost == "sending"
        assert (await world.delivery("ann"))["state"] == "sent"
        assert world.recipients == ["ann"]
        logs.interface_record(caplog, "Sending a batch failed; it will be repeated.")

    async def test_a_batch_whose_commit_got_no_answer_is_sent_once(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The database stored the batch and the connection broke: the worker must
        not make another one."""

        await _ready(world, "ann")
        real = batches._store

        async def cut_off(*args: object, **kwargs: object) -> object:
            await real(*args, **kwargs)  # type: ignore[arg-type]

            return 1 / 0

        loop = DigestLoop(world.context(), asyncio.Event())

        with monkeypatch.context() as patched:
            patched.setattr(batches, "_store", cut_off)

            with pytest.raises(ZeroDivisionError):
                await loop.step()

        asked = len(world.email.batches.attempts)
        await world.deliver()
        await world.advance(minutes=4)
        await world.deliver()

        assert asked == 0
        assert len(world.email.batches.attempts) == 1
        assert world.recipients == ["ann"]


class TestChangedWhileBuilt:
    """Between the choice of the stories and the batch, no lock holds the reader or the
    edition."""

    @staticmethod
    def _before_storing(
        monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[object]]
    ) -> None:
        store = DeliveryRepository.store_builds
        is_changed = False

        async def changing(
            self: DeliveryRepository,
            builds: Sequence[tuple[ClaimedDelivery, DeliveryPins]],
            *,
            seconds: float,
        ) -> list[str]:
            nonlocal is_changed

            if not is_changed:
                is_changed = True
                await change()

            return await store(self, builds, seconds=seconds)

        monkeypatch.setattr(DeliveryRepository, "store_builds", changing)

    async def test_a_story_that_is_withdrawn_is_in_no_digest(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def withdraw() -> None:
            async with world.database.atomic():
                await EditionControl(world.database).unpublish_event("event-3")

        self._before_storing(monkeypatch, withdraw)
        await _ready(world, "ann")

        await world.deliver()

        (message,) = world.email.batches.delivered
        assert ">Story 3<" not in message.html
        assert ">Story 4<" in message.html

    async def test_an_address_suppressed_under_an_older_key_gets_no_digest(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mac = keys.macs(delivery.keyrings().email, "ann@example.org")[0]

        async def suppress() -> None:
            await world.database.execute(
                "INSERT INTO suppressions (email_hmac, reason, created_at) "
                "VALUES (?, 'hard_bounce', app_now())",
                (mac,),
            )

        monkeypatch.setattr(
            settings,
            "EMAIL_HMAC_KEYS",
            ("a-new-key-" + "k" * 32, *settings.EMAIL_HMAC_KEYS),
        )

        self._before_storing(monkeypatch, suppress)
        await _ready(world, "ann")

        await world.deliver()

        assert world.recipients == []
        assert (await world.delivery("ann"))["error"] == "suppressed"

    async def test_an_address_that_was_given_up_gets_no_digest(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def move() -> None:
            await world.database.execute(
                "UPDATE users SET email = 'new@example.org' WHERE id = 'ann'"
            )

        self._before_storing(monkeypatch, move)
        await _ready(world, "ann")
        await world.deliver()
        await world.advance(minutes=10)

        await world.deliver()

        assert world.recipients == ["new"]


class TestRefused:
    async def test_halves_find_the_message_at_fault_and_the_others_arrive(
        self, world: DeliveryWorld
    ) -> None:
        world.email = PickyEmail("user-0002")
        await _ready(world, *(f"user-{index:04}" for index in range(5)))
        loop = DigestLoop(world.context(), asyncio.Event())
        await delivery.drain(loop)
        others = world.recipients

        # Whoever comes later shows that the provider accepts what is good.
        for index in range(3):
            await world.add_user(f"later-{index}")
            await world.enqueue()
            await world.advance(minutes=10)
            await delivery.drain(loop)

        assert others == ["user-0000", "user-0001", "user-0003", "user-0004"]
        assert len(world.recipients) == 7
        bad = await world.delivery("user-0002")
        assert (bad["state"], bad["error"]) == ("failed", "refused")

    async def test_a_refused_address_is_asked_for_again_the_next_day(
        self, world: DeliveryWorld
    ) -> None:
        """Only a bounce says that an address is bad. A refusal can be the provider's
        fault, or this service's, and would take the reader off for good."""

        world.email = PickyEmail("ben")
        await _ready(world, "ann", "ben")
        await world.deliver()
        suppressed = await world.database.fetch_all("SELECT reason FROM suppressions")
        world.email = delivery.RecordingEmail()
        await world.advance(days=1)
        await world.add_edition("next", first=100)
        await world.deliver()

        await world.morning()

        assert suppressed == []
        assert world.recipients == ["ann", "ben"]

    async def test_nobody_is_blamed_while_no_mail_is_accepted(
        self, world: DeliveryWorld
    ) -> None:
        world.email = PickyEmail("ann", "ben")
        await _ready(world, "ann", "ben")
        loop = DigestLoop(world.context(), asyncio.Event())

        for _ in range(3):
            await delivery.drain(loop)
            await world.advance(minutes=10)

        waiting = await world.states()
        world.email = delivery.RecordingEmail()
        await world.advance(minutes=30)
        await world.deliver()

        assert set(waiting.values()) == {"sending"}
        assert world.recipients == ["ann", "ben"]

    async def test_mail_accepted_long_before_does_not_blame_a_message_that_is_alone(
        self, world: DeliveryWorld
    ) -> None:
        """The key or the domain may have failed since."""

        world.email = PickyEmail("ben")
        await _ready(world, "ann")
        loop = DigestLoop(world.context(), asyncio.Event())
        await delivery.drain(loop)
        await world.advance(minutes=10)
        await world.add_user("ben")
        await world.enqueue()

        await delivery.drain(loop)

        assert world.recipients == ["ann"]
        assert (await world.delivery("ben"))["state"] == "sending"

    async def test_a_repeat_that_is_refused_is_never_divided(
        self, world: DeliveryWorld
    ) -> None:
        """A half would have a key of its own, and its readers a second digest."""

        await _ready(world, "ann", "ben")
        world.email.batches.lose_reply()
        await world.deliver()
        await world.advance(minutes=6)

        world.email.batches.script(
            BatchFailure(
                error=EmailError.PERMANENT_BATCH, status=422, code="validation_error"
            )
        )

        for _ in range(3):
            await world.deliver()
            await world.advance(minutes=6)

        keys = {attempt.idempotency_key for attempt in world.email.batches.attempts}
        assert len(keys) == 1
        assert world.recipients == ["ann", "ben"]
        assert set((await world.states()).values()) == {"sent"}

    async def test_refusals_without_end_stop_the_sending(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        users = [f"user-{index:04}" for index in range(40)]
        world.email = PickyEmail(*users)
        await _ready(world, *users)
        before = counted("aid_email_batches_total", outcome="not_authorised")

        await world.deliver()

        # Nobody is blamed: these can all still go out when the account is mended.
        assert set((await world.states()).values()) <= {"queued", "built", "sending"}

        assert (
            counted("aid_email_batches_total", outcome="not_authorised") == before + 1
        )

        logged = logs.interface_record(
            caplog, "The provider refuses every batch; sending stops for a while."
        )

        assert logged["code"] == "validation_error"

    async def test_a_refusal_by_a_proxy_ends_no_batch_that_may_be_accepted(
        self, world: DeliveryWorld
    ) -> None:
        await _ready(world, "ann", "ben")
        world.email.batches.lose_reply()
        await world.deliver()
        await world.advance(minutes=6)

        world.email.batches.script(
            BatchFailure(error=EmailError.PERMANENT_BATCH, status=413)
        )

        await world.deliver()
        await world.advance(minutes=6)

        await world.deliver()

        assert world.recipients == ["ann", "ben"]
        assert [batch["state"] for batch in await world.batches()] == ["sent"]

    async def test_a_half_is_not_sent_from_an_edition_that_was_held(
        self, world: DeliveryWorld
    ) -> None:
        world.email = PickyEmail("ben")
        await _ready(world, "ann", "ben")
        loop = DigestLoop(world.context(), asyncio.Event())
        await loop.step()
        await loop.finish()
        pending = [batch["state"] for batch in await world.batches()]

        async with world.database.atomic():
            await EditionControl(world.database).hold("edition")

        await delivery.drain(loop)

        assert sorted(map(str, pending)) == ["failed", "pending", "pending"]
        assert world.recipients == []
        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"], ann["attempts"]) == ("queued", None, 0)

    async def test_a_half_loses_a_story_that_was_withdrawn(
        self, world: DeliveryWorld
    ) -> None:
        world.email = PickyEmail("ben")
        await _ready(world, "ann", "ben")
        loop = DigestLoop(world.context(), asyncio.Event())
        await loop.step()
        await loop.finish()

        async with world.database.atomic():
            await EditionControl(world.database).unpublish_event("event-3")

        await delivery.drain(loop)

        (message,) = world.email.batches.delivered
        assert message.to == "ann@example.org"
        assert ">Story 3<" not in message.html
        assert ">Story 4<" in message.html

    async def test_a_reader_who_left_is_taken_out_of_a_half(
        self, world: DeliveryWorld
    ) -> None:
        users = ("ann", "ben", "cat", "dan")
        world.email = PickyEmail("dan")
        await _ready(world, *users)
        loop = DigestLoop(world.context(), asyncio.Event())
        await loop.step()
        await loop.finish()
        await _unsubscribe(world, "ann")

        await delivery.drain(loop)

        assert world.recipients == ["ben", "cat"]
        assert (await world.delivery("ann"))["state"] == "cancelled"
