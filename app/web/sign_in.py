from datetime import datetime
from datetime import timedelta
from typing import override

from app import keys
from app import logging
from app import settings
from app import texts
from app.models import Model
from app.models import ReaderLanguage
from app.repositories import sessions
from app.repositories.login_tokens import LoginPurpose
from app.repositories.login_tokens import OpenToken
from app.repositories.sessions import Session
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web import login_code
from app.web import preferences
from app.web import tokens
from app.web.context import WebContext

logger = logging.get_logger(__name__)

# The versions of the text a reader agrees to on the page behind the link in the mail,
# and the language each is written in. A change of a text needs a new version, which is
# stored with every consent.
_CONSENTS = {
    texts.texts_in(language).pages.consent_version: language
    for language in ReaderLanguage
}
_CODE_ATTEMPTS = 5
# A working day. The provider tells nobody that somebody has left, so the next login has
# to show it.
_OIDC_SESSION = timedelta(hours=10)
_MAY_SIGN_IN = frozenset({UserStatus.ACTIVE, UserStatus.UNSUBSCRIBED})


class SignInError(ServiceError):
    # One value for every cause: unknown, used, expired, or asked for elsewhere.
    INVALID_LINK = "invalid_link"
    # The link is not used up: the page with the text can be shown again.
    CONSENT_MISSING = "consent_missing"
    # As above: the hour or the timezone is not one of the list.
    SCHEDULE_INVALID = "schedule_invalid"
    # Wrong, or the address gets no mail, which must look the same.
    CODE_WRONG = "code_wrong"
    CODE_SPENT = "code_spent"

    @override
    def service(self) -> str:
        return "sign_in"


class Schedule(Model):
    timezone: str
    delivery_hour: int


class Redeemed(Model):
    """The token stands for the link in the mail, which no longer works."""

    token: str
    purpose: LoginPurpose


class SignedIn(Model):
    session_token: str
    user_id: str
    email: str


def consent_language(version: str) -> ReaderLanguage | None:
    return _CONSENTS.get(version)


def session_lifetime() -> timedelta:
    return _OIDC_SESSION if settings.uses_oidc() else sessions.LIFETIME


def is_allowed(email: str) -> bool:
    """Whether the domain of the address is one of the company."""

    allowed = settings.SIGNUP_ALLOWED_DOMAINS

    return allowed == ("*",) or email.rpartition("@")[2] in allowed


async def find_link(ctx: WebContext, *, token: str, nonce: str) -> OnSuccess[OpenToken]:
    """The account a link would open. It uses nothing up."""

    found = await ctx.login_tokens.find_open(
        tokens.digest(token), nonce_hash=tokens.digest(nonce)
    )

    # NOTE: With an identity provider, only the page for the consent has a token. One in
    # a mail belongs to an account that nobody has linked yet.
    if found is None or (
        settings.uses_oidc() and await ctx.identities.find_of(found.user_id) is None
    ):
        return SignInError.INVALID_LINK

    return found


async def redeem_code(
    ctx: WebContext, *, typed: str, nonce: str
) -> OnSuccess[Redeemed]:
    """Exchanges the code in a mail for a link that opens in the browser with `nonce`.

    Whoever typed it learns nothing of the address: without a mail there is no row, and
    the same statements run and give the same answer. The attempts are counted for the
    browser, over this hour and the last, which is longer than any mail works."""

    code = login_code.read(typed)

    if code == "" or len(nonce) != tokens.LENGTH:
        return SignInError.CODE_WRONG

    token = tokens.new()
    nonce_hash = tokens.digest(nonce)
    bucket = keys.mac(ctx.keys.rate_limit[0], f"code attempts\n{nonce_hash}")
    hour = ctx.clock.now().replace(minute=0, second=0, microsecond=0)

    async with ctx.database.atomic():
        attempts = await ctx.rate_limits.add(bucket, window=hour, amount=1)
        attempts += await ctx.rate_limits.find(bucket, window=hour - timedelta(hours=1))
        accepted = login_code.macs(ctx.keys, code, nonce)
        waiting = await ctx.login_tokens.waiting(nonce_hash)
        found = next((mail for mail in waiting if mail.code_mac in accepted), None)

        if attempts > _CODE_ATTEMPTS:
            return SignInError.CODE_SPENT

        if found is not None and await ctx.login_tokens.exchange(
            found.token_hash, for_hash=tokens.digest(token)
        ):
            return Redeemed(token=token, purpose=found.purpose)

    return (
        SignInError.CODE_SPENT if attempts == _CODE_ATTEMPTS else SignInError.CODE_WRONG
    )


