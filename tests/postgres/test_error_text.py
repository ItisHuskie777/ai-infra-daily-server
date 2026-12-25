"""What a refused statement leaves in the log. The server quotes the row, and a row can
hold an address."""

import asyncio
import json
import logging as stdlib_logging
import sys
from collections.abc import Awaitable
from collections.abc import Callable

import pytest

from app import logging
from app.adapters.postgres import PostgresDatabase

pytestmark = pytest.mark.postgres

_ANN = "ann@example.org"


async def _add_user(
    database: PostgresDatabase, user_id: str, *, status: str = "pending", hour: object
) -> None:
    await database.execute(
        "INSERT INTO users (id, email, status, timezone, delivery_hour, digest_style, "
        "jitter_slot, created_at, updated_at) "
        "VALUES (?, ?, ?, 'UTC', ?, 'balanced', 0, app_now(), app_now())",
        (user_id, _ANN, status, hour),
    )


async def _logged(action: Callable[[], Awaitable[None]]) -> str:
    """The exception as every process writes it, in one line of the log."""

    record = stdlib_logging.LogRecord(
        "app.test", stdlib_logging.ERROR, "file.py", 1, "It failed.", (), None
    )

    try:
        await action()
    except Exception:
        record.exc_info = sys.exc_info()

    assert record.exc_info is not None

    return str(json.loads(logging._JsonFormatter().format(record))["exception"])


class TestErrorText:
    async def test_a_duplicate_names_the_constraint_and_not_the_address(
        self, database: PostgresDatabase
    ) -> None:
        await _add_user(database, "a", hour=8)

        text = await _logged(lambda: _add_user(database, "b", hour=8))

        assert _ANN not in text
        assert "UniqueViolationError: [not shown]" in text
        assert "constraint_name=users_email_key" in text
        assert "in _add_user" in text

    async def test_a_refused_row_is_not_quoted(
        self, database: PostgresDatabase
    ) -> None:
        text = await _logged(
            lambda: _add_user(database, "a", status="nonsense", hour=8)
        )

        assert "nonsense" not in text
        assert "constraint_name=users_status_check" in text

    async def test_an_argument_of_the_wrong_type_is_not_quoted(
        self, database: PostgresDatabase
    ) -> None:
        text = await _logged(lambda: _add_user(database, "a", hour=_ANN))

        assert _ANN not in text
        assert "DataError: [not shown]" in text

    async def test_it_holds_for_a_cause_and_for_a_group_of_tasks(
        self, database: PostgresDatabase
    ) -> None:
        """The worker runs its loops in a group."""

        await _add_user(database, "a", hour=8)

        async def chained() -> None:
            try:
                await _add_user(database, "b", hour=8)
            except Exception:
                _ = {}["handler"]

        async def grouped() -> None:
            async with asyncio.TaskGroup() as group:
                group.create_task(chained())

        text = await _logged(grouped)

        assert _ANN not in text
        assert "constraint_name=users_email_key" in text
        assert "KeyError: 'handler'" in text
