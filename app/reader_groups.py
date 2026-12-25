import hashlib

# Each is a minute after the delivery hour, modulo `DELIVERY_JITTER_MINUTES`.
_JITTER_SLOTS = 60


def canary_bound(percent: float) -> str:
    """The share of the readers who get an edition first, as the text below which the
    end of an id has to be: ids are UUIDs of version 7, whose last digits are random,
    and the end taken is four hexadecimal digits. The empty text is below all of them
    and "g" above."""

    limit = round(percent / 100 * 0x1_0000)

    if limit == 0:
        return ""

    return "g" if limit > 0xFFFF else f"{limit:04x}"


def jitter_slot(user_id: str) -> int:
    digest = hashlib.sha256(user_id.encode()).digest()

    return int.from_bytes(digest[:8]) % _JITTER_SLOTS
