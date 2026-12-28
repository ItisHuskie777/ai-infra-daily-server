import hmac
import re
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime
from typing import Literal
from typing import NamedTuple
from typing import override

import pydantic
from joserfc import jws
from joserfc.errors import JoseError
from joserfc.jwk import ECKey
from joserfc.jwk import RSAKey
from joserfc.jws import CompactSignature
from joserfc.jws import JWSRegistry
from pydantic import ConfigDict
from pydantic import Field

from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

type KeyType = Literal["RSA", "EC"]

# What a token may be signed with, and the kind of key each takes. None is symmetric:
# with one of those, whoever knows the public key could sign.
_KEY_TYPES: Mapping[str, KeyType] = {"RS256": "RSA", "PS256": "RSA", "ES256": "EC"}
_MIN_RSA_BITS = 2_048
# How far the clocks of the two sides may be apart.
_LEEWAY_SECONDS = 60
# OpenID Connect Core, section 2: at most 255 ASCII characters.
_SUBJECT = re.compile(r"[\x20-\x7e]{1,255}")
_GOOGLE = "https://accounts.google.com"


class IdTokenError(ServiceError):
    MALFORMED = "malformed"
    ALGORITHM = "algorithm"
    UNKNOWN_KEY = "unknown_key"
    SIGNATURE = "signature"
    ISSUER = "issuer"
    AUDIENCE = "audience"
    EXPIRED = "expired"
    NOT_YET_VALID = "not_yet_valid"
    NONCE = "nonce"
    SUBJECT = "subject"

    @override
    def service(self) -> str:
        return "id_token"


class KeyName(NamedTuple):
    id: str
    type: KeyType


class SigningKey(NamedTuple):
    value: RSAKey | ECKey
    # The only algorithm the provider uses it with, where it says so.
    algorithm: str | None


type SigningKeys = Mapping[KeyName, SigningKey]


class Claims(Model):
    """What a checked token says. `issuer` is the one of the configuration."""

    issuer: str
    subject: str
    # When the person last proved who they are. None when the token does not say.
    authenticated_at: datetime | None
    email: str | None
    # As the provider wrote it, since each has its own way to say or leave out these.
    email_verified: object
    # Of Microsoft: whether the domain of the address belongs to the tenant.
    is_domain_verified: object
    # Of Google: the organisation that the account belongs to.
    hosted_domain: object
    # Of Microsoft: where the user is at home.
    tenant: object
    home_provider: object
    account_kind: object


class _Payload(Model):
    model_config = ConfigDict(extra="ignore", strict=True, allow_inf_nan=False)

    iss: str
    sub: str
    aud: str | tuple[str, ...]
    exp: float
    iat: float
    nbf: float | None = None
    azp: str | None = None
    nonce: str = ""
    auth_time: object = None
    email: object = None
    email_verified: object = None
    xms_edov: object = None
    hd: object = None
    tid: object = None
    idp: object = None
    acct: object = None


class _KeySet(Model):
    model_config = ConfigDict(extra="ignore")

    keys: tuple[dict[str, object], ...]


class _PublishedKey(Model):
    """The parts that are used. Private ones and symmetric keys are never read."""

    model_config = ConfigDict(extra="ignore")

    kty: KeyType
    kid: str = Field(min_length=1)
    use: Literal["sig"] = "sig"
    alg: str | None = None
    n: str = ""
    e: str = ""
    crv: str = ""
    x: str = ""
    y: str = ""


def _signing_key(published: Mapping[str, object]) -> tuple[KeyName, SigningKey] | None:
    """None for a key that signs no token here."""

    try:
        found = _PublishedKey.model_validate(published)

        value = (
            RSAKey.import_key({"kty": "RSA", "n": found.n, "e": found.e})
            if found.kty == "RSA"
            else ECKey.import_key(
                {"kty": "EC", "crv": found.crv, "x": found.x, "y": found.y}
            )
        )

        is_weak = (
            isinstance(value, RSAKey) and value.public_key.key_size < _MIN_RSA_BITS
        )
    except JoseError, ValueError:
        # NOTE: Neither library has a way to read a key that does not raise.
        return None

    if is_weak or (found.kty == "EC" and found.crv != "P-256"):
        return None

    return KeyName(found.kid, found.kty), SigningKey(value, found.alg)


def read_keys(document: bytes) -> SigningKeys | None:
    """The keys of a set that can sign a token, or None when it is no set. One key that
    cannot be read does not cost the others."""

    try:
        published = _KeySet.model_validate_json(document).keys
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None

    return dict(found for key in published if (found := _signing_key(key)) is not None)


