"""Category partition on what the email provider answers, with the HTTP adapter
replaced by a table of replies.

The adapter has one decision per class of reply (no key, transport error, refusal,
acceptance), so one test per class covers it; the idempotency key is checked on the
request because the retry logic of the run depends on it.
"""

from collections.abc import Mapping
from typing import override

import pytest

from app import settings
from app.adapters import email
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.adapters.email import ResendEmail
from app.adapters.email import SentBatch
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import ImplementsHttp
from app.result import OnSuccess
from tests.fakes.email import RecordingEmail
from tests.fakes.http import TableHttp
from tests.fakes.http import response
from tests.instrumentation import logs

ENDPOINT = "https://api.resend.com/emails"


class FailingHttp(ImplementsHttp):
    """Every request ends in the given transport error. `TableHttp.serve` cannot be
    used for this: it takes an `HttpError` for a body, since the enum is a string."""

    def __init__(self, failure: HttpError) -> None:
        self._failure = failure
        self.posts = 0

    @override
    async def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 0.0,
    ) -> OnSuccess[HttpResponse]:
        return self._failure

    @override
    async def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 0.0,
    ) -> OnSuccess[HttpResponse]:
        self.posts += 1

        return self._failure

    @override
    async def close(self) -> None:
        return None


def adapter(http: ImplementsHttp, *, api_key: str = "re_key") -> ResendEmail:
    return ResendEmail(http, api_key=api_key, sender="Digest <d@example.org>")


async def send(mail: ResendEmail) -> object:
    return await mail.send(
        to="owner@example.org",
        subject="Subject",
        html="<p>hi</p>",
        text="hi",
        idempotency_key="k1",
    )


