from typing import override

from app import logging
from app.models import Model
from app.repositories.login_tokens import LoginPurpose
from app.repositories.login_tokens import OpenToken
from app.repositories.sessions import Session
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web import tokens
from app.web.context import WebContext

logger = logging.get_logger(__name__)

# What a reader agrees to on the page that the link in the mail opens. A change of the
# text needs a new version, which is stored with every consent.
CONSENT_TEXT_VERSION = "2026-12-25"
CONSENT_TEXT = (
    "By subscribing you agree to receive one email a day with a digest of AI news. "
    "The email shows what you see in it: your answers to its questions are stored to "
    "choose later stories. You can stop at any time with the link in every email."
)
_MAY_SIGN_IN = frozenset({UserStatus.ACTIVE, UserStatus.UNSUBSCRIBED})


class SignInError(ServiceError):
    # One value for every cause: unknown, used, expired, or asked for elsewhere.
    INVALID_LINK = "invalid_link"
    # The link is not used up: the page with the text can be shown again.
    CONSENT_MISSING = "consent_missing"

    @override
    def service(self) -> str:
        return "sign_in"


class SignedIn(Model):
    session_token: str
    user_id: str
    email: str


async def find_link(ctx: WebContext, *, token: str, nonce: str) -> OnSuccess[OpenToken]:
    """The account a link would open. It uses nothing up."""

    found = await ctx.login_tokens.find_open(
        tokens.digest(token), nonce_hash=tokens.digest(nonce)
    )

    return SignInError.INVALID_LINK if found is None else found


async def open_session(
    ctx: WebContext,
    *,
    token: str,
    nonce: str,
    replaces: str | None,
    consent: str,
    ip: str,
) -> OnSuccess[SignedIn]:
    """Uses the link up and opens a session. `replaces` is the token of the session the
    browser has now, which ends here. `consent` is the version of the text the reader
    agreed to on the page, without which a sign-up is not completed."""

    session_token = tokens.new()

    async with ctx.database.atomic():
        link = await find_link(ctx, token=token, nonce=nonce)

        if is_error(link):
            return link

        is_confirmation = link.purpose is LoginPurpose.CONFIRM

        if is_confirmation and consent != CONSENT_TEXT_VERSION:
            return SignInError.CONSENT_MISSING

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
            await ctx.users.activate(user.id)

            await ctx.consents.add(
                ctx.ids.new(),
                user_id=user.id,
                text_version=consent,
                requested_at=link.requested_at,
                ip=ip,
            )

        if replaces is not None:
            await ctx.sessions.delete(tokens.digest(replaces))

        await ctx.sessions.add(tokens.digest(session_token), user_id=user.id)

    logger.info(
        "Signed in.", extra={"user_id": link.user_id, "purpose": link.purpose.value}
    )

    return SignedIn(session_token=session_token, user_id=link.user_id, email=link.email)


async def find_session(ctx: WebContext, token: str) -> Session | None:
    session = await ctx.sessions.find(tokens.digest(token))

    if session is not None and session.is_stale:
        await ctx.sessions.touch(session.token_hash)

    return session
