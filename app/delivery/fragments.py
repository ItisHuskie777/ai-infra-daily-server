# NOTE: The check of the fragments that come out of an edition. They were escaped when
# they were written, and an email is HTML built from other people's text, so the process
# that sends it does not take that on trust: a fragment may hold only what the template
# of an entry holds.

import re
from html.parser import HTMLParser
from typing import override

from app.models import FeedbackSignal
from app.pipeline import render

_TAGS = frozenset({"div", "span", "h3", "p", "ul", "li", "blockquote", "a"})
_ATTRIBUTES = frozenset({"style", "lang", "href"})
_STYLE = re.compile(r"(?:[a-z-]+:[a-z0-9 .,#%-]+;)*")
_LANGUAGE = re.compile(r"[a-z]{2,5}")
_PLACEHOLDERS = frozenset(
    f"{render.PLACEHOLDER_SCHEME}:{signal.value}" for signal in FeedbackSignal
)
_TEXT_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problem: str | None = None
        self._open: list[str] = []

    def _refuse(self, problem: str) -> None:
        self.problem = self.problem or problem

    def finish(self) -> None:
        # What is left unread is a tag without an end.
        if self.rawdata != "":
            self._refuse("markup")

        self.close()

        if self._open:
            self._refuse("unbalanced")

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _TAGS:
            self._refuse("tag")

        names = [name for name, _ in attrs]

        if len(set(names)) != len(names) or not set(names) <= _ATTRIBUTES:
            self._refuse("attribute")

        for name, value in attrs:
            if not _is_allowed_value(name, value or ""):
                self._refuse(name)

        self._open.append(tag)

    @override
    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._refuse("tag")

    @override
    def handle_endtag(self, tag: str) -> None:
        # A fragment that closes a tag it did not open would leave its place.
        if not self._open or self._open.pop() != tag:
            self._refuse("unbalanced")

    @override
    def handle_comment(self, data: str) -> None:
        self._refuse("markup")

    @override
    def handle_decl(self, decl: str) -> None:
        self._refuse("markup")

    @override
    def handle_pi(self, data: str) -> None:
        self._refuse("markup")

    @override
    def unknown_decl(self, data: str) -> None:
        self._refuse("markup")


def _is_allowed_value(name: str, value: str) -> bool:
    match name:
        case "style":
            return _STYLE.fullmatch(value) is not None
        case "lang":
            return _LANGUAGE.fullmatch(value) is not None
        case "href":
            return value in _PLACEHOLDERS or render.web_link(value) is not None
        case _:
            return True


def problem_with(html: str, text: str) -> str | None:
    """What is wrong with the first part that is not allowed. It is a word from this
    module and never a piece of the fragment."""

    # The template writes every other "<" as an entity, so one that starts no tag is a
    # sign that something was not escaped.
    if re.search(r"<(?![a-z/])", html) is not None:
        return "markup"

    if _TEXT_CONTROL.search(text) is not None:
        return "text"

    reader = _Reader()
    reader.feed(html)
    reader.finish()

    return reader.problem
