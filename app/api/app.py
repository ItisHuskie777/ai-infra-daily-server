import asyncio
import sys
from collections.abc import AsyncGenerator
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from contextlib import asynccontextmanager
from contextlib import suppress
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI

from app import context
from app import logging
from app import settings
from app.api import routes
from app.api.middleware import BodyLimit
from app.api.middleware import SecurityHeaders
from app.context import AbstractContext
from app.pipeline.run import RunOutcome
from app.result import is_error
from app.sources import registry

logger = logging.get_logger(__name__)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _lifespan(
    context_factory: Callable[[], AbstractContext],
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        ctx = context_factory()
        # NOTE: Migrations are safe to run from several processes; the API applies them
        # too, so it never serves a schema older than the code.
        migrated = await ctx.database.migrate(settings.MIGRATIONS_DIRECTORY)

        if is_error(migrated):
            logger.error("API stopped: database migration failed.")
            await ctx.close()
            sys.exit(1)

        app.state.context = ctx
        app.state.run_task = None
        logger.info("API started.")

        try:
            yield
        finally:
            await _stop_run(app.state.run_task)
            await ctx.close()

    return lifespan


async def _stop_run(task: asyncio.Task[RunOutcome] | None) -> None:
    if task is None or task.done():
        return

    logger.warning("Cancelling the in-flight run for shutdown.")
    task.cancel()

    with suppress(asyncio.CancelledError):
        await task


def _default_context() -> AbstractContext:
    return context.default(registry.ADAPTERS)


def create_app(
    context_factory: Callable[[], AbstractContext] = _default_context,
) -> FastAPI:
    """`context_factory` lets a test serve the API over a context of fakes."""

    # NOTE: The generated documentation pages would describe the owner API to anyone
    # who can reach the port, so they are off.
    app = FastAPI(
        title="AI Infra Daily",
        lifespan=_lifespan(context_factory),
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    app.include_router(routes.router)
    # NOTE: The middleware added last runs first, so the headers also go on the
    # refusals of the body limit.
    app.add_middleware(BodyLimit, max_bytes=settings.MAX_REQUEST_BYTES)
    app.add_middleware(SecurityHeaders)

    return app


def _weak_secrets() -> list[str]:
    """An empty secret switches its feature off; a short one could be guessed."""

    secrets = {
        "OWNER_TOKEN": settings.OWNER_TOKEN,
        "FEEDBACK_SECRET": settings.FEEDBACK_SECRET,
    }

    return [
        name
        for name, value in secrets.items()
        if 0 < len(value) < settings.MIN_SECRET_LENGTH
    ]


def _is_plain_http_on_a_network() -> bool:
    parts = urlsplit(settings.PUBLIC_BASE_URL)

    return parts.scheme == "http" and parts.hostname not in _LOOPBACK_HOSTS


def serve(*, host: str, port: int) -> None:
    """Blocks; uvicorn owns the event loop, so this is called from the CLI only."""

    weak = _weak_secrets()

    if weak:
        logger.error(
            "API not started: a secret is too short.",
            extra={"names": weak, "minimum_length": settings.MIN_SECRET_LENGTH},
        )

        sys.exit(1)

    if _is_plain_http_on_a_network():
        logger.warning(
            "PUBLIC_BASE_URL is plain HTTP on a network address: the link tokens and "
            "the owner token would cross the network unencrypted."
        )

    uvicorn.run(
        "app.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        log_config=None,
        # NOTE: Access lines carry the query string, and email links carry tokens.
        access_log=False,
        server_header=False,
    )
