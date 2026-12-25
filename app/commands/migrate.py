import argparse

from app import settings
from app.commands import _common
from app.result import is_error


async def run(args: argparse.Namespace) -> int:
    """Safe to start twice at once: the second waits and finds nothing left to do."""

    database = _common.open_database()

    try:
        applied = await database.migrate(
            settings.MIGRATIONS_DIRECTORY / database.dialect.name
        )
    finally:
        await database.close()

    if is_error(applied):
        print(f"aid migrate: {applied}")

        return _common.FAILED

    print(f"applied: {', '.join(applied) or 'nothing, the schema is current'}")

    return _common.OK