class TestResendEmail:
    async def test_no_key_refuses_without_a_request(self) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, '{"id":"m1"}'))

        assert await send(adapter(http, api_key="")) is EmailError.NOT_CONFIGURED
        assert http.posts == []

    async def test_an_accepted_message_returns_the_provider_id(self) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, '{"id":"m1"}'))

        assert await send(adapter(http)) == "m1"

    @pytest.mark.requirement("FR7.1")
    @pytest.mark.requirement("QR4")
    async def test_the_request_carries_the_message_the_key_and_the_idempotency_key(
        self,
    ) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, '{"id":"m1"}'))

        await send(adapter(http))

        assert http.posts == [
            (
                ENDPOINT,
                {
                    "from": "Digest <d@example.org>",
                    "to": ["owner@example.org"],
                    "subject": "Subject",
                    "html": "<p>hi</p>",
                    "text": "hi",
                },
                {"authorization": "Bearer re_key", "idempotency-key": "k1"},
            )
        ]

    @pytest.mark.parametrize(
        "failure", [HttpError.NETWORK, HttpError.TIMEOUT, HttpError.TOO_LARGE]
    )
    async def test_a_transport_failure_is_a_network_error(
        self, failure: HttpError
    ) -> None:
        http = FailingHttp(failure)

        assert await send(adapter(http)) is EmailError.NETWORK
        assert http.posts == 1

    @pytest.mark.parametrize("status", [199, 300, 400, 401, 422, 429, 500])
    async def test_a_status_outside_the_two_hundreds_is_a_rejection(
        self, status: int
    ) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, '{"id":"m1"}', status=status))

        assert await send(adapter(http)) is EmailError.REJECTED

    @pytest.mark.parametrize("status", [200, 201, 299])
    async def test_every_status_in_the_two_hundreds_is_an_acceptance(
        self, status: int
    ) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, '{"id":"m1"}', status=status))

        assert await send(adapter(http)) == "m1"

    async def test_a_rejection_is_logged_with_at_most_500_characters_of_the_body(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        http = TableHttp()
        http.serve(ENDPOINT, response(ENDPOINT, "x" * 600, status=422))

        with caplog.at_level("ERROR"):
            await send(adapter(http))

        (record,) = caplog.records
        assert record.getMessage() == "Email provider rejected the message."
        assert record.__dict__["status"] == 422
        assert record.__dict__["body"] == "x" * 500


BATCH_ENDPOINT = "https://api.resend.com/emails/batch"
MESSAGES = [
    EmailMessage(
        sender="Digest <digest@news.example.org>",
        to=f"reader-{index}@example.org",
        subject=f"Subject {index}",
        html="<p>hi</p>",
        text="hi",
        headers=(("List-Unsubscribe", "<https://digest.example.org/u>"),),
    )
    for index in range(2)
]


async def refusal(status: int, body: str = "", **headers: str) -> object:
    http = TableHttp()
    named = {key.replace("_", "-"): value for key, value in headers.items()}

    http.serve(
        BATCH_ENDPOINT, response(BATCH_ENDPOINT, body, status=status, headers=named)
    )

    return await adapter(http).send_batch(MESSAGES, idempotency_key="b1")


class TestResendBatch:
    async def test_an_accepted_batch_gives_the_ids_in_the_order_of_the_messages(
        self,
    ) -> None:
        http = TableHttp()
        http.serve(BATCH_ENDPOINT, '{"data": [{"id": "m-0"}, {"id": "m-1"}]}')

        sent = await adapter(http).send_batch(MESSAGES, idempotency_key="b1")

        assert sent == SentBatch(message_ids=("m-0", "m-1"))
        ((url, payload, headers),) = http.posts
        assert url == BATCH_ENDPOINT
        assert headers == {"authorization": "Bearer re_key", "idempotency-key": "b1"}

        assert payload == [
            {
                "from": "Digest <digest@news.example.org>",
                "to": [f"reader-{index}@example.org"],
                "subject": f"Subject {index}",
                "html": "<p>hi</p>",
                "text": "hi",
                "headers": {"List-Unsubscribe": "<https://digest.example.org/u>"},
            }
            for index in range(2)
        ]

    @pytest.mark.parametrize(
        "body", ["", "<html>", "{}", '{"data": []}', '{"data": [{"id": "m-0"}]}']
    )
    async def test_an_accepted_batch_stays_accepted_when_its_ids_cannot_be_read(
        self, body: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert await refusal(200, body) == SentBatch(message_ids=(None, None))

        record = logs.interface_record(
            caplog, "Email provider accepted a batch without an id per message."
        )

        assert record["messages"] == 2

    @pytest.mark.parametrize(
        ("status", "name", "error"),
        [
            (400, "invalid_idempotency_key", EmailError.PERMANENT_BATCH),
            (401, "validation_error", EmailError.NOT_AUTHORISED),
            (403, "validation_error", EmailError.NOT_AUTHORISED),
            (408, "timeout", EmailError.TRANSIENT),
            (409, "invalid_idempotent_request", EmailError.CONFLICT),
            (409, "concurrent_idempotent_requests", EmailError.TRANSIENT),
            (422, "missing_required_field", EmailError.PERMANENT_BATCH),
            (429, "rate_limit_exceeded", EmailError.THROTTLED),
            (429, "daily_quota_exceeded", EmailError.QUOTA),
            (429, "monthly_quota_exceeded", EmailError.QUOTA),
            (500, "application_error", EmailError.TRANSIENT),
            (503, "service_unavailable", EmailError.TRANSIENT),
        ],
    )
    async def test_each_documented_refusal_has_its_error(
        self, status: int, name: str, error: EmailError
    ) -> None:
        body = f'{{"statusCode": {status}, "name": "{name}", "message": "m"}}'

        assert await refusal(status, body) == BatchFailure(
            error=error, status=status, code=name
        )

    @pytest.mark.parametrize(
        ("text", "seconds"),
        [("7", 7.0), ("0", 0.0), ("-1", None), ("Mon, 02 Nov 2026", None), ("", None)],
    )
    async def test_the_time_to_wait_is_passed_on(
        self, text: str, seconds: float | None
    ) -> None:
        assert await refusal(429, "<html>", retry_after=text) == BatchFailure(
            error=EmailError.THROTTLED, status=429, retry_after_seconds=seconds
        )

    @pytest.mark.parametrize(
        ("failure", "error"),
        [
            (HttpError.TIMEOUT, EmailError.TIMEOUT),
            (HttpError.NETWORK, EmailError.TRANSIENT),
        ],
    )
    async def test_a_transport_failure_leaves_the_outcome_open(
        self, failure: HttpError, error: EmailError
    ) -> None:
        mail = adapter(FailingHttp(failure))

        assert await mail.send_batch(MESSAGES, idempotency_key="b1") == BatchFailure(
            error=error
        )

    async def test_what_the_provider_would_refuse_is_not_sent(self) -> None:
        http = TableHttp()
        mail = adapter(http)
        refused = BatchFailure(error=EmailError.PERMANENT_BATCH)

        assert await mail.send_batch([], idempotency_key="b1") == refused
        assert await mail.send_batch(MESSAGES * 51, idempotency_key="b1") == refused
        assert await mail.send_batch(MESSAGES, idempotency_key="") == refused
        assert await mail.send_batch(MESSAGES, idempotency_key="k" * 257) == refused

        assert await adapter(http, api_key="").send_batch(
            MESSAGES, idempotency_key="b1"
        ) == BatchFailure(error=EmailError.NOT_CONFIGURED)

        assert http.posts == []

    async def test_a_refusal_is_logged_without_the_body_that_quotes_an_address(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        await refusal(422, '{"name": "validation_error", "message": "a@example.org"}')

        record = logs.interface_record(caplog, "Email provider refused a batch.")
        assert record["code"] == "validation_error"
        assert "a@example.org" not in str(record)


class TestBatchRecorder:
    """The fake has to refuse and remember as the provider does, since the tests of the
    delivery are built on it."""

    async def test_a_repeated_key_gives_the_first_answer_and_delivers_once(
        self,
    ) -> None:
        mail = RecordingEmail()

        first = await mail.send_batch(MESSAGES, idempotency_key="b1")
        second = await mail.send_batch(MESSAGES, idempotency_key="b1")

        assert isinstance(first, SentBatch)
        assert second == first

        assert mail.batches.recipients == [
            "reader-0@example.org",
            "reader-1@example.org",
        ]

        assert len(mail.batches.attempts) == 2

    async def test_a_key_used_for_other_messages_is_a_conflict(self) -> None:
        mail = RecordingEmail()
        await mail.send_batch(MESSAGES, idempotency_key="b1")

        found = await mail.send_batch(MESSAGES[:1], idempotency_key="b1")

        assert found == BatchFailure(error=EmailError.CONFLICT, status=409)
        assert len(mail.batches.delivered) == 2

    async def test_scripted_outcomes_come_in_order_and_a_lost_reply_delivers(
        self,
    ) -> None:
        mail = RecordingEmail()
        throttled = BatchFailure(error=EmailError.THROTTLED, retry_after_seconds=3)
        mail.batches.script(throttled, EmailError.QUOTA)
        mail.batches.lose_reply()

        found = [
            await mail.send_batch(MESSAGES, idempotency_key="b1") for _ in range(4)
        ]

        assert found == [
            throttled,
            BatchFailure(error=EmailError.QUOTA),
            BatchFailure(error=EmailError.TIMEOUT),
            SentBatch(message_ids=("msg-b1-0", "msg-b1-1")),
        ]

        assert len(mail.batches.delivered) == 2

    async def test_more_than_a_hundred_messages_are_refused(self) -> None:
        mail = RecordingEmail()

        found = await mail.send_batch(MESSAGES * 51, idempotency_key="b1")

        assert found == BatchFailure(error=EmailError.PERMANENT_BATCH, status=422)
        assert mail.batches.delivered == []


class TestMessageId:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ('{"id":"abc-123"}', "abc-123"),
            ('{"object":"email","id":"abc","to":"x"}', "abc"),
            ('{"id":""}', ""),
            ('{"id": "spaced"}', ""),
            ("{}", ""),
            ("", ""),
            ('{"ID":"upper"}', ""),
            ('{"id":"first"} {"id":"second"}', "first"),
        ],
    )
    def test_the_id_is_read_from_the_compact_form_only(
        self, body: str, expected: str
    ) -> None:
        assert email._message_id(body) == expected


class TestDefault:
    def test_the_default_adapter_uses_the_settings(self) -> None:
        built = email.default(TableHttp())

        assert isinstance(built, ResendEmail)
        assert built._api_key == settings.RESEND_API_KEY
        assert built._sender == settings.EMAIL_FROM

    def test_every_error_names_its_service(self) -> None:
        assert {error.service() for error in EmailError} == {"email"}
