"""Readers who use the web pages while the digests go out.

Requests start at a fixed rate whether or not earlier ones were answered, and a time is
counted from the moment a request should have started. A server that hangs is therefore
seen by every request it delays."""

import asyncio
import hashlib
import random
import time
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from ipaddress import IPv4Address

import httpx

from app import keys
from app import links
from app.keys import KeyPurpose
from app.models import ReaderLanguage
from app.models import Topic
from scripts import load_checks
from scripts.load_processes import Connection

# Requests per second.
SIGN_UPS = 1.0
PREFERENCE_CHANGES = 5.0
UNSUBSCRIBES = 2.0
LINK_SCANS = 20.0
# The test stands for the proxy that `serve` trusts, and gives everybody who signs up an
# address of their own. From a single one, the limit for each client refuses the rest.
PROXY = "127.0.0.1/32"
_FIRST_CLIENT = IPv4Address("198.18.0.1")
SESSIONS = 2_000
# What the design allows the API at the 95th percentile.
P95_SECONDS = 0.2
_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class Reader:
    id: str
    email: str
    timezone: str
    delivery_hour: int


@dataclass(slots=True)
class Kind:
    name: str
    per_second: float
    request: Callable[[int], Awaitable[httpx.Response]]
    expected_status: int
    seconds: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def session_token(number: int) -> str:
    return f"load-session-{number:06d}-{'x' * 23}"


async def write_sessions(connection: Connection, readers: Sequence[Reader]) -> None:
    await connection.executemany(
        "INSERT INTO sessions (token_hash, user_id, created_at, expires_at, "
        "last_seen_at) VALUES ($1, $2, app_now(), app_now_plus(86400), app_now()) "
        "ON CONFLICT DO NOTHING",
        [
            (hashlib.sha256(session_token(number).encode()).hexdigest(), reader.id)
            for number, reader in enumerate(readers)
        ],
    )


class Traffic:
    """`leaving` unsubscribe, one after the other, and `staying` change their
    preferences, who have the sessions of `write_sessions`."""

    __slots__ = (
        "_base_url",
        "_chance",
        "_client",
        "_key",
        "_leaving",
        "_origin",
        "_staying",
        "_tasks",
        "kinds",
        "left",
        "signed_up",
    )

    def __init__(
        self,
        base_url: str,
        *,
        origin: str,
        secret: str,
        leaving: Sequence[Reader],
        staying: Sequence[Reader],
    ) -> None:
        self._base_url = base_url
        self._origin = origin
        self._key = keys.derive(secret, KeyPurpose.LINK)
        self._leaving = leaving
        self._staying = staying
        self._chance = random.Random(1)
        self._tasks: set[asyncio.Task[None]] = set()

        self._client = httpx.AsyncClient(
            trust_env=False,
            timeout=_TIMEOUT_SECONDS,
            limits=httpx.Limits(max_connections=200),
        )

        self.left: set[str] = set()
        self.signed_up: set[str] = set()

        self.kinds = (
            Kind("sign_up", SIGN_UPS, self._sign_up, 303),
            Kind("preferences", PREFERENCE_CHANGES, self._change_preferences, 200),
            Kind("unsubscribe", UNSUBSCRIBES, self._unsubscribe, 200),
            Kind("link_scan", LINK_SCANS, self._scan, 200),
        )

    def _unsubscribe_url(self, reader: Reader) -> str:
        token = links.with_language(
            links.sign_unsubscribe(self._key, reader.id), ReaderLanguage.EN
        )

        return f"{self._base_url}/unsubscribe?token={token}"

    async def _sign_up(self, number: int) -> httpx.Response:
        email = f"new-{number:06d}@example.org"
        self.signed_up.add(email)

        return await self._client.post(
            f"{self._base_url}/signup",
            data={"email": email},
            headers={
                "origin": self._origin,
                "x-forwarded-for": str(_FIRST_CLIENT + number),
            },
        )

    async def _change_preferences(self, number: int) -> httpx.Response:
        version, index = divmod(number, len(self._staying))
        reader = self._staying[index]

        return await self._client.put(
            f"{self._base_url}/api/me",
            headers={"authorization": f"Bearer {session_token(index)}"},
            json={
                "timezone": reader.timezone,
                "delivery_hour": reader.delivery_hour,
                "digest_style": "balanced",
                "interests": {
                    "topics": ["inference"],
                    "topic_weights": {self._chance.choice(tuple(Topic)).value: 1.3},
                },
                "version": version,
            },
        )

    async def _unsubscribe(self, number: int) -> httpx.Response:
        reader = self._leaving[number % len(self._leaving)]
        self.left.add(reader.email)

        return await self._client.post(
            self._unsubscribe_url(reader), data={"List-Unsubscribe": "One-Click"}
        )

    async def _scan(self, number: int) -> httpx.Response:
        return await self._client.get(
            self._unsubscribe_url(self._staying[number % len(self._staying)])
        )

    async def unsubscribe(self, readers: Sequence[Reader]) -> list[str]:
        """One after the other, before the peak. Returns what went wrong."""

        failures: list[str] = []

        for reader in readers:
            answer = await self._client.post(
                self._unsubscribe_url(reader), data={"List-Unsubscribe": "One-Click"}
            )

            if answer.status_code != 200:
                failures.append(f"an unsubscribe got {answer.status_code}")

        return failures

    async def run(self, until: asyncio.Event) -> None:
        async with asyncio.TaskGroup() as group:
            for kind in self.kinds:
                group.create_task(self._send_all(kind, until))

        if self._tasks:
            await asyncio.wait(self._tasks)

        await self._client.aclose()

    async def _send_all(self, kind: Kind, until: asyncio.Event) -> None:
        started = time.monotonic()
        number = 0

        while not until.is_set():
            wanted_at = started + number / kind.per_second
            await asyncio.sleep(max(0.0, wanted_at - time.monotonic()))
            task = asyncio.create_task(self._send(kind, number, wanted_at))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            number += 1

    async def _send(self, kind: Kind, number: int, wanted_at: float) -> None:
        try:
            answer = await kind.request(number)
        except httpx.HTTPError as error:
            # NOTE: The client reports a failed request in no other way.
            kind.errors.append(type(error).__name__)

            return

        kind.seconds.append(time.monotonic() - wanted_at)

        if answer.status_code != kind.expected_status:
            kind.errors.append(str(answer.status_code))

    def figures(self) -> dict[str, object]:
        return {
            kind.name: {
                "per_second": kind.per_second,
                "requests": len(kind.seconds),
                "errors": len(kind.errors),
                "seconds": load_checks.distribution(kind.seconds),
            }
            for kind in self.kinds
        }

    def failures(self) -> list[str]:
        found: list[str] = []

        for kind in self.kinds:
            if kind.errors:
                kinds = load_checks.shown(set(kind.errors))
                found.append(f"{kind.name}: {len(kind.errors)} errors ({kinds})")

            if not kind.seconds:
                found.append(f"{kind.name}: no request was answered")
            elif load_checks.distribution(kind.seconds)["p95"] > P95_SECONDS:
                found.append(f"{kind.name}: p95 above {P95_SECONDS} s")

        return found
