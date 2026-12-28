import base64
import binascii
import hashlib
import hmac
from collections.abc import Sequence
from datetime import UTC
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
from app.web import account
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
# Faults of the mail and not of the address: another mail may get through. They count
# for the automatic pause like every bounce. See
# https://resend.com/docs/dashboard/emails/email-bounces (read 2026-12-28).
_REFUSED_CONTENT = frozenset(
    {"ContentRejected", "MessageTooLarge", "AttachmentRejected", "MessageRejected"}
)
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
    subtype: str = pydantic.Field(default="", alias="subType")


class _Data(pydantic.BaseModel):
    email_id: str = ""
    # When the provider took the mail; the field beside `type` is the time of the event.
    created_at: str = ""
    sender: str = pydantic.Field(default="", alias="from")
    to: tuple[str, ...] = ()
    bounce: _Bounce = _Bounce()


class _Event(pydantic.BaseModel):
    """https://resend.com/docs/webhooks/emails/bounced and its neighbours. Unlike the
    models of the service it lets unknown fields pass, since the provider adds some."""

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
    """The scheme of Svix, which the provider uses: see
    https://docs.svix.com/receiving/verifying-payloads/how-manual (read 2026-12-25).
    The signature is the base64 HMAC-SHA-256 of `<svix-id>.<svix-timestamp>.<raw body>`
    under the base64-decoded part of the secret after `whsec_`. The header lists
    several, separated by spaces, each with its version."""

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


def _is_refused_content(event: _Event) -> bool:
    return event.data.bounce.subtype in _REFUSED_CONTENT


def _type_of(event: _Event) -> EmailEventType | None:
    if event.type == "email.bounced":
        # The other types are `Transient` and `Undetermined`, which may pass.
        return (
            EmailEventType.HARD_BOUNCE
            if event.data.bounce.type == "Permanent" and not _is_refused_content(event)
            else EmailEventType.SOFT_BOUNCE
        )

    return _TYPES.get(event.type)


def _sent_at(event: _Event, *, now: datetime) -> datetime:
    """Without a time that can be read, the mail counts as sent now, so that the event
    is not lost to the automatic pause."""

    try:
        sent_at = datetime.fromisoformat(event.data.created_at)
    except ValueError:
        # NOTE: The datetime module has no parser that does not raise.
        return now

    return min(now, sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=UTC))


async def _suppress(
    ctx: WebContext, email: str, user: User | None, reason: SuppressionReason
) -> None:
    await ctx.suppressions.add(keys.mac(ctx.keys.email[0], email), reason)

    if user is not None:
        has_ended = await ctx.users.change_status(
            user.id, UserStatus.UNSUBSCRIBED, only_from=(UserStatus.ACTIVE,)
        )

        if has_ended:
            await ctx.audit_log.add(
                ctx.ids.new(),
                actor="provider",
                action=account.SUPPRESSED,
                target=user.id,
                detail={"reason": reason.value},
            )

        await ctx.deliveries.cancel_open(user.id)

    logger.info(
        "Address suppressed.",
        extra={
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "reason": reason.value,
        },
    )


async def _hold(ctx: WebContext, email: str) -> None:
    """A full mailbox says nothing about the wish of its owner: the subscription stays,
    and the digests go on by themselves."""

    await ctx.suppressions.hold(
        keys.mac(ctx.keys.email[0], email), days=settings.SOFT_BOUNCE_HOLD_DAYS
    )

    logger.info(
        "Address held.",
        extra={
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "days": settings.SOFT_BOUNCE_HOLD_DAYS,
        },
    )


async def _count_soft_bounce(ctx: WebContext, event: _Event, owner: User) -> None:
    # An automatic reply comes back like a bounce, and says that the mail arrived.
    if _is_refused_content(event) or await ctx.email_events.has_arrived(
        event.data.email_id
    ):
        return

    count = await ctx.users.count_soft_bounce(owner.id)

    if count >= settings.SOFT_BOUNCE_LIMIT and owner.email is not None:
        await _hold(ctx, owner.email)


async def _act(
    ctx: WebContext,
    email: str,
    type_: EmailEventType,
    *,
    event: _Event,
    users: Sequence[User],
) -> None:
    """`users` are those with the address and the reader of the mail, who can have
    another address by now. A bounce is about the address alone, and so ends no
    subscription that goes elsewhere. A complaint is about the mail, so its reader gets
    no more of it at any address."""

    owner = next((user for user in users if user.email == email), None)

    match type_:
        case EmailEventType.HARD_BOUNCE:
            await _suppress(ctx, email, owner, SuppressionReason.HARD_BOUNCE)
        case EmailEventType.COMPLAINT:
            await _suppress(ctx, email, owner, SuppressionReason.COMPLAINT)

            for user in users:
                if user is not owner and user.email is not None:
                    await _suppress(ctx, user.email, user, SuppressionReason.COMPLAINT)
        case EmailEventType.SOFT_BOUNCE if owner is not None:
            await _count_soft_bounce(ctx, event, owner)
        case EmailEventType.DELIVERED if owner is not None:
            if await ctx.users.clear_soft_bounces(owner.id):
                await ctx.suppressions.end_hold(keys.macs(ctx.keys.email, email))
        case _:
            pass


async def _lock_users(ctx: WebContext, *user_ids: str | None) -> list[User]:
    """Two events about one reader take their turns, and deletion waits. In the order of
    the ids, so that two events about the same two readers do not wait for each
    other."""

    known = sorted({user_id for user_id in user_ids if user_id is not None})
    locked = [await ctx.users.lock(user_id) for user_id in known]

    return [
        user
        for user in locked
        if user is not None and user.status is not UserStatus.DELETED
    ]


async def _record(
    ctx: WebContext,
    *,
    message_id: str,
    event: _Event,
    email: str,
    type_: EmailEventType,
) -> bool:
    mail = event.data.email_id

    async with ctx.database.atomic():
        found = await ctx.users.find_by_email(email)
        delivery = await ctx.delivery_history.find_by_message(mail)

        reader_id = (
            await ctx.email_events.find_reader(mail)
            if delivery is None
            else delivery.user_id
        )

        owner_id = None if found is None else found.id
        users = await _lock_users(ctx, owner_id, reader_id)
        known = {user.id for user in users}
        is_readers = reader_id in known

        is_new = await ctx.email_events.add(
            ctx.ids.new(),
            provider_event_id=message_id,
            user_id=reader_id
            if is_readers
            else owner_id
            if owner_id in known
            else None,
            delivery_id=delivery.id if delivery is not None and is_readers else None,
            message_id=mail or None,
            type_=type_,
            mail_sent_at=_sent_at(event, now=ctx.clock.now()),
            sender_domain=settings.domain_of(event.data.sender),
        )

        if is_new:
            await _act(ctx, email, type_, event=event, users=users)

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