def _signature_of(token: str) -> CompactSignature | None:
    try:
        return jws.extract_compact(token.encode())
    except JoseError, ValueError, RecursionError:
        # NOTE: The library reports a malformed token by raising.
        return None


def key_name(token: str) -> OnSuccess[KeyName]:
    """Which key the token says it is signed with. Nothing of it is proven yet."""

    signature = _signature_of(token)

    if signature is None:
        return IdTokenError.MALFORMED

    header = signature.headers()
    algorithm, key_id = header.get("alg"), header.get("kid")

    if not isinstance(algorithm, str) or algorithm not in _KEY_TYPES:
        return IdTokenError.ALGORITHM

    if not isinstance(key_id, str):
        return IdTokenError.UNKNOWN_KEY

    return KeyName(key_id, _KEY_TYPES[algorithm])


def _signed_payload(token: str, keys: SigningKeys) -> OnSuccess[bytes]:
    name = key_name(token)

    if is_error(name):
        return name

    key = keys.get(name)
    signature = _signature_of(token)

    if key is None or signature is None:
        return IdTokenError.UNKNOWN_KEY

    if key.algorithm not in {None, signature.headers()["alg"]}:
        return IdTokenError.ALGORITHM

    try:
        is_signed = jws.validate_compact(
            signature,
            key.value,
            registry=JWSRegistry(
                algorithms=list(_KEY_TYPES), strict_check_header=False
            ),
        )
    except JoseError, ValueError:
        # NOTE: A header that asks for what the library does not know ends here.
        return IdTokenError.SIGNATURE

    payload = signature.payload

    return payload if is_signed and payload is not None else IdTokenError.SIGNATURE


def _issuers(issuer: str) -> frozenset[str]:
    # Google says that its tokens may leave out the scheme.
    return frozenset(
        {issuer, issuer.removeprefix("https://")} if issuer == _GOOGLE else {issuer}
    )


def _is_for(payload: _Payload, client_id: str) -> bool:
    """A token for several clients has to say that this one asked for it."""

    audiences = (payload.aud,) if isinstance(payload.aud, str) else payload.aud

    if client_id not in audiences or payload.azp not in {None, client_id}:
        return False

    return len(audiences) == 1 or payload.azp == client_id


def _broken_rule(
    payload: _Payload, *, issuer: str, client_id: str, nonce: str, time: float
) -> IdTokenError | None:
    rules = {
        IdTokenError.ISSUER: payload.iss in _issuers(issuer),
        IdTokenError.AUDIENCE: _is_for(payload, client_id),
        IdTokenError.EXPIRED: time < payload.exp + _LEEWAY_SECONDS,
        IdTokenError.NOT_YET_VALID: max(payload.iat, payload.nbf or 0)
        <= time + _LEEWAY_SECONDS,
        IdTokenError.NONCE: nonce != ""
        and hmac.compare_digest(payload.nonce.encode(), nonce.encode()),
        IdTokenError.SUBJECT: _SUBJECT.fullmatch(payload.sub) is not None,
    }

    return next((error for error, is_kept in rules.items() if not is_kept), None)


def _authenticated_at(payload: _Payload, now: datetime) -> datetime | None:
    given = payload.auth_time

    if isinstance(given, bool) or not isinstance(given, int | float) or given < 0:
        return None

    # The clocks may differ, and a time to come would stay recent for longer.
    return datetime.fromtimestamp(min(given, now.timestamp()), tz=UTC)


def verify(
    token: str,
    keys: SigningKeys,
    *,
    issuer: str,
    client_id: str,
    nonce: str,
    now: datetime,
) -> OnSuccess[Claims]:
    """The checks of OpenID Connect Core, section 3.1.3.7. The age of a token is not
    limited by `iat`, which Microsoft describes as the time of the login: the nonce,
    which is minutes old, says that the token was made for this login."""

    signed = _signed_payload(token, keys)

    if is_error(signed):
        return signed

    try:
        payload = _Payload.model_validate_json(signed)
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return IdTokenError.MALFORMED

    broken = _broken_rule(
        payload, issuer=issuer, client_id=client_id, nonce=nonce, time=now.timestamp()
    )

    if broken is not None:
        return broken

    return Claims(
        issuer=issuer,
        subject=payload.sub,
        authenticated_at=_authenticated_at(payload, now),
        email=payload.email if isinstance(payload.email, str) else None,
        email_verified=payload.email_verified,
        is_domain_verified=payload.xms_edov,
        hosted_domain=payload.hd,
        tenant=payload.tid,
        home_provider=payload.idp,
        account_kind=payload.acct,
    )
