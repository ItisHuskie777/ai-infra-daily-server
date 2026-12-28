"""One morning of the load test: how it is set up, started and waited for."""

import asyncio
import random
import time
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from app import reader_groups
from app import settings
from app.timestamps import to_iso
from scripts import load_seed
from scripts.load_checks import Record
from scripts.load_processes import Connection
from scripts.load_processes import Processes
from scripts.load_processes import Sampler
from scripts.load_processes import Server
from scripts.load_processes import ShiftedClock
from scripts.load_seed import Edition
from scripts.load_traffic import PROXY
from scripts.load_traffic import Reader

READERS = 50_000


_SMALL = 10_000


# Every worker queues digests again within it, so a doubled one would come.
_SETTLE_SECONDS = 35.0


_REPORT_SECONDS = 15.0


_NOTHING_OPEN = (
    "SELECT NOT EXISTS (SELECT 1 FROM deliveries "
    "WHERE state IN ('queued', 'claimed', 'built')) AND NOT EXISTS "
    "(SELECT 1 FROM send_batches WHERE state IN ('pending', 'sending'))"
)


_NOTHING_HELD = (
    "SELECT NOT EXISTS (SELECT 1 FROM deliveries "
    "WHERE state IN ('claimed', 'built')) AND NOT EXISTS "
    "(SELECT 1 FROM send_batches WHERE state IN ('pending', 'sending'))"
)


def say(text: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)  # noqa: T201


@dataclass(frozen=True, slots=True)
class Plan:
    readers: int
    workers: int
    capacity_workers: tuple[int, ...]
    folder: Path

    @property
    def scale(self) -> float:
        return self.readers / READERS

    @property
    def is_small(self) -> bool:
        return self.readers < _SMALL

    @property
    def jitter_minutes(self) -> int:
        return max(1, min(60, round(settings.DELIVERY_JITTER_MINUTES * self.scale)))

    @property
    def patience_seconds(self) -> float:
        """Twice what the default rate needs, and time for claims to run out."""

        return 900 + 2 * self.readers / _digest_rate()


def _digest_rate() -> float:
    return settings.EMAIL_SENDS_PER_SECOND * (1 - settings.TRANSACTIONAL_SHARE)


@dataclass(frozen=True, slots=True)
class Due:
    """A reader who is owed a digest this morning."""

    reader: Reader
    due_at: datetime
    is_canary: bool


@dataclass(slots=True)
class Stage:
    """What stays for the whole run."""

    plan: Plan
    server: Server
    clock: ShiftedClock
    chance: random.Random
    environments: dict[str, dict[str, str]]
    provider_port: int
    # The hour at which everybody is due, on the first morning.
    first_top: datetime
    edition: Edition
    mornings: int = 0


@dataclass(slots=True)
class Morning:
    """One scenario. All times are of the clock of the database."""

    stage: Stage
    name: str
    top: datetime
    jitter_minutes: int
    edition: Edition
    processes: Processes
    record: Record
    # By address.
    due: dict[str, Due]
    connection: Connection
    sampler: Sampler
    statement_share: float
    failures: list[str] = field(default_factory=list)
    figures: dict[str, object] = field(default_factory=dict)

    @property
    def canaries(self) -> int:
        return sum(one.is_canary for one in self.due.values())

    async def is_true(self, sql: str) -> bool:
        return bool(await self.connection.fetchval(sql))


async def _due_readers(
    connection: Connection, *, top: datetime, jitter_minutes: int
) -> dict[str, Due]:
    """Worked out here from the accounts, and not read from what the service queued."""

    bound = reader_groups.canary_bound(settings.CANARY_PERCENT)

    rows = await connection.fetch(
        "SELECT id, email, timezone, delivery_hour, jitter_slot FROM users "
        "WHERE status = 'active' AND email LIKE 'due-%' ORDER BY id"
    )

    found: dict[str, Due] = {}

    for row in rows:
        is_canary = str(row["id"])[-4:] < bound

        wait = timedelta(
            minutes=-settings.CANARY_LEAD_MINUTES
            if is_canary
            else row["jitter_slot"] % jitter_minutes
        )

        reader = Reader(
            id=row["id"],
            email=row["email"],
            timezone=row["timezone"],
            delivery_hour=row["delivery_hour"],
        )

        found[reader.email] = Due(reader=reader, due_at=top + wait, is_canary=is_canary)

    return found


def _environments(
    stage: Stage, *, workers: int, jitter_minutes: int, is_limited: bool
) -> dict[str, dict[str, str]]:
    deliver = stage.environments["deliver"] | {
        "DELIVERY_WORKERS": str(workers),
        "DELIVERY_JITTER_MINUTES": str(jitter_minutes),
    }

    if not is_limited:
        deliver["EMAIL_SENDS_PER_SECOND"] = "10000"
        deliver["EMAIL_REQUESTS_PER_SECOND"] = "1000"

    serve = stage.environments["serve"] | {"TRUSTED_PROXIES": PROXY}

    return stage.environments | {"deliver": deliver, "serve": serve}


