from datetime import datetime
from datetime import timedelta
from enum import StrEnum
from typing import override

from app import keys
from app import links
from app import logging
from app import reader_groups
from app import settings
from app.models import Model
from app.models import ReaderLanguage
from app.outbox_payload import OutboxPayload
from app.repositories.login_tokens import LoginPurpose
from app.repositories.outbox_queue import OutboxKind
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.web import login_code
from app.web import privacy
from app.web import tokens
from app.web.client_address import network_of
from app.web.context import WebContext

logger = logging.get_logger(__name__)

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


class KnownBrowser(Model):
    """What the cookie of a browser proves: that it was logged in to this account."""

    id: str
    user_id: str


class _Budget(StrEnum):
    """Mails are counted apart by what they are for, so that a flood of one kind leaves
    the others alone."""

    SIGN_UP = "sign_up"
    LOGIN = "login"
    # Logins from a browser that has been logged in to the same account before.
    # Strangers cannot spend this, whatever they ask for in the name of its owner.
    KNOWN_BROWSER = "known_browser"
    UNSUBSCRIBE = "unsubscribe"


# The counts a request touches, in the order in which it locks them.
_COUNTED = {
    MailReason.SIGN_UP: (_Budget.SIGN_UP,),
    MailReason.LOGIN: (_Budget.SIGN_UP, _Budget.LOGIN, _Budget.KNOWN_BROWSER),
    MailReason.UNSUBSCRIBE: (_Budget.UNSUBSCRIBE,),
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


def _paying(
    reason: MailReason, kind: OutboxKind | None, *, is_paid_by_browser: bool
) -> _Budget | None:
    """The budget the mail is counted in, if there is one. A login of an address that
    never confirmed is paid for as a sign-up: anybody can sign up addresses and ask for
    their logins."""

    if kind is None:
        return None

    if kind is OutboxKind.CONFIRM or reason is MailReason.SIGN_UP:
        return _Budget.SIGN_UP

    if reason is MailReason.UNSUBSCRIBE:
        return _Budget.UNSUBSCRIBE

    return _Budget.KNOWN_BROWSER if is_paid_by_browser else _Budget.LOGIN


def _bucket(ctx: WebContext, *parts: str) -> str:
    return keys.mac(ctx.keys.rate_limit[0], "\n".join(parts))


def _hour(ctx: WebContext) -> datetime:
    return ctx.clock.now().replace(minute=0, second=0, microsecond=0)


async def _count(
    ctx: WebContext, *bucket: str, amount: int, is_daily: bool = False
) -> int:
    window = _hour(ctx)

    return await ctx.rate_limits.add(
        _bucket(ctx, *bucket),
        window=window.replace(hour=0) if is_daily else window,
        amount=amount,
    )


async def _counted(ctx: WebContext, *bucket: str) -> int:
    """The count of this hour so far. It waits for nobody."""

    return await ctx.rate_limits.find(_bucket(ctx, *bucket), window=_hour(ctx))


async def _full_budgets(ctx: WebContext, reason: MailReason) -> set[_Budget]:
    limit = settings.SIGNUP_MAILS_PER_HOUR

    return {
        budget
        for budget in _COUNTED[reason]
        if await _counted(ctx, "all-mail", budget) >= limit
    }


async def _is_paid_by_browser(
    ctx: WebContext,
    *,
    email: str,
    network: str,
    browser: KnownBrowser | None,
    is_known: bool,
) -> bool:
    """Whether the browser of a reader has a mail left of its own.

    Each browser is counted by itself, so one that others use now, or a copy of its
    cookie, takes nothing from the other browsers of the reader. Every login makes a new
    proof, though, so all browsers of the address together have a limit too."""

    name = f"{email}\n{network}" if browser is None else browser.id
    a_day = settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY
    is_paid = is_known

    # NOTE: Always all three, also for a browser that proves nothing, since whether a
    # proof still holds tells whether the account still exists.
    for bucket, limit, is_daily in (
        (("browser", name), settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR, False),
        # NOTE: A name of its own, since the first hour of a day begins with the day.
        (("browser of the day", name), a_day, True),
        (("browsers of", email), a_day, False),
    ):
        count = await _count(ctx, *bucket, amount=int(is_paid), is_daily=is_daily)
        is_paid = is_paid and count <= limit

    return is_paid


async def _count_all_mail(
    ctx: WebContext, reason: MailReason, *, paying: _Budget | None
) -> set[_Budget]:
    """Counts the mail, if there is one, and returns the budgets that were spent before
    it."""

    limit = settings.SIGNUP_MAILS_PER_HOUR
    full: set[_Budget] = set()

    # NOTE: Always every count, since which one pays tells the state of the address.
    for budget in _COUNTED[reason]:
        amount = int(budget is paying)
        before = await _count(ctx, "all-mail", budget, amount=amount) - amount

        if before >= limit:
            full.add(budget)

        # NOTE: Only the first mail over the limit, so a flood does not fill the log.
        if amount == 1 and before == limit:
            logger.warning(
                "Hourly limit of account mail reached.",
                extra={"budget": budget, "limit": limit},
            )

    return full


async def _add_login_mail(
    ctx: WebContext,
    user_id: str,
    *,
    outbox_id: str,
    email: str,
    kind: OutboxKind,
    nonce: str,
    language: ReaderLanguage,
) -> None:
    token = tokens.new()
    code = login_code.new()
    purpose = LoginPurpose.CONFIRM if kind is OutboxKind.CONFIRM else LoginPurpose.LOGIN

    await ctx.login_tokens.replace(
        user_id,
        token_hash=tokens.digest(token),
        nonce_hash=tokens.digest(nonce),
        code_mac=None if nonce == "" else login_code.mac(ctx.keys, code, nonce),
        email_hmac=keys.mac(ctx.keys.email[0], email),
        purpose=purpose,
        lifetime=TOKEN_LIFETIME,
    )

    await ctx.outbox.add(
        outbox_id,
        user_id=user_id,
        kind=kind,
        payload=OutboxPayload(
            url=f"{settings.PUBLIC_BASE_URL}/confirm?token={token}",
            expires_at=ctx.clock.now() + TOKEN_LIFETIME,
            language=language,
            code="" if nonce == "" else login_code.shown(code),
        ),
        lifetime=TOKEN_LIFETIME,
    )


async def add_confirmation(
    ctx: WebContext,
    user_id: str,
    *,
    email: str,
    language: ReaderLanguage = ReaderLanguage.EN,
) -> None:
    """For an account that an operator made. Nobody asked for the link in a browser, so
    there is no nonce, and the link works in any browser that has not just asked for one
    of its own. MUST be called in an `atomic` block that has locked the user."""

    await _add_login_mail(
        ctx,
        user_id,
        outbox_id=ctx.ids.new(),
        email=email,
        kind=OutboxKind.CONFIRM,
        nonce="",
        language=language,
    )


async def _add_unsubscribe_mail(
    ctx: WebContext, user_id: str, *, outbox_id: str, language: ReaderLanguage
) -> None:
    token = links.sign_unsubscribe(ctx.keys.link[0], user_id)

    await ctx.outbox.add(
        outbox_id,
        user_id=user_id,
        kind=OutboxKind.UNSUBSCRIBE,
        payload=OutboxPayload(
            url=f"{settings.PUBLIC_BASE_URL}/unsubscribe?token={token}",
            expires_at=ctx.clock.now() + _UNSUBSCRIBE_MAIL_LIFETIME,
            language=language,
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
    browser: KnownBrowser | None = None,
    language: ReaderLanguage = ReaderLanguage.EN,
) -> OnSuccess[None]:
    """Queues the mail an address asked for. `email` MUST be normalised, and `browser`
    MUST come from a proof for that address. `language` is that of the page; who has an
    account gets the mail in their own.

    The caller learns nothing of the address, and neither does whoever measures the
    time: for one reason the same statements run in the same order for every address, in
    one transaction that always writes. Where there is no mail to send they are about a
    user who does not exist. The one error depends on what the client asked for before.

    Locks are taken in one order: the counts of the address, its user, the count of the
    client, the counts of all mail. Everybody shares the last ones, so they come after
    the mail is written, and a request that hangs before them holds up nobody else.
    """

    network = network_of(ip)
    outbox_id = ctx.ids.new()

    async with ctx.database.atomic():
        found = await ctx.users.find_by_email(email)
        full = await _full_budgets(ctx, reason)
        is_paid_by_browser = False

        if reason is MailReason.LOGIN:
            is_paid_by_browser = await _is_paid_by_browser(
                ctx,
                email=email,
                network=network,
                browser=browser,
                is_known=browser is not None
                and found is not None
                and browser.user_id == found.id
                and _Budget.KNOWN_BROWSER not in full,
            )

        # A browser whose own mails are spent is a stranger like any other.
        is_asking = not is_paid_by_browser

        asked = await _count(
            ctx, "address and client", reason, email, network, amount=int(is_asking)
        )

        is_asked_often = (
            is_asking and asked > settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR
        )

        # NOTE: What one client asks for in vain does not count here, or it could use up
        # the day of the address alone. This row also makes requests about one address
        # wait for each other.
        asked_today = await _count(
            ctx,
            "address",
            reason,
            email,
            amount=int(is_asking and not is_asked_often),
            is_daily=True,
        )

        is_spent_today = (
            is_asking and asked_today > settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY
        )

        if reason is MailReason.SIGN_UP:
            user_id = ctx.ids.new()

            await ctx.users.add_pending(
                user_id,
                email=email,
                timezone=settings.DEFAULT_TIMEZONE,
                delivery_hour=settings.DEFAULT_DELIVERY_HOUR,
                jitter_slot=reader_groups.jitter_slot(user_id),
                language=language,
            )

            found = await ctx.users.find_by_email(email)

        # NOTE: Whatever changes the rows of a user locks the user first. A deletion at
        # the same moment would otherwise wait for this and be waited for.
        user = await ctx.users.lock(_NOBODY if found is None else found.id)

        is_suppressed = await ctx.suppressions.is_suppressed(
            keys.macs(ctx.keys.email, email)
        )

        kind = _kind(reason, user, is_suppressed=is_suppressed)
        # NOTE: By the cookie alone and not by whether its account still exists, which
        # the answer would tell.
        is_new_address = browser is None and asked == 1
        addresses = await _counted(ctx, "client", reason, network) + int(is_new_address)
        limit = settings.SIGNUP_ADDRESSES_PER_IP_PER_HOUR
        is_over_client = browser is None and addresses > limit

        if is_asked_often or is_spent_today or is_over_client:
            kind = None

        paying = _paying(reason, kind, is_paid_by_browser=is_paid_by_browser)
        is_queued = user is not None and paying is not None and paying not in full
        user_id = user.id if user is not None and is_queued else _NOBODY

        if user is not None and user.status is not UserStatus.PENDING:
            language = user.language

        if reason is MailReason.UNSUBSCRIBE:
            await _add_unsubscribe_mail(
                ctx, user_id, outbox_id=outbox_id, language=language
            )
        else:
            await _add_login_mail(
                ctx,
                user_id,
                outbox_id=outbox_id,
                email=email,
                kind=kind or OutboxKind.LOGIN,
                nonce=nonce,
                language=language,
            )

        addresses = await _count(
            ctx, "client", reason, network, amount=int(is_new_address)
        )

        is_over_client = browser is None and addresses > limit
        full = await _count_all_mail(ctx, reason, paying=paying)

        # NOTE: Others can have spent the rest since it was read above, and the limits
        # are exact. This runs for every address then, whether it has a mail or not.
        if is_over_client or full:
            is_queued = is_queued and not is_over_client and paying not in full
            await ctx.outbox.drop(_NOBODY if is_queued else outbox_id)

    logger.info(
        "Account mail requested.",
        extra={
            "reason": reason,
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "is_queued": is_queued,
        },
    )

    return AccountMailError.TOO_MANY_ADDRESSES if is_over_client else None
