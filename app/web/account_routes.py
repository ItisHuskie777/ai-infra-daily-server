from typing import Annotated

from fastapi import APIRouter
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from app import keys
from app import settings
from app.repositories.login_tokens import LoginPurpose
from app.repositories.login_tokens import OpenToken
from app.repositories.system_flags import SystemFlag
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import is_error
from app.web import access
from app.web import account
from app.web import account_mail
from app.web import pages
from app.web import preference_form
from app.web import preferences
from app.web import sign_in
from app.web import tokens
from app.web.access import Access
from app.web.access import AccessError
from app.web.account_mail import MailReason
from app.web.pages import Button
from app.web.sign_in import SignInError
from app.web.state import Ctx
from app.web.state import Limiter

router = APIRouter()

_SEE_OTHER = 303
_DELIVERIES_SHOWN = 14
_LINK_INVALID = (
    "This link cannot be used. It works once, for 15 minutes, and only in the browser "
    "in which you asked for it."
)


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=_SEE_OTHER)


def _refused(error: AccessError) -> Response:
    if error is AccessError.CROSS_SITE:
        return pages.cross_site()

    return _redirect("/login")


def _sign_up_page(*, error: str = "", email: str = "") -> HTMLResponse:
    return pages.render(
        "address",
        title="AI news, once a day",
        paragraphs=(
            "One email a day with the news on AI systems that matters to you: grouped "
            "by story, short, and shaped by your answers.",
        ),
        action="/signup",
        label="Sign up",
        hint="We send a link to this address. You subscribe on the page it opens, "
        "and nothing else is sent to an address that does not.",
        error=error,
        email=email,
        status=400 if error else 200,
    )


def _login_page(*, error: str = "", email: str = "") -> HTMLResponse:
    return pages.render(
        "address",
        title="Log in",
        paragraphs=("There is no password. We send you a link that logs you in.",),
        action="/login",
        label="Send me a link",
        hint="",
        error=error,
        email=email,
        status=400 if error else 200,
    )


def _is_allowed(email: str) -> bool:
    allowed = settings.SIGNUP_ALLOWED_DOMAINS

    return allowed == ("*",) or email.rpartition("@")[2] in allowed


def _link_page(token: str, link: OnSuccess[OpenToken]) -> HTMLResponse:
    if is_error(link):
        return pages.message("Link not valid", _LINK_INVALID, status=400)

    if link.purpose is LoginPurpose.LOGIN:
        return pages.message(
            "Continue",
            f"You are about to log in as {link.email}.",
            button=Button("/confirm", "Continue", {"token": token}),
        )

    return pages.message(
        "Subscribe",
        f"The digest will be sent to {link.email}.",
        sign_in.CONSENT_TEXT,
        button=Button(
            "/confirm",
            "Subscribe",
            {"token": token, "consent": sign_in.CONSENT_TEXT_VERSION},
        ),
    )


async def _send_link(
    request: Request, ctx: Ctx, *, reason: MailReason, email: str, ip: str
) -> Response:
    """A browser that asks again keeps its nonce, so when the limit drops the new mail,
    the link it was sent before still works."""

    nonce = request.cookies.get(access.LOGIN_COOKIE, "")

    if len(nonce) != tokens.LENGTH:
        nonce = tokens.new()

    asked = await account_mail.request(
        ctx,
        reason=reason,
        email=email,
        ip=ip,
        nonce=nonce,
        browser=access.known_browser(ctx, request, email),
    )

    if is_error(asked):
        return pages.too_many_requests()

    response = _redirect("/signup/sent")
    access.set_login_nonce(response, nonce)

    return response


@router.get("/", response_class=HTMLResponse)
async def home() -> HTMLResponse:
    return _sign_up_page()


@router.post("/signup")
async def sign_up(
    request: Request, ctx: Ctx, limiter: Limiter, email: Annotated[str, Form()] = ""
) -> Response:
    if not access.is_own_origin(request):
        return pages.cross_site()

    ip = access.address_of(request)

    if not limiter.admits(ip):
        return pages.too_many_requests()

    address = keys.normalise_email(email)

    if is_error(address):
        return _sign_up_page(error="Please enter a valid email address.", email=email)

    if not _is_allowed(address):
        return _sign_up_page(
            error="Sign-up is open only to addresses of the company.", email=email
        )

    if await ctx.system_flags.is_set(SystemFlag.SIGNUP_PAUSED):
        return pages.message(
            "Sign-up is paused",
            "We are not taking new readers at the moment. Please try again later.",
            status=503,
        )

    return await _send_link(
        request, ctx, reason=MailReason.SIGN_UP, email=address, ip=ip
    )


@router.get("/signup/sent", response_class=HTMLResponse)
async def link_sent() -> HTMLResponse:
    return pages.message(
        "Check your inbox",
        "If the address can be used here, a mail with a link is on its way. The link "
        "works for 15 minutes, once, and in this browser only.",
        "Nothing after a few minutes? Look in the spam folder, then ask again.",
        "An address that has refused our mail, or reported it as spam, gets none, not "
        "even this one. Write to us at the address below to use, export or delete such "
        "an account.",
    )


@router.get("/login", response_class=HTMLResponse)
async def login() -> HTMLResponse:
    return _login_page()


