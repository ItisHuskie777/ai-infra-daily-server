"""What of a stored story an email may show. The content run cleaned it before; here the
database is taken to hold anything."""

import pytest

from app import settings
from app.adapters.email import EmailMessage
from app.delivery import fragments
from app.delivery import payload
from app.models import EntryView
from app.models import Language
from app.models import TakeView

_VIEW = EntryView(
    title="A lab released a model",
    summary="It is faster than the last one.",
    language=Language.EN,
    url="https://www.lab.example.org/post",
    domain="lab.example.org",
    takes=(
        TakeView(
            quote="It is fast.",
            language=Language.EN,
            author="A. Reader",
            url="https://forum.example.org/1",
        ),
    ),
)


def _cleaned(**fields: object) -> EntryView:
    view = fragments.cleaned(_VIEW.model_copy(update=fields))
    assert view is not None

    return view


def test_a_clean_story_stays_as_it_is_with_the_domain_of_its_address() -> None:
    assert _cleaned(domain="bank.example.com") == _VIEW


def test_no_field_keeps_an_address_or_a_control_character() -> None:
    hostile = "Read\x01 \u202emore at evil.example.com/login\x02 now"
    take = _VIEW.takes[0].model_copy(update={"quote": hostile, "author": hostile})
    view = _cleaned(title=hostile, summary=hostile, takes=(take,))

    shown = (view.title, view.summary, view.takes[0].quote, view.takes[0].author)
    assert set(shown) == {"Read more at now"}


@pytest.mark.parametrize(
    "url",
    [
        None,
        "javascript:alert(1)",
        "https://bank.example@evil.example/",
        "https://example.org/\x01",
        "https://blocked.example.org/a",
        "https://example.org/" + "a" * 2_000,
    ],
)
def test_a_bad_or_blocked_address_is_no_link(
    monkeypatch: pytest.MonkeyPatch, url: str | None
) -> None:
    monkeypatch.setattr(settings, "LINK_DOMAIN_BLOCKLIST", ("blocked.example.org",))
    take = _VIEW.takes[0].model_copy(update={"url": url or ""})
    view = _cleaned(url=url, takes=(take,))

    assert (view.url, view.domain, view.takes) == (None, None, ())
    assert view.title == _VIEW.title


def test_long_fields_are_cut() -> None:
    view = _cleaned(title="t " * 900, summary="s " * 9_000, takes=_VIEW.takes * 9)

    assert len(view.title) <= 300
    assert len(view.summary) <= 1_500
    assert view.title.endswith("\u2026")
    assert len(view.takes) == 3


def test_a_story_without_a_headline_is_none() -> None:
    assert fragments.cleaned(_VIEW.model_copy(update={"title": "\x01 "})) is None


def test_a_stored_payload_gives_back_equal_messages() -> None:
    messages = tuple(
        EmailMessage(
            sender="Digest <digest@example.org>",
            to=f"{name}@example.org",
            subject="Gr\u00fc\u00dfe \U0001f600",
            html="<p>a</p>" * 1_000,
            text="a\n",
            headers=(("List-Unsubscribe", "<https://example.org/u>"),),
        )
        for name in ("ann", "ben")
    )

    packed = payload.pack(messages)

    assert payload.unpack(packed) == messages
    assert len(packed) < 1_000
