import asyncio
from datetime import timedelta

import pytest

from app import settings
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.delivery.outbox import OutboxLoop
from app.models import ReaderLanguage
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import PickyEmail
from tests.instrumentation import accessibility
from tests.instrumentation import logs


async def _send(world: DeliveryWorld) -> None:
    """One worker that has not sent anything lately, until nothing is left to do now."""

    loop = OutboxLoop(world.context(), asyncio.Event())

    while await loop.step():
        pass


async def _rows(world: DeliveryWorld) -> dict[str, str]:
    rows = await world.database.fetch_all("SELECT id, state FROM outbox")

    return {str(row["id"]): str(row["state"]) for row in rows}


class TestMails:
    @pytest.mark.parametrize(
        ("kind", "subject", "limits"),
        [
            (
                "confirm",
                "Confirm your subscription to AI Infra Daily",
                "The link works once, within 15 minutes of asking, in the browser in "
                "which you asked for it.",
            ),
            (
                "login",
                "Log in to AI Infra Daily",
                "The link works once, within 15 minutes of asking, in the browser in "
                "which you asked for it.",
            ),
            (
                "unsubscribe",
                "Unsubscribe from AI Infra Daily",
                "The link works within an hour of asking.",
            ),
        ],
    )
    async def test_each_kind_has_its_own_text_with_the_link(
        self, world: DeliveryWorld, kind: str, subject: str, limits: str
    ) -> None:
        await world.add_mail("ann", kind=kind)

        await _send(world)

        (message,) = world.email.batches.delivered
        url = f"https://digest.example.org/{kind}?token=ann"
        assert message.sender == settings.EMAIL_FROM_TRANSACTIONAL
        assert message.to == "ann@example.org"
        assert message.subject == subject
        assert limits in message.text
        assert limits in message.html
        assert url in message.text
        assert f'href="{url}"' in message.html
        assert message.html.count("href=") == 1
        assert settings.COMPANY_ADDRESS in message.text
        assert message.reply_to == settings.SUPPORT_EMAIL
        assert dict(message.headers) == {"X-Auto-Response-Suppress": "OOF, AutoReply"}

    async def test_the_code_and_the_language_of_the_request_are_in_the_mail(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_mail("ann", code="MKFD-VKMS", language=ReaderLanguage.ZH)

        await _send(world)

        (message,) = world.email.batches.delivered
        assert message.subject == "\u767b\u5f55 AI Infra Daily"
        assert '<html lang="zh">' in message.html
        assert "MKFD-VKMS" in message.html
        assert "MKFD-VKMS" in message.text
        assert accessibility.problems(message.html) == []

    async def test_a_mail_that_was_sent_leaves_no_row(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_mail("ann")

        await _send(world)
        await _send(world)

        assert await _rows(world) == {}
        assert world.recipients == ["ann"]
        assert world.email.batches.attempts[0].idempotency_key == "ann"

    async def test_mails_go_out_while_digests_are_paused(
        self, world: DeliveryWorld
    ) -> None:
        await world.pause()
        await world.add_mail("ann")

        await _send(world)

        assert world.recipients == ["ann"]

    async def test_a_mail_is_not_sent_after_its_link_has_expired(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_mail("ann", minutes=15)
        await world.advance(minutes=15)

        await _send(world)

        assert world.email.batches.attempts == []
        assert await _rows(world) == {}

    async def test_a_link_that_expires_while_the_rate_is_waited_for_is_not_sent(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await world.add_mail("ann", minutes=1)
        loop = OutboxLoop(world.context(), asyncio.Event())
        real = loop._may_send

        async def waited(_: OutboxLoop) -> bool:
            await world.advance(minutes=1)

            return await real()

        monkeypatch.setattr(OutboxLoop, "_may_send", waited)
        await loop.step()

        assert world.email.batches.attempts == []
        assert await _rows(world) == {}

    async def test_a_mail_that_waits_for_an_hour_is_purged(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_mail("ann", minutes=1_000)
        world.email.batches.script(EmailError.TRANSIENT)
        await _send(world)
        await world.advance(minutes=61)

        await _send(world)

        assert await _rows(world) == {}
        assert world.recipients == []


class TestFailures:
    @pytest.mark.parametrize(
        "error",
        [
            EmailError.THROTTLED,
            EmailError.QUOTA,
            EmailError.TRANSIENT,
            EmailError.TIMEOUT,
        ],
    )
    async def test_a_mail_is_repeated_under_its_key(
        self, world: DeliveryWorld, error: EmailError
    ) -> None:
        await world.add_mail("ann")
        world.email.batches.script(error)
        await _send(world)
        waiting = await _rows(world)
        await world.advance(minutes=6)

        await _send(world)

        first, second = world.email.batches.attempts
        assert waiting == {"ann": "queued"}
        assert first == second
        assert world.recipients == ["ann"]

    async def test_a_lost_answer_leads_to_one_mail(self, world: DeliveryWorld) -> None:
        await world.add_mail("ann")
        world.email.batches.lose_reply()
        await _send(world)
        await world.advance(minutes=6)

        await _send(world)

        assert world.recipients == ["ann"]
        assert await _rows(world) == {}

    async def test_a_conflict_means_that_it_was_sent(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_mail("ann")
        world.email.batches.script(EmailError.CONFLICT)

        await _send(world)

        assert await _rows(world) == {}

    async def test_a_key_that_is_refused_keeps_the_mail_and_raises_an_alarm(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        await world.add_mail("ann")

        world.email.batches.script(
            BatchFailure(error=EmailError.NOT_AUTHORISED, status=401)
        )

        await _send(world)

        assert await _rows(world) == {"ann": "queued"}

        logged = logs.interface_record(
            caplog, "The provider refuses the account mails; they wait."
        )

        assert logged == {"error": EmailError.NOT_AUTHORISED, "wait_seconds": 300.0}

    async def test_a_refused_mail_ends_only_after_another_was_accepted(
        self, world: DeliveryWorld
    ) -> None:
        world.email = PickyEmail("ann")
        await world.add_mail("ann", minutes=60)
        loop = OutboxLoop(world.context(), asyncio.Event())
        states: list[str | None] = []

        for name in ("", "", "ben", ""):
            if name:
                await world.add_mail(name)

            while await loop.step():
                pass

            states.append((await _rows(world)).get("ann"))
            await world.advance(minutes=5)

        assert states[:2] == ["queued", "queued"]
        assert states[-1] == "failed"
        assert world.recipients == ["ben"]
        assert await world.database.fetch_all("SELECT reason FROM suppressions") == []

    async def test_many_refused_mails_in_a_row_are_the_fault_of_the_account(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        names = [f"reader-{index:02}" for index in range(20)]
        world.email = PickyEmail(*names)

        for name in names:
            await world.add_mail(name)

        await _send(world)

        assert set((await _rows(world)).values()) == {"queued"}

        logs.interface_record(
            caplog, "The provider refuses every account mail; they wait."
        )

    async def test_refusals_between_accepted_mails_raise_no_alarm(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        names = [f"stranger-{index:02}" for index in range(20)]
        world.email = PickyEmail(*names)
        loop = OutboxLoop(world.context(), asyncio.Event())

        for index, name in enumerate(names):
            await world.add_mail(name)

            if index == 10:
                await world.add_mail("reader")

            while await loop.step():
                pass

        alarms = logs.interface_records(
            caplog, "The provider refuses every account mail; they wait."
        )

        assert world.recipients == ["reader"]
        assert alarms == []

    async def test_addresses_that_are_refused_keep_nobody_waiting(
        self, world: DeliveryWorld
    ) -> None:
        """A stranger asks for mail to fifty addresses that the provider refuses, and
        for as many again every ten minutes."""

        strangers = [f"stranger-{index:03}" for index in range(100)]
        world.email = PickyEmail(*strangers)
        loop = OutboxLoop(world.context(), asyncio.Event())
        late: list[str] = []

        for minute in range(20):
            if minute % 10 == 0:
                for name in strangers[minute * 5 : minute * 5 + 50]:
                    await world.add_mail(name)

            await world.add_mail(f"reader-{minute:02}")

            while await loop.step():
                pass

            if f"reader-{minute:02}" not in world.recipients:
                late.append(f"reader-{minute:02}")

            await world.advance(minutes=1)

        assert late == []

    async def test_a_mail_that_was_never_refused_is_claimed_first(
        self, world: DeliveryWorld
    ) -> None:
        strangers = [f"stranger-{index:02}" for index in range(12)]
        world.email = PickyEmail(*strangers)

        for name in strangers:
            await world.add_mail(name, minutes=60)

        await _send(world)
        await world.advance(minutes=5)
        await world.add_mail("the-reader")

        claimed = await world.context().outbox.claim("worker", limit=2, seconds=60)

        assert len(claimed) == 2
        assert claimed[0].id == "the-reader"

    async def test_a_wait_of_hours_is_not_believed(self, world: DeliveryWorld) -> None:
        await world.add_mail("ann")

        world.email.batches.script(
            BatchFailure(error=EmailError.QUOTA, status=429, retry_after_seconds=36_000)
        )

        await _send(world)
        await world.advance(minutes=5)

        await _send(world)

        assert world.recipients == ["ann"]

    async def test_a_mail_that_was_refused_by_mistake_arrives(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_mail("ann")

        world.email.batches.script(
            BatchFailure(error=EmailError.PERMANENT_BATCH, status=422)
        )

        await _send(world)
        await world.advance(minutes=2)

        await _send(world)

        assert world.recipients == ["ann"]

    async def test_a_row_that_cannot_be_read_does_not_stop_the_others(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture
    ) -> None:
        await world.add_mail("bad")
        await world.add_mail("good")

        await world.database.execute(
            "UPDATE outbox SET payload_json = '{}' WHERE id = 'bad'"
        )

        await _send(world)

        assert world.recipients == ["good"]
        assert await _rows(world) == {"bad": "failed"}
        logged = logs.interface_record(caplog, "A mail could not be written.")
        assert logged == {"mail_id": "bad"}

    async def test_the_loop_goes_on_after_the_database_failed(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        await world.add_mail("ann")
        stop = asyncio.Event()
        loop = OutboxLoop(world.context(), stop)
        real = loop.step
        steps = 0

        async def failing_once(_: OutboxLoop) -> bool:
            nonlocal steps
            steps += 1

            if steps == 1:
                return bool(1 / 0)

            if world.recipients == ["ann"]:
                stop.set()

            return await real()

        monkeypatch.setattr(OutboxLoop, "step", failing_once)

        async with asyncio.timeout(20):
            await loop.run()

        assert world.recipients == ["ann"]
        logs.interface_record(caplog, "The outbox loop failed; trying again.")


class TestRate:
    async def test_mails_have_a_share_of_the_rate_of_their_own(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "EMAIL_SENDS_PER_SECOND", 0.01)

        for name in ("ann", "ben"):
            await world.add_mail(name)

        stop = asyncio.Event()
        loop = OutboxLoop(world.context(), stop)
        asyncio.get_running_loop().call_later(0.3, stop.set)

        await loop.step()

        assert world.recipients == []

        rows = await world.database.fetch_all(
            "SELECT state, claimed_by, available_at FROM outbox"
        )

        now = await world.database.now()

        assert [(row["state"], row["claimed_by"]) for row in rows] == [
            ("queued", None),
            ("queued", None),
        ]

        latest = max(str(row["available_at"]) for row in rows)
        assert latest <= (now + timedelta(seconds=1)).isoformat()


@pytest.mark.parametrize("next_worker", ["other", "slow"])
async def test_a_mail_that_was_claimed_again_is_not_held_by_its_first_worker(
    world: DeliveryWorld, next_worker: str
) -> None:
    """Also when the first one claimed it again itself, in another of its loops."""

    await world.add_mail("ann")
    outbox = world.context().outbox
    (first,) = await outbox.claim("slow", limit=1, seconds=0)

    assert await outbox.time_if_held(first) is not None

    (second,) = await outbox.claim(next_worker, limit=1, seconds=60)

    assert await outbox.time_if_held(first) is None
    assert await outbox.time_if_held(second) is not None
