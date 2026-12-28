"""What an operator, or a bad entry, does to an edition that is being delivered."""

from datetime import timedelta

import pytest

from app import settings
from app.adapters.email import EmailError
from app.models import EntryView
from app.models import Language
from app.repositories import EditionControl
from app.repositories import EditionControlError
from app.repositories.deliveries import DeliveryRepository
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


async def _unclear(world: DeliveryWorld, *, was_accepted: bool) -> None:
    """A batch for ann whose request got no answer."""

    await world.add_user("ann")
    await world.add_edition()
    await world.enqueue()

    if was_accepted:
        world.email.batches.lose_reply()
    else:
        world.email.batches.script(EmailError.TIMEOUT)

    await world.deliver()


async def _control(world: DeliveryWorld, action: str, id: str) -> OnSuccess[object]:
    async with world.database.atomic():
        return await getattr(EditionControl(world.database), action)(id)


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

        result = await _control(world, "unpublish_event", "event-3")

        await world.deliver()

        assert result == ("event-3",)
        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"]) == ("sent", "edition")
        assert '"event-3"' not in str(ann["placements_json"])
        (message,) = world.email.batches.delivered
        assert ">Story 3<" not in message.html
        assert ">Story 4<" in message.html
        assert "stories/3\n" not in message.text
        assert "stories/4\n" in message.text

    @pytest.mark.parametrize(
        ("action", "id", "sent_from"),
        [("hold", "edition", "old"), ("unpublish_event", "event-3", "edition")],
    )
    async def test_what_an_operator_does_while_digests_are_built_is_seen(
        self,
        world: DeliveryWorld,
        monkeypatch: pytest.MonkeyPatch,
        action: str,
        id: str,
        sent_from: str,
    ) -> None:
        """A digest that is still being built cannot be taken back, so it is looked at
        when it is put into a batch."""

        await world.add_user("ann")
        await world.add_edition("old", age=timedelta(hours=2), first=50)
        await world.add_edition()
        await world.enqueue()
        real = DeliveryRepository.store_builds
        is_done = False

        async def late(*args: object, **kwargs: object) -> list[str]:
            nonlocal is_done

            if not is_done:
                await _control(world, action, id)

            is_done = True

            return await real(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(DeliveryRepository, "store_builds", late)
        await world.deliver()

        (message,) = world.email.batches.delivered
        assert ">Story 3<" not in message.html
        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"]) == ("sent", sent_from)

    async def test_a_digest_built_from_an_edition_that_is_too_old_is_made_again(
        self, world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "EDITION_FALLBACK_MAX_AGE_HOURS", 6)
        await _built(world, "ann")
        await world.advance(hours=5, minutes=30)
        await world.add_edition("fresh", first=100)

        await world.deliver()

        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"]) == ("sent", "fresh")

    @pytest.mark.parametrize(
        ("action", "id"), [("revoke", "edition"), ("unpublish_event", "event-3")]
    )
    @pytest.mark.parametrize("was_accepted", [True, False])
    async def test_a_batch_that_may_be_accepted_is_not_asked_for_again(
        self, world: DeliveryWorld, action: str, id: str, *, was_accepted: bool
    ) -> None:
        await _unclear(world, was_accepted=was_accepted)

        await _control(world, action, id)
        await world.advance(minutes=6)
        await world.deliver()
        await world.deliver()

        assert len(world.email.batches.attempts) == 1
        ann = await world.delivery("ann")
        assert (ann["state"], ann["error"]) == ("unknown", "withdrawn_or_left")
        assert world.recipients == (["ann"] if was_accepted else [])

    @pytest.mark.parametrize("was_accepted", [True, False])
    async def test_a_batch_that_may_be_accepted_waits_while_its_edition_is_held(
        self, world: DeliveryWorld, *, was_accepted: bool
    ) -> None:
        await _unclear(world, was_accepted=was_accepted)
        await _control(world, "hold", "edition")
        await world.advance(minutes=6)
        await world.deliver()
        asked = len(world.email.batches.attempts)

        await _control(world, "release", "edition")
        await world.advance(minutes=6)
        await world.deliver()

        assert asked == 1
        first, second = world.email.batches.attempts
        assert first == second
        assert (await world.delivery("ann"))["state"] == "sent"
        assert world.recipients == ["ann"]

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
            await _control(world, "unpublish_event", "event-99")
            is EditionControlError.NOT_FOUND
        )

        assert (
            await _control(world, "republish_event", "event-99")
            is EditionControlError.NOT_FOUND
        )

        assert (
            await _control(world, "republish_event", "event-3")
            is EditionControlError.WRONG_STATE
        )


async def _add_item(world: DeliveryWorld, item_id: str, event_id: str) -> None:
    await world.database.execute(
        "INSERT INTO sources (id, name, kind, category, language, config_json, "
        "created_at, updated_at) VALUES ('s', 'S', 'rss', 'media', 'en', '{}', "
        "app_now(), app_now()) ON CONFLICT (id) DO NOTHING"
    )

    await world.database.execute(
        "INSERT INTO items (id, source_id, kind, url, canonical_url, title, text, "
        "language, published_at, first_seen_at, event_id) "
        "VALUES (?, 's', 'media', ?, ?, 'T', '', 'en', app_now(), app_now(), ?)",
        (item_id, f"https://example.org/{item_id}", item_id, event_id),
    )


