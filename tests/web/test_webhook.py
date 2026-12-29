import base64
import hashlib
import hmac
import json
from datetime import UTC
from datetime import datetime

import httpx
import pytest

from app import keys
from app import settings
from app.repositories.recipients import RecipientRepository
from app.repositories.suppressions import SuppressionReason
from app.repositories.users import User
from app.repositories.users import UserRepository
from app.web import account
from app.web import webhook
from tests.instrumentation import logs
from tests.web.site import ANN
from tests.web.site import Site

_KEY = b"the first test key of the hook"
_LATER = "ann.later@example.org"
_OLD_KEY = b"the older test key of the hook"


def _secret(key: bytes) -> str:
    return f"whsec_{base64.b64encode(key).decode()}"


@pytest.fixture(autouse=True)
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "RESEND_WEBHOOK_SECRETS", (_secret(_KEY), _secret(_OLD_KEY))
    )


def _event(type_: str = "email.bounced", **data: object) -> bytes:
    return json.dumps(
        {
            "type": type_,
            "created_at": "2026-12-25T08:00:00.000Z",
            "data": {
                "email_id": "message-1",
                "created_at": "2026-12-25T07:59:00.000Z",
                "from": "AI Infra Daily <digest@News.example.org>",
                "to": [ANN],
                **data,
            },
        }
    ).encode()


_HARD = {"bounce": {"type": "Permanent", "subType": "General", "message": "gone"}}
_SOFT = {"bounce": {"type": "Transient", "subType": "MailboxFull", "message": "full"}}


async def _send(
    site: Site,
    body: bytes,
    *,
    event_id: str = "msg_1",
    key: bytes = _KEY,
    age: int = 0,
    signature: str | None = None,
) -> httpx.Response:
    timestamp = str(int(datetime.now(tz=UTC).timestamp()) - age)
    mac = hmac.digest(key, f"{event_id}.{timestamp}.".encode() + body, hashlib.sha256)

    return await site.browser().post(
        "/webhooks/resend",
        content=body,
        headers={
            "svix-id": event_id,
            "svix-timestamp": timestamp,
            "svix-signature": (
                signature or f"v1,{base64.b64encode(mac).decode()}"
            ).encode("latin-1"),
        },
    )


async def _reader(site: Site) -> str:
    await site.member()
    user_id = await site.user_id()
    await site.add_delivery(user_id, message_id="message-1")
    await site.add_delivery(user_id, date="2026-12-25", state="queued")

    return user_id


class TestSignature:
    def test_the_example_of_the_documentation_verifies(self) -> None:
        """docs.svix.com, "Verifying webhooks manually", read on 2026-12-25."""

        example = "plJ3nmyCDGBKInavdOK15jsl"

        refused = webhook.verify(
            b'{"event_type":"ping","data":{"success":true}}',
            message_id="msg_loFOjxBNrRLzqYUf",
            timestamp="1731705121",
            signatures="v1,rAvfW3dJ/X/qxhsaXPOyyCGmRKsaKWcsNccKXlIktD0=",
            secrets=[f"whsec_{example}"],
            now=datetime.fromtimestamp(1731705121, tz=UTC),
        )

        assert refused is None

    async def test_both_secrets_of_a_rotation_and_one_of_several_signatures_pass(
        self, site: Site
    ) -> None:
        older = await _send(site, _event("email.sent"), key=_OLD_KEY)
        timestamp = str(int(datetime.now(tz=UTC).timestamp()))
        body = _event("email.sent")

        mac = base64.b64encode(
            hmac.digest(_KEY, f"m.{timestamp}.".encode() + body, hashlib.sha256)
        ).decode()

        several = await site.browser().post(
            "/webhooks/resend",
            content=body,
            headers={
                "svix-id": "m",
                "svix-timestamp": timestamp,
                "svix-signature": f"v1a,xxxx v1,AAAA v1,{mac}",
            },
        )

        assert (older.status_code, several.status_code) == (200, 200)

    async def test_a_request_not_signed_by_the_provider_changes_nothing(
        self, site: Site, caplog: pytest.LogCaptureFixture
    ) -> None:
        await _reader(site)
        before = await site.dump()
        body = _event(**_HARD)

        answers = [
            await _send(site, body, key=b"another key"),
            await _send(site, body, signature="v1,\u00e9"),
            await _send(site, body, signature="v2,AAAA"),
            await _send(site, body, age=301),
            await _send(site, body, age=-310),
            await site.browser().post("/webhooks/resend", content=body),
        ]

        assert {answer.status_code for answer in answers} == {400}
        assert {answer.text for answer in answers} == {'{"error":"refused"}'}
        assert await site.dump() == before

    async def test_a_refusal_is_logged_with_its_reason(
        self, site: Site, caplog: pytest.LogCaptureFixture
    ) -> None:
        await _send(site, _event(), age=301)

        assert logs.interface_record(caplog, "Webhook refused.") == {"reason": "stale"}

    async def test_the_signature_is_over_the_bytes_as_they_came(
        self, site: Site
    ) -> None:
        body = b'{ "type":"email.sent",\n"data":{"to":["ann@example.org"]} }'

        assert (await _send(site, body)).status_code == 200

    async def test_a_signed_body_that_is_no_event_is_refused(self, site: Site) -> None:
        assert (await _send(site, b"[1]")).status_code == 400


