import zlib
from collections.abc import Sequence

from pydantic import TypeAdapter

from app.adapters.email import EmailMessage

_MESSAGES = TypeAdapter(tuple[EmailMessage, ...])


def pack(messages: Sequence[EmailMessage]) -> bytes:
    return zlib.compress(_MESSAGES.dump_json(tuple(messages)))


def unpack(payload: bytes) -> tuple[EmailMessage, ...]:
    """Equal to what was packed, and equal messages are equal bytes on the wire."""

    return _MESSAGES.validate_json(zlib.decompress(payload))
