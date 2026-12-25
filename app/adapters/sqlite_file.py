import asyncio
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import override

from app.result import OnSuccess
from app.result import ServiceError


class SqliteFileError(ServiceError):
    # Not there, not a SQLite database, or without a table that was asked for.
    UNREADABLE = "unreadable"

    @override
    def service(self) -> str:
        return "sqlite_file"


class SqliteFile:
    """A database that belongs to another program and is only read. Nothing is written
    beside it either."""

    __slots__ = ("_path",)

    def __init__(self, path: Path) -> None:
        self._path = path

    async def fetch_all(
        self, statements: Sequence[str]
    ) -> OnSuccess[list[list[dict[str, object]]]]:
        """The rows of each statement, all from one state of the file."""

        return await asyncio.to_thread(self._fetch_all, statements)

    def _fetch_all(
        self, statements: Sequence[str]
    ) -> OnSuccess[list[list[dict[str, object]]]]:
        path = self._path.absolute()

        if not path.is_file():
            return SqliteFileError.UNREADABLE

        # NOTE: A file in the mode of a write-ahead log makes SQLite create two files
        # next to it, even for a reader. Without a log there is no writer and nothing to
        # catch up on, and `immutable` keeps the folder as it is.
        has_log = path.with_name(f"{path.name}-wal").exists()
        mode = "mode=ro" if has_log else "mode=ro&immutable=1"

        try:
            with closing(
                sqlite3.connect(f"{path.as_uri()}?{mode}", uri=True)
            ) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")

                return [
                    [dict(row) for row in connection.execute(statement)]
                    for statement in statements
                ]
        except sqlite3.Error:
            # NOTE: The module says in no other way that a file is not a database.
            return SqliteFileError.UNREADABLE
