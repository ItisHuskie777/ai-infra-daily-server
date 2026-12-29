"""Databases with the 4.0 schema for the tests, on either engine.

A SQLite database is a new file. A PostgreSQL one is a copy of a template that is
migrated once in a test session, which takes some tens of milliseconds. The server is
the one of `TEST_DATABASE_URL`, which CI sets, or a private one started for the
session."""

import os
import uuid
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

import asyncpg

from app.adapters.database import ImplementsDatabase
from app.result import is_error
from scripts import local_postgres

MIGRATIONS = Path(__file__).resolve().parent.parent.parent / "migrations"

type OpenDatabase = Callable[[], ImplementsDatabase]


@contextmanager
def server() -> Iterator[str]:
    given = os.environ.get("TEST_DATABASE_URL")

    if given is not None:
        yield given

        return

    with local_postgres.running() as address:
        yield address


def address_of(server_url: str, database: str, *, role: str | None = None) -> str:
    query = "" if role is None else f"role={role}"

    return urlunsplit(urlsplit(server_url)._replace(path=f"/{database}", query=query))


def new_name() -> str:
    return f"aid_test_{uuid.uuid4().hex}"


async def run(server_url: str, statement: str) -> None:
    connection = await asyncpg.connect(server_url)

    try:
        await connection.execute(statement)
    finally:
        await connection.close()


async def login_as(server_url: str, database: str, role: str) -> str:
    """An address with a login of the role itself. With `address_of` the session is that
    of a superuser who took the role on."""

    await run(server_url, f"ALTER ROLE {role} LOGIN PASSWORD 'canary'")
    parts = urlsplit(server_url)

    return urlunsplit(
        parts._replace(
            netloc=f"{role}:canary@{parts.hostname}:{parts.port}", path=f"/{database}"
        )
    )


async def create(server_url: str, name: str, *, options: str) -> None:
    await run(server_url, f"CREATE DATABASE {name} {options}")


async def drop(server_url: str, name: str) -> None:
    await run(server_url, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


async def migrate(database: ImplementsDatabase) -> None:
    """Applies the 4.0 schema of the engine and closes the database."""

    applied = await database.migrate(MIGRATIONS / database.dialect.name)
    assert not is_error(applied)
    await database.close()
