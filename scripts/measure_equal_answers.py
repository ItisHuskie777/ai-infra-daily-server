"""Measures whether the time of an answer tells an address the service knows from one it
does not. It asks a private PostgreSQL server that waits for the disk, as a real one
does, and prints the median and the 95th percentile for each kind of address.

    uv run --env-file tests/test.env python -m scripts.measure_equal_answers

The statements are the same for every kind of address, which a test checks. What is left
is the rows they touch; the numbers in the report of a run say how much that is."""

import asyncio
import random
import statistics
import sys
import time
from pathlib import Path

from app import keys
from app import settings
from app.adapters.postgres import PostgresDatabase
from app.repositories.suppressions import SuppressionReason
from app.result import is_error
from app.web import account_mail
from app.web import context
from app.web.account_mail import MailReason
from app.web.context import WebContext
from scripts import local_postgres

_MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
_ROUNDS = 400
_KINDS = ("unknown", "pending", "active", "suppressed")


async def _prepare(ctx: WebContext, kind: str, email: str) -> None:
    if kind == "unknown":
        return

    user_id = ctx.ids.new()

    await ctx.users.add_pending(
        user_id, email=email, timezone="UTC", delivery_hour=8, jitter_slot=0
    )

    if kind != "pending":
        await ctx.users.activate(user_id)

    if kind == "suppressed":
        await ctx.suppressions.add(
            keys.mac(ctx.keys.email[0], email), SuppressionReason.COMPLAINT
        )


async def _measure(ctx: WebContext, reason: MailReason) -> dict[str, list[float]]:
    taken: dict[str, list[float]] = {kind: [] for kind in _KINDS}

    addresses = [
        (kind, f"{reason}-{kind}-{number}@example.org")
        for number in range(_ROUNDS)
        for kind in _KINDS
    ]

    for kind, email in addresses:
        await _prepare(ctx, kind, email)

    # Mixed, so that a slow moment of the machine meets every kind.
    random.Random(1).shuffle(addresses)

    for kind, email in addresses:
        started = time.perf_counter()
        await account_mail.request(ctx, reason=reason, email=email, ip="", nonce="n")
        taken[kind].append((time.perf_counter() - started) * 1_000)

    return taken


async def _run(address: str) -> None:
    settings.SIGNUP_MAILS_PER_HOUR = 1_000_000
    settings.SIGNUP_ADDRESSES_PER_IP_PER_HOUR = 1_000_000
    database = PostgresDatabase(address)
    migrated = await database.migrate(_MIGRATIONS / "postgres")

    if is_error(migrated):
        sys.exit("the schema could not be made")

    ctx = context.default(database)

    for reason in MailReason:
        for kind, taken in (await _measure(ctx, reason)).items():
            median = statistics.median(taken)
            high = statistics.quantiles(taken, n=20)[-1]

            sys.stdout.write(
                f"{reason:12} {kind:11} median {median:6.2f} ms  p95 {high:6.2f} ms\n"
            )

    await database.close()


def main() -> None:
    with local_postgres.running(durable=True) as address:
        asyncio.run(_run(address))


if __name__ == "__main__":
    main()
