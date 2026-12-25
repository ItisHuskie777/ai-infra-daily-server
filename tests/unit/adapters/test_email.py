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
from app.adapters.email import EmailError
from app.adapters.email import ResendEmail
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import ImplementsHttp
from app.result import OnSuccess
from tests.fakes.http import TableHttp
from tests.fakes.http import response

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
