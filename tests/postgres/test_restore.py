"""The SQL of `docs/privacy.md` for a restored backup, run as it stands there."""

import re
from pathlib import Path

import asyncpg
import pytest

from app.adapters.postgres import PostgresDatabase
from tests.fakes import rows
from tests.fakes import stores

pytestmark = pytest.mark.postgres

_PAGE = Path(__file__).resolve().parents[2] / "docs" / "privacy.md"


def _statements() -> list[str]:
    """The role for the export, the export, the pause and the replay."""

    section = _PAGE.read_text().partition("## Restoring a backup")[2]

    return re.findall(r"```sql\n(.*?)```", section, re.DOTALL)


async def test_the_role_of_the_export_reads_the_departures_and_nothing_else(
    postgres_server: str, postgres_url: str
) -> None:
    role = stores.new_name()
    make, export, _, _ = _statements()
    owner = await asyncpg.connect(postgres_url)
    await owner.execute(make.replace("aid_departures", role))
    name = postgres_url.rpartition("/")[2]
    job = await asyncpg.connect(stores.address_of(postgres_server, name, role=role))

    await job.execute(export)

    for sql in ("SELECT email FROM users", "DELETE FROM suppressions"):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await job.execute(sql)

    await job.close()
    await owner.execute(f"DROP OWNED BY {role}; DROP ROLE {role}")
    await owner.close()


async def test_a_replay_takes_over_every_departure_since_the_backup(
    postgres_url: str, database: PostgresDatabase
) -> None:
    for name in ("deleted", "unsubscribed", "stays"):
        await rows.add(database, "users", id=name)

    for name, reason, expires_at in (
        ("held then", "soft_bounce", rows.ago(days=-1)),
        ("bounced then", "hard_bounce", None),
        ("bounced only then", "hard_bounce", None),
    ):
        await rows.add(
            database,
            "suppressions",
            email_hmac=name,
            reason=reason,
            expires_at=expires_at,
        )

    owner = await asyncpg.connect(postgres_url)

    await owner.execute(
        "CREATE TEMP TABLE departures (id TEXT, status TEXT);"
        "CREATE TEMP TABLE suppressed "
        "(email_hmac TEXT, reason TEXT, created_at TEXT);"
        "INSERT INTO departures VALUES "
        "('deleted', 'deleted'), ('unsubscribed', 'unsubscribed');"
        "INSERT INTO suppressed VALUES ('held then', 'complaint', 'x'), "
        "('bounced then', 'complaint', 'x'), ('new', 'hard_bounce', 'x'), "
        # The exports of several days name an address more than once.
        "('new', 'hard_bounce', 'x')"
    )

    _, _, pause, replay = _statements()
    await owner.execute(pause)
    await owner.execute(replay)
    await owner.close()

    assert await database.fetch_all("SELECT id, status FROM users ORDER BY id") == [
        {"id": "stays", "status": "active"},
        {"id": "unsubscribed", "status": "unsubscribed"},
    ]

    assert await database.fetch_all(
        "SELECT email_hmac AS name, reason, expires_at FROM suppressions ORDER BY 1"
    ) == [
        {"name": "bounced only then", "reason": "hard_bounce", "expires_at": None},
        {"name": "bounced then", "reason": "complaint", "expires_at": None},
        {"name": "held then", "reason": "complaint", "expires_at": None},
        {"name": "new", "reason": "hard_bounce", "expires_at": None},
    ]
