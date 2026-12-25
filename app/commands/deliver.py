import argparse
import asyncio
import signal
import socket

from app import keys
from app import settings
from app.adapters import email
from app.adapters import http
from app.adapters import ids
from app.commands import _common
from app.delivery import worker
from app.delivery._common import create_context
from app.delivery.metrics_port import MetricsPort


async def run(args: argparse.Namespace) -> int:
    """Until SIGTERM or SIGINT. Then it claims nothing more, waits for the batches the
    provider has, gives back the rest and exits with 0."""

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stop.set)

    database = _common.open_database()
    client = http.default()
    new_ids = ids.default()

    ctx = create_context(
        worker=f"{socket.gethostname()}:{new_ids.new()}",
        database=database,
        email=email.default(client),
        ids=new_ids,
        keyrings=keys.create_keyrings(
            secret_keys=settings.SECRET_KEYS, email_hmac_keys=settings.EMAIL_HMAC_KEYS
        ),
    )

    try:
        async with MetricsPort(port=settings.INTERNAL_PORT) as port:
            if not await port.is_serving():
                print(f"aid deliver: port {settings.INTERNAL_PORT} cannot be opened")

                return _common.FAILED

            await worker.work(ctx, stop)
    finally:
        await client.close()
        await database.close()

    return _common.OK
