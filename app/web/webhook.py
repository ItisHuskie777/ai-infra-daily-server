# NOTE: The events of the mail provider, signed the way Svix signs them.
#
# https://docs.svix.com/receiving/verifying-payloads/how-manual (read 2026-12-25): the
# signature is the base64 HMAC-SHA-256 of `<svix-id>.<svix-timestamp>.<raw body>` under
# the base64-decoded part of the secret after `whsec_`; the header lists several,
# separated by spaces, each with its version (`v1,`); a timestamp more than five minutes
# away is refused. The fields of an event are those of
# https://resend.com/docs/webhooks/emails/bounced and its neighbours.

import base64
import binascii
import hashlib
import hmac
from collections.abc import Sequence
from datetime import datetime
from typing import override

import pydantic

from app import keys
from app import logging
from app import metrics
from app import settings
from app.repositories.email_events import EmailEventType
from app.repositories.suppressions import SuppressionReason
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web import privacy
from app.web.context import WebContext

logger = logging.get_logger(__name__)

_PREFIX = "whsec_"
_VERSION = "v1"
_TOLERANCE_SECONDS = 300
_MAX_ID_LENGTH = 200
_TYPES = {
    "email.sent": EmailEventType.SENT,
    "email.delivered": EmailEventType.DELIVERED,
    "email.delivery_delayed": EmailEventType.DELAYED,
    "email.complained": EmailEventType.COMPLAINT,
    "email.failed": EmailEventType.FAILED,
    # The provider has the address on its own list, after a hard bounce or a complaint.
    "email.suppressed": EmailEventType.HARD_BOUNCE,
}
_METRIC_NAMES = {
    EmailEventType.DELIVERED: "delivered",
    EmailEventType.HARD_BOUNCE: "bounced_hard",
    EmailEventType.SOFT_BOUNCE: "bounced_soft",
    EmailEventType.COMPLAINT: "complained",
}


class WebhookError(ServiceError):
    BAD_SIGNATURE = "bad_signature"
    STALE = "stale"
    MALFORMED = "malformed"

    @override
    def service(self) -> str:
        return "webhook"


class _Bounce(pydantic.BaseModel):
    type: str = ""


class _Data(pydantic.BaseModel):
    email_id: str = ""
    to: tuple[str, ...] = ()
    bounce: _Bounce = _Bounce()


class _Event(pydantic.BaseModel):
    """Unlike the models of the service it lets unknown fields pass, since the provider
    adds some."""

    type: str
    data: _Data = _Data()


def key_of(secret: str) -> bytes | None:
    """None for a secret that is not in the provider's format."""

    if not secret.startswith(_PREFIX):
        return None

    try:
        return base64.b64decode(secret.removeprefix(_PREFIX), validate=True)
    except binascii.Error:
        # NOTE: The base64 module has no non-raising decoder.
        return None


def _is_signed(content: bytes, signatures: str, secrets: Sequence[str]) -> bool:
    expected = [
        base64.b64encode(hmac.digest(key, content, hashlib.sha256))
        for secret in secrets
        if (key := key_of(secret)) is not None
    ]

    offered = [
        signature.encode()
        for version, _, signature in (
            entry.partition(",") for entry in signatures.split(" ")
        )
        if version == _VERSION
    ]

    found = [hmac.compare_digest(one, other) for one in expected for other in offered]

    return any(found)


def verify(
    body: bytes,
    *,
    message_id: str,
    timestamp: str,
    signatures: str,
    secrets: Sequence[str],
    now: datetime,
) -> WebhookError | None:
    # NOTE: The headers become part of what is signed, so their form is checked first.
    if (
        not 0 < len(message_id) <= _MAX_ID_LENGTH
        or not message_id.isascii()
        or not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12)
    ):
        return WebhookError.BAD_SIGNATURE

    content = f"{message_id}.{timestamp}.".encode() + body

    if not _is_signed(content, signatures, secrets):
        return WebhookError.BAD_SIGNATURE

    if abs(now.timestamp() - int(timestamp)) > _TOLERANCE_SECONDS:
        return WebhookError.STALE

    return None


