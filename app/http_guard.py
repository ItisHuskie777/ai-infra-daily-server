from collections.abc import Callable
from collections.abc import Mapping

from starlette.types import ASGIApp
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (
        b"content-security-policy",
        b"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        b"base-uri 'none'; frame-ancestors 'none'",
    ),
)


# Without `includeSubDomains`, since the other hosts of the domain are not ours.
_ONLY_HTTPS = (b"strict-transport-security", b"max-age=31536000")


class BodyLimit:
    """Refuses a request whose body is over the limit or has no declared length.

    FastAPI reads and parses the body before it checks who asks, so without this
    an anonymous caller could make the process buffer whatever it sends. The server
    holds a body to its declared length, so checking the header is enough."""

    __slots__ = ("_app", "_max_bytes", "_page")

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        page: Callable[[Scope, int], ASGIApp | None] | None = None,
    ) -> None:
        """`page` answers in the place of the JSON where somebody would read it."""

        self._app = app
        self._max_bytes = max_bytes
        self._page = page

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)

            return

        refusal = self._refusal(dict(scope["headers"]))

        if refusal is None:
            await self._app(scope, receive, send)

            return

        status, reason = refusal
        page = None if self._page is None else self._page(scope, status)

        if page is None:
            await _refuse(send, status, reason)
        else:
            await page(scope, receive, _closing(send))

    def _refusal(self, headers: Mapping[bytes, bytes]) -> tuple[int, bytes] | None:
        if b"transfer-encoding" in headers:
            return 411, b"content-length is required"

        declared = headers.get(b"content-length", b"0")

        if not declared.isdigit():
            return 400, b"invalid content-length"

        if int(declared) > self._max_bytes:
            return 413, b"request body too large"

        return None


class SecurityHeaders:
    """Adds the same restrictive headers to every response: no scripts, no framing, no
    caching and no referrer, since the pages are opened from links that carry tokens and
    a stored digest is HTML built from other people's text."""

    __slots__ = ("_app", "_headers")

    def __init__(self, app: ASGIApp, *, is_https: bool = False) -> None:
        self._app = app
        self._headers = (*_SECURITY_HEADERS, *((_ONLY_HTTPS,) if is_https else ()))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)

            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *self._headers]

            await send(message)

        await self._app(scope, receive, send_with_headers)


def _closing(send: Send) -> Send:
    """The body that nobody reads is still on its way in the connection."""

    async def send_closing(message: Message) -> None:
        if message["type"] == "http.response.start":
            message["headers"] = [
                *message.get("headers", []),
                (b"connection", b"close"),
            ]

        await send(message)

    return send_closing


async def _refuse(send: Send, status: int, reason: bytes) -> None:
    body = b'{"error":"' + reason + b'"}'

    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"connection", b"close"),
            ],
        }
    )

    await send({"type": "http.response.body", "body": body})
