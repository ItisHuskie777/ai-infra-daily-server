from typing import NamedTuple
from urllib.parse import parse_qsl
from urllib.parse import urlencode

from fastapi import Request

from app.models import ReaderLanguage

COOKIE = "__Host-language"
_PARAMETER = "lang"
_LANGUAGES = {language.value: language for language in ReaderLanguage}
_OTHER = {
    ReaderLanguage.EN: ReaderLanguage.ZH,
    ReaderLanguage.ZH: ReaderLanguage.EN,
}
# The answer to a form has an address that cannot be asked for, so this is the page on
# which to switch the language. Without one the link is left out.
_PAGE_OF_FORM = {
    "/signup": "/",
    "/login": "/login",
    "/code": "/signup/sent",
    "/unsubscribe": "/unsubscribe",
}


class Frame(NamedTuple):
    """What a page needs to know of its request."""

    language: ReaderLanguage
    # The address of the page in the other language, or empty.
    switch_url: str = ""
    # The reader chose the language with this request, so the browser keeps it.
    is_chosen: bool = False


def _accepted(header: str) -> ReaderLanguage | None:
    """The first language of the browser that there is, by its preference. `q=0` means
    that a language is not wanted."""

    found: list[tuple[float, int, ReaderLanguage]] = []

    for index, item in enumerate(header.split(",")):
        name, _, parameters = item.partition(";")
        language = _LANGUAGES.get(name.strip().lower().partition("-")[0])
        weight = parameters.strip().removeprefix("q=")
        is_plain = weight.replace(".", "", 1).isdigit() and weight.isascii()
        quality = float(weight) if is_plain and len(weight) < 10 else 1.0

        if language is not None and quality > 0:
            found.append((-quality, index, language))

    return min(found)[2] if found else None


def _switch_url(request: Request, language: ReaderLanguage) -> str:
    path = request.url.path
    fields: list[tuple[str, str]] = []

    if request.method in {"GET", "HEAD"}:
        fields = [
            (name, value)
            for name, value in parse_qsl(request.url.query)
            if name != _PARAMETER
        ]
    elif path in _PAGE_OF_FORM:
        path = _PAGE_OF_FORM[path]
    else:
        return ""

    # NOTE: A path that starts with two slashes would lead to another site.
    return f"/{path.lstrip('/')}?{urlencode([*fields, (_PARAMETER, _OTHER[language])])}"


def frame_of(request: Request, *, stored: ReaderLanguage | None = None) -> Frame:
    """What the reader chose with this request or earlier in this browser goes before
    the language of the account a link belongs to, and that before the browser's."""

    asked = _LANGUAGES.get(request.query_params.get(_PARAMETER, ""))
    kept = _LANGUAGES.get(request.cookies.get(COOKIE, ""))
    accepted = _accepted(request.headers.get("accept-language", ""))
    language = asked or kept or stored or accepted or ReaderLanguage.EN

    return Frame(
        language=language,
        switch_url=_switch_url(request, language),
        is_chosen=asked is not None,
    )


def account_frame(language: ReaderLanguage) -> Frame:
    """For a page behind the login, where the language is one of the preferences."""

    return Frame(language=language)
