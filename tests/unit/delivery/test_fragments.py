import pytest

from app.adapters.email import EmailMessage
from app.delivery import fragments
from app.delivery import payload
from app.models import FeedbackSignal
from app.models import Language
from app.pipeline import render


def _fragment(headline: str, url: str = "https://example.org/a") -> tuple[str, str]:
    made = render.render_entry_fragment(
        render.EntryContent(
            headline=headline,
            summary=headline,
            language=Language.EN,
            url=url,
            key_claims=(headline,),
            feedback=tuple(FeedbackSignal),
        )
    )

    return made.html, made.text


@pytest.mark.parametrize(
    "headline",
    ["Plain", "<script>alert(1)</script>", 'a "quoted" & <b>bold</b> 1 < 2', "中文 😀"],
)
def test_what_the_template_writes_is_accepted(headline: str) -> None:
    assert fragments.problem_with(*_fragment(headline)) is None


@pytest.mark.parametrize(
    ("html", "problem"),
    [
        ("<script>x</script>", "tag"),
        ("<img src='https://example.org/x.png'>", "tag"),
        ("<br/>", "tag"),
        ("<p onclick='x()'>a</p>", "attribute"),
        ("<p lang='en' lang='de'>a</p>", "attribute"),
        ("<a href='javascript:alert(1)'>a</a>", "href"),
        ("<a href='data:text/html,x'>a</a>", "href"),
        ("<a href='//example.org'>a</a>", "href"),
        ("<p style='background:url(https://example.org)'>a</p>", "style"),
        ("<p style='width:expression(1)'>a</p>", "style"),
        ("</div><div>", "unbalanced"),
        ("<div>", "unbalanced"),
        ("<!-- x -->", "markup"),
        ("<!DOCTYPE html>", "markup"),
        ("<?php x ?>", "markup"),
        ("<p>a</p><p", "markup"),
        ("1 < 2", "markup"),
    ],
)
def test_anything_else_is_refused(html: str, problem: str) -> None:
    assert fragments.problem_with(html, "a") == problem


def test_control_characters_in_the_text_are_refused() -> None:
    assert fragments.problem_with("<p>a</p>", "a\x1b[2J") == "text"


def test_a_stored_payload_gives_back_equal_messages() -> None:
    messages = tuple(
        EmailMessage(
            sender="Digest <digest@example.org>",
            to=f"{name}@example.org",
            subject="Grüße 😀",
            html="<p>a</p>" * 1_000,
            text="a\n",
            headers=(("List-Unsubscribe", "<https://example.org/u>"),),
        )
        for name in ("ann", "ben")
    )

    packed = payload.pack(messages)

    assert payload.unpack(packed) == messages
    assert len(packed) < 1_000
