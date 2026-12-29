from collections.abc import Sequence
from typing import Annotated
from typing import NamedTuple

from fastapi import APIRouter
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from app import keys
from app import settings
from app import texts
from app.models import ReaderLanguage
from app.pipeline import render
from app.repositories.delivery_history import PastDelivery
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
from app.web import reader_language
from app.web import schedule_fields
from app.web import sign_in
from app.web import tokens
from app.web.access import Access
from app.web.access import AccessError
from app.web.account_mail import MailReason
from app.web.oidc import OidcError
from app.web.pages import Button
from app.web.pages import Next
from app.web.reader_language import Frame
from app.web.sign_in import Schedule
from app.web.sign_in import SignedIn
from app.web.sign_in import SignInError
from app.web.state import Ctx
from app.web.state import Limiter

router = APIRouter()

_SEE_OTHER = 303
_DELIVERIES_SHOWN = 14
_LOGIN_FOR_ACCOUNT = "/login?to=account"
# HEAD as well: these pages are opened from links in emails, which scanners ask for so.
_READ = ["GET", "HEAD"]
# After these another login ends the same way. Only a person can help.
_FOR_SUPPORT = frozenset(
    {
        OidcError.ADDRESS_TAKEN,
        OidcError.ADDRESS_UNVERIFIED,
        OidcError.CLOSED,
        OidcError.MISCONFIGURED,
        OidcError.PAUSED,
        OidcError.SUPPRESSED,
    }
)


class _DeliveryRow(NamedTuple):
    headline: str
    day: str
    note: str


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=_SEE_OTHER)


def _refused(
    request: Request, error: AccessError, *, login: str = "/login"
) -> Response:
    if error is AccessError.CROSS_SITE:
        return pages.cross_site(reader_language.frame_of(request))

    return _redirect(login)


def _sign_up_page(
    frame: Frame,
    *,
    error: str = "",
    email: str = "",
    is_signed_in: bool = False,
    is_subscribed: bool = False,
) -> HTMLResponse:
    """`is_subscribed` is for a reader who is logged in, and has nothing to sign up
    for."""

    said = pages.said_in(frame)

    return pages.render(
        frame,
        "landing",
        title=said.landing_title,
        is_signed_in=is_signed_in,
        is_subscribed=is_subscribed,
        is_wide=True,
        wording=texts.texts_in(frame.language),
        provider_url=pages.PROVIDER_FOR_DIGEST if settings.uses_oidc() else "",
        error=error,
        email=email,
        status=400 if error else 200,
    )


def _login_page(frame: Frame, *, error: str = "", email: str = "") -> HTMLResponse:
    said = pages.said_in(frame)

    return pages.render(
        frame,
        "address",
        title=said.log_in,
        current="/login",
        paragraphs=(said.login_lead,),
        action="/login",
        email_label=said.email,
        label=said.send_link,
        hint="",
        error=error,
        email=email,
        status=400 if error else 200,
    )


def _provider_login_page(frame: Frame, *, refused: str) -> HTMLResponse:
    """`refused` comes from the address of the page, where anybody can write, so only a
    reason with a text of its own is said. Not an error status: the page is in order,
    and a provider that is away must not set off the alert for this service."""

    said = pages.said_in(frame)
    refusal = said.refusals.get(refused, "")

    return pages.render(
        frame,
        "login",
        title=said.refused_title if refusal else said.log_in,
        current="/login",
        paragraphs=(refusal or said.provider_lead,),
        provider_url=pages.PROVIDER,
        asks_support=refused in _FOR_SUPPORT,
        label=said.log_in_again if refusal else said.provider_button,
    )


def _sent_page(frame: Frame, *, has_nonce: bool, error: str = "") -> HTMLResponse:
    """The code is asked for whether a mail was sent or not."""

    return pages.render(
        frame,
        "sent",
        title=pages.said_in(frame).sent_title,
        has_nonce=has_nonce,
        error=error,
        status=400 if error else 200,
    )


def _nonce_of(request: Request) -> str:
    return request.cookies.get(access.LOGIN_COOKIE, "")


