from typing import Annotated

from fastapi import APIRouter
from fastapi import Form
from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app import keys
from app import links
from app import settings
from app import texts
from app.links import FeedbackClaims
from app.links import QuizClaims
from app.models import DigestStyle
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.pipeline import render
from app.result import ServiceError
from app.result import is_error
from app.web import access
from app.web import account
from app.web import account_mail
from app.web import pages
from app.web import reactions
from app.web import reader_language
from app.web import tokens
from app.web import webhook
from app.web.account_mail import MailReason
from app.web.pages import Button
from app.web.pages import Next
from app.web.reactions import ReactionError
from app.web.reader_language import Frame
from app.web.state import Ctx
from app.web.state import Limiter
from app.web.state import Stories

# None of these routes has a session, and none gives one: an email can be passed on.
#
# Mail scanners open every link of every email, some with HEAD, so a page that only
# shows a button reads nothing from the database that it can know without.
router = APIRouter()

_READ = ["GET", "HEAD"]


async def _frame(
    request: Request, ctx: Ctx, user_id: str, language: ReaderLanguage | None
) -> Frame:
    """In the language of the email that the link was in, which the link names. It is
    all that these pages say of the reader."""

    if language is None:
        user = await ctx.users.find_by_id(user_id)
        language = None if user is None else user.language

    return reader_language.frame_of(request, stored=language)


def _refusal(frame: Frame, error: ServiceError) -> HTMLResponse:
    said = pages.said_in(frame)

    match error:
        case ReactionError.EXPIRED:
            title, text, status = said.expired_title, said.expired, 400
        case ReactionError.GONE:
            title, text, status = said.gone_title, said.gone, 400
        case ReactionError.ALREADY_APPLIED:
            title, text, status = said.repeated_title, said.repeated, 200
        case _:
            title, text, status = said.link_broken_title, said.link_broken, 400

    return pages.message(
        frame,
        title,
        text,
        next=Next("/preferences", said.see_preferences),
        status=status,
    )


def _answer(frame: Frame, claims: QuizClaims) -> str:
    """Empty for an answer that the question does not have."""

    wording = texts.texts_in(frame.language)

    if claims.question is QuizQuestion.LENGTH:
        return wording.lengths.get(claims.answer, "")

    return next(
        (label for topic, label in wording.topics.items() if topic == claims.answer),
        "",
    )


def _effect(
    frame: Frame, claims: FeedbackClaims | QuizClaims, style: DigestStyle
) -> str:
    said = pages.said_in(frame)

    if isinstance(claims, FeedbackClaims):
        return said.noted_feedback

    match claims.question:
        case QuizQuestion.LENGTH:
            return said.noted_length.format(style=said.styles[style])
        case QuizQuestion.TOPICS:
            return said.noted_more.format(topic=_answer(frame, claims))
        case _:
            return said.noted_less.format(topic=_answer(frame, claims))


async def _apply[C: (FeedbackClaims, QuizClaims)](
    request: Request, ctx: Ctx, given: str, kind: type[C]
) -> HTMLResponse:
    token, language = links.split_language(given)
    claims = reactions.verify(ctx, token, kind=kind)

    if is_error(claims):
        return _refusal(reader_language.frame_of(request), claims)

    frame = await _frame(request, ctx, claims.user_id, language)
    outcome = await reactions.apply(ctx, claims)

    if is_error(outcome):
        return _refusal(frame, outcome)

    said = pages.said_in(frame)

    return pages.message(
        frame,
        said.noted_title,
        _effect(frame, claims, outcome),
        next=Next("/preferences", said.see_preferences),
    )


@router.api_route("/feedback", methods=_READ, response_class=HTMLResponse)
async def show_feedback(
    request: Request, ctx: Ctx, stories: Stories, token: str = ""
) -> HTMLResponse:
    signed, language = links.split_language(token)
    claims = reactions.verify(ctx, signed, kind=FeedbackClaims)

    if is_error(claims):
        return _refusal(reader_language.frame_of(request), claims)

    frame = await _frame(request, ctx, claims.user_id, language)
    said = pages.said_in(frame)
    story = await stories.find(claims.event_id)

    # There is nothing left to learn from, which a button would only say later.
    if story is None and claims.signal is not FeedbackSignal.MUTE_SOURCE:
        return _refusal(frame, ReactionError.GONE)

    return pages.message(
        frame,
        said.signal_titles[claims.signal],
        said.signal_effects[claims.signal],
        button=Button(
            "/feedback", said.signal_buttons[claims.signal], {"token": token}
        ),
        story="" if story is None else render.clean_line(story.headline),
        story_language="" if story is None else story.language,
    )


