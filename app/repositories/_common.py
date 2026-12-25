import json
from collections.abc import Iterator
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from typing import override

from app.result import ServiceError

_ISO_UTC = "%Y-%m-%dT%H:%M:%S.%fZ"


class StoreError(ServiceError):
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"

    @override
    def service(self) -> str:
        return "store"


def to_iso(value: datetime) -> str:
    """UTC with a fixed width, so stored timestamps order correctly as text."""
    return value.astimezone(UTC).strftime(_ISO_UTC)


def from_iso(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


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