async def open_morning(
    stage: Stage,
    name: str,
    *,
    workers: int,
    is_limited: bool = True,
    has_edition: bool = True,
) -> Morning:
    """Up to the moment before the first process starts."""

    top = stage.first_top + timedelta(days=stage.mornings)
    stage.mornings += 1
    connection = await stage.server.connect()

    # What a failed scenario left open must not count in this one.
    await connection.execute(
        "UPDATE deliveries SET state = 'expired', claimed_by = NULL "
        "WHERE state IN ('queued', 'claimed', 'built', 'sending')"
    )

    await connection.execute(
        "UPDATE send_batches SET state = 'failed', claimed_by = NULL "
        "WHERE state IN ('pending', 'sending')"
    )

    stage.edition = load_seed.next_edition(stage.chance, stage.edition)

    await load_seed.write_edition(
        connection,
        stage.chance,
        stage.edition,
        published_at=top - timedelta(hours=2),
        is_draft=not has_edition,
    )

    # As autovacuum leaves the tables at night: nothing is open when it counts.
    await connection.execute("VACUUM (ANALYZE)")
    await connection.execute("CHECKPOINT")
    jitter_minutes = stage.plan.jitter_minutes if is_limited else 1
    folder = stage.plan.folder / name
    folder.mkdir(parents=True)

    processes = Processes(
        folder,
        _environments(
            stage,
            workers=workers,
            jitter_minutes=jitter_minutes,
            is_limited=is_limited,
        ),
        provider_port=stage.provider_port,
    )

    share = min(1.0, 2_500 / stage.plan.readers)
    await stage.server.sample_statements(share)

    await stage.clock.move_to(
        top - timedelta(minutes=settings.CANARY_LEAD_MINUTES, seconds=5)
    )

    return Morning(
        stage=stage,
        name=name,
        top=top,
        jitter_minutes=jitter_minutes,
        edition=stage.edition,
        processes=processes,
        record=Record(processes.record),
        due=await _due_readers(connection, top=top, jitter_minutes=jitter_minutes),
        connection=connection,
        sampler=Sampler(stage.server, processes),
        statement_share=share,
    )


async def start_workers(morning: Morning, *provider: str, workers: int) -> None:
    say(f"{morning.name}: {len(morning.due)} readers are due, {workers} workers")
    await morning.processes.start_provider(*provider)

    for number in range(1, workers + 1):
        await morning.processes.start(f"deliver-{number}")

    await morning.sampler.start()


async def wait_for(
    morning: Morning,
    condition: Callable[[], Awaitable[bool]],
    *,
    what: str,
    poll_seconds: float = 1.0,
) -> bool:
    started = time.monotonic()
    said = started

    while not await condition():
        now = time.monotonic()

        if now - started > morning.stage.plan.patience_seconds:
            morning.failures.append(f"gave up waiting for {what}")

            return False

        if now - said > _REPORT_SECONDS:
            said = now
            sent = len(morning.record.digests())
            say(f"{morning.name}: {sent} digests accepted, waiting for {what}")

        await asyncio.sleep(poll_seconds)

    return True


async def until_canaries_are_done(morning: Morning) -> None:
    async def are_done() -> bool:
        return len(morning.record.digests()) >= morning.canaries and (
            await morning.is_true(_NOTHING_OPEN)
        )

    await wait_for(morning, are_done, what="the canary readers")


async def skip_to(morning: Morning, moment: datetime) -> None:
    async def is_quiet() -> bool:
        return await morning.is_true(_NOTHING_HELD)

    if morning.stage.clock.now() < moment and await wait_for(
        morning, is_quiet, what="a quiet moment", poll_seconds=0.2
    ):
        await morning.stage.clock.move_to(moment)


async def until_share(morning: Morning, share: float) -> None:
    async def is_reached() -> bool:
        return len(morning.record.digests()) >= share * len(morning.due)

    await wait_for(morning, is_reached, what=f"{share:.0%} of them", poll_seconds=0.1)


async def are_all_queued(morning: Morning) -> bool:
    """Of those who are still readers."""

    return bool(
        await morning.connection.fetchval(
            "SELECT NOT EXISTS (SELECT 1 FROM users u WHERE u.status = 'active' "
            "AND u.email LIKE 'due-%' AND NOT EXISTS (SELECT 1 FROM deliveries d "
            "WHERE d.user_id = u.id AND d.local_date >= $1 AND d.created_at >= $2))",
            (morning.top - timedelta(days=1)).date().isoformat(),
            to_iso(morning.top - timedelta(hours=1)),
        )
    )


async def until_done(morning: Morning) -> None:
    async def is_done() -> bool:
        return await morning.is_true(_NOTHING_OPEN) and await are_all_queued(morning)

    await wait_for(morning, is_done, what="the last digest")
    await asyncio.sleep(_SETTLE_SECONDS)


async def peak(morning: Morning) -> None:
    """The canary readers, and then everybody else until nothing is left to do."""

    await until_canaries_are_done(morning)
    await skip_to(morning, morning.top - timedelta(seconds=2))
    await until_done(morning)
