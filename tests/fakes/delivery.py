"""A delivery worker over a real database with readers and editions in it, on either
engine, at a time the test chooses."""

import asyncio
import json
from collections.abc import Callable
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import override

import pytest

from app import keys
from app import metrics
from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.database import SqliteDatabase
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.adapters.email import ImplementsEmail
from app.adapters.email import SentBatch
from app.adapters.ids import TimeOrderedIds
from app.adapters.postgres import PostgresDatabase
from app.delivery._common import DeliveryContext
from app.delivery._common import Timings
from app.delivery._common import create_context
from app.delivery.digests import DigestLoop
from app.delivery.enqueue import Enqueuer
from app.delivery.sending import Sender
from app.edition_signals import EntrySignals
from app.models import DigestSection
from app.models import EntryView
from app.models import ItemKind
from app.models import Language
from app.models import ReaderLanguage
from app.outbox_payload import OutboxPayload
from app.repositories.system_flags import SystemFlag
from app.timestamps import to_iso
from tests.fakes.clock import SteppingClock
from tests.fakes.email import RecordingEmail

# A Monday in winter, eight in the morning in London.
MORNING = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
DATE = "2026-12-07"
QUICK = Timings(
    claim=180,
    batch=180,
    tick=0.05,
    idle=0.01,
    figures=0.05,
    sweep=0,
    after_failure=0.01,
    stop=20,
)
SECTIONS = tuple(DigestSection)

# Lets a test choose the time of the server. Everything in the service reads it through
# these functions, in every process.
_MOVABLE_CLOCK = (
    "CREATE TABLE test_clock (ahead DOUBLE PRECISION NOT NULL)",
    "INSERT INTO test_clock VALUES (0)",
    "GRANT SELECT ON test_clock TO PUBLIC",
    """CREATE OR REPLACE FUNCTION app_now_plus(seconds DOUBLE PRECISION) RETURNS TEXT
    LANGUAGE sql STABLE RETURN to_char(
      (statement_timestamp() + make_interval(
        secs => seconds + (SELECT ahead FROM test_clock)
      )) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')""",
)


def keyrings() -> keys.Keyrings:
    return keys.create_keyrings(
        secret_keys=settings.SECRET_KEYS, email_hmac_keys=settings.EMAIL_HMAC_KEYS
    )


def signals(
    index: int,
    *,
    published_at: datetime,
    relevance: float | None = None,
    kinds: dict[str, ItemKind] | None = None,
    source: str | None = None,
    text: str = "",
) -> EntrySignals:
    return EntrySignals(
        relevance=0.9 - index % 600 * 0.0005 if relevance is None else relevance,
        source_weights={source or f"source-{index}": 1.0},
        coverage_factor=1.0,
        substance_factor=1.0,
        published_at=published_at - timedelta(hours=1),
        item_kinds=kinds or {f"item-{index}": ItemKind.MEDIA},
        keywords_text=text or f"story {index}",
        individual_voice=False,
        lead_source_id=source or f"source-{index}",
    )


