import base64
import binascii
import hashlib
import hmac
import json
import re
from datetime import UTC
from datetime import datetime
from typing import override

from pydantic import Field
from pydantic import ValidationError

from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

_BASE64URL = re.compile(r"^[A-Za-z0-9_-]*$")


class FeedbackTokenError(ServiceError):
    MALFORMED = "malformed"
    BAD_SIGNATURE = "bad_signature"
    EXPIRED = "expired"
    WRONG_SCOPE = "wrong_scope"
    NOT_CONFIGURED = "not_configured"

    @override
    def service(self) -> str:
        return "feedback_token"


class FeedbackClaims(Model):
    digest_id: str
    expires_at: datetime


# The last second of year 9999, the latest moment a datetime can hold.
_MAX_EXPIRY = 253_402_300_799


class _Payload(Model):
    digest_id: str = Field(min_length=1)
    # NOTE: A larger value cannot be turned into a datetime, so it is not a token.
    exp: int = Field(gt=0, le=_MAX_EXPIRY)
    scope: str = Field(min_length=1)


def _part(value: str | None) -> str:
    """One field of a scope. The fields are joined with ":", so a ":" inside a field
    is written as an escape; two different actions then never share a scope."""

    return (value or "").replace("%", "%25").replace(":", "%3A")


def feedback_scope(
    signal: str, event_id: str | None, source_id: str | None, item_id: str | None
) -> str:
    """What one feedback link may do: one signal on one event, source and item."""

    return ":".join(
        [
            "feedback",
            *(_part(value) for value in (signal, event_id, source_id, item_id)),
        ]
    )


def quiz_scope(question: str, answer: str) -> str:
    return f"quiz:{_part(question)}:{_part(answer)}"


def _to_base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _from_base64url(text: str) -> bytes | None:
    if _BASE64URL.match(text) is None or len(text) % 4 == 1:
        return None

    padded = text + "=" * (-len(text) % 4)

    try:
        decoded = base64.urlsafe_b64decode(padded)
    except binascii.Error:
        # NOTE: The base64 module has no non-raising decoder; a rejected body is a
        # malformed token.
        return None

    # NOTE: The last character of an unpadded encoding carries spare bits that the
    # decoder ignores, so several texts decode to the same bytes. Only the spelling
    # `sign` writes is a token; otherwise a changed token would still verify.
    return decoded if _to_base64url(decoded) == text else None


def _signature(secret: str, body: str) -> bytes:
    return hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()


def _parse_payload(data: bytes) -> _Payload | None:
    try:
        return _Payload.model_validate_json(data)
    except ValidationError:
        # NOTE: Pydantic signals an invalid document by raising; the token is malformed.
        return None


def sign(secret: str, *, digest_id: str, expires_at: datetime, scope: str) -> str:
    """Each link carries its own token, bound to the one action it performs, so a
    forwarded or scanned link cannot be replayed for anything else."""

    payload = {
        "digest_id": digest_id,
        "exp": int(expires_at.timestamp()),
        "scope": scope,
    }

    body = _to_base64url(json.dumps(payload, separators=(",", ":")).encode())
    signature = _to_base64url(_signature(secret, body))

    return f"{body}.{signature}"


def _signed_payload(secret: str, token: str) -> OnSuccess[_Payload]:
    body, separator, signature_text = token.partition(".")

    if separator == "" or body == "" or "." in signature_text:
        return FeedbackTokenError.MALFORMED

    body_bytes = _from_base64url(body)
    signature = _from_base64url(signature_text)

    if body_bytes is None or signature is None:
        return FeedbackTokenError.MALFORMED

    if not hmac.compare_digest(_signature(secret, body), signature):
        return FeedbackTokenError.BAD_SIGNATURE

    payload = _parse_payload(body_bytes)

    return FeedbackTokenError.MALFORMED if payload is None else payload


def verify(
    secret: str, token: str, *, now: datetime, scope: str
) -> OnSuccess[FeedbackClaims]:
    # NOTE: An empty secret would let anyone sign tokens; it means links are disabled.
    if secret == "":  # nosec B105
        return FeedbackTokenError.NOT_CONFIGURED

    payload = _signed_payload(secret, token)

    if is_error(payload):
        return payload

    expires_at = datetime.fromtimestamp(payload.exp, tz=UTC)

    if expires_at <= now:
        return FeedbackTokenError.EXPIRED

    if not hmac.compare_digest(payload.scope.encode(), scope.encode()):
        return FeedbackTokenError.WRONG_SCOPE

    return FeedbackClaims(digest_id=payload.digest_id, expires_at=expires_at)
