from app import metrics
from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.postgres import PostgresDatabase

# The exit codes of every command. argparse itself exits with USAGE.
OK = 0
FAILED = 1
USAGE = 2
CONFIGURATION = 3


def not_implemented(command: str) -> int:
    print(f"aid {command}: not implemented yet")

    return FAILED


def open_database() -> ImplementsDatabase:
    """A new database object each time: one belongs to the event loop that uses it. The
    pool metrics of the process are those of the last one."""

    database = PostgresDatabase(
        settings.DATABASE_URL,
        pool_min=settings.DATABASE_POOL_MIN,
        pool_max=settings.DATABASE_POOL_MAX,
    )

    metrics.DB_POOL_SIZE.read_from(lambda: database.open_connections)
    metrics.DB_POOL_IN_USE.read_from(lambda: database.connections_in_use)

    return database
