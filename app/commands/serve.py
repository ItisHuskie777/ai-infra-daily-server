import argparse

from app import logging
from app import settings
from app.commands import _common
from app.web import context
from app.web import server
from app.web import webhook

logger = logging.get_logger(__name__)


async def run(args: argparse.Namespace) -> int:
    """The schema is not touched: `aid migrate` is run before a rollout."""

    unusable = [
        secret
        for secret in settings.RESEND_WEBHOOK_SECRETS
        if webhook.key_of(secret) is None
    ]

    if unusable:
        print(
            "configuration: RESEND_WEBHOOK_SECRETS has an entry that is not in the "
            "provider's form (whsec_ and base64)"
        )

        return _common.CONFIGURATION

    database = _common.open_database()

    try:
        await server.run(context.default(database))
    finally:
        await database.close()

    logger.info("Server stopped.")

    return _common.OK
