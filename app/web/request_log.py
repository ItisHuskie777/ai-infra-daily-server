import time
import uuid

from starlette.requests import Request
from starlette.types import ASGIApp
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

from app import logging
from app import metrics
from app.web import pages
from app.web import privacy
from app.web import reader_language

logger = logging.get_logger(__name__)


class RequestLog:
    """Gives every request an id, which is in each log record made for it and in the
    answer, and counts and times it. It is the last boundary: what a handler did not
    expect becomes a page that says nothing and a record without values.

    The path and the client address are not logged: an email link has a token in the
    one, and the other is personal data."""

    __slots__ = ("_app",)

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)

            return

        request_id = uuid.uuid4().hex

        with logging.scoped(request_id=request_id):
            await self._answer(scope, receive, send, request_id)

    async def _answer(
        self, scope: Scope, receive: Receive, send: Send, request_id: str
    ) -> None:
        started = time.perf_counter()
        status = 0

        async def send_with_id(message: Message) -> None:
            nonlocal status

            if message["type"] == "http.response.start":
                status = message["status"]

                message["headers"] = [
                    *message.get("headers", []),
                    (b"x-request-id", request_id.encode()),
                ]

            await send(message)

        try:
            await self._app(scope, receive, send_with_id)
        except Exception as error:
            logger.error(
                "Request failed.",
                extra={"error": type(error).__name__, "frames": privacy.frames(error)},
            )

            if status == 0:
                frame = reader_language.frame_of(Request(scope))
                await pages.failed(frame)(scope, receive, send_with_id)

        seconds = time.perf_counter() - started
        route = getattr(scope.get("route"), "path", metrics.OTHER)

        metrics.HTTP_REQUESTS.increment(
            route=route, method=scope["method"], status=str(status)
        )

        metrics.HTTP_REQUEST_SECONDS.observe(seconds, route=route)

        logger.info(
            "Request answered.",
            extra={
                "route": route if route in metrics.ROUTES else metrics.OTHER,
                "method": scope["method"],
                "status": status,
                "seconds": round(seconds, 4),
            },
        )