def _parsed(body: bytes) -> _Event | None:
    try:
        return _Event.model_validate_json(body)
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None


def _type_of(event: _Event) -> EmailEventType | None:
    if event.type == "email.bounced":
        # The other types are `Transient` and `Undetermined`, which may pass.
        return (
            EmailEventType.HARD_BOUNCE
            if event.data.bounce.type == "Permanent"
            else EmailEventType.SOFT_BOUNCE
        )

    return _TYPES.get(event.type)


async def _suppress(
    ctx: WebContext, email: str, user: User | None, reason: SuppressionReason
) -> None:
    await ctx.suppressions.add(keys.mac(ctx.keys.email[0], email), reason)

    if user is not None:
        await ctx.users.change_status(
            user.id, UserStatus.UNSUBSCRIBED, only_from=(UserStatus.ACTIVE,)
        )

        await ctx.deliveries.cancel_open(user.id)

    logger.info(
        "Address suppressed.",
        extra={
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "reason": reason.value,
        },
    )


async def _act(
    ctx: WebContext, email: str, user: User | None, type_: EmailEventType
) -> None:
    match type_:
        case EmailEventType.HARD_BOUNCE:
            await _suppress(ctx, email, user, SuppressionReason.HARD_BOUNCE)
        case EmailEventType.COMPLAINT:
            await _suppress(ctx, email, user, SuppressionReason.COMPLAINT)
        case EmailEventType.SOFT_BOUNCE if user is not None:
            count = await ctx.users.count_soft_bounce(user.id)

            if count >= settings.SOFT_BOUNCE_LIMIT:
                await _suppress(ctx, email, user, SuppressionReason.SOFT_BOUNCE)
        case EmailEventType.DELIVERED if user is not None:
            await ctx.users.clear_soft_bounces(user.id)
        case _:
            pass


async def _record(
    ctx: WebContext,
    *,
    message_id: str,
    event: _Event,
    email: str,
    type_: EmailEventType,
) -> bool:
    async with ctx.database.atomic():
        user = await ctx.users.find_by_email(email)

        if user is not None:
            # Two events about one reader take their turns, and deletion waits.
            user = await ctx.users.lock(user.id)

        is_new = await ctx.email_events.add(
            ctx.ids.new(),
            provider_event_id=message_id,
            user_id=None if user is None else user.id,
            delivery_id=None
            if user is None
            else await ctx.deliveries.find_by_message(
                event.data.email_id, user_id=user.id
            ),
            message_id=event.data.email_id or None,
            type_=type_,
        )

        if is_new:
            await _act(ctx, email, user, type_)

    return is_new


async def receive(
    ctx: WebContext, body: bytes, *, message_id: str, timestamp: str, signatures: str
) -> OnSuccess[None]:
    """An event that came before is accepted again, so that the provider stops sending
    it, and changes nothing."""

    refused = verify(
        body,
        message_id=message_id,
        timestamp=timestamp,
        signatures=signatures,
        secrets=settings.RESEND_WEBHOOK_SECRETS,
        now=ctx.clock.now(),
    )

    if refused is not None:
        logger.warning("Webhook refused.", extra={"reason": refused.value})

        return refused

    event = _parsed(body)

    if event is None:
        logger.warning(
            "Webhook refused.", extra={"reason": WebhookError.MALFORMED.value}
        )

        return WebhookError.MALFORMED

    type_ = _type_of(event)
    email = keys.normalise_email(event.data.to[0]) if len(event.data.to) == 1 else None

    # NOTE: Every message of the service has one recipient. Other events, such as an
    # opened mail, are not asked for and mean nothing here.
    if type_ is None or email is None or is_error(email):
        logger.info("Webhook event ignored.")

        return None

    is_new = await _record(
        ctx, message_id=message_id, event=event, email=email, type_=type_
    )

    if is_new:
        metrics.EMAIL_EVENTS.increment(type=_METRIC_NAMES.get(type_, metrics.OTHER))

    logger.info(
        "Webhook event recorded.", extra={"type": type_.value, "is_new": is_new}
    )

    return None
