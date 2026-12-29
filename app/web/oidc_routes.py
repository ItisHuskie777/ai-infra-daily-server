from urllib.parse import urlencode

from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from app import metrics
from app.result import OnSuccess
from app.result import is_error
from app.web import access
from app.web import oidc
from app.web import reader_language
from app.web import tokens
from app.web.oidc import Entered
from app.web.oidc import Intent
from app.web.oidc import OidcError
from app.web.state import Ctx
from app.web.state import LoginLimiter

# Every answer is a redirect to a page of the service, so a code never stays in the
# address bar, and nothing that the provider or a stranger wrote is shown.
router = APIRouter()

_SEE_OTHER = 303


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=_SEE_OTHER)


def _refused(error: OidcError) -> Response:
    metrics.OIDC_LOGINS.increment(outcome=error.value)
    response = _redirect(f"/login?{urlencode({'refused': error.value})}")
    access.clear_flow(response)
    # A login for the account page asks the provider for more than a plain one. If that
    # is what failed, the next login must not ask for it again.
    access.clear_return(response)

    return response


@router.get("/oidc/start")
async def start(request: Request, ctx: Ctx, to: str = "") -> Response:
    """A link and not a form, since a browser does not let a form lead to another site
    under the content security policy of these pages. It changes nothing here."""

    if ctx.identity_provider is None:
        return _redirect("/login")

    intent = oidc.intent_of(to, is_for_account=access.is_for_account(request))
    flow = oidc.new_flow(ctx, intent)

    url = await ctx.identity_provider.login_url(
        state=flow.state,
        nonce=flow.nonce,
        challenge=flow.challenge,
        max_age=oidc.MAX_AGE if intent is Intent.ACCOUNT else None,
    )

    if is_error(url):
        return _refused(oidc.failure_of(url))

    response = _redirect(url)
    access.set_flow(response, oidc.cookie_of(ctx, flow))

    return response


async def _entered(
    request: Request, ctx: Ctx, limiter: LoginLimiter, *, login_nonce: str
) -> OnSuccess[Entered]:
    """The cheap checks come first: without the cookie of an attempt that this browser
    began, a callback reaches neither the database nor the provider."""

    flow = oidc.read_cookie(ctx, request.cookies.get(access.FLOW_COOKIE, ""))
    given = request.query_params

    if (
        ctx.identity_provider is None
        or flow is None
        or not tokens.is_equal(given.get("state", ""), flow.state)
    ):
        return OidcError.START_AGAIN

    if not limiter.admits(access.address_of(request)):
        return OidcError.BUSY

    if not await oidc.use_up(ctx, flow):
        return OidcError.START_AGAIN

    if "error" in given:
        return oidc.refusal_by_provider(given["error"])

    claims = await ctx.identity_provider.redeem(
        given.get("code", ""),
        verifier=flow.verifier,
        nonce=flow.nonce,
        sender=given.get("iss"),
    )

    if is_error(claims):
        return oidc.failure_of(claims)

    return await oidc.enter(
        ctx,
        claims,
        intent=flow.intent,
        language=reader_language.frame_of(request).language,
        login_nonce=login_nonce,
        replaces=request.cookies.get(access.SESSION_COOKIE),
    )


@router.get("/oidc/callback")
async def callback(request: Request, ctx: Ctx, limiter: LoginLimiter) -> Response:
    login_nonce = tokens.new()
    entered = await _entered(request, ctx, limiter, login_nonce=login_nonce)

    if is_error(entered):
        return _refused(OidcError(entered.value))

    if entered.consent_token != "":  # nosec B105
        response = _redirect(f"/confirm?token={entered.consent_token}")
        access.set_login_nonce(response, login_nonce)
        metrics.OIDC_LOGINS.increment(outcome="consent")
    else:
        response = _redirect(access.path_after_login(request))
        access.set_session(response, entered.session_token)
        metrics.OIDC_LOGINS.increment(outcome="session")

    access.clear_flow(response)

    return response