async def _subscribe_page(
    ctx: Ctx,
    frame: Frame,
    *,
    token: str,
    link: OpenToken,
    error: str = "",
    typed: tuple[str, str] | None = None,
) -> HTMLResponse:
    """`typed` is the hour and the timezone of a refused form."""

    said = pages.said_in(frame)
    user = await ctx.users.find_by_id(link.user_id)

    if user is None:
        return _broken_link_page(frame)

    hour, zone = str(user.delivery_hour), user.timezone

    # Nobody chose the timezone of a new account. UTC is seldom right, and a list that
    # shows it chosen is passed over.
    if user.status is UserStatus.PENDING and zone == "UTC":
        zone = ""

    if typed is not None:
        hour, zone = typed

    if zone not in preferences.TIMEZONES:
        zone = ""

    return pages.render(
        frame,
        "subscribe",
        title=said.subscribe_title,
        email=link.email,
        token=token,
        hour=schedule_fields.hour_of(hour),
        zone=zone,
        zone_groups=schedule_fields.zone_groups(zone, frame.language, ctx.clock.now()),
        error=error,
        status=400 if error else 200,
    )


def _broken_link_page(frame: Frame) -> HTMLResponse:
    said = pages.said_in(frame)

    if settings.uses_oidc():
        return pages.message(
            frame,
            said.link_broken_title,
            said.provider_link_invalid,
            next=Next("/login", said.log_in),
            status=400,
        )

    return pages.message(
        frame,
        said.link_invalid_title,
        *said.link_invalid,
        next=Next("/login", said.new_link),
        status=400,
    )


def _spent_page(frame: Frame) -> HTMLResponse:
    """Without the cookie, the links of the mails so far are of no use either."""

    said = pages.said_in(frame)

    page = pages.message(
        frame,
        said.code_spent_title,
        said.code_spent,
        next=Next("/login", said.new_link),
        status=400,
    )

    access.clear_login_nonce(page)

    return page


async def _link_page(
    request: Request, ctx: Ctx, token: str, link: OnSuccess[OpenToken]
) -> HTMLResponse:
    if is_error(link):
        return _broken_link_page(reader_language.frame_of(request))

    user = await ctx.users.find_by_id(link.user_id)

    frame = reader_language.frame_of(
        request, stored=None if user is None else user.language
    )

    if link.purpose is LoginPurpose.CONFIRM:
        return await _subscribe_page(ctx, frame, token=token, link=link)

    said = pages.said_in(frame)

    return pages.message(
        frame,
        said.log_in,
        said.login_confirm.format(email=link.email),
        button=Button("/confirm", said.log_in, {"token": token}),
    )


async def _send_link(
    request: Request,
    ctx: Ctx,
    frame: Frame,
    *,
    reason: MailReason,
    email: str,
    ip: str,
) -> Response:
    """A browser that asks again keeps its nonce, so when the limit drops the new mail,
    the link it was sent before still works."""

    nonce = _nonce_of(request)

    if len(nonce) != tokens.LENGTH:
        nonce = tokens.new()

    asked = await account_mail.request(
        ctx,
        reason=reason,
        email=email,
        ip=ip,
        nonce=nonce,
        browser=access.known_browser(ctx, request, email),
        language=frame.language,
    )

    if is_error(asked):
        return pages.not_asked(frame, asked)

    response = _redirect("/signup/sent")
    access.set_login_nonce(response, nonce)

    return response


def _turned_away(request: Request, limiter: Limiter, frame: Frame) -> Response | None:
    """For the forms that anybody can send, all of which are about login by mail."""

    if settings.uses_oidc():
        return _redirect("/login")

    if not access.is_own_origin(request):
        return pages.cross_site(frame)

    if not limiter.admits(access.address_of(request)):
        return pages.too_many_requests(frame)

    return None


def _enter(request: Request, ctx: Ctx, opened: SignedIn) -> Response:
    response = _redirect(access.path_after_login(request))
    access.set_session(response, opened.session_token)

    if not settings.uses_oidc():
        access.set_known_browser(
            response, ctx, user_id=opened.user_id, email=opened.email
        )

    return response


@router.api_route("/", methods=_READ, response_class=HTMLResponse)
async def home(request: Request, ctx: Ctx) -> HTMLResponse:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _sign_up_page(reader_language.frame_of(request))

    user = allowed.session.user

    # Somebody who stopped the digest comes here from the account page to start it
    # again, so they still get the form.
    return _sign_up_page(
        reader_language.account_frame(user.language),
        is_signed_in=True,
        is_subscribed=user.status is UserStatus.ACTIVE,
    )