@router.post("/login")
async def ask_for_login(
    request: Request, ctx: Ctx, limiter: Limiter, email: Annotated[str, Form()] = ""
) -> Response:
    if not access.is_own_origin(request):
        return pages.cross_site()

    ip = access.address_of(request)

    if not limiter.admits(ip):
        return pages.too_many_requests()

    address = keys.normalise_email(email)

    if is_error(address):
        return _login_page(error="Please enter a valid email address.", email=email)

    return await _send_link(request, ctx, reason=MailReason.LOGIN, email=address, ip=ip)


@router.get("/confirm", response_class=HTMLResponse)
async def confirm(request: Request, ctx: Ctx, token: str = "") -> HTMLResponse:
    nonce = request.cookies.get(access.LOGIN_COOKIE, "")

    return _link_page(token, await sign_in.find_link(ctx, token=token, nonce=nonce))


@router.post("/confirm")
async def use_link(
    request: Request,
    ctx: Ctx,
    *,
    token: Annotated[str, Form()] = "",
    consent: Annotated[str, Form()] = "",
) -> Response:
    if not access.is_own_origin(request):
        return pages.cross_site()

    nonce = request.cookies.get(access.LOGIN_COOKIE, "")

    opened = await sign_in.open_session(
        ctx,
        token=token,
        nonce=nonce,
        replaces=request.cookies.get(access.SESSION_COOKIE),
        consent=consent,
        ip=access.address_of(request),
    )

    # The text changed while the page was open: the page is shown again, with the new.
    if opened is SignInError.CONSENT_MISSING:
        return _link_page(token, await sign_in.find_link(ctx, token=token, nonce=nonce))

    if is_error(opened):
        return _link_page(token, opened)

    response = _redirect("/preferences")
    access.set_session(response, opened.session_token)
    access.set_known_browser(response, ctx, user_id=opened.user_id, email=opened.email)

    return response


@router.post("/logout")
async def log_out(
    request: Request, ctx: Ctx, csrf: Annotated[str, Form()] = ""
) -> Response:
    allowed = await access.may_change(ctx, request, csrf=csrf)

    if isinstance(allowed, Access):
        await ctx.sessions.delete(allowed.session.token_hash)
    elif allowed is AccessError.CROSS_SITE:
        return pages.cross_site()

    response = _redirect("/")
    access.clear_session(response)

    return response


@router.post("/logout-all")
async def log_out_everywhere(
    request: Request, ctx: Ctx, csrf: Annotated[str, Form()] = ""
) -> Response:
    allowed = await access.may_change(ctx, request, csrf=csrf)

    if isinstance(allowed, Access):
        await ctx.sessions.delete_all_of(allowed.session.user.id)
    elif allowed is AccessError.CROSS_SITE:
        return pages.cross_site()

    response = _redirect("/")
    access.clear_session(response)

    return response


@router.get("/preferences")
async def show_preferences(request: Request, ctx: Ctx, saved: str = "") -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _redirect("/login")

    return await preference_form.page(
        ctx, allowed.session.user, csrf=allowed.csrf_token or "", is_saved=saved == "1"
    )


@router.post("/preferences")
async def save_preferences(request: Request, ctx: Ctx) -> Response:
    form = preference_form.fields_of(await request.form())
    allowed = await access.may_change(ctx, request, csrf=form.get("csrf", ""))

    if not isinstance(allowed, Access):
        return _refused(AccessError(allowed.value))

    user = allowed.session.user
    parsed = await preference_form.parse(ctx, user, form)

    saved = (
        parsed
        if is_error(parsed)
        else await preferences.save(
            ctx,
            user.id,
            parsed.preferences,
            version=parsed.version,
            sources=parsed.sources,
        )
    )

    if is_error(saved):
        # The page shows what is stored now, so after a conflict the next try works.
        current = await ctx.users.find_by_id(user.id)

        return await preference_form.page(
            ctx, current or user, csrf=allowed.csrf_token or "", error=saved
        )

    return _redirect("/preferences?saved=1")


async def _account_page(ctx: Ctx, allowed: Access, *, error: str = "") -> HTMLResponse:
    session = allowed.session

    return pages.render(
        "account",
        title="Account",
        signed_in=True,
        email=session.user.email,
        is_subscribed=session.user.status is UserStatus.ACTIVE,
        is_recent=session.is_recent,
        deliveries=await ctx.delivery_history.list_recent(
            session.user.id, limit=_DELIVERIES_SHOWN
        ),
        csrf=allowed.csrf_token or "",
        error=error,
        status=400 if error else 200,
    )


@router.get("/account")
async def show_account(request: Request, ctx: Ctx) -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _redirect("/login")

    return await _account_page(ctx, allowed)


@router.post("/account")
async def change_account(
    request: Request,
    ctx: Ctx,
    *,
    csrf: Annotated[str, Form()] = "",
    action: Annotated[str, Form()] = "",
    sure: Annotated[str, Form()] = "",
) -> Response:
    allowed = await access.may_change(ctx, request, csrf=csrf)

    if not isinstance(allowed, Access):
        return _refused(AccessError(allowed.value))

    user_id = allowed.session.user.id

    match action:
        case "unsubscribe":
            await account.unsubscribe(ctx, user_id)

            return _redirect("/account")
        case "delete" if not allowed.session.is_recent:
            return _redirect("/login")
        case "delete" if sure == "yes":
            await account.delete(ctx, user_id)

            response = pages.message(
                "Account deleted",
                "Your account and what was stored about you are deleted. An email that "
                "was already on its way may still arrive.",
            )

            access.forget_browser(response)

            return response
        case _:
            return await _account_page(
                ctx, allowed, error="Tick the box to delete the account."
            )
