"""How PostgreSQL finds the rows of a change when its statistics are from a quiet hour:
finished digests in them, and not one that is open."""

import json
from collections.abc import AsyncGenerator
from collections.abc import Sequence
from datetime import timedelta
from typing import override

import asyncpg
import pytest

from app.adapters import postgres
from app.adapters.database import Params
from app.adapters.database import Row
from app.adapters.postgres import PostgresDatabase
from app.repositories.deliveries import ClaimedDelivery
from app.repositories.deliveries import DeliveryPins
from app.repositories.deliveries import DeliveryRepository
from app.repositories.outbox_sending import OutboxMail
from app.repositories.outbox_sending import OutboxSendingRepository
from app.repositories.send_batches import SendBatch
from app.repositories.send_batches import SendBatchRepository
from tests.fakes.delivery import MORNING

pytestmark = pytest.mark.postgres

_OPEN = 3_000
# In a small table a scan of everything is the best plan, so the history is long.
_AS_IF_AT_NIGHT = """
ALTER TABLE deliveries SET (autovacuum_enabled = false);
ALTER TABLE send_batches SET (autovacuum_enabled = false);
ALTER TABLE outbox SET (autovacuum_enabled = false);

INSERT INTO users (id, email, status, timezone, delivery_hour, digest_style,
  jitter_slot, created_at, updated_at)
SELECT 'user-' || n, n || '@example.org', 'active', 'UTC', 8, 'brief', 0, '', ''
FROM generate_series(1, 3000) n;

INSERT INTO deliveries (id, user_id, local_date, state, available_at, due_at,
  expires_at, created_at)
SELECT 'user-' || n || ':' || day, 'user-' || n, 'day-' || day, 'sent', '', '', '', ''
FROM generate_series(1, 3000) n, generate_series(1, 60) day;

INSERT INTO send_batches (id, state, available_at, created_at)
SELECT 'old-' || n, 'sent', '', '' FROM generate_series(1, 5000) n;

INSERT INTO outbox (id, kind, email, payload_json, state, available_at, expires_at,
  created_at)
SELECT 'old-' || n, 'login', '', '', 'failed', '', '', ''
FROM generate_series(1, 5000) n;

VACUUM ANALYZE;

INSERT INTO deliveries (id, user_id, local_date, state, claimed_by, claim_epoch,
  available_at, due_at, expires_at, created_at)
SELECT 'user-' || n || ':now', 'user-' || n, 'now', 'claimed', 'worker', 1, '', '', '',
  ''
FROM generate_series(1, 3000) n;

INSERT INTO send_batches (id, state, claimed_by, claim_epoch, available_at, created_at)
SELECT 'batch-' || n, 'sending', 'worker', 1, '', '' FROM generate_series(1, 3000) n;

INSERT INTO outbox (id, kind, email, payload_json, state, claimed_by, claim_epoch,
  available_at, expires_at, created_at)
SELECT 'mail-' || n, 'login', '', '', 'sending', 'worker', 1, '', '', ''
FROM generate_series(1, 3000) n;
"""


class _Recording(PostgresDatabase):
    """Runs nothing, and keeps what it was asked."""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.asked: list[tuple[str, Params]] = []

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        self.asked.append((sql, params))

        return 1

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        self.asked.append((sql, params))

        return []


@pytest.fixture
async def connection(
    postgres_url: str,
) -> AsyncGenerator[asyncpg.Connection[asyncpg.Record]]:
    opened = await asyncpg.connect(postgres_url)

    for statement in _AS_IF_AT_NIGHT.strip().removesuffix(";").split(";\n"):
        await opened.execute(statement)

    yield opened

    await opened.close()


def _literal(value: object) -> str:
    match value:
        case None:
            return "NULL"
        case list():
            return f"ARRAY[{', '.join(_literal(one) for one in value)}]"
        case str():
            return "'" + value.replace("'", "''") + "'"
        case _:
            return str(value)


def _passed_over(node: dict[str, object]) -> int:
    """Rows that were read and thrown away, in the whole plan."""

    loops = int(str(node.get("Actual Loops", 1)))
    here = float(str(node.get("Rows Removed by Filter", 0))) * loops
    children = node.get("Plans", [])
    assert isinstance(children, list)

    return round(here) + sum(_passed_over(child) for child in children)


def _scanned(node: dict[str, object]) -> int:
    """The most rows of `deliveries` that one scan returned."""

    children = node.get("Plans", [])
    assert isinstance(children, list)

    is_scan = (
        node.get("Relation Name") == "deliveries" and node["Node Type"] != "ModifyTable"
    )

    here = float(str(node.get("Actual Rows", 0))) if is_scan else 0

    return max(round(here), *(_scanned(child) for child in children), 0)


