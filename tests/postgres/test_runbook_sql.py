"""The queries of the runbooks, run as the person on call runs them: `aid_readonly` may
read what they name, and the columns exist."""

import re
from pathlib import Path

import pytest

from app.adapters.postgres import PostgresDatabase

pytestmark = pytest.mark.postgres

_RUNBOOKS = Path(__file__).resolve().parents[2] / "docs" / "operations" / "runbooks"
# Only the administrator of the server sees the sessions of others and changes it.
_OF_THE_SERVER = re.compile(
    r"pg_stat_|ALTER SYSTEM|pg_reload_conf|\b(CREATE|ALTER) ROLE\b"
)


def _queries() -> list[str]:
    return [
        statement.strip()
        for page in sorted(_RUNBOOKS.glob("*.md"))
        for block in re.findall(r"```sql\n(.*?)```", page.read_text(), re.DOTALL)
        for statement in block.split(";")
        if statement.strip() != "" and _OF_THE_SERVER.search(statement) is None
    ]


async def test_every_query_of_the_runbooks_works_for_the_role_that_reads(
    postgres_url: str,
) -> None:
    queries = _queries()
    database = PostgresDatabase(f"{postgres_url}?role=aid_readonly")

    for query in queries:
        await database.fetch_all(query)

    await database.close()

    assert len(queries) > 5
