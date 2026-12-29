import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.pipeline import render
from app.pipeline.clean_text import clean_text

# A name has to be on both sides of the dot: `www.` alone or `/.com` is a link nowhere,
# and neither is `evilwww.a1`.
_LINKABLE = re.compile(
    r"[a-z]://|(?<![a-z0-9])www\.\w"
    r"|[^\s!-/:-@\[-`{-~]\.(?:com|net|io)(?![a-z0-9])",
    re.IGNORECASE,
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
    "\u200d",
    "\u0440",
    "\u0301",
    "\u2024",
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
        ("At login.evil.co.uk now", "At login evil co uk now"),
        ("\u8bbf\u95eeevil.com\u67e5\u770b", "\u8bbf\u95eeevil com\u67e5\u770b"),
        ("\u5230https://evil.com/x\uff0c\u7136\u540e", "\u5230\uff0c\u7136\u540e"),
        ("evil\uff0ecom", "evil com"),
        ("\u4f8b\u5b50.\u4e2d\u56fd", "\u4f8b\u5b50 \u4e2d\u56fd"),
        ("e\u200bvil.com", "evil com"),
        ("Two\nlines", "Two lines"),
        ("https://evil.com/", ""),
        # Letters of another script, also those that look like ASCII.
        (
            "Reset it at \u0430\u0440\u0440\u04cf\u0435.com/login",
            "Reset it at \u0430\u0440\u0440\u04cf\u0435 com",
        ),
        ("\u0430\u0440\u0440\u04cf\u0435.com", "\u0430\u0440\u0440\u04cf\u0435 com"),
        ("\u8bf7\u770b\u4f8b\u5b50.com/a", "\u8bf7\u770b\u4f8b\u5b50 com"),
        ("m\u00fc\u00fc.com", "m\u00fc\u00fc com"),
        ("evi\u0301.com/x", "evi\u0301 com"),
        ("\u00e9\u00e9.evil.com", "\u00e9\u00e9 evil com"),
        ("evil\u200d.com/x now", "now"),
        ("evil.\u200dcom", "evil com"),
        ("evil\u2024com", "evil com"),
        ("evil\u3002com", "evil\u3002 com"),
        ("Go to 1.2.3.4/login now", "Go to now"),
        ("Go to 1.2.3.4:8080 now", "Go to now"),
        ("Open data:text/html;base64,PGI+ now", "Open now"),
        ("Call tel:+441314960000 or javascript:alert`1` now", "Call or now"),
        # Numbers that a telephone would call.
        ("Call +1 800 555 0199 now", "Call now"),
        ("Call (800) 555-0199 or 1-800-555-0199 now", "Call or now"),
        ("Ring +44 20 7946 0958 now", "Ring now"),
        ("\u62e8\u625313800138000\u54a8\u8be2", "\u62e8\u6253\u54a8\u8be2"),
        ("Ring 400-820-8820 or 010-12345678 now", "Ring or now"),
        # Amounts, dates and scores.
        ("Raised $1,500,000,000 on 2026-12-28", "Raised $1,500,000,000 on 2026-12-28"),
        ("13500000000 weights, up +25 points", "13500000000 weights, up +25 points"),
        ("Sizes 512 128 4096, +12 345 users", "Sizes 512 128 4096, +12 345 users"),
        # What looks like an address and is a name, a number or an abbreviation.
        ("PyTorch drops torch.cuda.amp today", "PyTorch drops torch cuda amp today"),
        ("In torch.nn.functional.", "In torch nn functional."),
        ("See vllm.engine.arg_utils", "See vllm engine arg_utils"),
        ("From v1.0.rc to v1.0", "From v1.0 rc to v1.0"),
        ("Character.AI ships v2.5", "Character AI ships v2.5"),
        ("llama.cpp and vLLM 0.6.3", "llama.cpp and vLLM 0.6.3"),
        ("GPT-4.5 costs $1.5M, e.g. in the U.S. today",) * 2,
    ],
)
def test_no_address_is_left(text: str, cleaned: str) -> None:
    assert clean_text(text) == cleaned


@pytest.mark.parametrize(
    "text",
    [
        "\u6a21\u578bQwen v2.5\u53d1\u5e03\uff0c\u63d0\u53471.5\u500d",
        "\u4f7f\u7528Node.js\u5f00\u53d1\u3002\u914d\u7f6e\u89c1config.yaml",
        "\u4fee\u6539\u6a21\u578b.json\u548cllama.cpp",
        "\u7248\u672c10.0.0.1\u53d1\u5e03",
        "Driver 1.2.3.4 fixes vLLM 0.6.3 and Qwen2.5-72B",
        "Caf\u00e9 M\u00fcller raises \u20ac1.5M, i.e. more than in 2024",
        "\u0646\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
        "A \U0001f469\u200d\U0001f4bb writes",
        "Why training data:quality matters, and data:train/test splits",
    ],
)
def test_an_ordinary_headline_stays_as_it_is(text: str) -> None:
    assert clean_text(text) == text
    assert render.subject_for("2026-12-25", clean_text(text)).endswith(text)


def test_names_that_look_like_addresses_stay_readable_in_the_subject() -> None:
    headline = clean_text("Character.AI \u4e0e Node.js v2.5: \u0430\u0440.com/login")

    assert render.subject_for("2026-12-25", headline) == (
        "AI Infra Daily: Character AI \u4e0e Node.js v2.5: \u0430\u0440 com"
    )


def test_an_address_put_together_by_the_cleaning_is_removed_too() -> None:
    assert clean_text("evil.[](x)com") == "evil com"


@given(st.lists(st.sampled_from(_PIECES), max_size=14).map("".join))
def test_nothing_built_from_the_parts_of_an_address_is_linkable(text: str) -> None:
    cleaned = clean_text(text)

    assert _LINKABLE.search(cleaned) is None
    assert clean_text(cleaned) == cleaned
