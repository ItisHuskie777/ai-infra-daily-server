from datetime import timedelta
from enum import StrEnum

from app import keys
from app import links
from app import logging
from app import reader_groups
from app import settings
from app.outbox_payload import OutboxPayload
from app.repositories.login_tokens import LoginPurpose
from app.repositories.outbox_queue import OutboxKind
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.web import privacy
from app.web import tokens
from app.web.context import WebContext

logger = logging.get_logger(__name__)

# What a reader agrees to at sign-up. A change of the text needs a new version, which is
# stored with every consent.
CONSENT_TEXT_VERSION = "2026-12"
CONSENT_TEXT = (
    "By signing up you agree to receive one email a day with a digest of AI news. "
    "The email shows what you see in it: your answers to its questions are stored to "
    "choose later stories. You can stop at any time with the link in every email."
)
TOKEN_LIFETIME = timedelta(minutes=15)
# An unsubscribe link does not expire, but a mail that is an hour late helps nobody.
_UNSUBSCRIBE_MAIL_LIFETIME = timedelta(hours=1)
_ALL_MAIL = "all-mail"
# No user has this id, so a statement about it runs and changes nothing.
_NOBODY = "00000000-0000-0000-0000-000000000000"


class MailReason(StrEnum):
    SIGN_UP = "sign_up"
    LOGIN = "login"
    UNSUBSCRIBE = "unsubscribe"


# The mail for each reason and state. Where there is none here, nothing is sent.
_KINDS = {
    (MailReason.SIGN_UP, UserStatus.PENDING): OutboxKind.CONFIRM,
    (MailReason.SIGN_UP, UserStatus.UNSUBSCRIBED): OutboxKind.CONFIRM,
    (MailReason.SIGN_UP, UserStatus.ACTIVE): OutboxKind.LOGIN,
    (MailReason.LOGIN, UserStatus.PENDING): OutboxKind.CONFIRM,
    (MailReason.LOGIN, UserStatus.UNSUBSCRIBED): OutboxKind.LOGIN,
    (MailReason.LOGIN, UserStatus.ACTIVE): OutboxKind.LOGIN,
    (MailReason.UNSUBSCRIBE, UserStatus.ACTIVE): OutboxKind.UNSUBSCRIBE,
}


def _kind(
    reason: MailReason, user: User | None, *, is_suppressed: bool
) -> OutboxKind | None:
    if user is None or is_suppressed:
        return None

    return _KINDS.get((reason, user.status))


async def _count(ctx: WebContext, bucket: str, amount: int) -> int:
    window = ctx.clock.now().replace(minute=0, second=0, microsecond=0)

    return await ctx.rate_limits.add(
        keys.mac(ctx.keys.rate_limit[0], bucket), window=window, amount=amount
    )


async def _add_login_mail(
    ctx: WebContext, user_id: str, *, email: str, kind: OutboxKind, nonce: str
) -> None:
    token = tokens.new()
    purpose = LoginPurpose.CONFIRM if kind is OutboxKind.CONFIRM else LoginPurpose.LOGIN

    await ctx.login_tokens.replace(
        user_id,
        token_hash=tokens.digest(token),
        nonce_hash=tokens.digest(nonce),
        email_hmac=keys.mac(ctx.keys.email[0], email),
        purpose=purpose,
        lifetime=TOKEN_LIFETIME,
    )

    await ctx.outbox.add(
        ctx.ids.new(),
        user_id=user_id,
        kind=kind,
        payload=OutboxPayload(
            url=f"{settings.PUBLIC_BASE_URL}/confirm?token={token}",
            expires_at=ctx.clock.now() + TOKEN_LIFETIME,
        ),
        lifetime=TOKEN_LIFETIME,
    )


async def add_confirmation(ctx: WebContext, user_id: str, *, email: str) -> None:
    """For an account that an operator made. Nobody asked for the link in a browser, so
    there is no nonce, and the link works in any browser that has not just asked for one
    of its own. MUST be called in an `atomic` block that has locked the user."""

    await _add_login_mail(ctx, user_id, email=email, kind=OutboxKind.CONFIRM, nonce="")


async def _add_unsubscribe_mail(ctx: WebContext, user_id: str) -> None:
    token = links.sign_unsubscribe(ctx.keys.link[0], user_id)

    await ctx.outbox.add(
        ctx.ids.new(),
        user_id=user_id,
        kind=OutboxKind.UNSUBSCRIBE,
        payload=OutboxPayload(
            url=f"{settings.PUBLIC_BASE_URL}/unsubscribe?token={token}",
            expires_at=ctx.clock.now() + _UNSUBSCRIBE_MAIL_LIFETIME,
        ),
        lifetime=_UNSUBSCRIBE_MAIL_LIFETIME,
    )


async def request(
    ctx: WebContext, *, reason: MailReason, email: str, ip: str, nonce: str
) -> None:
    """Queues the mail an address asked for. `email` MUST be normalised.

    The caller learns nothing, and neither does whoever measures the time: for one
    reason the same statements run in the same order for every address, in one
    transaction that always writes. Where there is no mail to send they are about a user
    who does not exist."""

    async with ctx.database.atomic():
        # First, since it makes requests about one address wait for each other.
        asked = await _count(ctx, f"address:{email}", 1)

        if reason is MailReason.SIGN_UP:
            user_id = ctx.ids.new()

            await ctx.users.add_pending(
                user_id,
                email=email,
                timezone=settings.DEFAULT_TIMEZONE,
                delivery_hour=settings.DEFAULT_DELIVERY_HOUR,
                jitter_slot=reader_groups.jitter_slot(user_id),
            )

        found = await ctx.users.find_by_email(email)
        # NOTE: Whatever changes the rows of a user locks the user first. A deletion at
        # the same moment would otherwise wait for this and be waited for.
        user = await ctx.users.lock(_NOBODY if found is None else found.id)

        is_suppressed = await ctx.suppressions.is_suppressed(
            keys.macs(ctx.keys.email, email)
        )

        kind = _kind(reason, user, is_suppressed=is_suppressed)

        if asked > settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR:
            kind = None

        sent = await _count(ctx, _ALL_MAIL, 0 if kind is None else 1)

        is_queued = (
            user is not None
            and kind is not None
            and sent <= settings.SIGNUP_MAILS_PER_HOUR
        )

        user_id = user.id if user is not None and is_queued else _NOBODY

        if reason is MailReason.SIGN_UP:
            await ctx.consents.request(
                ctx.ids.new(),
                user_id=user_id if kind is OutboxKind.CONFIRM else _NOBODY,
                text_version=CONSENT_TEXT_VERSION,
                ip=ip,
            )

        if reason is MailReason.UNSUBSCRIBE:
            await _add_unsubscribe_mail(ctx, user_id)
        else:
            await _add_login_mail(
                ctx, user_id, email=email, kind=kind or OutboxKind.LOGIN, nonce=nonce
            )

    # NOTE: Only the first mail over the limit, so a flood does not fill the log too.
    if kind is not None and sent == settings.SIGNUP_MAILS_PER_HOUR + 1:
        logger.warning(
            "Hourly limit of account mail reached.",
            extra={"limit": settings.SIGNUP_MAILS_PER_HOUR},
        )

    logger.info(
        "Account mail requested.",
        extra={
            "reason": reason,
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "is_queued": is_queued,
        },
    )
