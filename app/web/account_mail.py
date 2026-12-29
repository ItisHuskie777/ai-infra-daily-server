from collections.abc import Collection
from datetime import datetime
from datetime import timedelta
from enum import StrEnum
from typing import override

from app import keys
from app import links
from app import logging
from app import mail_budgets
from app import metrics
from app import reader_groups
from app import settings
from app.mail_budgets import MailBudget
from app.models import Model
from app.models import ReaderLanguage
from app.outbox_payload import OutboxPayload
from app.repositories.login_tokens import LoginPurpose
from app.repositories.outbox_queue import OutboxKind
from app.repositories.system_flags import SystemFlag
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
    # An hourly budget of the whole service is spent. No mail was sent, whatever the
    # address, so it says nothing about the address either.
    TRY_LATER = "try_later"
    # Readers log in at the identity provider.
    SWITCHED_OFF = "switched_off"

    @override
    def service(self) -> str:
        return "account_mail"


class KnownBrowser(Model):
    """What the cookie of a browser proves: that it was logged in to this account."""

    id: str
    user_id: str


class _Request(Model):
    reason: MailReason
    email: str
    # What the limits go by.
    mailbox: str
    network: str
    browser: KnownBrowser | None
    # Of the page. Who has an account gets the mail in their own.
    language: ReaderLanguage


class _Claim(Model):
    is_granted: bool
    is_paid_by_browser: bool
    # The client has not asked for this address in this hour.
    is_new_address: bool


class _Mail(Model):
    user_id: str
    kind: OutboxKind
    paying: MailBudget
    language: ReaderLanguage


class _Outcome(Model):
    is_queued: bool
    error: AccountMailError | None


