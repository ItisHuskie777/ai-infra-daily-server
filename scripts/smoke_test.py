"""Runs the real commands against PostgreSQL and the fake mail provider.

    uv run python -m scripts.smoke_test --migrator-url URL \\
        --api-url URL --app-url URL

The database `aid` and its roles must exist and be empty (`deploy/postgres/roles.sh`).
The script migrates it, writes one edition and two readers, one of whom has
unsubscribed, and starts the provider, the API and two delivery workers, each with only
the settings its command requires. It passes when:

- a second migration changes nothing and succeeds;
- the API is ready, and the API and each worker show every metric of `app/metrics.py`;
- the provider recorded one digest, for the active reader, and still only one after two
  more ticks of the workers;
- the database and the metrics agree that one digest was sent;
- every process ends in order on SIGTERM.

It exits with 1 and names what failed otherwise. The output of the processes is on
standard error."""

import argparse
import asyncio
import json
import os
import secrets
import signal
import socket
import sys
import tempfile
import uuid
from asyncio.subprocess import Process
from base64 import b64encode
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import asyncpg
import httpx

from app import metrics
from app.edition_signals import EntrySignals
from app.models import DigestSection
from app.models import EntryView
from app.models import ItemKind
from app.models import Language

_ROOT = Path(__file__).resolve().parent.parent
_BINARIES = Path(sys.executable).parent
READER = "reader@example.org"
_UNSUBSCRIBED = "left@example.org"
_ENTRIES = 21
_START_SECONDS = 60.0
_DELIVERY_SECONDS = 120.0
# Two ticks of the enqueue loop, which runs every 30 seconds.
_SETTLE_SECONDS = 65.0
_STOP_SECONDS = 90.0
_POLL_SECONDS = 0.5
# 143 is what the command line returns when SIGTERM cancelled its work in order. An
# unhandled SIGTERM shows as -15.
_ORDERLY_EXITS = frozenset({0, 143})


@dataclass(frozen=True)
class Service:
    name: str
    process: Process
    # Where the metrics are; None for the fake provider.
    internal_url: str | None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def noon_zone(now: datetime) -> str:
    """A timezone in which it is between 12:00 and 13:00, so that a digest for noon is
    due and midnight is far, whenever the test runs."""

    offset = 12 - now.astimezone(UTC).hour

    # NOTE: The sign of these names is the opposite of the usual one (POSIX).
    return f"Etc/GMT{-offset:+d}" if offset != 0 else "Etc/GMT"


def user_rows(now: datetime) -> list[tuple[object, ...]]:
    return [
        (
            str(uuid.uuid7()),
            email,
            status,
            noon_zone(now),
            12,
            "balanced",
            0,
            _iso(now),
            _iso(now),
            _iso(now),
        )
        for email, status in ((READER, "active"), (_UNSUBSCRIBED, "unsubscribed"))
    ]


def entry_rows(edition_id: str, now: datetime) -> list[tuple[object, ...]]:
    sections = tuple(DigestSection)
    rows: list[tuple[object, ...]] = []

    for rank in range(_ENTRIES):
        section = sections[rank % len(sections)]
        headline = f"Example story {rank + 1}"

        view = EntryView(
            title=headline,
            summary="A summary written for the smoke test.",
            language=Language.EN,
            url=f"https://example.org/stories/{rank + 1}",
            domain="example.org",
        )

        signals = EntrySignals(
            relevance=0.9,
            source_weights={"smoke-source": 1.0},
            coverage_factor=1.0,
            substance_factor=1.0,
            published_at=now - timedelta(hours=1),
            item_kinds={f"item-{rank}": ItemKind.PRIMARY},
            keywords_text=headline.lower(),
            individual_voice=False,
            lead_source_id="smoke-source",
        )

        rows.append(
            (
                edition_id,
                f"event-{rank}",
                f"signature-{rank}",
                f"signature-{rank}",
                section.value,
                rank,
                0.9,
                json.dumps(["models"]),
                json.dumps([f"item-{rank}"]),
                signals.model_dump_json(),
                view.model_dump_json(),
                headline.lower(),
            )
        )

    return rows


