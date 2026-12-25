# NOTE: What the links in an email lead to, and the webhook of the mail provider. None
# of these has a session, and none gives one.

from typing import Annotated

from fastapi import APIRouter
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app import keys
from app import links
from app.links import ActionPurpose
from app.models import FeedbackSignal
from app.result import ServiceError
from app.result import is_error
from app.web import access
from app.web import account
from app.web import account_mail
from app.web import pages
from app.web import reactions
from app.web import tokens
from app.web import webhook
from app.web.account_mail import MailReason
from app.web.pages import Button
from app.web.reactions import ReactionError
from app.web.state import Ctx
from app.web.state import Limiter

router = APIRouter()

_SIGNALS = {
    FeedbackSignal.MORE_LIKE_THIS.value: "Show more stories like this one.",
    FeedbackSignal.LESS_LIKE_THIS.value: "Show fewer stories like this one.",
    FeedbackSignal.MUTE_SOURCE.value: "Stop using the source of this story.",
}
_NOT_VALID = ("Invalid link", "This link is not valid.", 400)
_REFUSED: dict[ServiceError, tuple[str, str, int]] = {
    ReactionError.EXPIRED: ("Link expired", "This link has expired.", 400),
    ReactionError.GONE: (
        "Story not found",
        "This story is too old to learn from. Nothing was changed.",
        400,
    ),
    ReactionError.ALREADY_APPLIED: (
        "Already done",
        "This link was used before; nothing changed.",
        200,
    ),
}


def _refusal(error: ServiceError) -> HTMLResponse:
    title, text, status = _REFUSED.get(error, _NOT_VALID)

    return pages.message(title, text, status=status)


async def _apply(ctx: Ctx, token: str, purpose: ActionPurpose) -> HTMLResponse:
    claims = reactions.verify(ctx, token, purpose=purpose)

    if is_error(claims):
        return _refusal(claims)

    outcome = await reactions.apply(ctx, claims)

    return (
        _refusal(outcome)
        if is_error(outcome)
        else pages.message("Thanks, noted", outcome)
    )


@router.get("/feedback", response_class=HTMLResponse)
async def show_feedback(ctx: Ctx, token: str = "") -> HTMLResponse:
    claims = reactions.verify(ctx, token, purpose="feedback")

    if is_error(claims):
        return _refusal(claims)

    signal = links.split_scope(claims.scope)[0]

    return pages.message(
        "Confirm",
        _SIGNALS.get(signal, "Apply this feedback."),
        button=Button("/feedback", "Confirm", {"token": token}),
    )


@router.post("/feedback", response_class=HTMLResponse)
async def apply_feedback(ctx: Ctx, token: Annotated[str, Form()] = "") -> HTMLResponse:
    return await _apply(ctx, token, "feedback")


@router.get("/quiz", response_class=HTMLResponse)
async def show_quiz(ctx: Ctx, token: str = "") -> HTMLResponse:
    claims = reactions.verify(ctx, token, purpose="quiz")

    if is_error(claims):
        return _refusal(claims)

    return pages.message(
        "Confirm",
        "Save this answer for tomorrow's digest.",
        button=Button("/quiz", "Confirm", {"token": token}),
    )


@router.post("/quiz", response_class=HTMLResponse)
async def apply_quiz(ctx: Ctx, token: Annotated[str, Form()] = "") -> HTMLResponse:
    return await _apply(ctx, token, "quiz")


def _ask_for_address(*, error: str = "", email: str = "") -> HTMLResponse:
    return pages.render(
        "address",
        title="Unsubscribe",
        paragraphs=(
            "The link at the foot of every email unsubscribes you at once. Without it, "
            "enter your address and we send you such a link.",
        ),
        action="/unsubscribe",
        label="Send me the link",
        consent="",
        error=error,
        email=email,
        status=400 if error else 200,
    )


@router.get("/unsubscribe", response_class=HTMLResponse)
async def show_unsubscribe(ctx: Ctx, token: str = "") -> HTMLResponse:
    if token == "":  # nosec B105
        return _ask_for_address()

    if is_error(links.verify_unsubscribe(ctx.keys.link, token)):
        return _refusal(ReactionError.INVALID)

    return pages.message(
        "Unsubscribe",
        "You will not receive the daily email any more. Your account stays; you can "
        "delete it after you log in.",
        button=Button("/unsubscribe", "Unsubscribe", {"token": token}),
    )


async def _mail_the_link(
    request: Request, ctx: Ctx, limiter: Limiter, email: str
) -> Response:
    if not access.is_own_origin(request):
        return pages.cross_site()

    ip = access.address_of(request)

    if not limiter.admits(ip):
        return pages.too_many_requests()

    address = keys.normalise_email(email)

    if is_error(address):
        return _ask_for_address(
            error="Please enter a valid email address.", email=email
        )

    asked = await account_mail.request(
        ctx, reason=MailReason.UNSUBSCRIBE, email=address, ip=ip, nonce=tokens.new()
    )

    if is_error(asked):
        return pages.too_many_requests()

    return pages.message(
        "Check your inbox",
        "If this address receives the daily email, a mail with a link to stop it is on "
        "its way.",
    )


@router.post("/unsubscribe")
async def unsubscribe(
    request: Request,
    ctx: Ctx,
    limiter: Limiter,
    *,
    token: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
) -> Response:
    """A mail client posts here by itself (RFC 8058): the token is in the address, there
    is no cookie and no `Origin`, and the answer must not be a redirect."""

    given = request.query_params.get("token", "") or token

    if given == "":  # nosec B105
        return await _mail_the_link(request, ctx, limiter, email)

    user_id = links.verify_unsubscribe(ctx.keys.link, given)

    if is_error(user_id):
        return _refusal(ReactionError.INVALID)

    await account.unsubscribe(ctx, user_id)

    return pages.message(
        "Unsubscribed",
        "You will not receive the daily email any more. One that is already on its way "
        "may still arrive.",
    )


@router.post("/webhooks/resend")
async def receive_event(request: Request, ctx: Ctx) -> JSONResponse:
    received = await webhook.receive(
        ctx,
        await request.body(),
        message_id=request.headers.get("svix-id", ""),
        timestamp=request.headers.get("svix-timestamp", ""),
        signatures=request.headers.get("svix-signature", ""),
    )

    if is_error(received):
        return JSONResponse({"error": "refused"}, status_code=400)

    return JSONResponse({"ok": True})