class DeliveryWorld:
    def __init__(
        self,
        database: ImplementsDatabase,
        *,
        clock: SteppingClock | None = None,
        connect: Callable[[], ImplementsDatabase] | None = None,
    ) -> None:
        self.database = database
        # What the workers use: on PostgreSQL, with the rights of their role.
        self.served = database
        self.email = RecordingEmail()
        self._clock = clock
        self._connect = connect
        self._opened: list[ImplementsDatabase] = []

    async def prepare(self) -> None:
        if self._clock is None:
            for statement in _MOVABLE_CLOCK:
                await self.database.execute(statement)

        await self.set_time(MORNING)

    async def close(self) -> None:
        for database in self._opened:
            await database.close()

    async def set_time(self, moment: datetime) -> None:
        if self._clock is not None:
            self._clock.set(moment)

            return

        ahead = (moment - datetime.now(UTC)).total_seconds()
        await self.database.execute("UPDATE test_clock SET ahead = ?", (ahead,))

    async def advance(self, **step: float) -> None:
        await self.set_time(await self.database.now() + timedelta(**step))

    def context(
        self,
        worker: str = "worker",
        *,
        email: ImplementsEmail | None = None,
        database: ImplementsDatabase | None = None,
        timings: Timings = QUICK,
    ) -> DeliveryContext:
        return create_context(
            worker=worker,
            database=database or self.served,
            email=email or self.email,
            ids=TimeOrderedIds(),
            keyrings=keyrings(),
            timings=timings,
        )

    def rival(self, worker: str) -> DeliveryContext:
        """Another process, as far as the server can tell."""

        assert self._connect is not None
        database = self._connect()
        self._opened.append(database)

        return self.context(worker, database=database)

    async def add_user(
        self,
        id: str,
        *,
        timezone: str = "Europe/London",
        hour: int = 8,
        status: str = "active",
        canary: bool = False,
        style: str = "balanced",
        interests: dict[str, object] | None = None,
        jitter: int = 0,
    ) -> str:
        now = await self.database.now()

        await self.database.execute(
            "INSERT INTO users (id, email, status, timezone, delivery_hour, "
            "digest_style, interests_json, canary, jitter_slot, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                id,
                f"{id}@example.org",
                status,
                timezone,
                hour,
                style,
                json.dumps(interests or {}),
                int(canary),
                jitter,
                to_iso(now),
                to_iso(now),
            ),
        )

        return id

    async def add_users(self, count: int) -> list[str]:
        return [await self.add_user(f"user-{index:04}") for index in range(count)]

    async def add_edition(
        self,
        id: str = "edition",
        *,
        age: timedelta = timedelta(minutes=45),
        hold: timedelta = timedelta(minutes=30),
        entries: int = 21,
        first: int = 0,
        state: str = "published",
        custom: Sequence[EntrySignals] | None = None,
        pairs: Sequence[tuple[str, str]] = (),
        view_json: str | None = None,
    ) -> str:
        """`first` is the number of the first story, so two editions can share some."""

        # A worker that is already running must not see half of it.
        async with self.database.atomic():
            published_at = await self.database.now() - age

            await self.database.execute(
                "INSERT INTO editions (id, run_id, state, created_at, published_at, "
                "released_at, entry_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    id,
                    f"run-{id}",
                    state,
                    to_iso(published_at),
                    to_iso(published_at),
                    to_iso(published_at + hold),
                    entries,
                ),
            )

            chosen = list(custom or ()) or [
                signals(index, published_at=published_at)
                for index in range(first, first + entries)
            ]

            for rank, entry in enumerate(chosen):
                await self._add_entry(id, first + rank, entry, view_json=view_json)

            await self.database.execute_many(
                "INSERT INTO edition_pairs (edition_id, event_a, event_b) "
                "VALUES (?, ?, ?)",
                [(id, *pair) for pair in pairs],
            )

        return id

    async def _add_entry(
        self, edition_id: str, index: int, entry: EntrySignals, *, view_json: str | None
    ) -> None:
        headline = f"Story {index}"
        event_id = f"event-{index}"
        now = to_iso(await self.database.now())

        view = EntryView(
            title=headline,
            summary=f"What happened in story {index}.",
            language=Language.EN,
            url=f"https://example.org/stories/{index}",
            domain="example.org",
        )

        item_ids = sorted(entry.item_kinds)
        signature = "+".join(item_ids)

        await self.database.execute(
            "INSERT INTO events (id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
            (event_id, headline, now, now),
        )

        await self.database.execute(
            "INSERT INTO event_summaries (event_id, signature, headline, summary, "
            "language, payload_json, item_ids_json, item_kinds_json, topics_json, "
            "title_key, created_at) VALUES (?, ?, ?, 'x', 'en', '{}', ?, '{}', '[]', "
            "?, ?) ON CONFLICT (event_id, signature) DO NOTHING",
            (event_id, signature, headline, json.dumps(item_ids), f"story{index}", now),
        )

        await self.database.execute(
            "INSERT INTO edition_entries (edition_id, event_id, signature, "
            "summary_signature, section, rank, score, topics_json, item_ids_json, "
            "signals_json, view_json, title_key) "
            "VALUES (?, ?, ?, ?, ?, ?, 0.5, ?, ?, ?, ?, ?)",
            (
                edition_id,
                event_id,
                signature,
                signature,
                SECTIONS[index % len(SECTIONS)].value,
                index,
                json.dumps(["models" if index % 2 else "agents"]),
                json.dumps(item_ids),
                entry.model_dump_json(),
                view.model_dump_json() if view_json is None else view_json,
                f"story{index}",
            ),
        )

    async def pause(self, *, is_set: bool = True) -> None:
        await self.context().flags.change(
            SystemFlag.DELIVERY_PAUSED, is_set=is_set, actor="operator"
        )

    async def add_mail(
        self,
        id: str,
        *,
        kind: str = "login",
        minutes: float = 15,
        code: str = "",
        language: ReaderLanguage = ReaderLanguage.EN,
    ) -> None:
        now = await self.database.now()
        expires_at = now + timedelta(minutes=minutes)

        payload = OutboxPayload(
            url=f"https://digest.example.org/{kind}?token={id}",
            expires_at=expires_at,
            code=code,
            language=language,
        )

        await self.database.execute(
            "INSERT INTO outbox (id, kind, email, payload_json, state, available_at, "
            "expires_at, created_at) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)",
            (
                id,
                kind,
                f"{id}@example.org",
                payload.model_dump_json(),
                to_iso(now),
                to_iso(expires_at),
                to_iso(now),
            ),
        )

    async def enqueue(self) -> int:
        return await Enqueuer(self.context()).tick()

    async def deliver(self, ctx: DeliveryContext | None = None) -> DigestLoop:
        """One worker until it finds nothing more to do now."""

        loop = DigestLoop(ctx or self.context(), asyncio.Event())
        await drain(loop)

        return loop

    async def morning(self) -> DigestLoop:
        await self.enqueue()

        return await self.deliver()

    async def states(self) -> dict[str, str]:
        rows = await self.database.fetch_all("SELECT id, state FROM deliveries")

        return {str(row["id"]): str(row["state"]) for row in rows}

    async def delivery(self, user_id: str, date: str = DATE) -> dict[str, object]:
        row = await self.database.fetch_one(
            "SELECT * FROM deliveries WHERE id = ?", (f"{user_id}:{date}",)
        )

        assert row is not None

        return dict(row)

    async def batches(self) -> list[dict[str, object]]:
        rows = await self.database.fetch_all(
            "SELECT * FROM send_batches ORDER BY created_at, id"
        )

        return [dict(row) for row in rows]

    @property
    def recipients(self) -> list[str]:
        """Everybody who got a message, by the provider's record."""

        return sorted(
            address.partition("@")[0] for address in self.email.batches.recipients
        )