@router.post("/feedback", response_class=HTMLResponse)
async def apply_feedback(
    request: Request, ctx: Ctx, token: Annotated[str, Form()] = ""
) -> HTMLResponse:
    return await _apply(request, ctx, token, FeedbackClaims)


@router.api_route("/quiz", methods=_READ, response_class=HTMLResponse)
async def show_quiz(request: Request, ctx: Ctx, token: str = "") -> HTMLResponse:
    signed, language = links.split_language(token)
    claims = reactions.verify(ctx, signed, kind=QuizClaims)

    if is_error(claims):
        return _refusal(reader_language.frame_of(request), claims)

    frame = await _frame(request, ctx, claims.user_id, language)
    said = pages.said_in(frame)
    answer = _answer(frame, claims)

    if answer == "":
        return _refusal(frame, ReactionError.INVALID)

    return pages.message(
        frame,
        said.your_answer.format(answer=answer),
        texts.texts_in(frame.language).questions[claims.question],
        button=Button("/quiz", said.save_answer, {"token": token}),
    )


@router.post("/quiz", response_class=HTMLResponse)
async def apply_quiz(
    request: Request, ctx: Ctx, token: Annotated[str, Form()] = ""
) -> HTMLResponse:
    return await _apply(request, ctx, token, QuizClaims)


def _ask_for_address(
    frame: Frame, *, error: str = "", email: str = "", is_gone: bool = False
) -> HTMLResponse:
    """`is_gone` is for the link of an account that is no more. Nothing was refused
    then, and a mail program that posts by itself needs a success."""

    said = pages.said_in(frame)

    return pages.render(
        frame,
        "address",
        title=said.older_link_title if is_gone else said.unsubscribe_title,
        paragraphs=(said.older_link if is_gone else said.unsubscribe_ask,),
        action="/unsubscribe",
        email_label=said.email,
        label=said.send_link,
        hint="",
        error=error,
        email=email,
        status=400 if error else 200,
    )


@router.api_route("/unsubscribe", methods=_READ, response_class=HTMLResponse)
async def show_unsubscribe(request: Request, ctx: Ctx, token: str = "") -> HTMLResponse:
    if token == "":  # nosec B105
        return _ask_for_address(reader_language.frame_of(request))

    signed, language = links.split_language(token)
    user_id = links.verify_unsubscribe(ctx.keys.link, signed)

    if is_error(user_id):
        return _refusal(reader_language.frame_of(request), ReactionError.INVALID)

    frame = await _frame(request, ctx, user_id, language)
    said = pages.said_in(frame)

    return pages.message(
        frame,
        said.unsubscribe_title,
        said.unsubscribe_lead,
        button=Button("/unsubscribe", said.unsubscribe_button, {"token": token}),
    )


async def _mail_the_link(
    request: Request, ctx: Ctx, limiter: Limiter, email: str
) -> Response:
    frame = reader_language.frame_of(request)
    said = pages.said_in(frame)

    if not access.is_own_origin(request):
        return pages.cross_site(frame)

    ip = access.address_of(request)

    if not limiter.admits(ip):
        return pages.too_many_requests(frame)

    address = keys.normalise_email(email)

    if is_error(address):
        return _ask_for_address(frame, error=said.address_invalid, email=email)

    asked = await account_mail.request(
        ctx,
        reason=MailReason.UNSUBSCRIBE,
        email=address,
        ip=ip,
        nonce=tokens.new(),
        language=frame.language,
    )

    if is_error(asked):
        return pages.not_asked(frame, asked)

    return pages.message(frame, said.sent_title, said.unsubscribe_sent)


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

    signed, language = links.split_language(given)
    user_id = links.verify_unsubscribe(ctx.keys.link, signed)

    if is_error(user_id):
        return _refusal(reader_language.frame_of(request), ReactionError.INVALID)

    frame = await _frame(request, ctx, user_id, language)
    said = pages.said_in(frame)

    if not await account.unsubscribe(ctx, user_id):
        return _ask_for_address(frame, is_gone=True)

    if settings.uses_oidc():
        return pages.message(
            frame,
            said.unsubscribed_title,
            *said.provider_unsubscribed,
            next=Next(pages.PROVIDER_FOR_DIGEST, said.provider_start_again),
        )

    return pages.message(
        frame,
        said.unsubscribed_title,
        *said.unsubscribed,
        next=Next("/", said.sign_up_again),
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
