from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from fastapi.responses import HTMLResponse
from jinja2 import Environment
from jinja2 import FileSystemLoader
from jinja2 import StrictUndefined

from app import settings

SITE_NAME = "AI Infra Daily"
_ENVIRONMENT = Environment(
    loader=FileSystemLoader(
        Path(__file__).resolve().parents[2] / "templates" / "web",
    ),
    autoescape=True,
    undefined=StrictUndefined,
)


class Button(NamedTuple):
    """A form that is one button: what a link in an email leads to."""

    action: str
    label: str
    fields: Mapping[str, str]


def render(template: str, *, status: int = 200, **values: object) -> HTMLResponse:
    html = _ENVIRONMENT.get_template(f"{template}.html.j2").render(
        site_name=SITE_NAME,
        support_email=settings.SUPPORT_EMAIL,
        privacy_url=settings.PRIVACY_URL,
        **values,
    )

    return HTMLResponse(html, status_code=status)


def message(
    title: str, *paragraphs: str, button: Button | None = None, status: int = 200
) -> HTMLResponse:
    return render(
        "message", title=title, paragraphs=paragraphs, button=button, status=status
    )


def cross_site() -> HTMLResponse:
    return message(
        "Request refused",
        "This request did not come from a page of this site, or the page was open for "
        "too long. Nothing was changed. Open the page again and repeat what you did.",
        status=403,
    )


def too_many_requests() -> HTMLResponse:
    page = message(
        "Too many requests",
        "Your network has sent too many requests this hour. Please try again later.",
        status=429,
    )

    page.headers["retry-after"] = "3600"

    return page


def failed() -> HTMLResponse:
    return message(
        "Something went wrong",
        "This is our fault and has been recorded. Please try again in a few minutes.",
        status=500,
    )
