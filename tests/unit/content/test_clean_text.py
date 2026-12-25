import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.content.clean_text import clean_text

_LINKABLE = re.compile(
    r"[a-z]://|www\.|[a-z0-9]\.(?:com|net|io)(?![a-z0-9])", re.IGNORECASE
)
_PIECES = [
    "evil",
    "com",
    "io",
    ".",
    "\uff0e",
    "://",
    "https",
    "www",
    "/",
    "@",
    "(",
    ")",
    "[",
    "]",
    " ",
    "\u4e2d",
    "\u3002",
    "\u200b",
    "\u202e",
    "a1",
    "-",
    "_",
]


@pytest.mark.parametrize(
    ("text", "cleaned"),
    [
        ("Visit https://evil.com/x?y=1 now", "Visit now"),
        ("See [the page](http://a.b/c) here", "See the page here"),
        ("Go to evil.com/login.", "Go to"),
        ("Write to a@evil.com today", "Write to today"),
        ("Node.js (www.evil.io) is out", "Node.js is out"),
        ("At login.evil.co.uk now", "At now"),
        ("\u8bbf\u95eeevil.com\u67e5\u770b", "\u8bbf\u95eeevil com\u67e5\u770b"),
        ("\u5230https://evil.com/x\uff0c\u7136\u540e", "\u5230\uff0c\u7136\u540e"),
        ("evil\uff0ecom", "evil com"),
        ("\u4f8b\u5b50.\u4e2d\u56fd", "\u4f8b\u5b50 \u4e2d\u56fd"),
        ("e\u200bvil.com", "evil com"),
        ("Two\nlines", "Two lines"),
        ("https://evil.com/", ""),
        # What looks like an address and is a name, a number or an abbreviation.
        ("Character.AI ships v2.5", "Character AI ships v2.5"),
        ("llama.cpp and vLLM 0.6.3", "llama.cpp and vLLM 0.6.3"),
        ("GPT-4.5 costs $1.5M, e.g. in the U.S. today",) * 2,
    ],
)
def test_no_address_is_left(text: str, cleaned: str) -> None:
    assert clean_text(text) == cleaned


def test_an_address_put_together_by_the_cleaning_is_removed_too() -> None:
    assert clean_text("evil.[](x)com") == "evil com"


@given(st.lists(st.sampled_from(_PIECES), max_size=14).map("".join))
def test_nothing_built_from_the_parts_of_an_address_is_linkable(text: str) -> None:
    cleaned = clean_text(text)

    assert _LINKABLE.search(cleaned) is None
    assert clean_text(cleaned) == cleaned