class TestEffect:
    async def test_a_replayed_event_is_accepted_and_does_nothing(
        self, site: Site
    ) -> None:
        user_id = await _reader(site)
        await _send(site, _event(**_SOFT))
        once = await site.dump()

        replayed = await _send(site, _event(**_SOFT))

        user = await site.value("SELECT soft_bounces FROM users WHERE id = ?", user_id)
        assert replayed.status_code == 200
        assert user == 1
        assert await site.dump() == once

    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            (_event(**_HARD), "hard_bounce"),
            (_event("email.complained"), "complaint"),
            (
                _event("email.suppressed", suppressed={"type": "OnAccountList"}),
                "hard_bounce",
            ),
        ],
    )
    async def test_a_hard_bounce_and_a_complaint_end_all_mail(
        self, site: Site, body: bytes, reason: str
    ) -> None:
        await _reader(site)

        await _send(site, body)
        await site.ask(site.browser(), "/login", ANN)

        states = await site.store.fetch_all(
            "SELECT state FROM deliveries ORDER BY local_date"
        )

        assert await site.value("SELECT reason FROM suppressions") == reason
        assert await site.value("SELECT status FROM users") == "unsubscribed"
        assert [row["state"] for row in states] == ["sent", "cancelled"]
        # The one of the sign-up.
        assert await site.value("SELECT count(*) FROM outbox") == 1

    async def test_soft_bounces_in_a_row_hold_the_digests_for_some_days(
        self, site: Site
    ) -> None:
        await _reader(site)
        kinds = ["soft", "soft", "delivered", "soft", "soft"]

        for number, kind in enumerate(kinds):
            mail = {"email_id": f"mail-{number}"}

            body = (
                _event("email.delivered", **mail)
                if kind == "delivered"
                else _event(**_SOFT, **mail)
            )

            await _send(site, body, event_id=f"msg_{number}")

        below = await site.value("SELECT count(*) FROM suppressions")
        await _send(site, _event(**_SOFT), event_id="msg_last")

        assert settings.SOFT_BOUNCE_LIMIT == 3
        assert below == 0
        assert await site.value("SELECT reason FROM suppressions") == "soft_bounce"
        assert await site.value("SELECT status FROM users") == "active"

        assert await site.value(
            "SELECT count(*) FROM suppressions WHERE expires_at > app_now_plus(?) "
            "AND expires_at < app_now_plus(?)",
            (settings.SOFT_BOUNCE_HOLD_DAYS - 0.1) * 86_400,
            (settings.SOFT_BOUNCE_HOLD_DAYS + 0.1) * 86_400,
        ) == (1)

    async def test_a_held_reader_gets_no_digest_and_still_the_login_mail_they_ask_for(
        self, site: Site
    ) -> None:
        await _reader(site)
        macs = keys.macs(site.ctx.keys.email, ANN)
        recipients = RecipientRepository(site.store)

        for number in range(3):
            await _send(site, _event(**_SOFT), event_id=f"msg_{number}")

        held = await recipients.suppressed(macs)
        await site.ask(site.browser(), "/login", ANN)
        mails = await site.value("SELECT count(*) FROM outbox WHERE kind = 'login'")
        await site.store.execute("UPDATE suppressions SET expires_at = app_now()")

        assert (held, mails) == ({macs[0]}, 1)
        assert await recipients.suppressed(macs) == set()

    @pytest.mark.parametrize("is_reply_first", [False, True])
    async def test_an_automatic_reply_to_a_mail_that_arrived_holds_nobody(
        self, site: Site, *, is_reply_first: bool
    ) -> None:
        await _reader(site)
        order = ("email.bounced", "email.delivered")

        for type_ in order if is_reply_first else order[::-1]:
            for number in range(settings.SOFT_BOUNCE_LIMIT + 1):
                await _send(
                    site,
                    _event(type_, **_SOFT, email_id=f"holiday-{number}"),
                    event_id=f"{type_}-{number}",
                )

        assert await site.value("SELECT soft_bounces FROM users") == 0
        assert await site.value("SELECT count(*) FROM suppressions") == 0

    async def test_a_mail_that_arrives_ends_the_hold(self, site: Site) -> None:
        await _reader(site)

        for number in range(3):
            await _send(site, _event(**_SOFT), event_id=f"msg_{number}")

        await _send(site, _event("email.delivered"), event_id="msg_last")

        assert await site.value("SELECT count(*) FROM suppressions") == 0

    @pytest.mark.parametrize(
        "subtype", ["ContentRejected", "MessageTooLarge", "AttachmentRejected"]
    )
    @pytest.mark.parametrize("type_", ["Transient", "Permanent"])
    async def test_a_refused_text_is_no_fault_of_the_address(
        self, site: Site, type_: str, subtype: str
    ) -> None:
        await _reader(site)
        body = _event(bounce={"type": type_, "subType": subtype})

        for number in range(settings.SOFT_BOUNCE_LIMIT + 1):
            await _send(site, body, event_id=f"msg_{number}")

        assert await site.value("SELECT count(*) FROM suppressions") == 0
        assert await site.value("SELECT status FROM users") == "active"
        assert await site.value("SELECT soft_bounces FROM users") == 0

        # The automatic pause counts them.
        assert await site.value(
            "SELECT count(*) FROM email_events WHERE type = 'soft_bounce'"
        ) == (settings.SOFT_BOUNCE_LIMIT + 1)

    async def test_a_reason_for_good_replaces_a_hold_and_no_hold_replaces_it(
        self, site: Site
    ) -> None:
        mac = keys.mac(site.ctx.keys.email[0], ANN)
        await site.ctx.suppressions.hold(mac, days=3)
        await site.ctx.suppressions.add(mac, SuppressionReason.HARD_BOUNCE)
        await site.ctx.suppressions.hold(mac, days=3)

        assert await site.store.fetch_all(
            "SELECT reason, expires_at FROM suppressions"
        ) == [{"reason": "hard_bounce", "expires_at": None}]

    @pytest.mark.parametrize(
        ("first", "then", "stays"),
        [
            ("complaint", "hard_bounce", "complaint"),
            ("complaint", "invalid_address", "complaint"),
            ("complaint", "hold", "complaint"),
            ("hard_bounce", "hold", "hard_bounce"),
            ("hard_bounce", "invalid_address", "hard_bounce"),
            ("hard_bounce", "complaint", "complaint"),
        ],
    )
    async def test_nothing_weakens_a_suppression(
        self, site: Site, first: str, then: str, stays: str
    ) -> None:
        suppressions = site.ctx.suppressions
        mac = keys.mac(site.ctx.keys.email[0], ANN)
        await suppressions.add(mac, SuppressionReason(first))

        if then == "hold":
            await suppressions.hold(mac, days=3)
        else:
            await suppressions.add(mac, SuppressionReason(then))

        await suppressions.end_hold([mac])

        assert await site.store.fetch_all(
            "SELECT reason, expires_at FROM suppressions"
        ) == [{"reason": stays, "expires_at": None}]

    @pytest.mark.parametrize(
        ("created_at", "stored"),
        [
            ("2026-12-25 07:59:00.5+00", "2026-12-25T07:59:00.500000Z"),
            ("2026-12-25T07:59:00", "2026-12-25T07:59:00.000000Z"),
        ],
    )
    async def test_an_event_is_kept_with_the_time_and_the_sender_of_its_mail(
        self, site: Site, created_at: str, stored: str
    ) -> None:
        await _send(site, _event(**_HARD, created_at=created_at))

        row = await site.store.fetch_one("SELECT * FROM email_events")
        assert row is not None
        assert row["mail_sent_at"] == stored
        assert row["sender_domain"] == "news.example.org"

    @pytest.mark.parametrize("created_at", ["", "yesterday", "2999-01-01T00:00:00Z"])
    async def test_a_mail_without_a_usable_time_counts_as_sent_now(
        self, site: Site, created_at: str
    ) -> None:
        await _send(site, _event(**_HARD, created_at=created_at))

        assert await site.value(
            "SELECT count(*) FROM email_events WHERE mail_sent_at > app_now_plus(-60) "
            "AND mail_sent_at < app_now_plus(60)"
        ) == (1)

    async def test_a_delay_is_no_bounce(self, site: Site) -> None:
        await _reader(site)

        await _send(site, _event("email.delivery_delayed"))

        assert await site.value("SELECT soft_bounces FROM users") == 0

    async def test_an_event_is_kept_with_its_reader_and_delivery(
        self, site: Site
    ) -> None:
        user_id = await _reader(site)

        await _send(site, _event("email.delivered"))

        row = await site.store.fetch_one("SELECT * FROM email_events")
        assert row is not None
        assert row["user_id"] == user_id
        assert row["delivery_id"] == f"{user_id}:2026-12-24"
        assert row["provider_event_id"] == "msg_1"
        assert row["provider_message_id"] == "message-1"

    async def test_a_bounce_of_an_address_without_a_reader_suppresses_it(
        self, site: Site
    ) -> None:
        await _send(site, _event(**_HARD))

        await site.ask(site.browser(), "/signup", ANN)

        assert await site.value("SELECT count(*) FROM outbox") == 0

    @pytest.mark.parametrize(
        "body",
        [
            _event("email.opened"),
            _event("contact.created", to=[]),
            b'{"type":"domain.updated","data":{"id":"x"}}',
        ],
    )
    async def test_other_events_are_accepted_and_ignored(
        self, site: Site, body: bytes
    ) -> None:
        assert (await _send(site, body)).status_code == 200
        assert await site.value("SELECT count(*) FROM email_events") == 0


