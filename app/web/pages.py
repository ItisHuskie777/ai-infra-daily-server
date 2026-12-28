from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from fastapi.responses import HTMLResponse
from jinja2 import Environment
from jinja2 import FileSystemLoader
from jinja2 import StrictUndefined

from app import settings
from app import texts
from app.models import ReaderLanguage
from app.pipeline import render as mail
from app.result import ServiceError
from app.texts import PageTexts
from app.web import access
from app.web.account_mail import AccountMailError
from app.web.reader_language import Frame

# Where a login at the provider of the company starts, and one that also subscribes.
PROVIDER = "/oidc/start"
PROVIDER_FOR_DIGEST = "/oidc/start?to=digest"
_ENVIRONMENT = Environment(
    loader=FileSystemLoader(
        Path(__file__).resolve().parents[2] / "templates" / "web",
    ),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    auto_reload=False,
)


class Button(NamedTuple):
    """A form that is one button: what a link in an email leads to."""

    action: str
    label: str
    fields: Mapping[str, str]


class Next(NamedTuple):
    path: str
    label: str


def said_in(frame: Frame) -> PageTexts:
    return texts.texts_in(frame.language).pages


def render(
    frame: Frame,
    template: str,
    *,
    title: str,
    status: int = 200,
    error: str = "",
    current: str = "",
    is_signed_in: bool = False,
    is_wide: bool = False,
    **values: object,
) -> HTMLResponse:
    """`current` is the path of the entry in the navigation that this page is."""

    html = _ENVIRONMENT.get_template(f"{template}.html.j2").render(
        site_name=mail.DIGEST_NAME,
        support_email=settings.SUPPORT_EMAIL,
        privacy_url=settings.PRIVACY_URL,
        language=frame.language.value,
        said=said_in(frame),
        switch_url=frame.switch_url,
        other=texts.texts_in(
            ReaderLanguage.EN
            if frame.language is ReaderLanguage.ZH
            else ReaderLanguage.ZH
        ),
        title=title,
        error=error,
        current=current,
        is_signed_in=is_signed_in,
        is_wide=is_wide,
        **values,
    )

    response = HTMLResponse(html, status_code=status)

    if frame.is_chosen:
        access.set_language(response, frame.language)

    return response


def message(
    frame: Frame,
    title: str,
    *paragraphs: str,
    button: Button | None = None,
    next: Next | None = None,
    story: str = "",
    story_language: str = "",
    status: int = 200,
) -> HTMLResponse:
    """`story` is what the page is about, in the words of the email."""

    return render(
        frame,
        "message",
        title=title,
        paragraphs=paragraphs,
        button=button,
        next=next,
        story=story,
        story_language=story_language,
        status=status,
    )


def cross_site(frame: Frame) -> HTMLResponse:
    said = said_in(frame)

    return message(frame, said.cross_site_title, said.cross_site, status=403)


def too_many_requests(frame: Frame) -> HTMLResponse:
    said = said_in(frame)
    page = message(frame, said.too_many_title, said.too_many, status=429)
    page.headers["retry-after"] = "3600"

    return page


def try_later(frame: Frame) -> HTMLResponse:
    """Everybody together asked for too many mails. Not a 5xx: a flood of requests
    would otherwise set off the alert for errors of the service."""

    said = said_in(frame)
    page = message(frame, said.try_later_title, said.try_later, status=429)
    page.headers["retry-after"] = "3600"

    return page


def not_asked(frame: Frame, error: ServiceError) -> HTMLResponse:
    """Why no mail was asked for, which is the same for every address."""

    if error is AccountMailError.TRY_LATER:
        return try_later(frame)

    return too_many_requests(frame)


def unreadable(frame: Frame, *, status: int) -> HTMLResponse:
    """For a form that is too long or has no such fields."""

    said = said_in(frame)

    return message(frame, said.unreadable_title, said.unreadable, status=status)


def not_found(frame: Frame, *, status: int) -> HTMLResponse:
    said = said_in(frame)

    return message(
        frame,
        said.not_found_title,
        said.not_found,
        next=Next("/", said.to_start),
        status=status,
    )


def failed(frame: Frame) -> HTMLResponse:
    said = said_in(frame)

    return message(frame, said.failed_title, said.failed, status=500)
