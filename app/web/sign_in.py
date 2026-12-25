from typing import override

from app import logging
from app.models import Model
from app.repositories.login_tokens import LoginPurpose
from app.repositories.sessions import Session
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.web import tokens
from app.web.context import WebContext

logger = logging.get_logger(__name__)

_MAY_SIGN_IN = frozenset({UserStatus.ACTIVE, UserStatus.UNSUBSCRIBED})


class SignInError(ServiceError):
    # One value for every cause: unknown, used, expired, or asked for elsewhere.
    INVALID_LINK = "invalid_link"

    @override
    def service(self) -> str:
        return "sign_in"


class SignedIn(Model):
    session_token: str
    email: str


async def address_of(ctx: WebContext, *, token: str, nonce: str) -> OnSuccess[str]:
    """The account a link would open. It uses nothing up."""

    found = await ctx.login_tokens.address_of(
        tokens.digest(token), nonce_hash=tokens.digest(nonce)
    )

    return SignInError.INVALID_LINK if found is None else found


async def open_session(
    ctx: WebContext, *, token: str, nonce: str, replaces: str | None
) -> OnSuccess[SignedIn]:
    """Uses the link up and opens a session. `replaces` is the token of the session the
    browser has now, which ends here."""

    session_token = tokens.new()

    async with ctx.database.atomic():
        # NOTE: The user is locked before the token is used and the session added, so a
        # deletion at the same moment runs wholly before or wholly after this.
        owner = await ctx.login_tokens.owner_of(tokens.digest(token))
        user = None if owner is None else await ctx.users.lock(owner)

        used = await ctx.login_tokens.use(
            tokens.digest(token), nonce_hash=tokens.digest(nonce)
        )

        if used is None:
            return SignInError.INVALID_LINK

        is_confirmation = used.purpose is LoginPurpose.CONFIRM

        if user is None or not (
            user.status in _MAY_SIGN_IN
            or (is_confirmation and user.status is UserStatus.PENDING)
        ):
            return SignInError.INVALID_LINK

        if is_confirmation:
            await ctx.users.activate(user.id)
            await ctx.consents.confirm(user.id)

        if replaces is not None:
            await ctx.sessions.delete(tokens.digest(replaces))

        await ctx.sessions.add(tokens.digest(session_token), user_id=user.id)

    logger.info(
        "Signed in.", extra={"user_id": used.user_id, "purpose": used.purpose.value}
    )

    return SignedIn(session_token=session_token, email=user.email)


async def find_session(ctx: WebContext, token: str) -> Session | None:
    session = await ctx.sessions.find(tokens.digest(token))

    if session is not None and session.is_stale:
        await ctx.sessions.touch(session.token_hash)

    return session
