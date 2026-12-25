# NOTE: Tokens of the links in an email.
#
# A token is `<claims>.<signature>`, both base64url without padding. The claims are a
# JSON object with fixed names in a fixed order, so equal claims give equal bytes, which
# the delivery needs: a retried batch has to be the same as the first. The names and
# their order are the contract; links already sent depend on them.
#
#     k  id of the signing key       d  delivery id   (not in unsubscribe)
#     p  purpose                     s  scope         (not in unsubscribe)
#     u  user id                     e  expiry, Unix  (not in unsubscribe)
#
# An unsubscribe link has no expiry and names no delivery: it has to work for as long as
# somebody keeps the email. A token proves only that this service wrote the link.
# Whether the user is active and owns the delivery is for the caller to check.

import base64
import binascii
import hashlib
import hmac
import json
import re
from datetime import UTC
from datetime import datetime
from typing import Literal
from typing import override

from pydantic import Field
from pydantic import ValidationError

from app import keys
from app.keys import DerivedKey
from app.keys import Keyring
from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

type ActionPurpose = Literal["feedback", "quiz"]

_UNSUBSCRIBE = "unsubscribe"
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
# Far above any token written here; longer input is refused before it is decoded.
_MAX_TOKEN_LENGTH = 2_048
# The last second of year 9999, the latest moment a datetime can hold.
_MAX_EXPIRY = 253_402_300_799


class LinkError(ServiceError):
    MALFORMED = "malformed"
    BAD_SIGNATURE = "bad_signature"
    WRONG_PURPOSE = "wrong_purpose"
    EXPIRED = "expired"

    @override
    def service(self) -> str:
        return "links"


class ActionClaims(Model):
    """`scope` is the one thing the link does, built with `join_scope`: signal, event id
    and source id for feedback; question and answer for a quiz. `expires_at` counts in
    whole seconds."""

    purpose: ActionPurpose
    user_id: str = Field(min_length=1)
    delivery_id: str = Field(min_length=1)
    scope: str = Field(min_length=1)
    expires_at: datetime


class _ActionPayload(Model):
    k: str
    p: ActionPurpose
    u: str = Field(min_length=1)
    d: str = Field(min_length=1)
    s: str = Field(min_length=1)
    e: int = Field(gt=0, le=_MAX_EXPIRY, strict=True)


class _UnsubscribePayload(Model):
    k: str
    p: Literal["unsubscribe"]
    u: str = Field(min_length=1)


class _Header(Model):
    """The part of every payload that says how to read the rest."""

    k: str
    p: Literal["feedback", "quiz", "unsubscribe"]


def join_scope(*parts: str) -> str:
    """A ":" inside a part is escaped, so two different actions never share a scope."""

    return ":".join(part.replace("%", "%25").replace(":", "%3A") for part in parts)


def split_scope(scope: str) -> tuple[str, ...]:
    return tuple(
        part.replace("%3A", ":").replace("%25", "%") for part in scope.split(":")
    )


def _to_base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _from_base64url(text: str) -> bytes | None:
    if _BASE64URL.fullmatch(text) is None or len(text) % 4 == 1:
        return None

    try:
        decoded = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error:
        # NOTE: The base64 module has no non-raising decoder.
        return None

    # NOTE: The last character can carry spare bits that the decoder ignores. Only the
    # spelling written here is a token, so one token has one text.
    return decoded if _to_base64url(decoded) == text else None


def _encoded(payload: Model) -> bytes:
    return json.dumps(payload.model_dump(), separators=(",", ":")).encode()


def _signature(key: DerivedKey, body: str) -> bytes:
    return hmac.digest(key.value, body.encode(), hashlib.sha256)


def _sign(key: DerivedKey, payload: Model) -> str:
    body = _to_base64url(_encoded(payload))

    return f"{body}.{_to_base64url(_signature(key, body))}"


def _parsed[M: Model](schema: type[M], data: bytes, *, partial: bool) -> M | None:
    try:
        return schema.model_validate_json(data, extra="ignore" if partial else None)
    except ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None


def _verified_body(ring: Keyring, token: str) -> OnSuccess[tuple[bytes, _Header]]:
    body, separator, signature_text = token.partition(".")

    if len(token) > _MAX_TOKEN_LENGTH or separator == "":
        return LinkError.MALFORMED

    data = _from_base64url(body)
    signature = _from_base64url(signature_text)

    if data is None or signature is None:
        return LinkError.MALFORMED

    header = _parsed(_Header, data, partial=True)

    if header is None:
        return LinkError.MALFORMED

    key = keys.find(ring, header.k)

    if key is None or not hmac.compare_digest(_signature(key, body), signature):
        return LinkError.BAD_SIGNATURE

    return data, header


def sign_action(key: DerivedKey, claims: ActionClaims) -> str:
    """The caller picks the key: the first of the ring, or the one a delivery was
    pinned to, which `keys.find` looks up."""

    return _sign(
        key,
        _ActionPayload(
            k=key.id,
            p=claims.purpose,
            u=claims.user_id,
            d=claims.delivery_id,
            s=claims.scope,
            e=int(claims.expires_at.timestamp()),
        ),
    )


def sign_unsubscribe(key: DerivedKey, user_id: str) -> str:
    return _sign(key, _UnsubscribePayload(k=key.id, p=_UNSUBSCRIBE, u=user_id))


def verify_action(
    ring: Keyring, token: str, *, purpose: ActionPurpose, now: datetime
) -> OnSuccess[ActionClaims]:
    verified = _verified_body(ring, token)

    if is_error(verified):
        return verified

    data, header = verified

    if header.p != purpose:
        return LinkError.WRONG_PURPOSE

    payload = _parsed(_ActionPayload, data, partial=False)

    if payload is None or _encoded(payload) != data:
        return LinkError.MALFORMED

    expires_at = datetime.fromtimestamp(payload.e, tz=UTC)

    if expires_at <= now:
        return LinkError.EXPIRED

    return ActionClaims(
        purpose=payload.p,
        user_id=payload.u,
        delivery_id=payload.d,
        scope=payload.s,
        expires_at=expires_at,
    )


def verify_unsubscribe(ring: Keyring, token: str) -> OnSuccess[str]:
    """The user id. There is no check of a delivery and no expiry."""

    verified = _verified_body(ring, token)

    if is_error(verified):
        return verified

    data, header = verified

    if header.p != _UNSUBSCRIBE:
        return LinkError.WRONG_PURPOSE

    payload = _parsed(_UnsubscribePayload, data, partial=False)

    if payload is None or _encoded(payload) != data:
        return LinkError.MALFORMED

    return payload.u