class PickyEmail(RecordingEmail):
    """A provider that refuses a batch with one of the given addresses in it."""

    __slots__ = ("_code", "_refused")

    def __init__(self, *refused: str, code: str | None = "validation_error") -> None:
        super().__init__()
        self._refused = {f"{name}@example.org" for name in refused}
        self._code = code

    @override
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        if not self._refused.isdisjoint(message.to for message in messages):
            return BatchFailure(
                error=EmailError.PERMANENT_BATCH, status=422, code=self._code
            )

        return await super().send_batch(messages, idempotency_key=idempotency_key)


def counted(metric: str, **labels: str) -> float:
    """The value of a counter as a scraper reads it now."""

    inside = ",".join(f'{name}="{value}"' for name, value in sorted(labels.items()))
    prefix = f"{metric}{{{inside}}} " if labels else f"{metric} "

    return sum(
        float(line.removeprefix(prefix))
        for line in metrics.render().decode().splitlines()
        if line.startswith(prefix)
    )


def lose_outcomes(patched: pytest.MonkeyPatch) -> None:
    """Every request goes out, and the worker dies before it stores the answer."""

    async def dying(*_: object) -> bool:
        return bool(1 / 0)

    patched.setattr(Sender, "_store", dying)


async def drain(loop: DigestLoop) -> None:
    while True:
        was_busy = await loop.step()
        await loop.finish()

        if not was_busy:
            return


async def create_world(
    connect: Callable[[], ImplementsDatabase] | None, *, path: str = ""
) -> DeliveryWorld:
    """On PostgreSQL with `connect`, and else on a SQLite file."""

    if connect is not None:
        world = DeliveryWorld(connect(), connect=connect)
    else:
        clock = SteppingClock(MORNING)
        world = DeliveryWorld(SqliteDatabase(path, clock=clock), clock=clock)

    await world.prepare()

    return world


def postgres(address: str) -> Callable[[], ImplementsDatabase]:
    return lambda: PostgresDatabase(address, pool_max=5)
