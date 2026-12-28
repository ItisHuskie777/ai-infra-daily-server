import hashlib
import hmac
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from enum import StrEnum
from typing import override

from app.result import OnSuccess
from app.result import ServiceError

_HASH = hashlib.sha256
_HASH_LENGTH = 32
# Separates these keys from any other use of the same secret. Changing it invalidates
# every link in every email already sent and every stored address hash.
_SALT = b"ai-infra-daily/v4"
_KEY_ID = b"key-id"
_KEY_ID_LENGTH = 8
_MAX_ADDRESS_LENGTH = 254
_MAX_LOCAL_LENGTH = 64
_SPECIALS = frozenset('()<>[]:;,@\\"')
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class KeyPurpose(StrEnum):
    LINK = "link"
    CSRF = "csrf"
    EMAIL_HMAC = "email-hmac"
    RATE_LIMIT = "rate-limit"
    LOG_HMAC = "log-hmac"


class AddressError(ServiceError):
    INVALID = "invalid"

    @override
    def service(self) -> str:
        return "address"


@dataclass(frozen=True, slots=True)
class DerivedKey:
    """`id` names the key inside a token, so it is public; it says nothing about the
    secret. The key itself stays out of `repr`, which ends up in logs."""

    id: str
    value: bytes = field(repr=False)


type Keyring = tuple[DerivedKey, ...]


@dataclass(frozen=True, slots=True)
class Keyrings:
    """The keys of one process. The first key of a ring is used for new values and
    every key is accepted. A ring is empty where the command has no such secret."""

    link: Keyring = ()
    csrf: Keyring = ()
    rate_limit: Keyring = ()
    log: Keyring = ()
    email: Keyring = ()


def hkdf(secret: bytes, *, salt: bytes, info: bytes, length: int) -> bytes:
    """HKDF with SHA-256 (RFC 5869)."""

    pseudorandom = hmac.digest(salt or bytes(_HASH_LENGTH), secret, _HASH)
    block = b""
    output = b""
    counter = 1

    while len(output) < length:
        block = hmac.digest(pseudorandom, block + info + bytes([counter]), _HASH)
        output += block
        counter += 1

    return output[:length]


def derive(secret: str, purpose: KeyPurpose) -> DerivedKey:
    """The key id is derived from the secret alone, so reordering or extending the list
    of secrets does not change it."""

    raw = secret.encode()

    return DerivedKey(
        id=hkdf(raw, salt=_SALT, info=_KEY_ID, length=_KEY_ID_LENGTH // 2).hex(),
        value=hkdf(raw, salt=_SALT, info=purpose.value.encode(), length=_HASH_LENGTH),
    )


def keyring(secrets: Sequence[str], purpose: KeyPurpose) -> Keyring:
    return tuple(derive(secret, purpose) for secret in secrets)


def create_keyrings(
    *, secret_keys: Sequence[str], email_hmac_keys: Sequence[str]
) -> Keyrings:
    return Keyrings(
        link=keyring(secret_keys, KeyPurpose.LINK),
        csrf=keyring(secret_keys, KeyPurpose.CSRF),
        rate_limit=keyring(secret_keys, KeyPurpose.RATE_LIMIT),
        log=keyring(secret_keys, KeyPurpose.LOG_HMAC),
        email=keyring(email_hmac_keys, KeyPurpose.EMAIL_HMAC),
    )


def find(ring: Keyring, key_id: str) -> DerivedKey | None:
    return next((key for key in ring if key.id == key_id), None)


def mac(key: DerivedKey, message: str) -> str:
    """For an address, `message` MUST be what `normalise_email` returned."""

    return hmac.new(key.value, message.encode(), _HASH).hexdigest()


def macs(ring: Keyring, message: str) -> tuple[str, ...]:
    """What `mac` gives under every key, for a lookup: the row may have been written
    before the last rotation."""

    return tuple(mac(key, message) for key in ring)


def mac_matches(ring: Keyring, message: str, candidate: str) -> bool:
    """Compares with every key, without stopping at the first match."""

    found = [
        hmac.compare_digest(expected.encode(), candidate.encode())
        for expected in macs(ring, message)
    ]

    return any(found)


def _is_plain(text: str) -> bool:
    """No white space, control, format (bidirectional marks, joiners), private-use,
    surrogate or unassigned characters."""

    return all(unicodedata.category(character)[0] not in "CZ" for character in text)


def _ascii_domain(domain: str) -> str | None:
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        # NOTE: The codec has no non-raising form; such a name cannot be looked up.
        return None


def _is_domain(domain: str) -> bool:
    labels = domain.split(".")

    return (
        len(labels) >= 2
        and all(_LABEL.fullmatch(label) is not None for label in labels)
        and not labels[-1].isdigit()
    )


def _is_local_part(local: str) -> bool:
    # NOTE: A domain has an ASCII form and this has none. Few providers take another
    # one, and a stranger could have them refuse mail after mail of ours.
    return (
        local.isascii()
        and 0 < len(local) <= _MAX_LOCAL_LENGTH
        and _SPECIALS.isdisjoint(local)
        and "" not in local.split(".")
    )


def _folded(text: str) -> str:
    # NOTE: Lower-casing can leave a sequence that NFKC composes again, so it runs on
    # both sides; the result is then the same for every spelling of the address.
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).lower())


def normalise_email(text: str) -> OnSuccess[str]:
    """The one spelling of an address that is stored, compared, hashed and mailed."""

    trimmed = text.strip(" ")

    # NOTE: The limit is checked before the text is worked on, since anyone can post it.
    if len(trimmed) > _MAX_ADDRESS_LENGTH or not _is_plain(trimmed):
        return AddressError.INVALID

    address = _folded(trimmed)
    local, _, unicode_domain = address.rpartition("@")

    if not _is_plain(address) or not _is_local_part(local):
        return AddressError.INVALID

    domain = _ascii_domain(unicode_domain)

    if domain is None or not _is_domain(domain):
        return AddressError.INVALID

    normalised = f"{local}@{domain}"

    if len(normalised.encode()) > _MAX_ADDRESS_LENGTH:
        return AddressError.INVALID

    return normalised
