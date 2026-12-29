from app import keys
from app.keys import Keyrings

_LENGTH = 16


def pseudonym(keyrings: Keyrings, email: str) -> str:
    """What a log record says in place of an address: equal for equal addresses, and
    meaningless without the key."""

    return keys.mac(keyrings.log[0], email)[:_LENGTH]
