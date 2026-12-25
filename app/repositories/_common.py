import json
from collections.abc import Iterator
from collections.abc import Sequence
from typing import override

from app.result import ServiceError
from app.timestamps import from_iso  # noqa: F401  # For the repositories.
from app.timestamps import to_iso  # noqa: F401


class StoreError(ServiceError):
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"

    @override
    def service(self) -> str:
        return "store"


def to_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def from_json(value: object) -> object:
    return json.loads(str(value))


def placeholders(count: int) -> str:
    return ",".join("?" * count)


# SQLite refuses a statement with more bound values than its build allows: 999 in
# older builds, 32,766 since 3.32. A list of ids is asked for in pieces of this size.
QUERY_CHUNK = 500


def chunks[T](values: Sequence[T]) -> Iterator[Sequence[T]]:
    """`values` in pieces of at most `QUERY_CHUNK`, in order."""

    for start in range(0, len(values), QUERY_CHUNK):
        yield values[start : start + QUERY_CHUNK]


def state_in(*states: str) -> str:
    """The condition on `state` for a statement that finds its rows by a key.

    NOTE: The operator hides the column from the planner on purpose. Written plainly,
    the condition matches the index of open rows, which is empty whenever statistics
    are taken at a quiet hour. PostgreSQL then reads that whole index for every row
    looked up, at the time of day when it is longest."""

    listed = ", ".join(f"'{state}'" for state in states)

    return f"state || '' IN ({listed})"


_LIST_SIZES = (1, 10, 50, QUERY_CHUNK)


def id_lists(ids: Sequence[str]) -> Iterator[tuple[str, ...]]:
    """`ids` in pieces whose lengths come from a few fixed sizes, each filled up with
    its last id. PostgreSQL prepares and keeps one plan for each text of a statement,
    and a list of any length would be a new text for every length."""

    for chunk in chunks(ids):
        size = next(size for size in _LIST_SIZES if size >= len(chunk))
        yield (*chunk, *[chunk[-1]] * (size - len(chunk)))