async def write_fixture(migrator_url: str) -> None:
    now = datetime.now(UTC)
    edition_id = str(uuid.uuid7())
    connection = await asyncpg.connect(migrator_url)

    try:
        async with connection.transaction():
            await connection.execute(
                "INSERT INTO editions (id, run_id, state, created_at, published_at,"
                " released_at, entry_count) VALUES ($1, $2, 'published', $3, $4, $5,"
                " $6)",
                edition_id,
                str(uuid.uuid7()),
                _iso(now - timedelta(minutes=20)),
                _iso(now - timedelta(minutes=10)),
                _iso(now - timedelta(minutes=5)),
                _ENTRIES,
            )

            await connection.executemany(
                "INSERT INTO edition_entries (edition_id, event_id, signature,"
                " summary_signature, section, rank, score, topics_json, item_ids_json,"
                " signals_json, view_json, title_key)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
                entry_rows(edition_id, now),
            )

            await connection.executemany(
                "INSERT INTO users (id, email, status, timezone, delivery_hour,"
                " digest_style, jitter_slot, created_at, verified_at, updated_at)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
                user_rows(now),
            )
    finally:
        await connection.close()


async def _deliveries(app_url: str) -> list[tuple[str, str, str | None]]:
    connection = await asyncpg.connect(app_url)

    try:
        rows = await connection.fetch(
            "SELECT u.email, d.state, d.provider_message_id FROM deliveries d"
            " JOIN users u ON u.id = d.user_id"
        )
    finally:
        await connection.close()

    return [(row[0], row[1], row[2]) for row in rows]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))

        return int(probe.getsockname()[1])


def environments(
    *, api_url: str, app_url: str, provider_url: str
) -> dict[str, dict[str, str]]:
    """What `serve` and `deliver` are given: the settings they require and, of the
    others, only what the test has to change."""

    webhook_key = b64encode(secrets.token_bytes(32)).decode()

    shared = {
        "SECRET_KEYS": secrets.token_hex(32),
        "EMAIL_HMAC_KEYS": secrets.token_hex(32),
        "PUBLIC_BASE_URL": "https://digest.example.org",
    }

    return {
        "serve": shared
        | {
            "DATABASE_URL": api_url,
            "RESEND_WEBHOOK_SECRETS": f"whsec_{webhook_key}",
            "SIGNUP_ALLOWED_DOMAINS": "example.org",
            "SUPPORT_EMAIL": "support@example.org",
            "PRIVACY_URL": "https://example.org/privacy",
        },
        "deliver": shared
        | {
            "DATABASE_URL": app_url,
            "RESEND_API_KEY": secrets.token_hex(32),
            "EMAIL_PROVIDER_BASE_URL": provider_url,
            "EMAIL_FROM_DIGEST": "AI Infra Daily <digest@news.example.org>",
            "EMAIL_FROM_TRANSACTIONAL": "AI Infra Daily <account@mail.example.org>",
            "COMPANY_ADDRESS": "Example Company, 1 Example Street",
            "DELIVERY_WORKERS": "2",
            "DELIVERY_JITTER_MINUTES": "1",
        },
    }


async def _start(*command: str, environment: Mapping[str, str]) -> Process:
    path = {"PATH": os.environ["PATH"]}

    # NOTE: The output joins this script's own standard error, where a CI log keeps it.
    return await asyncio.create_subprocess_exec(
        *command, cwd=_ROOT, env={**path, **environment}, stdout=sys.stderr
    )


async def _migrate(url: str) -> int:
    process = await _start(
        str(_BINARIES / "aid"), "migrate", environment={"DATABASE_URL": url}
    )

    return await process.wait()


async def _until(check: Callable[[], Awaitable[bool]], *, seconds: float) -> bool:
    for _ in range(int(seconds / _POLL_SECONDS)):
        if await check():
            return True

        await asyncio.sleep(_POLL_SECONDS)

    return False


async def _answers(client: httpx.AsyncClient, url: str) -> bool:
    try:
        return (await client.get(url)).status_code == 200
    except httpx.HTTPError:
        return False


@asynccontextmanager
async def _running(
    *, api_url: str, app_url: str, record: Path, api_port: int
) -> AsyncGenerator[list[Service]]:
    provider_port = _free_port()

    provided = environments(
        api_url=api_url,
        app_url=app_url,
        provider_url=f"http://127.0.0.1:{provider_port}",
    )

    aid = str(_BINARIES / "aid")
    services: list[Service] = []

    try:
        provider = await _start(
            sys.executable,
            "-m",
            "scripts.fake_provider",
            "--port",
            str(provider_port),
            "--record",
            str(record),
            environment={},
        )

        services.append(Service("fake provider", provider, None))

        for name, command in (
            ("serve", "serve"),
            ("deliver 1", "deliver"),
            ("deliver 2", "deliver"),
        ):
            port = _free_port()
            environment = provided[command] | {"INTERNAL_PORT": str(port)}

            if command == "serve":
                environment["API_PORT"] = str(api_port)

            process = await _start(aid, command, environment=environment)
            services.append(Service(name, process, f"http://127.0.0.1:{port}"))

        yield services
    finally:
        for service in services:
            if service.process.returncode is None:
                service.process.kill()
                await service.process.wait()


