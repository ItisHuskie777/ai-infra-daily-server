import hashlib
import hmac
import secrets

_BYTES = 32
# Of the text: base64 without padding.
LENGTH = 43


def new() -> str:
    """256 random bits. Only the digest of it is ever stored."""

    return secrets.token_urlsafe(_BYTES)


def is_equal(one: str, other: str) -> bool:
    return hmac.compare_digest(one.encode(), other.encode())


def digest(token: str) -> str:
    """A plain hash is enough: nobody can guess the token it was made from."""

    return hashlib.sha256(token.encode()).hexdigest()
