import hmac
from typing import override
from urllib.parse import urlsplit

from fastapi import Request
from starlette.responses import Response

from app import keys
from app import settings
from app.keys import Keyrings
from app.models import Model
from app.models import ReaderLanguage
from app.repositories.sessions import Session
from app.result import OnSuccess
from app.result import ServiceError
from app.web import client_address
from app.web import reader_language
from app.web import sign_in
from app.web import tokens
from app.web.account_mail import KnownBrowser
from app.web.context import WebContext

# The prefix makes a browser refuse the cookie unless it is Secure, for this host alone
# and for the whole site, so a sibling domain cannot plant one.
SESSION_COOKIE = "__Host-session"
LOGIN_COOKIE = "__Host-login"
KNOWN_BROWSER_COOKIE = "__Host-known"
# Where a login leads that was asked for on the account page.
RETURN_COOKIE = "__Host-return"
# An attempt to log in at the identity provider, until the browser comes back.
FLOW_COOKIE = "__Host-oidc"
CSRF_HEADER = "x-csrf-token"
_LOGIN_SECONDS = 15 * 60
_FLOW_SECONDS = 10 * 60
_KNOWN_BROWSER_SECONDS = 365 * 24 * 3_600
_LANGUAGE_SECONDS = 365 * 24 * 3_600
# The id of the browser, the user and the proof.
_KNOWN_BROWSER_PARTS = 3
_BEARER = "bearer "
_DEFAULT_PORTS = {"http": 80, "https": 443}


class AccessError(ServiceError):
    NOT_SIGNED_IN = "not_signed_in"
    CROSS_SITE = "cross_site"

    @override
    def service(self) -> str:
        return "access"


class Access(Model):
    session: Session
    # None for a bearer token, which no other site can make a browser send.
    csrf_token: str | None


def _origin_of(url: str) -> tuple[str, str, int | None] | None:
    try:
        parts = urlsplit(url)
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        # NOTE: urlsplit raises on a malformed port and has no other form.
        return None

    if parts.hostname is None:
        return None

    return parts.scheme, parts.hostname, port


def is_own_origin(request: Request) -> bool:
    """A request without the header is refused too: every browser sends it with a
    POST."""

    given = request.headers.get("origin")

    return given is not None and _origin_of(given) == _origin_of(
        settings.PUBLIC_BASE_URL
    )


def csrf_token(keyrings: Keyrings, session: Session) -> str:
    return keys.mac(keyrings.csrf[0], session.token_hash)


def _known_browser_message(browser: KnownBrowser, email: str) -> str:
    return "\n".join(("known browser", browser.id, browser.user_id, email))


def known_browser(ctx: WebContext, request: Request, email: str) -> KnownBrowser | None:
    """What the browser proves about the address. It opens nothing; it only keeps the
    owner's requests for a link apart from those of strangers. The account can be gone
    by now, which only a look at the user tells."""

    given = request.cookies.get(KNOWN_BROWSER_COOKIE, "").split(".")

    if len(given) != _KNOWN_BROWSER_PARTS:
        return None

    browser_id, user_id, proof = given
    browser = KnownBrowser(id=browser_id, user_id=user_id)
    message = _known_browser_message(browser, email)

    return browser if keys.mac_matches(ctx.keys.rate_limit, message, proof) else None


def address_of(request: Request) -> str:
    peer = "" if request.client is None else request.client.host

    return client_address.client_address(
        peer,
        request.headers.getlist("x-forwarded-for"),
        trusted=settings.TRUSTED_PROXIES,
    )


