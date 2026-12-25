import traceback
from pathlib import Path

from app import keys
from app.keys import Keyrings

_LENGTH = 16


def pseudonym(keyrings: Keyrings, email: str) -> str:
    """What a log record says in place of an address: equal for equal addresses, and
    meaningless without the key."""

    return keys.mac(keyrings.log[0], email)[:_LENGTH]


def frames(error: BaseException) -> list[str]:
    """Where an unexpected exception was raised. A log record has this and the class,
    and not the message: a database quotes the row it refuses, and with it an
    address."""

    return [
        f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
        for frame in traceback.extract_tb(error.__traceback__)
    ]