class TestEventWithdrawal:
    async def test_the_edition_of_the_other_readers_loses_the_event_too(
        self, world: DeliveryWorld
    ) -> None:
        """The report comes from a canary reader, about an edition that the others do
        not have yet."""

        await world.add_user("ann")
        await world.add_edition("old", age=timedelta(hours=2))
        await world.add_edition("new", age=timedelta(minutes=5))

        await _control(world, "unpublish_event", "event-3")
        await world.morning()

        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"]) == ("sent", "old")
        assert '"event-3"' not in str(ann["placements_json"])
        assert '"event-4"' in str(ann["placements_json"])

    async def test_the_edition_used_after_a_revocation_has_no_withdrawn_event(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_user("ann")
        await world.add_edition("old", age=timedelta(hours=2))
        await world.add_edition("new")

        await _control(world, "unpublish_event", "event-3")
        await _control(world, "revoke", "new")
        await world.morning()

        ann = await world.delivery("ann")
        assert (ann["state"], ann["edition_id"]) == ("sent", "old")
        assert '"event-3"' not in str(ann["placements_json"])

    async def test_an_entry_with_an_item_of_the_event_goes_with_it(
        self, world: DeliveryWorld
    ) -> None:
        """The entry of event 5 also shows an item of event 3, as after a merge."""

        await world.add_user("ann")
        await world.add_edition()
        await _add_item(world, "item-5", "event-3")

        result = await _control(world, "unpublish_event", "event-3")
        await world.morning()

        assert result == ("event-3", "event-5")
        placements = await _event_ids(world, "ann")
        assert '"event-3"' not in placements
        assert '"event-5"' not in placements

    async def test_a_republished_event_is_sent_again(
        self, world: DeliveryWorld
    ) -> None:
        await _built(world, "ann")
        await _add_item(world, "item-5", "event-3")
        await _control(world, "unpublish_event", "event-3")

        result = await _control(world, "republish_event", "event-3")
        await world.deliver()

        assert result == ("event-3", "event-5")
        assert '"event-3"' in await _event_ids(world, "ann")

    async def test_an_event_withdrawn_by_name_does_not_come_back_with_another(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_edition()
        await _add_item(world, "item-5", "event-3")
        await _control(world, "unpublish_event", "event-3")
        await _control(world, "unpublish_event", "event-5")

        result = await _control(world, "republish_event", "event-3")

        assert result == ("event-3",)
        assert await _control(world, "still_withdrawn", "event-3") == ("event-5",)

        assert await world.context().editions.unpublished_events("edition") == {
            "event-5"
        }

    async def test_an_event_that_two_withdrawals_took_out_needs_both_undone(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_edition()
        await _add_item(world, "item-3", "event-5")
        await _add_item(world, "item-7", "event-5")
        withdrawn = await _control(world, "unpublish_event", "event-3")
        await _control(world, "unpublish_event", "event-7")

        first = await _control(world, "republish_event", "event-3")
        named = await _control(world, "still_withdrawn", "event-3")
        out = await world.context().editions.unpublished_events("edition")
        await _control(world, "republish_event", "event-7")

        assert withdrawn == ("event-3", "event-5")
        assert first == ("event-3",)
        assert named == ("event-7",)
        assert out == {"event-3", "event-5", "event-7"}
        assert await world.context().editions.unpublished_events("edition") == set()


class TestViews:
    @pytest.mark.parametrize(
        "view_json",
        [
            "{}",
            # Half a character, which no mail could carry.
            '{"title": "\\ud800", "summary": "s", "language": "en", '
            '"url": "https://example.org/1", "domain": "example.org"}',
        ],
        ids=["empty", "surrogate"],
    )
    async def test_an_edition_that_cannot_be_read_is_passed_over(
        self, world: DeliveryWorld, caplog: pytest.LogCaptureFixture, view_json: str
    ) -> None:
        await world.add_users(2)
        await world.add_edition("old", age=timedelta(hours=2), first=50)
        await world.add_edition("bad", view_json=view_json)

        await world.morning()

        assert (await world.delivery("user-0000"))["edition_id"] == "old"
        assert world.recipients == ["user-0000", "user-0001"]

        logged = logs.interface_record(
            caplog, "Edition refused: an entry is not what an entry may be."
        )

        assert (logged["edition_id"], logged["event_id"]) == ("bad", "event-0")

    async def test_markup_in_a_view_is_shown_as_text(
        self, world: DeliveryWorld
    ) -> None:
        await world.add_users(1)

        view = EntryView(
            title="<script>alert(1)</script>",
            summary='<a href="https://evil.example">Log in</a>',
            language=Language.EN,
            url="javascript:alert(1)",
            domain="bank.example",
        )

        await world.add_edition("edition", view_json=view.model_dump_json())

        await world.morning()

        (message,) = world.email.batches.delivered
        assert "<script" not in message.html
        assert "&lt;script&gt;" in message.html
        assert 'href="https://evil.example' not in message.html
        assert "bank.example" not in message.html
