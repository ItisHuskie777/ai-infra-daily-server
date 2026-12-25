import asyncio
import signal
from collections.abc import Generator
from contextlib import contextmanager
from typing import override

import uvicorn
from fastapi import FastAPI

from app import settings
from app.web.app import create_internal_app
from app.web.app import create_public_app
from app.web.context import WebContext

# Prometheus reads the port from outside the pod. A network policy says who may.
_EVERY_INTERFACE = "0.0.0.0"  # nosec B104
_GRACE_SECONDS = 20


class _Server(uvicorn.Server):
    """uvicorn installs signal handlers for each server and, when one ends, raises the
    signal again. With two servers in one process the second would end the process
    before the first has answered its requests, so `run` handles the signals."""

    @override
    @contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


def _server(app: FastAPI, *, host: str, port: int) -> _Server:
    return _Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            lifespan="off",
            log_config=None,
            # NOTE: Access lines carry the query string, and email links carry tokens.
            access_log=False,
            server_header=False,
            # NOTE: By default uvicorn believes `X-Forwarded-For` from this machine. The
            # service reads that header itself, against TRUSTED_PROXIES.
            proxy_headers=False,
            timeout_graceful_shutdown=_GRACE_SECONDS,
        )
    )


async def run(ctx: WebContext) -> None:
    """Both ports, until SIGTERM or SIGINT. Requests in progress are answered first."""

    servers = (
        _server(create_public_app(ctx), host=settings.API_HOST, port=settings.API_PORT),
        _server(
            create_internal_app(ctx), host=_EVERY_INTERFACE, port=settings.INTERNAL_PORT
        ),
    )

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop)
    loop.add_signal_handler(signal.SIGINT, stop)

    async with asyncio.TaskGroup() as group:
        for server in servers:
            task = group.create_task(server.serve())
            # A server that ends by itself must not leave half a service behind.
            task.add_done_callback(lambda _: stop())
