"""What a stage left behind, in a form that two schedules can be compared by (S4).

`stored` reads every table of the service. `differences` names the schedules whose
observation is not that of the first one, with the choices that reproduce each."""

import os
from collections.abc import Mapping
from collections.abc import Sequence

import pytest

from app.adapters.database import ImplementsDatabase
from app.adapters.database import Row
from tests.fakes.gate import Run

type Observation = Mapping[str, object]

# The explorations that take minutes run when asked for, as the timed runs do:
# `LONG_SCHEDULES=1 uv run --env-file tests/test.env pytest -m slow -k schedules`.
long_exploration = pytest.mark.skipif(
    os.environ.get("LONG_SCHEDULES", "") == "",
    reason="takes minutes; set LONG_SCHEDULES=1 to run it",
)

# The one table whose rows carry the time of the real clock.
_NOT_COMPARED = ("schema_migrations",)


async def stored(
    database: ImplementsDatabase, *, in_order_of_storing: bool = False
) -> dict[str, list[Row]]:
    """Every row of every table, each table sorted by its key: a table is a set of
    rows, and S4 is stated over that set.

    With `in_order_of_storing` each row also carries its `rowid`, the place SQLite
    gave it, and the table is read in that order. Two schedules can store the same
    set of rows in two orders; no column shows that, and a query without a complete
    `ORDER BY` can."""

    names = await database.fetch_all(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )

    tables = [str(row["name"]) for row in names if row["name"] not in _NOT_COMPARED]

    if in_order_of_storing:
        return {
            table: await database.fetch_all(
                f"SELECT rowid AS stored_at, * FROM {table} ORDER BY rowid"
            )
            for table in tables
        }

    return {
        table: sorted(
            await database.fetch_all(f"SELECT * FROM {table}"),
            key=lambda row: repr(list(row.values())),
        )
        for table in tables
    }


def differences(runs: Sequence[Run[Observation]]) -> list[str]:
    """One line for every schedule that gave another observation than the first
    schedule did: the parts that differ and the choices that run it again."""

    first = runs[0]
    found: list[str] = []

    for run in runs[1:]:
        parts = sorted(
            part
            for part in {*first.result, *run.result}
            if first.result.get(part) != run.result.get(part)
        )

        if parts:
            found.append(
                f"Explicit({list(run.choices)}) differs from "
                f"Explicit({list(first.choices)}) in {', '.join(parts)}"
            )

    return found
