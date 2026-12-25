import traceback
from pathlib import Path

from app import keys
from app.keys import Keyrings

_LENGTH = 16


def pseudonym(keyrings: Keyrings, email: str) -> str:
    """What a log record says in place of an address: equal for equal addresses, and
    meaningless without the key."""
    return keys.mac(keyrings.log[0], email)[:_LENGTH]


def describe(error: BaseException) -> dict[str, object]:
    """What a log record may say of an unexpected exception. Its message is left out: a
    database quotes the row it refuses, and with it an address."""
    frames = traceback.extract_tb(error.__traceback__)

    return {
        "error": type(error).__name__,
        "frames": [
            f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
            for frame in frames
        ],
    }
