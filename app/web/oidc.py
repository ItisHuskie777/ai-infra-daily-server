import base64
import hashlib
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from enum import StrEnum
from typing import override

from app import keys
from app import logging
from app import reader_groups
from app import settings
from app.adapters.id_token import Claims
from app.adapters.identity_provider import ProviderError
from app.models import Model
from app.models import ReaderLanguage
from app.repositories import sessions
from app.repositories.identities import Identity
from app.repositories.login_tokens import LoginPurpose
from app.repositories.system_flags import SystemFlag
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web import account_mail
from app.web import sign_in
from app.web import tokens
from app.web.context import WebContext

logger = logging.get_logger(__name__)

# How long somebody may take at the provider, with a second factor to look for.
FLOW_LIFETIME = timedelta(minutes=10)
# Shorter than `sessions.RECENT`, so that some minutes are left to use the page.
MAX_AGE = timedelta(minutes=5)
_GOOGLE = "https://accounts.google.com"
_ACTOR = "user"
# Microsoft does not say which of these it sends.
_TRUE = frozenset({"1", "true"})
_MEMBER = "0"


class OidcError(ServiceError):
    """Why a login did not work. The value is in the address of the page that says so,
    and the text for it in the catalogue."""

    CANCELLED = "cancelled"
    # The cookie is missing, too old or used, or belongs to another attempt.
    START_AGAIN = "start_again"
    UNAVAILABLE = "unavailable"
    BUSY = "busy"
    # The provider and the service do not fit together. An operator has to look.
    MISCONFIGURED = "misconfigured"
    ADDRESS_MISSING = "address_missing"
    ADDRESS_UNVERIFIED = "address_unverified"
    DOMAIN = "domain"
    # Its account belongs to another identity.
    ADDRESS_TAKEN = "address_taken"
    CLOSED = "closed"
    SUPPRESSED = "suppressed"
    PAUSED = "paused"

    @override
    def service(self) -> str:
        return "oidc"


class Intent(StrEnum):
    LOGIN = "login"
    # From the start page: also starts the digest again for somebody who stopped it.
    DIGEST = "digest"
    # From the account page, where an export and a deletion need a recent proof.
    ACCOUNT = "account"


class Flow(Model):
    """One attempt to log in. The browser keeps it while it is at the provider."""

    state: str
    nonce: str
    verifier: str
    intent: Intent
    started_at: datetime

    @property
    def challenge(self) -> str:
        digest = hashlib.sha256(self.verifier.encode()).digest()

        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class Entered(Model):
    user_id: str
    # One of the two is set: a session, or the token of the page that asks for the
    # consent to the digest.
    session_token: str = ""
    consent_token: str = ""


# The errors of the standards that a reader or the provider can cause. Any other means
# that the service or its registration at the provider is wrong.
_PROVIDER_ERRORS: Mapping[str, OidcError] = {
    "access_denied": OidcError.CANCELLED,
    "login_required": OidcError.START_AGAIN,
    "interaction_required": OidcError.START_AGAIN,
    "consent_required": OidcError.CANCELLED,
    "server_error": OidcError.UNAVAILABLE,
    "temporarily_unavailable": OidcError.UNAVAILABLE,
}
_PROVIDER_FAILURES: Mapping[ServiceError, OidcError] = {
    ProviderError.UNAVAILABLE: OidcError.UNAVAILABLE,
    ProviderError.BUSY: OidcError.BUSY,
    ProviderError.CODE_REFUSED: OidcError.START_AGAIN,
}


def intent_of(to: str, *, is_for_account: bool) -> Intent:
    """`to` is in the address, where anybody can write."""

    if to == Intent.DIGEST:
        return Intent.DIGEST

    return Intent.ACCOUNT if is_for_account else Intent.LOGIN


def new_flow(ctx: WebContext, intent: Intent) -> Flow:
    return Flow(
        state=tokens.new(),
        nonce=tokens.new(),
        verifier=tokens.new(),
        intent=intent,
        started_at=ctx.clock.now().replace(microsecond=0),
    )


def _proof_message(content: str) -> str:
    return f"oidc flow\n{content}"


def cookie_of(ctx: WebContext, flow: Flow) -> str:
    started = str(int(flow.started_at.timestamp()))
    content = ".".join((flow.state, flow.nonce, flow.verifier, flow.intent, started))

    return f"{content}.{keys.mac(ctx.keys.csrf[0], _proof_message(content))}"