async def signed_in(ctx: WebContext, request: Request) -> OnSuccess[Access]:
    """For a request that changes nothing. With an `Authorization` header the cookie is
    ignored, valid header or not."""

    authorization = request.headers.get("authorization")
    is_bearer = authorization is not None

    if authorization is None:
        token = request.cookies.get(SESSION_COOKIE)
    elif authorization[: len(_BEARER)].lower() == _BEARER:
        token = authorization[len(_BEARER) :]
    else:
        token = None

    session = await sign_in.find_session(ctx, token) if token else None

    if session is None:
        return AccessError.NOT_SIGNED_IN

    return Access(
        session=session,
        csrf_token=None if is_bearer else csrf_token(ctx.keys, session),
    )


async def may_change(
    ctx: WebContext, request: Request, *, csrf: str | None = None
) -> OnSuccess[Access]:
    """For a request that changes something. `csrf` is the field of a form; the API
    takes the header."""

    access = await signed_in(ctx, request)

    if isinstance(access, ServiceError) or access.csrf_token is None:
        return access

    given = request.headers.get(CSRF_HEADER, "") if csrf is None else csrf

    if not is_own_origin(request) or not keys.mac_matches(
        ctx.keys.csrf, access.session.token_hash, given
    ):
        return AccessError.CROSS_SITE

    return access


def operator_index(request: Request) -> int | None:
    """Which of the operator tokens the request has. Compares with all of them."""

    authorization = request.headers.get("authorization", "")

    if authorization[: len(_BEARER)].lower() != _BEARER:
        return None

    given = authorization[len(_BEARER) :].encode()

    matches = [
        hmac.compare_digest(token.encode(), given) for token in settings.OPERATOR_TOKENS
    ]

    return matches.index(True) if any(matches) else None


def _set_cookie(response: Response, name: str, value: str, *, seconds: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=seconds,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def set_session(response: Response, token: str) -> None:
    seconds = int(sign_in.session_lifetime().total_seconds())
    _set_cookie(response, SESSION_COOKIE, token, seconds=seconds)
    clear_login_nonce(response)
    clear_return(response)


def clear_login_nonce(response: Response) -> None:
    """The links and codes that this browser asked for are of no use after this."""

    _set_cookie(response, LOGIN_COOKIE, "", seconds=0)


def set_return_to_account(response: Response) -> None:
    _set_cookie(response, RETURN_COOKIE, "account", seconds=_LOGIN_SECONDS)


def clear_return(response: Response) -> None:
    _set_cookie(response, RETURN_COOKIE, "", seconds=0)


def is_for_account(request: Request) -> bool:
    return request.cookies.get(RETURN_COOKIE) == "account"


def path_after_login(request: Request) -> str:
    """One of two paths, never the value of the cookie."""

    return "/account" if is_for_account(request) else "/preferences"


def set_language(response: Response, language: ReaderLanguage) -> None:
    _set_cookie(
        response, reader_language.COOKIE, language.value, seconds=_LANGUAGE_SECONDS
    )


def set_login_nonce(response: Response, nonce: str) -> None:
    _set_cookie(response, LOGIN_COOKIE, nonce, seconds=_LOGIN_SECONDS)


def set_flow(response: Response, flow: str) -> None:
    _set_cookie(response, FLOW_COOKIE, flow, seconds=_FLOW_SECONDS)


def clear_flow(response: Response) -> None:
    _set_cookie(response, FLOW_COOKIE, "", seconds=0)


def set_known_browser(
    response: Response, ctx: WebContext, *, user_id: str, email: str
) -> None:
    browser = KnownBrowser(id=tokens.new(), user_id=user_id)
    proof = keys.mac(ctx.keys.rate_limit[0], _known_browser_message(browser, email))

    _set_cookie(
        response,
        KNOWN_BROWSER_COOKIE,
        f"{browser.id}.{user_id}.{proof}",
        seconds=_KNOWN_BROWSER_SECONDS,
    )


def forget_browser(response: Response) -> None:
    clear_session(response)
    _set_cookie(response, KNOWN_BROWSER_COOKIE, "", seconds=0)


def clear_session(response: Response) -> None:
    _set_cookie(response, SESSION_COOKIE, "", seconds=0)
