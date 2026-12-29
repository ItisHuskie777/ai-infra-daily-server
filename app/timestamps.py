from datetime import UTC
from datetime import datetime

_ISO_UTC = "%Y-%m-%dT%H:%M:%S.%fZ"


def to_iso(value: datetime) -> str:
    """UTC with a fixed width, so stored timestamps order correctly as text. The SQL
    function `app_now()` gives the same format on both engines."""

    return value.astimezone(UTC).strftime(_ISO_UTC)


def from_iso(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


def readable(value: object) -> datetime | None:
    """For a time that another process has worked out: PostgreSQL knows years that
    Python does not."""

    try:
        return from_iso(value)
    except ValueError:
        return None
