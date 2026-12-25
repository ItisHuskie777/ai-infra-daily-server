import base64
import hashlib
import hmac
import json
from datetime import UTC
from datetime import datetime

import httpx
import pytest

from app import settings
from app.web import webhook
from tests.instrumentation import logs
from tests.web.site import ANN
from tests.web.site import Site

_KEY = b"the first test key of the hook"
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
            "data": {"email_id": "message-1", "to": [ANN], **data},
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

    async def test_soft_bounces_count_in_a_row_and_end_mail_at_the_limit(
        self, site: Site
    ) -> None:
        await _reader(site)
        kinds = ["soft", "soft", "delivered", "soft", "soft"]

        for number, kind in enumerate(kinds):
            body = _event("email.delivered") if kind == "delivered" else _event(**_SOFT)
            await _send(site, body, event_id=f"msg_{number}")

        below = await site.value("SELECT count(*) FROM suppressions")
        await _send(site, _event(**_SOFT), event_id="msg_last")

        assert settings.SOFT_BOUNCE_LIMIT == 3
        assert below == 0
        assert await site.value("SELECT reason FROM suppressions") == "soft_bounce"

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