def read_cookie(ctx: WebContext, value: str) -> Flow | None:
    """None too when the attempt is too old."""

    content, _, proof = value.rpartition(".")

    if not keys.mac_matches(ctx.keys.csrf, _proof_message(content), proof):
        return None

    state, nonce, verifier, intent, started = content.split(".")

    flow = Flow(
        state=state,
        nonce=nonce,
        verifier=verifier,
        intent=Intent(intent),
        started_at=datetime.fromtimestamp(int(started), tz=UTC),
    )

    return flow if ctx.clock.now() - flow.started_at < FLOW_LIFETIME else None


async def use_up(ctx: WebContext, flow: Flow) -> bool:
    """False when the attempt came back before. One statement, so of several callbacks
    at one moment one goes on."""

    bucket = keys.mac(ctx.keys.rate_limit[0], f"oidc state\n{flow.state}")

    return await ctx.rate_limits.add(bucket, window=flow.started_at, amount=1) == 1


def refusal_by_provider(error: str) -> OidcError:
    """For the parameter `error` of a callback, which anybody can write."""

    known = _PROVIDER_ERRORS.get(error)

    if known is None:
        logger.warning("The identity provider refused a login request.")

    return known or OidcError.MISCONFIGURED


def failure_of(error: ServiceError) -> OidcError:
    return _PROVIDER_FAILURES.get(error, OidcError.MISCONFIGURED)


def _may_be_guest(claims: Claims) -> bool:
    """Of a tenant of Microsoft: somebody whose home is elsewhere, and whose address the
    administrators of this tenant did not write. Both claims are optional there, so a
    token has to say that it is of a member."""

    if claims.tenant is None:
        return False

    home = claims.home_provider

    return str(claims.account_kind) != _MEMBER or (
        home is not None
        and home != claims.issuer
        and str(claims.tenant) not in str(home)
    )


def _is_vouched_for(claims: Claims, address: str) -> bool:
    """Whether the address is the user's own by the word of the provider.

    Many providers let a user write any address into the profile, and Microsoft sends
    the claim without saying whether anybody checked it. An address that is believed
    opens the account of whoever has it."""

    if claims.email_verified is False or str(claims.email_verified).lower() == "false":
        return False

    if claims.issuer == _GOOGLE and claims.hosted_domain is None:
        # NOTE: A private Google account can keep a company address long after its owner
        # has left. Google answers for its own addresses only.
        return claims.email_verified is True and address.endswith("@gmail.com")

    return (
        claims.email_verified is True
        or str(claims.is_domain_verified).lower() in _TRUE
        or (settings.OIDC_TRUST_EMAIL and not _may_be_guest(claims))
    )


def trusted_address(claims: Claims) -> OnSuccess[str]:
    """The address by which an account may be found, made or given a new address."""

    if claims.email is None:
        return OidcError.ADDRESS_MISSING

    address = keys.normalise_email(claims.email)

    if is_error(address):
        return OidcError.ADDRESS_MISSING

    # NOTE: The domain comes first, since that text helps somebody who took the wrong
    # account.
    if not sign_in.is_allowed(address):
        return OidcError.DOMAIN

    if not _is_vouched_for(claims, address):
        return OidcError.ADDRESS_UNVERIFIED

    is_foreign_google = (
        claims.issuer == _GOOGLE
        and settings.SIGNUP_ALLOWED_DOMAINS != ("*",)
        and claims.hosted_domain not in settings.SIGNUP_ALLOWED_DOMAINS
    )

    return OidcError.DOMAIN if is_foreign_google else address


async def _why_no_digest(ctx: WebContext, address: str) -> OidcError | None:
    if await ctx.system_flags.is_set(SystemFlag.SIGNUP_PAUSED):
        return OidcError.PAUSED

    if await ctx.suppressions.is_suppressed(keys.macs(ctx.keys.email, address)):
        return OidcError.SUPPRESSED

    return None


async def _add_user(
    ctx: WebContext, address: str, language: ReaderLanguage
) -> OnSuccess[User]:
    refusal = await _why_no_digest(ctx, address)

    if refusal is not None:
        return refusal

    user_id = ctx.ids.new()

    await ctx.users.add_pending(
        user_id,
        email=address,
        timezone=settings.DEFAULT_TIMEZONE,
        delivery_hour=settings.DEFAULT_DELIVERY_HOUR,
        jitter_slot=reader_groups.jitter_slot(user_id),
        language=language,
    )

    # NOTE: The insert changes nothing when somebody else was first.
    return await ctx.users.find_by_email(address) or OidcError.START_AGAIN


