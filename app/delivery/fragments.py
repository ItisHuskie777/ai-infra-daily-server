from app.models import EntryView
from app.models import TakeView
from app.pipeline import link_policy
from app.pipeline import render
from app.pipeline.clean_text import clean_text

# Far above what the content run writes. They bound what one story can take of an email.
_MAX_TITLE = 300
_MAX_SUMMARY = 1_500
_MAX_QUOTE = 600
_MAX_NAME = 100
_MAX_TAKES = 3
_MAX_URL = 2_000


def _cut(text: str, length: int) -> str:
    line = clean_text(text)

    return line if len(line) <= length else line[: length - 1].rstrip() + "\u2026"


def _link(url: str | None) -> render.WebLink | None:
    if url is None or len(url) > _MAX_URL or link_policy.is_blocked(url):
        return None

    return render.web_link(url)


def _takes(view: EntryView) -> tuple[TakeView, ...]:
    return tuple(
        take.model_copy(
            update={
                "quote": quote,
                "author": _cut(take.author, _MAX_NAME),
                "stance": _cut(take.stance, _MAX_NAME),
            }
        )
        for take in view.takes[:_MAX_TAKES]
        if _link(take.url) is not None and (quote := _cut(take.quote, _MAX_QUOTE)) != ""
    )


def cleaned(view: EntryView) -> EntryView | None:
    """The view as an email may show it, or None when no headline is left. The content
    run cleaned it before it was stored. An email is made from other people's text, so
    the process that sends it does not take that on trust, and a domain blocked since
    then gets no link."""

    title = _cut(view.title, _MAX_TITLE)

    if title == "":
        return None

    link = _link(view.url)

    return view.model_copy(
        update={
            "title": title,
            "summary": _cut(view.summary, _MAX_SUMMARY),
            "url": None if link is None else link.url,
            "domain": None if link is None else link.domain.removeprefix("www."),
            "takes": _takes(view),
        }
    )
