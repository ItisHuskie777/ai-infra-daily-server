from datetime import timedelta
from enum import StrEnum
from typing import override

from app import keys
from app import links
from app import logging
from app import settings
from app.outbox_payload import OutboxPayload
from app.repositories.login_tokens import LoginPurpose
from app.repositories.outbox_queue import OutboxKind
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.web import privacy
from app.web import tokens
from app.web.client_address import network_of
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
# No user has this id, so a statement about it runs and changes nothing.
_NOBODY = "00000000-0000-0000-0000-000000000000"


class MailReason(StrEnum):
    SIGN_UP = "sign_up"
    LOGIN = "login"
    UNSUBSCRIBE = "unsubscribe"


class AccountMailError(ServiceError):
    # It says something about the client and nothing about the address.
    TOO_MANY_ADDRESSES = "too_many_addresses"

    @override
    def service(self) -> str:
        return "account_mail"


class _Budget(StrEnum):
    """Mails are counted apart by what they are for, so that a flood of one kind leaves
    the others alone."""

    SIGN_UP = "sign_up"
    LOGIN = "login"
    # Logins from a browser that has been logged in to the same address before. Only its
    # owner can spend this, whatever strangers ask for in their name.
    KNOWN_BROWSER = "known_browser"
    UNSUBSCRIBE = "unsubscribe"


# The counts a request touches, in the order in which it locks them.
_COUNTED = {
    _Budget.SIGN_UP: (_Budget.SIGN_UP,),
    _Budget.LOGIN: (_Budget.SIGN_UP, _Budget.LOGIN),
    _Budget.KNOWN_BROWSER: (_Budget.SIGN_UP, _Budget.KNOWN_BROWSER),
    _Budget.UNSUBSCRIBE: (_Budget.UNSUBSCRIBE,),
}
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


def _budget_of(reason: MailReason, *, is_known_browser: bool) -> _Budget:
    match reason:
        case MailReason.SIGN_UP:
            return _Budget.SIGN_UP
        case MailReason.UNSUBSCRIBE:
            return _Budget.UNSUBSCRIBE
        case _:
            return _Budget.KNOWN_BROWSER if is_known_browser else _Budget.LOGIN


async def _count(
    ctx: WebContext, *bucket: str, amount: int, is_daily: bool = False
) -> int:
    window = ctx.clock.now().replace(minute=0, second=0, microsecond=0)

    return await ctx.rate_limits.add(
        keys.mac(ctx.keys.rate_limit[0], "\n".join(bucket)),
        window=window.replace(hour=0) if is_daily else window,
        amount=amount,
    )


async def _is_within_all_mail(
    ctx: WebContext, budget: _Budget, *, kind: OutboxKind | None
) -> bool:
    """Counts the mail, if there is one. A login of an address that never confirmed is
    paid for as a sign-up: anybody can sign up addresses and ask for their logins."""

    paying = _Budget.SIGN_UP if kind is OutboxKind.CONFIRM else budget
    limit = settings.SIGNUP_MAILS_PER_HOUR
    sent = 0

    # NOTE: Always every count of the budget, since which one pays tells the state of
    # the address.
    for counted in _COUNTED[budget]:
        is_paying = kind is not None and counted is paying
        count = await _count(ctx, "all-mail", counted, amount=int(is_paying))
        sent = count if is_paying else sent

    # NOTE: Only the first mail over the limit, so a flood does not fill the log too.
    if sent == limit + 1:
        logger.warning(
            "Hourly limit of account mail reached.",
            extra={"budget": paying, "limit": limit},
        )

    return sent <= limit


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
    ctx: WebContext,
    *,
    reason: MailReason,
    email: str,
    ip: str,
    nonce: str,
    is_known_browser: bool = False,
) -> OnSuccess[None]:
    """Queues the mail an address asked for. `email` MUST be normalised.

    The caller learns nothing of the address, and neither does whoever measures the
    time: for one reason the same statements run in the same order for every address, in
    one transaction that always writes. Where there is no mail to send they are about a
    user who does not exist. The one error depends on what the client asked for before.
    """

    budget = _budget_of(reason, is_known_browser=is_known_browser)
    # Whoever has the proof of a known browser is the owner, from any network.
    client = f"browser of {email}" if is_known_browser else network_of(ip)

    async with ctx.database.atomic():
        asked = await _count(ctx, "address and client", budget, email, client, amount=1)
        is_asked_often = asked > settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR

        # NOTE: What one client asks for in vain does not count here, or it could use up
        # the day of the address alone. This row also makes requests about one address
        # wait for each other.
        asked_today = await _count(
            ctx, "address", budget, email, amount=int(not is_asked_often), is_daily=True
        )

        if reason is MailReason.SIGN_UP:
            await ctx.users.add_pending(
                ctx.ids.new(),
                email=email,
                timezone=settings.DEFAULT_TIMEZONE,
                delivery_hour=settings.DEFAULT_DELIVERY_HOUR,
            )

        found = await ctx.users.find_by_email(email)
        # NOTE: Whatever changes the rows of a user locks the user first. A deletion at
        # the same moment would otherwise wait for this and be waited for.
        user = await ctx.users.lock(_NOBODY if found is None else found.id)

        is_suppressed = await ctx.suppressions.is_suppressed(
            keys.macs(ctx.keys.email, email)
        )

        kind = _kind(reason, user, is_suppressed=is_suppressed)
        addresses = await _count(ctx, "client", budget, client, amount=int(asked == 1))
        is_over_client = addresses > settings.SIGNUP_ADDRESSES_PER_IP_PER_HOUR

        if (
            is_asked_often
            or asked_today > settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY
            or is_over_client
        ):
            kind = None

        is_within = await _is_within_all_mail(ctx, budget, kind=kind)
        is_queued = user is not None and kind is not None and is_within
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

    logger.info(
        "Account mail requested.",
        extra={
            "reason": reason,
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "is_queued": is_queued,
        },
    )

    return AccountMailError.TOO_MANY_ADDRESSES if is_over_client else None