async def _read(
    connection: asyncpg.Connection[asyncpg.Record], sql: str, params: Sequence[object]
) -> int:
    values = ", ".join(_literal(value) for value in params)
    transaction = connection.transaction()
    await transaction.start()
    await connection.execute(f"PREPARE asked AS {postgres.translate(sql)}")

    text = await connection.fetchval(
        f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE asked ({values})"
    )

    await transaction.rollback()
    await connection.execute("DEALLOCATE asked")

    return _scanned(json.loads(text)[0]["Plan"])


async def _worst(
    connection: asyncpg.Connection[asyncpg.Record], sql: str, params: Sequence[object]
) -> int:
    """With the plan for these values, and with the one kept for all values."""

    found: list[int] = []
    values = ", ".join(_literal(value) for value in params)

    for mode in ("force_custom_plan", "force_generic_plan"):
        transaction = connection.transaction()
        await transaction.start()
        await connection.execute(f"SET LOCAL plan_cache_mode = {mode}")
        await connection.execute(f"PREPARE asked AS {postgres.translate(sql)}")

        text = await connection.fetchval(
            f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE asked ({values})"
        )

        found.append(_passed_over(json.loads(text)[0]["Plan"]))
        await transaction.rollback()
        await connection.execute("DEALLOCATE asked")

    return max(found)


def _claimed(number: int) -> ClaimedDelivery:
    return ClaimedDelivery(
        id=f"user-{number}:now",
        user_id=f"user-{number}",
        local_date="now",
        claimed_by="worker",
        epoch=1,
        due_at=MORNING,
        expires_at=MORNING + timedelta(hours=6),
        pins=None,
    )


async def _change_deliveries(database: _Recording) -> None:
    repository = DeliveryRepository(database)
    many = [_claimed(number) for number in range(1, 101)]

    pins = DeliveryPins(
        edition_id="edition",
        placements_json="[]",
        subject="Story",
        link_kid="kid",
        link_expires_at=MORNING,
        render_version=1,
    )

    await repository.store_builds([(one, pins) for one in many], seconds=180)
    await repository.mark_sent("batch", {one.id: "message" for one in many})
    await repository.end(many, state="skipped", error=None)
    await repository.release(many[:7], delay_seconds=0)
    await repository.requeue(many[:1])
    await repository.put_in_batch(many, "batch")
    await DeliveryRepository(database).cancel_open("user-1")


async def _change_batches(database: _Recording) -> None:
    repository = SendBatchRepository(database)

    batch = SendBatch(
        id="batch-1",
        state="sending",
        attempts=1,
        claimed_by="worker",
        epoch=1,
        payload_sha256=None,
        payload=None,
        created_at=MORNING,
    )

    await repository.lock(batch)
    await repository.release(batch, delay_seconds=0)
    await repository.finish(batch, state="sent", error=None)


async def _change_mails(database: _Recording) -> None:
    repository = OutboxSendingRepository(database)

    mail = OutboxMail(
        id="mail-1",
        kind="login",
        email="",
        payload_json="",
        claimed_by="worker",
        epoch=1,
        attempts=1,
        expires_at=MORNING,
    )

    await repository.release(mail, delay_seconds=0)
    await repository.fail(mail)
    await repository.remove(mail)


async def test_a_change_of_one_row_never_reads_every_open_one(
    postgres_url: str, connection: asyncpg.Connection[asyncpg.Record]
) -> None:
    database = _Recording(postgres_url)
    await _change_deliveries(database)
    await _change_batches(database)
    await _change_mails(database)

    passed_over = {
        sql: await _worst(connection, sql, params) for sql, params in database.asked
    }

    assert len(passed_over) == 13
    # The other digests of one reader may be read, but not those of every reader.
    assert {sql: rows for sql, rows in passed_over.items() if rows > _OPEN / 10} == {}


async def test_a_claim_reads_the_first_in_turn_and_not_the_whole_backlog(
    postgres_url: str, connection: asyncpg.Connection[asyncpg.Record]
) -> None:
    await connection.execute(
        "UPDATE deliveries SET state = 'queued', claimed_by = NULL, "
        "expires_at = '9999' WHERE local_date = 'now'"
    )

    database = _Recording(postgres_url)

    await DeliveryRepository(database).claim(
        "worker",
        limit=100,
        seconds=180,
        max_attempts=5,
        regular_due_by=MORNING,
        canary_due_by=MORNING,
        canary_bound="",
    )

    passed_over = [
        await _worst(connection, sql, params) for sql, params in database.asked
    ]

    assert len(passed_over) == 2
    assert max(passed_over) <= _OPEN / 10

    # Read and sorted, a backlog would not show above.
    assert [await _read(connection, sql, params) for sql, params in database.asked] == [
        0,
        100,
    ]
