"""Boundary values on the declared body length for `BodyLimit`, and a check of the
headers `SecurityHeaders` adds.

Both are plain ASGI callables, so the tests call them with a hand-built scope and
record what they send and whether the inner application was reached.
"""

import pytest
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

from app import settings
from app.api.middleware import BodyLimit
from app.api.middleware import SecurityHeaders

LIMIT = settings.MAX_REQUEST_BYTES


class Inner:
    """An application that records that it was called and answers 200."""

    def __init__(self, headers: list[tuple[bytes, bytes]] | None = None) -> None:
        self.calls = 0
        self._headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1

        if scope["type"] != "http":
            return

        start: Message = {"type": "http.response.start", "status": 200}

        if self._headers is not None:
            start["headers"] = list(self._headers)

        await send(start)
        await send({"type": "http.response.body", "body": b"inner"})


class Sent:
    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def __call__(self, message: Message) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return int(self.messages[0]["status"])

    @property
    def headers(self) -> list[tuple[bytes, bytes]]:
        return list(self.messages[0].get("headers", []))

    @property
    def body(self) -> bytes:
        return bytes(self.messages[1]["body"])


async def no_body() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


def http_scope(*headers: tuple[bytes, bytes]) -> Scope:
    return {"type": "http", "method": "POST", "path": "/", "headers": list(headers)}


async def through_limit(*headers: tuple[bytes, bytes]) -> tuple[Inner, Sent]:
    inner = Inner()
    sent = Sent()
    await BodyLimit(inner, max_bytes=LIMIT)(http_scope(*headers), no_body, sent)

    return inner, sent


class TestBodyLimit:
    def test_the_limit_is_64_kibibytes(self) -> None:
        assert LIMIT == 65_536

    async def test_a_request_without_a_length_passes_as_empty(self) -> None:
        inner, sent = await through_limit()

        assert inner.calls == 1
        assert sent.status == 200

    @pytest.mark.parametrize("length", [b"0", b"1", b"65535", b"65536", b"00065536"])
    async def test_a_length_up_to_the_limit_passes(self, length: bytes) -> None:
        inner, sent = await through_limit((b"content-length", length))

        assert inner.calls == 1
        assert sent.status == 200

    @pytest.mark.parametrize("length", [b"65537", b"100000", b"9" * 30])
    async def test_a_length_over_the_limit_is_refused_with_413(
        self, length: bytes
    ) -> None:
        inner, sent = await through_limit((b"content-length", length))

        assert inner.calls == 0
        assert sent.status == 413
        assert sent.body == b'{"error":"request body too large"}'

    @pytest.mark.parametrize(
        "length", [b"", b"-1", b"+5", b"1.5", b"abc", b"0x10", b"12 ", b"1,2"]
    )
    async def test_a_length_that_is_not_digits_is_refused_with_400(
        self, length: bytes
    ) -> None:
        inner, sent = await through_limit((b"content-length", length))

        assert inner.calls == 0
        assert sent.status == 400
        assert sent.body == b'{"error":"invalid content-length"}'

    @pytest.mark.parametrize(
        "headers",
        [
            ((b"transfer-encoding", b"chunked"),),
            ((b"transfer-encoding", b"chunked"), (b"content-length", b"3")),
            ((b"content-length", b"3"), (b"transfer-encoding", b"identity")),
        ],
    )
    async def test_a_transfer_encoding_is_refused_with_411(
        self, headers: tuple[tuple[bytes, bytes], ...]
    ) -> None:
        inner, sent = await through_limit(*headers)

        assert inner.calls == 0
        assert sent.status == 411
        assert sent.body == b'{"error":"content-length is required"}'

    async def test_a_refusal_is_complete_json_that_closes_the_connection(
        self,
    ) -> None:
        _, sent = await through_limit((b"content-length", b"65537"))

        assert [message["type"] for message in sent.messages] == [
            "http.response.start",
            "http.response.body",
        ]

        assert dict(sent.headers) == {
            b"content-type": b"application/json",
            b"content-length": str(len(sent.body)).encode(),
            b"connection": b"close",
        }

    @pytest.mark.parametrize("kind", ["lifespan", "websocket"])
    async def test_a_scope_that_is_not_http_passes_untouched(self, kind: str) -> None:
        inner = Inner()
        sent = Sent()

        scope: Scope = {
            "type": kind,
            "headers": [(b"transfer-encoding", b"chunked")],
        }

        await BodyLimit(inner, max_bytes=0)(scope, no_body, sent)

        assert inner.calls == 1
        assert sent.messages == []

    async def test_the_limit_given_is_the_one_applied(self) -> None:
        inner = Inner()
        sent = Sent()
        limited = BodyLimit(inner, max_bytes=10)

        await limited(http_scope((b"content-length", b"10")), no_body, sent)
        await limited(http_scope((b"content-length", b"11")), no_body, Sent())

        assert inner.calls == 1


EXPECTED_HEADERS = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"referrer-policy": b"no-referrer",
    b"cache-control": b"no-store",
    b"content-security-policy": (
        b"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        b"base-uri 'none'; frame-ancestors 'none'"
    ),
}


class TestSecurityHeaders:
    async def test_the_five_headers_are_added_after_the_response_headers(
        self,
    ) -> None:
        inner = Inner(headers=[(b"content-type", b"text/html")])
        sent = Sent()

        await SecurityHeaders(inner)(http_scope(), no_body, sent)

        assert sent.headers[0] == (b"content-type", b"text/html")
        assert dict(sent.headers[1:]) == EXPECTED_HEADERS
        assert len(sent.headers) == 6

    async def test_a_response_without_headers_gets_them_too(self) -> None:
        sent = Sent()

        await SecurityHeaders(Inner())(http_scope(), no_body, sent)

        assert dict(sent.headers) == EXPECTED_HEADERS

    async def test_with_https_a_browser_is_told_to_keep_to_it(self) -> None:
        sent = Sent()

        await SecurityHeaders(Inner(), is_https=True)(http_scope(), no_body, sent)

        assert dict(sent.headers) == {
            **EXPECTED_HEADERS,
            b"strict-transport-security": b"max-age=31536000",
        }

    async def test_the_body_message_is_passed_on_unchanged(self) -> None:
        sent = Sent()

        await SecurityHeaders(Inner())(http_scope(), no_body, sent)

        assert sent.messages[1] == {"type": "http.response.body", "body": b"inner"}

    async def test_a_scope_that_is_not_http_passes_untouched(self) -> None:
        inner = Inner()
        sent = Sent()

        await SecurityHeaders(inner)({"type": "lifespan"}, no_body, sent)

        assert inner.calls == 1
        assert sent.messages == []