async def _link(
    ctx: WebContext, identity: Identity, *, address: str, language: ReaderLanguage
) -> OnSuccess[User]:
    """The first login of an identity. An account from the time of login by mail goes to
    whoever the provider says has its address, once: that mailbox opened it before."""

    found = await ctx.users.find_by_email(address)

    if found is None:
        added = await _add_user(ctx, address, language)

        if is_error(added):
            return added

        found = added

    user = await ctx.users.lock(found.id)

    # Deleted, or given another address, since it was found.
    if user is None or user.email != address:
        return OidcError.START_AGAIN

    if user.status is UserStatus.SUSPENDED:
        return OidcError.CLOSED

    linked = await ctx.identities.find_of(user.id)

    if linked is not None:
        # The same person at the same moment, or a colleague who got the address of
        # somebody else.
        return user if linked == identity else OidcError.ADDRESS_TAKEN

    if not await ctx.identities.add(identity, user_id=user.id):
        return OidcError.START_AGAIN

    # NOTE: Whoever is still logged in by mail, or has a link in a mailbox, may be
    # somebody who had the address before.
    await ctx.sessions.delete_all_of(user.id)
    await ctx.login_tokens.delete_all_of(user.id)

    await ctx.audit_log.add(
        ctx.ids.new(), actor=_ACTOR, action="user.link", target=user.id
    )

    return user


async def _follow_address(ctx: WebContext, user: User, address: str) -> User:
    """Gives the account the address that the provider names now, unless somebody has
    it. The digest then goes to where the reader reads."""

    if address == user.email or not await ctx.users.change_email(user.id, address):
        return user

    await ctx.audit_log.add(
        ctx.ids.new(), actor=_ACTOR, action="user.address", target=user.id
    )

    return user.model_copy(update={"email": address})


async def _user_of(
    ctx: WebContext, claims: Claims, language: ReaderLanguage
) -> OnSuccess[User]:
    """The locked user. Only the first login goes by the address."""

    identity = Identity(issuer=claims.issuer, subject=claims.subject)
    address = trusted_address(claims)
    user_id = await ctx.identities.find_user(identity)

    if user_id is None:
        return (
            address
            if is_error(address)
            else await _link(ctx, identity, address=address, language=language)
        )

    user = await ctx.users.lock(user_id)

    if user is None or user.status is UserStatus.DELETED:
        return OidcError.START_AGAIN

    if user.status is UserStatus.SUSPENDED:
        return OidcError.CLOSED

    return user if is_error(address) else await _follow_address(ctx, user, address)


async def _ask_consent(
    ctx: WebContext, user: User, *, login_nonce: str
) -> OnSuccess[Entered]:
    address = user.email or ""
    refusal = await _why_no_digest(ctx, address)

    if refusal is not None:
        return refusal

    token = tokens.new()

    await ctx.login_tokens.replace(
        user.id,
        token_hash=tokens.digest(token),
        nonce_hash=tokens.digest(login_nonce),
        code_mac=None,
        email_hmac=keys.mac(ctx.keys.email[0], address),
        purpose=LoginPurpose.CONFIRM,
        lifetime=account_mail.TOKEN_LIFETIME,
    )

    return Entered(user_id=user.id, consent_token=token)


def _why_not_recent(ctx: WebContext, claims: Claims) -> OidcError | None:
    """Letting the reader in all the same would send them round in a circle: the account
    page would ask for this login again."""

    proven_at = claims.authenticated_at

    if proven_at is None:
        logger.warning("The identity provider does not say when somebody logged in.")

        return OidcError.MISCONFIGURED

    is_recent = ctx.clock.now() - proven_at < sessions.RECENT

    return None if is_recent else OidcError.START_AGAIN


async def enter(
    ctx: WebContext,
    claims: Claims,
    *,
    intent: Intent,
    language: ReaderLanguage,
    login_nonce: str,
    replaces: str | None,
) -> OnSuccess[Entered]:
    """What a checked token opens. `login_nonce` binds the page for the consent to this
    browser. `replaces` is the token of the session the browser has now."""

    refusal = _why_not_recent(ctx, claims) if intent is Intent.ACCOUNT else None

    if refusal is not None:
        return refusal

    async with ctx.database.atomic():
        user = await _user_of(ctx, claims, language)

        if is_error(user):
            return user

        if user.status is UserStatus.PENDING or (
            user.status is UserStatus.UNSUBSCRIBED and intent is Intent.DIGEST
        ):
            return await _ask_consent(ctx, user, login_nonce=login_nonce)

        session_token = tokens.new()

        await sign_in.add_session(
            ctx,
            user.id,
            session_token=session_token,
            replaces=replaces,
            authenticated_at=claims.authenticated_at,
        )

    logger.info(
        "Signed in.", extra={"user_id": user.id, "purpose": LoginPurpose.LOGIN.value}
    )

    return Entered(user_id=user.id, session_token=session_token)