async def _reasons(site: Site) -> dict[str, object]:
    """The reason for each of the addresses below that is suppressed."""

    macs = {
        keys.mac(site.ctx.keys.email[0], address): address for address in (ANN, _LATER)
    }

    return {
        macs[str(row["email_hmac"])]: row["reason"]
        for row in await site.store.fetch_all("SELECT * FROM suppressions")
    }


class TestChangedAddress:
    """The company renamed the reader after the mail was sent."""

    @pytest.mark.parametrize("is_digest", [True, False])
    async def test_a_complaint_stops_the_mail_to_the_new_address(
        self, site: Site, *, is_digest: bool
    ) -> None:
        user_id = await _reader(site)
        # Of a login mail, an earlier event is all that is left.
        mail = {"email_id": "message-1" if is_digest else "login-1"}
        await _send(site, _event("email.sent", **mail))
        await site.ctx.users.change_email(user_id, _LATER)

        await _send(site, _event("email.complained", **mail), event_id="msg_2")

        assert await _reasons(site) == {ANN: "complaint", _LATER: "complaint"}
        assert await site.value("SELECT status FROM users") == "unsubscribed"

        assert await site.value(
            "SELECT count(*) FROM deliveries WHERE state = 'cancelled'"
        ) == (1)

        assert await site.value(
            "SELECT count(*) FROM email_events WHERE user_id = ?", user_id
        ) == (2)

    async def test_a_bounce_of_the_old_address_leaves_the_new_one_alone(
        self, site: Site
    ) -> None:
        user_id = await _reader(site)
        await site.ctx.users.change_email(user_id, _LATER)

        for number in range(settings.SOFT_BOUNCE_LIMIT):
            await _send(site, _event(**_SOFT), event_id=f"soft-{number}")

        soft = await _reasons(site)
        await _send(site, _event(**_HARD))

        assert (soft, await _reasons(site)) == ({}, {ANN: "hard_bounce"})
        assert await site.value("SELECT status FROM users") == "active"
        assert await site.value("SELECT soft_bounces FROM users") == 0

    async def test_a_complaint_ends_both_when_somebody_else_has_the_old_address(
        self, site: Site
    ) -> None:
        """The provider blocks the address for everybody, so the colleague would get
        nothing and not know it."""

        user_id = await _reader(site)
        await site.ctx.users.change_email(user_id, _LATER)
        await site.member(ANN)

        await _send(site, _event("email.complained"))

        assert await _reasons(site) == {ANN: "complaint", _LATER: "complaint"}

        assert await site.value(
            "SELECT count(*) FROM users WHERE status = 'unsubscribed'"
        ) == (2)

        assert await site.value("SELECT user_id FROM email_events") == user_id


class TestLocks:
    async def test_an_event_about_a_reader_who_was_deleted_names_nobody(
        self, site: Site
    ) -> None:
        """The digest was with the provider at that moment, so its delivery stays."""

        await site.member()
        user_id = await site.user_id()
        assert await account.delete(site.ctx, user_id)
        await site.add_delivery(user_id, message_id="message-1")

        await _send(site, _event("email.complained"))

        assert await site.ctx.database.fetch_all(
            "SELECT type, user_id, delivery_id FROM email_events"
        ) == [{"type": "complaint", "user_id": None, "delivery_id": None}]

    async def test_readers_are_locked_in_the_order_of_their_ids(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two transactions show a wrong order only by chance: one process gives a set
        of the same ids the same order each time, and another process another one."""

        asked: list[str] = []
        lock = UserRepository.lock

        async def recording(self: UserRepository, user_id: str) -> User | None:
            asked.append(user_id)

            return await lock(self, user_id)

        monkeypatch.setattr(UserRepository, "lock", recording)
        ids = [f"reader-{number}" for number in range(8)]

        async with site.ctx.database.atomic():
            await webhook._lock_users(site.ctx, *reversed(ids), None, ids[3])

        assert asked == ids