# The counts a request touches, in the order in which it locks them.
_COUNTED = {
    MailReason.SIGN_UP: (MailBudget.SIGN_UP,),
    MailReason.LOGIN: (MailBudget.SIGN_UP, MailBudget.LOGIN, MailBudget.KNOWN_BROWSER),
    MailReason.UNSUBSCRIBE: (MailBudget.UNSUBSCRIBE,),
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


def _paying(
    reason: MailReason, kind: OutboxKind, *, is_paid_by_browser: bool
) -> MailBudget:
    """The budget the mail is counted in. A login of an address that
    never confirmed is paid for as a sign-up: anybody can sign up addresses and ask for
    their logins."""

    if kind is OutboxKind.CONFIRM or reason is MailReason.SIGN_UP:
        return MailBudget.SIGN_UP

    if reason is MailReason.UNSUBSCRIBE:
        return MailBudget.UNSUBSCRIBE

    return MailBudget.KNOWN_BROWSER if is_paid_by_browser else MailBudget.LOGIN


def _is_busy(asked: _Request, full: Collection[MailBudget]) -> bool:
    """Whether nobody who asks like this can get a mail now. It goes by what was asked
    for and the cookie alone. A login may also need the budget of sign-ups, for an
    address that never confirmed; saying that this one is spent would tell of it."""

    if asked.reason is MailReason.SIGN_UP:
        return MailBudget.SIGN_UP in full

    if asked.reason is MailReason.UNSUBSCRIBE:
        return MailBudget.UNSUBSCRIBE in full

    return MailBudget.LOGIN in full and (
        asked.browser is None or MailBudget.KNOWN_BROWSER in full
    )


def _is_over_client(asked: _Request, addresses: int) -> bool:
    limit = settings.SIGNUP_ADDRESSES_PER_IP_PER_HOUR

    return asked.browser is None and addresses > limit


def _mailbox(email: str) -> str:
    """The address without what follows a plus sign, which many servers ignore. Only
    limits go by it, or `ann+1`, `ann+2` and so on would fill the mailbox of Ann."""

    local, _, domain = email.rpartition("@")

    return f"{local.partition('+')[0] or local}@{domain}"


def _bucket(ctx: WebContext, *parts: str) -> str:
    return keys.mac(ctx.keys.rate_limit[0], mail_budgets.bucket(*parts))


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


async def _full_budgets(ctx: WebContext, reason: MailReason) -> set[MailBudget]:
    limit = settings.SIGNUP_MAILS_PER_HOUR

    return {
        budget
        for budget in _COUNTED[reason]
        if await _counted(ctx, *mail_budgets.of_all_mail(budget)) >= limit
    }


async def _is_paid_by_browser(
    ctx: WebContext,
    *,
    mailbox: str,
    network: str,
    browser: KnownBrowser | None,
    is_known: bool,
) -> bool:
    """Whether the browser of a reader has a mail left of its own.

    Each browser is counted by itself, so one that others use now, or a copy of its
    cookie, takes nothing from the other browsers of the reader. Every login makes a new
    proof, though, so all browsers of the address together have a limit too."""

    name = f"{mailbox}\n{network}" if browser is None else browser.id
    a_day = settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY
    is_paid = is_known

    # NOTE: Always all three, also for a browser that proves nothing, since whether a
    # proof still holds tells whether the account still exists.
    for bucket, limit, is_daily in (
        (("browser", name), settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR, False),
        # NOTE: A name of its own, since the first hour of a day begins with the day.
        (("browser of the day", name), a_day, True),
        (("browsers of", mailbox), a_day, False),
    ):
        count = await _count(ctx, *bucket, amount=int(is_paid), is_daily=is_daily)
        is_paid = is_paid and count <= limit

    return is_paid


async def _count_all_mail(
    ctx: WebContext, reason: MailReason, *, paying: MailBudget | None
) -> set[MailBudget]:
    """Counts the mail, if there is one, and returns the budgets that were spent before
    it."""

    limit = settings.SIGNUP_MAILS_PER_HOUR
    full: set[MailBudget] = set()

    # NOTE: Always every count, since which one pays tells the state of the address.
    for budget in _COUNTED[reason]:
        amount = int(budget is paying)
        name = mail_budgets.of_all_mail(budget)
        before = await _count(ctx, *name, amount=amount) - amount

        if before >= limit:
            full.add(budget)
            metrics.ACCOUNT_MAIL_LIMITED.increment(budget=budget)

        # NOTE: Only the last mail of the hour, so a flood does not fill the log.
        if amount == 1 and before + 1 == limit:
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
    of its own. With an identity provider there is no mail, since the first login finds
    the account. MUST be called in an `atomic` block that has locked the user."""

    if settings.uses_oidc():
        return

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
            url=f"{settings.PUBLIC_BASE_URL}/unsubscribe?token="
            f"{links.with_language(token, language)}",
            expires_at=ctx.clock.now() + _UNSUBSCRIBE_MAIL_LIFETIME,
            language=language,
        ),
        lifetime=_UNSUBSCRIBE_MAIL_LIFETIME,
    )


async def _claim_address(
    ctx: WebContext, asked: _Request, found: User | None, full: Collection[MailBudget]
) -> _Claim:
    """Counts the request for the address, and says whether it may have a mail."""

    is_paid_by_browser = asked.reason is MailReason.LOGIN and await _is_paid_by_browser(
        ctx,
        mailbox=asked.mailbox,
        network=asked.network,
        browser=asked.browser,
        is_known=asked.browser is not None
        and found is not None
        and asked.browser.user_id == found.id
        and MailBudget.KNOWN_BROWSER not in full,
    )

    # A browser whose own mails are spent is a stranger like any other.
    is_asking = not is_paid_by_browser

    of_client = await _count(
        ctx,
        "address and client",
        asked.reason,
        asked.mailbox,
        asked.network,
        amount=int(is_asking),
    )

    is_often = is_asking and of_client > settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR

    # NOTE: What one client asks for in vain does not count here, or it could use up the
    # day of the address alone. This row also makes requests about one address wait for
    # each other.
    today = await _count(
        ctx,
        "address",
        asked.reason,
        asked.mailbox,
        amount=int(is_asking and not is_often),
        is_daily=True,
    )

    is_spent = is_asking and today > settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY

    return _Claim(
        is_granted=not is_often and not is_spent,
        is_paid_by_browser=is_paid_by_browser,
        # NOTE: By the cookie alone and not by whether its account still exists, which
        # the answer would tell.
        is_new_address=asked.browser is None and of_client == 1,
    )


async def _lock_user(
    ctx: WebContext, asked: _Request, found: User | None
) -> User | None:
    if asked.reason is MailReason.SIGN_UP:
        user_id = ctx.ids.new()

        await ctx.users.add_pending(
            user_id,
            email=asked.email,
            timezone=settings.DEFAULT_TIMEZONE,
            delivery_hour=settings.DEFAULT_DELIVERY_HOUR,
            jitter_slot=reader_groups.jitter_slot(user_id),
            language=asked.language,
        )

        found = await ctx.users.find_by_email(asked.email)

    # NOTE: Whatever changes the rows of a user locks the user first. A deletion at the
    # same moment would otherwise wait for this and be waited for.
    return await ctx.users.lock(_NOBODY if found is None else found.id)


async def _choose_mail(
    ctx: WebContext,
    asked: _Request,
    user: User | None,
    claim: _Claim,
    full: Collection[MailBudget],
) -> _Mail | None:
    is_closed = await ctx.system_flags.is_set(SystemFlag.SIGNUP_PAUSED)

    is_suppressed = await ctx.suppressions.is_suppressed(
        keys.macs(ctx.keys.email, asked.email)
    )

    addresses = await _counted(ctx, "client", asked.reason, asked.network)

    if (
        user is None
        or is_suppressed
        or not claim.is_granted
        or _is_over_client(asked, addresses + int(claim.is_new_address))
        or _is_busy(asked, full)
    ):
        return None

    kind = _KINDS.get((asked.reason, user.status))
    # NOTE: A login of an address that never confirmed is a sign-up too.
    is_sign_up = asked.reason is MailReason.SIGN_UP or kind is OutboxKind.CONFIRM

    if kind is None or (is_closed and is_sign_up):
        return None

    paying = _paying(asked.reason, kind, is_paid_by_browser=claim.is_paid_by_browser)

    # NOTE: What is not sent is not counted: the automatic pause compares the bounces
    # with this count.
    if paying in full:
        return None

    return _Mail(
        user_id=user.id,
        kind=kind,
        paying=paying,
        language=asked.language if user.status is UserStatus.PENDING else user.language,
    )


async def _write_mail(
    ctx: WebContext, asked: _Request, mail: _Mail | None, *, outbox_id: str, nonce: str
) -> None:
    """Without a mail the same statements run for nobody."""

    user_id = _NOBODY if mail is None else mail.user_id
    language = asked.language if mail is None else mail.language

    if asked.reason is MailReason.UNSUBSCRIBE:
        await _add_unsubscribe_mail(
            ctx, user_id, outbox_id=outbox_id, language=language
        )

        return

    await _add_login_mail(
        ctx,
        user_id,
        outbox_id=outbox_id,
        email=asked.email,
        kind=OutboxKind.LOGIN if mail is None else mail.kind,
        nonce=nonce,
        language=language,
    )


async def _settle(
    ctx: WebContext,
    asked: _Request,
    mail: _Mail | None,
    *,
    is_new_address: bool,
    outbox_id: str,
) -> _Outcome:
    """Counts what everybody shares, and takes the mail back when others have spent the
    rest since it was chosen: the limits are exact."""

    addresses = await _count(
        ctx, "client", asked.reason, asked.network, amount=int(is_new_address)
    )

    paying = None if mail is None else mail.paying
    full = await _count_all_mail(ctx, asked.reason, paying=paying)
    is_over_client = _is_over_client(asked, addresses)
    is_busy = _is_busy(asked, full)
    is_refused = is_over_client or is_busy or paying in full
    is_queued = mail is not None and not is_refused

    # NOTE: This runs for every address then, whether it has a mail or not.
    if is_over_client or full:
        await ctx.outbox.drop(_NOBODY if is_queued else outbox_id)

    if is_over_client:
        return _Outcome(is_queued=False, error=AccountMailError.TOO_MANY_ADDRESSES)

    return _Outcome(
        is_queued=is_queued, error=AccountMailError.TRY_LATER if is_busy else None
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
    MUST come from a proof for that address. `language` is that of the page.

    The caller learns nothing of the address, and neither does whoever measures the
    time: for one reason the same statements run in the same order for every address, in
    one transaction that always writes. Where there is no mail to send they are about a
    user who does not exist. The errors depend on what the client asked for before, and
    on how many mails everybody asked for.

    The steps below take their locks in this order: the counts of the address, its user,
    the count of the client, the counts of all mail. Everybody shares the last ones, so
    they come after the mail is written, and a request that hangs before them holds up
    nobody else.
    """

    if settings.uses_oidc() and reason is not MailReason.UNSUBSCRIBE:
        return AccountMailError.SWITCHED_OFF

    asked = _Request(
        reason=reason,
        email=email,
        mailbox=_mailbox(email),
        network=network_of(ip),
        browser=browser,
        language=language,
    )

    outbox_id = ctx.ids.new()

    async with ctx.database.atomic():
        found = await ctx.users.find_by_email(email)
        full = await _full_budgets(ctx, reason)
        claim = await _claim_address(ctx, asked, found, full)
        user = await _lock_user(ctx, asked, found)
        mail = await _choose_mail(ctx, asked, user, claim, full)
        await _write_mail(ctx, asked, mail, outbox_id=outbox_id, nonce=nonce)

        outcome = await _settle(
            ctx,
            asked,
            mail,
            is_new_address=claim.is_new_address,
            outbox_id=outbox_id,
        )

    logger.info(
        "Account mail requested.",
        extra={
            "reason": reason,
            "address_hash": privacy.pseudonym(ctx.keys, email),
            "is_queued": outcome.is_queued,
        },
    )

    return outcome.error
