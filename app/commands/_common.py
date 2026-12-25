from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.postgres import PostgresDatabase

# The exit codes of every version 4 command. argparse itself exits with USAGE.
OK = 0
FAILED = 1
USAGE = 2
CONFIGURATION = 3


def not_implemented(command: str) -> int:
    print(f"aid {command}: not implemented yet")

    return FAILED


def open_database() -> ImplementsDatabase:
    """A new database object each time: one belongs to the event loop that uses it."""

    return PostgresDatabase(
        settings.DATABASE_URL,
        pool_min=settings.DATABASE_POOL_MIN,
        pool_max=settings.DATABASE_POOL_MAX,
    )