@router.post("/signup")
async def sign_up(
    request: Request, ctx: Ctx, limiter: Limiter, email: Annotated[str, Form()] = ""
) -> Response:
    frame = reader_language.frame_of(request)
    said = pages.said_in(frame)
    refusal = _turned_away(request, limiter, frame)

    if refusal is not None:
        return refusal

    ip = access.address_of(request)
    address = keys.normalise_email(email)

    if is_error(address):
        return _sign_up_page(frame, error=said.address_invalid, email=email)

    if not sign_in.is_allowed(address):
        domains = said.address_joiner.join(
            f"@{domain}" for domain in settings.SIGNUP_ALLOWED_DOMAINS
        )

        return _sign_up_page(
            frame, error=said.address_foreign.format(domains=domains), email=email
        )

    if await ctx.system_flags.is_set(SystemFlag.SIGNUP_PAUSED):
        return pages.message(
            frame, said.sign_up_paused_title, said.sign_up_paused, status=503
        )

    return await _send_link(
        request, ctx, frame, reason=MailReason.SIGN_UP, email=address, ip=ip
    )


@router.get("/signup/sent")
async def link_sent(request: Request) -> Response:
    if settings.uses_oidc():
        return _redirect("/login")

    return _sent_page(
        reader_language.frame_of(request), has_nonce=_nonce_of(request) != ""
    )


@router.post("/code")
async def use_code(
    request: Request, ctx: Ctx, limiter: Limiter, code: Annotated[str, Form()] = ""
) -> Response:
    """What the link in the mail does, for a mail that was opened elsewhere. The code
    counts only together with the cookie of this browser."""

    frame = reader_language.frame_of(request)
    refusal = _turned_away(request, limiter, frame)

    if refusal is not None:
        return refusal

    nonce = _nonce_of(request)
    redeemed = await sign_in.redeem_code(ctx, typed=code, nonce=nonce)

    if redeemed is SignInError.CODE_SPENT:
        return _spent_page(frame)

    if is_error(redeemed):
        return _sent_page(
            frame, has_nonce=nonce != "", error=pages.said_in(frame).code_wrong
        )

    # The page to subscribe asks for the consent, the hour and the timezone.
    if redeemed.purpose is LoginPurpose.CONFIRM:
        return _redirect(f"/confirm?token={redeemed.token}")

    opened = await sign_in.open_session(
        ctx,
        token=redeemed.token,
        nonce=nonce,
        replaces=request.cookies.get(access.SESSION_COOKIE),
        consent="",
        ip=access.address_of(request),
    )

    return (
        _broken_link_page(frame) if is_error(opened) else _enter(request, ctx, opened)
    )


@router.api_route("/login", methods=_READ, response_class=HTMLResponse)
async def login(request: Request, to: str = "", refused: str = "") -> HTMLResponse:
    frame = reader_language.frame_of(request)

    page = (
        _provider_login_page(frame, refused=refused)
        if settings.uses_oidc()
        else _login_page(frame)
    )

    if to == "account":
        access.set_return_to_account(page)

    return page


@router.post("/login")
async def ask_for_login(
    request: Request, ctx: Ctx, limiter: Limiter, email: Annotated[str, Form()] = ""
) -> Response:
    frame = reader_language.frame_of(request)
    refusal = _turned_away(request, limiter, frame)

    if refusal is not None:
        return refusal

    ip = access.address_of(request)
    address = keys.normalise_email(email)

    if is_error(address):
        return _login_page(
            frame, error=pages.said_in(frame).address_invalid, email=email
        )

    return await _send_link(
        request, ctx, frame, reason=MailReason.LOGIN, email=address, ip=ip
    )


@router.api_route("/confirm", methods=_READ, response_class=HTMLResponse)
async def confirm(request: Request, ctx: Ctx, token: str = "") -> HTMLResponse:
    link = await sign_in.find_link(ctx, token=token, nonce=_nonce_of(request))

    return await _link_page(request, ctx, token, link)


