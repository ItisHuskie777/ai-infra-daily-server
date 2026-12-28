import asyncio

from app import logging
from app import metrics
from app.web import privacy
from app.web.context import WebContext

logger = logging.get_logger(__name__)

# The number of the oldest migration this code can work with.
SCHEMA_MIN = 2
# A release after this one adds tables and columns while this one still serves, and
# that must not take it out of service. A migration that removes something this code
# uses gets a number from 100 on.
SCHEMA_MAX = 99
_PATIENCE_SECONDS = 3.0


async def is_ready(ctx: WebContext) -> bool:
    """False within seconds when the database does not answer, and when it only reads:
    nobody can sign in or unsubscribe then."""

    is_ready = await _is_usable(ctx)
    metrics.READY.set(int(is_ready))

    return is_ready


async def _is_usable(ctx: WebContext) -> bool:
    try:
        async with asyncio.timeout(_PATIENCE_SECONDS):
            state = await ctx.database.server_state()
            version = await ctx.schema_version.current()
    except Exception as error:
        logger.warning(
            "Not ready: the database cannot be read.",
            extra={"error": type(error).__name__, "frames": privacy.frames(error)},
        )

        return False

    if not state.is_writable:
        logger.warning("Not ready: the database server is read-only.")

        return False

    if SCHEMA_MIN <= version <= SCHEMA_MAX:
        return True

    logger.warning(
        "Not ready: the schema is not one this code knows.",
        extra={"version": version, "minimum": SCHEMA_MIN, "maximum": SCHEMA_MAX},
    )

    return False