def _is_offered(schedule: Schedule) -> bool:
    return (
        schedule.timezone in preferences.TIMEZONES and 0 <= schedule.delivery_hour <= 23
    )


async def add_session(
    ctx: WebContext,
    user_id: str,
    *,
    session_token: str,
    replaces: str | None,
    authenticated_at: datetime | None,
) -> None:
    """MUST be called in an `atomic` block that has locked the user. `replaces` is the
    token of the session the browser has now, which ends here."""

    if replaces is not None:
        await ctx.sessions.delete(tokens.digest(replaces))

    await ctx.sessions.add(
        tokens.digest(session_token),
        user_id=user_id,
        authenticated_at=authenticated_at,
        lifetime=session_lifetime(),
    )


async def open_session(
    ctx: WebContext,
    *,
    token: str,
    nonce: str,
    replaces: str | None,
    consent: str,
    ip: str,
    schedule: Schedule | None = None,
) -> OnSuccess[SignedIn]:
    """Uses the link up and opens a session. `replaces` is the token of the session the
    browser has now, which ends here. `consent` is the version of the text the reader
    agreed to on the page, without which a sign-up is not completed. `schedule` is
    chosen there too; without it the stored one stays."""

    session_token = tokens.new()

    async with ctx.database.atomic():
        link = await find_link(ctx, token=token, nonce=nonce)

        if is_error(link):
            return link

        is_confirmation = link.purpose is LoginPurpose.CONFIRM

        if is_confirmation and consent not in _CONSENTS:
            return SignInError.CONSENT_MISSING

        if is_confirmation and schedule is not None and not _is_offered(schedule):
            return SignInError.SCHEDULE_INVALID

        # NOTE: The user is locked before the token is used and the session added, so a
        # deletion at the same moment runs wholly before or wholly after this.
        user = await ctx.users.lock(link.user_id)

        if user is None or not (
            user.status in _MAY_SIGN_IN
            or (is_confirmation and user.status is UserStatus.PENDING)
        ):
            return SignInError.INVALID_LINK

        # Of several requests with one link, the first has used it by now.
        if not await ctx.login_tokens.use(
            tokens.digest(token), nonce_hash=tokens.digest(nonce)
        ):
            return SignInError.INVALID_LINK

        if is_confirmation:
            await ctx.users.set_schedule(
                user.id,
                timezone=user.timezone if schedule is None else schedule.timezone,
                delivery_hour=user.delivery_hour
                if schedule is None
                else schedule.delivery_hour,
                language=_CONSENTS[consent],
            )

            await ctx.users.activate(user.id)

            await ctx.consents.add(
                ctx.ids.new(),
                user_id=user.id,
                text_version=consent,
                requested_at=link.requested_at,
                ip=ip,
            )

        # NOTE: With an identity provider this is the page for the consent, which a
        # login without a question may have led to. A link in a mail is a proof itself.
        await add_session(
            ctx,
            user.id,
            session_token=session_token,
            replaces=replaces,
            authenticated_at=None if settings.uses_oidc() else ctx.clock.now(),
        )

    logger.info(
        "Signed in.", extra={"user_id": link.user_id, "purpose": link.purpose.value}
    )

    return SignedIn(session_token=session_token, user_id=link.user_id, email=link.email)


async def find_session(ctx: WebContext, token: str) -> Session | None:
    session = await ctx.sessions.find(tokens.digest(token), max_age=session_lifetime())

    if session is not None and session.is_stale:
        await ctx.sessions.touch(session.token_hash)

    return session