def missing_metrics(exposed: str) -> list[str]:
    # NOTE: The library writes a counter without its `_total` in the comment lines.
    types = {
        line.split(" ")[2] for line in exposed.splitlines() if line.startswith("# TYPE")
    }

    return [
        metric.name
        for metric in metrics.ALL
        if metric.name not in types and metric.name.removesuffix("_total") not in types
    ]


def sent_count(exposed: str) -> float:
    prefix = 'aid_deliveries_total{state="sent"} '

    return sum(
        float(line.removeprefix(prefix))
        for line in exposed.splitlines()
        if line.startswith(prefix)
    )


def recorded(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []

    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


async def _check_metrics(
    client: httpx.AsyncClient, services: list[Service]
) -> list[str]:
    failures: list[str] = []
    total = 0.0

    for service in services:
        if service.internal_url is None:
            continue

        url = f"{service.internal_url}/metrics"

        if not await _answers(client, url):
            failures.append(f"{service.name} does not serve its metrics")

            continue

        exposed = (await client.get(url)).text

        failures.extend(
            f"{service.name} does not show {name}" for name in missing_metrics(exposed)
        )

        total += sent_count(exposed)

    if total != 1:
        failures.append(f"the metrics count {total:g} sent digests")

    return failures


async def _check_delivery(app_url: str, record: Path) -> list[str]:
    async def has_arrived() -> bool:
        return recorded(record) != []

    if not await _until(has_arrived, seconds=_DELIVERY_SECONDS):
        return [f"no digest arrived; deliveries: {await _deliveries(app_url)}"]

    await asyncio.sleep(_SETTLE_SECONDS)
    lines = recorded(record)
    failures: list[str] = []

    if [line["to"] for line in lines] != [READER]:
        failures.append(f"the provider recorded {[line['to'] for line in lines]}")

    expected = [(READER, "sent", lines[0]["id"])]

    if (stored := await _deliveries(app_url)) != expected:
        failures.append(f"the deliveries are {stored} and not {expected}")

    return failures


async def _stop(services: list[Service]) -> list[str]:
    failures: list[str] = []

    for service in services:
        if service.process.returncode is not None:
            failures.append(f"{service.name} had ended by itself")

            continue

        service.process.send_signal(signal.SIGTERM)

        try:
            async with asyncio.timeout(_STOP_SECONDS):
                code = await service.process.wait()
        except TimeoutError:
            failures.append(f"{service.name} did not end after SIGTERM")

            continue

        # The provider is part of the test and not of the service.
        if service.internal_url is not None and code not in _ORDERLY_EXITS:
            failures.append(f"{service.name} ended with {code} after SIGTERM")

    return failures


async def smoke_test(migrator_url: str, *, api_url: str, app_url: str) -> list[str]:
    for attempt in ("first", "second"):
        if (code := await _migrate(migrator_url)) != 0:
            return [f"the {attempt} migration ended with {code}"]

    await write_fixture(migrator_url)
    api_port = _free_port()

    with tempfile.TemporaryDirectory() as folder:
        record = Path(folder) / "sent.jsonl"

        async with (
            httpx.AsyncClient(trust_env=False, timeout=5) as client,
            _running(
                api_url=api_url, app_url=app_url, record=record, api_port=api_port
            ) as services,
        ):

            async def is_ready() -> bool:
                return await _answers(client, f"http://127.0.0.1:{api_port}/readyz")

            failures = await _check_delivery(app_url, record)

            if not await _until(is_ready, seconds=_START_SECONDS):
                failures.append("the API is not ready")

            failures.extend(await _check_metrics(client, services))
            failures.extend(await _stop(services))

    return failures


def main() -> None:
    parser = argparse.ArgumentParser(prog="smoke_test")
    parser.add_argument("--migrator-url", required=True, metavar="URL")
    parser.add_argument("--api-url", required=True, metavar="URL")
    parser.add_argument("--app-url", required=True, metavar="URL")
    args = parser.parse_args()

    failures = asyncio.run(
        smoke_test(args.migrator_url, api_url=args.api_url, app_url=args.app_url)
    )

    for failure in failures:
        print(f"smoke test: {failure}")  # noqa: T201

    if failures:
        sys.exit(1)

    print("smoke test: passed")  # noqa: T201


if __name__ == "__main__":
    main()
