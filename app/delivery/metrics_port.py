import asyncio
import threading
from types import TracebackType
from typing import Self

import uvicorn
from fastapi import FastAPI
from fastapi import Response

from app import metrics
from app import settings
from app.http_guard import BodyLimit
from app.http_guard import SecurityHeaders

_START_SECONDS = 10.0
_POLL_SECONDS = 0.05


def create_app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/metrics")
    async def read_metrics() -> Response:
        return Response(metrics.render(), media_type=metrics.CONTENT_TYPE)

    @app.get("/readyz")
    async def ready() -> Response:
        """Once the worker has looked for due digests and gone through its queue."""

        is_ready = min(
            metrics.LAST_ENQUEUE_TIMESTAMP.last_set,
            metrics.LAST_TICK_TIMESTAMP.last_set,
        )

        return Response(status_code=200 if is_ready > 0 else 503)

    app.add_middleware(BodyLimit, max_bytes=settings.MAX_REQUEST_BYTES)
    app.add_middleware(SecurityHeaders)

    return app


class MetricsPort:
    """Serves `/metrics` and `/readyz` for as long as the block runs, on a thread
    with an event loop of its own: it answers while the worker is busy, and leaves the
    signals of the process to the worker."""

    __slots__ = ("_server", "_thread")

    def __init__(self, *, port: int) -> None:
        self._server = uvicorn.Server(
            uvicorn.Config(
                create_app(),
                # The scraper is another machine. What is served names no reader, and
                # who may reach the port is decided by the network policy.
                host="0.0.0.0",  # nosec B104
                port=port,
                log_config=None,
                access_log=False,
                server_header=False,
                lifespan="off",
            )
        )

        self._thread = threading.Thread(
            target=self._serve, name="metrics-port", daemon=True
        )

    def _serve(self) -> None:
        try:
            self._server.run()
        except SystemExit:
            # NOTE: So uvicorn reports a port that is taken, and it would end the
            # thread with a traceback. `is_serving` says it instead.
            return

    async def __aenter__(self) -> Self:
        self._thread.start()

        return self

    async def is_serving(self) -> bool:
        """False when the port could not be opened."""

        for _ in range(round(_START_SECONDS / _POLL_SECONDS)):
            if self._server.started or not self._thread.is_alive():
                break

            await asyncio.sleep(_POLL_SECONDS)

        return self._server.started

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._server.should_exit = True
        await asyncio.to_thread(self._thread.join, _START_SECONDS)