@router.post("/confirm")
async def use_link(
    request: Request,
    ctx: Ctx,
    *,
    token: Annotated[str, Form()] = "",
    consent: Annotated[str, Form()] = "",
    delivery_hour: Annotated[str | None, Form()] = None,
    timezone: Annotated[str | None, Form()] = None,
) -> Response:
    if not access.is_own_origin(request):
        return pages.cross_site(reader_language.frame_of(request))

    nonce = _nonce_of(request)
    is_scheduled = delivery_hour is not None or timezone is not None
    typed = (delivery_hour or "", timezone or "")

    opened = await sign_in.open_session(
        ctx,
        token=token,
        nonce=nonce,
        replaces=request.cookies.get(access.SESSION_COOKIE),
        consent=consent,
        ip=access.address_of(request),
        schedule=Schedule(
            delivery_hour=schedule_fields.hour_of(typed[0]), timezone=typed[1]
        )
        if is_scheduled
        else None,
    )

    if not is_error(opened):
        return _enter(request, ctx, opened)

    link = await sign_in.find_link(ctx, token=token, nonce=nonce)

    if opened is SignInError.SCHEDULE_INVALID and not is_error(link):
        frame = reader_language.frame_of(
            request, stored=sign_in.consent_language(consent)
        )

        return await _subscribe_page(
            ctx,
            frame,
            token=token,
            link=link,
            error=pages.said_in(frame).schedule_invalid,
            typed=typed,
        )

    # The text changed while the page was open: the page is shown again, with the new.
    if opened is SignInError.CONSENT_MISSING:
        return await _link_page(request, ctx, token, link)

    return _broken_link_page(reader_language.frame_of(request))


@router.post("/logout")
async def log_out(
    request: Request, ctx: Ctx, csrf: Annotated[str, Form()] = ""
) -> Response:
    allowed = await access.may_change(ctx, request, csrf=csrf)

    if isinstance(allowed, Access):
        await ctx.sessions.delete(allowed.session.token_hash)
    elif allowed is AccessError.CROSS_SITE:
        return pages.cross_site(reader_language.frame_of(request))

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
        return pages.cross_site(reader_language.frame_of(request))

    response = _redirect("/")
    access.clear_session(response)

    return response


@router.api_route("/preferences", methods=_READ)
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
        return _refused(request, AccessError(allowed.value))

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
            ctx,
            current or user,
            csrf=allowed.csrf_token or "",
            error=saved,
            typed=form,
        )

    response = _redirect("/preferences?saved=1")

    if not is_error(parsed) and parsed.preferences.language is not None:
        access.set_language(response, parsed.preferences.language)

    return response


def _delivery_rows(
    deliveries: Sequence[PastDelivery], language: ReaderLanguage
) -> list[_DeliveryRow]:
    said = texts.texts_in(language).pages

    return [
        _DeliveryRow(
            # The page is about the digest, so its name before each would say nothing.
            headline=(past.subject or said.untitled_email).removeprefix(
                render.SUBJECT_PREFIX
            ),
            day=texts.long_date(past.local_date, language),
            note=said.states.get(past.state, said.on_its_way),
        )
        for past in deliveries
    ]


async def _account_page(ctx: Ctx, allowed: Access, *, error: str = "") -> HTMLResponse:
    session = allowed.session
    user = session.user
    frame = reader_language.account_frame(user.language)

    return pages.render(
        frame,
        "account",
        title=pages.said_in(frame).account,
        current="/account",
        is_signed_in=True,
        email=user.email,
        is_subscribed=user.status is UserStatus.ACTIVE,
        is_recent=session.is_recent,
        hour=f"{user.delivery_hour:02}:00",
        zone=schedule_fields.place_of(user.timezone, user.language),
        provider_url=pages.PROVIDER_FOR_DIGEST if settings.uses_oidc() else "",
        login_url=_LOGIN_FOR_ACCOUNT,
        deliveries=_delivery_rows(
            await ctx.delivery_history.list_recent(user.id, limit=_DELIVERIES_SHOWN),
            user.language,
        ),
        csrf=allowed.csrf_token or "",
        error=error,
        status=400 if error else 200,
    )


@router.get("/account")
async def show_account(request: Request, ctx: Ctx) -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _redirect(_LOGIN_FOR_ACCOUNT)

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
        return _refused(request, AccessError(allowed.value), login=_LOGIN_FOR_ACCOUNT)

    user_id = allowed.session.user.id
    frame = reader_language.account_frame(allowed.session.user.language)
    said = pages.said_in(frame)

    match action:
        case "unsubscribe":
            await account.unsubscribe(ctx, user_id)

            return _redirect("/account")
        case "delete" if not allowed.session.is_recent:
            return _redirect(_LOGIN_FOR_ACCOUNT)
        case "delete" if sure == "yes":
            await account.delete(ctx, user_id)
            response = pages.message(frame, said.deleted_title, said.deleted)
            access.forget_browser(response)

            return response
        case _:
            return await _account_page(ctx, allowed, error=said.delete_unticked)
