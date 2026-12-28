"""Both languages say the same things: the same fields, the same names in braces, and a
word for everything the service can show."""

import dataclasses
import re
from collections.abc import Iterator
from collections.abc import Mapping

import pytest

from app import texts
from app.models import DigestSection
from app.models import DigestStyle
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.models import SourceCategory
from app.models import Topic
from app.texts import Texts

_NAMES = re.compile(r"\{(\w*)\}")


def _all(value: object, path: str) -> Iterator[tuple[str, str]]:
    if dataclasses.is_dataclass(value):
        for field in dataclasses.fields(value):
            yield from _all(getattr(value, field.name), f"{path}.{field.name}")
    elif isinstance(value, Mapping):
        for name, one in value.items():
            yield from _all(one, f"{path}.{name}")
    elif isinstance(value, tuple):
        for index, one in enumerate(value):
            yield from _all(one, f"{path}.{index}")
    else:
        yield path, str(value)


def _texts(language: ReaderLanguage) -> dict[str, str]:
    return dict(_all(texts.texts_in(language), ""))


def test_every_text_is_there_in_both_languages_with_the_same_names_to_fill() -> None:
    english, chinese = (_texts(language) for language in ReaderLanguage)

    # Only Chinese needs names of its own for some cities.
    chinese = {
        path: text for path, text in chinese.items() if ".zone_names." not in path
    }

    assert english.keys() == chinese.keys()

    assert {
        path
        for path, text in english.items()
        if set(_NAMES.findall(text)) != set(_NAMES.findall(chinese[path]))
    } == set()


@pytest.mark.parametrize("language", ReaderLanguage)
def test_no_text_is_empty_or_has_markup(language: ReaderLanguage) -> None:
    empty = {path for path, text in _texts(language).items() if text.strip() == ""}

    # What was sent needs no remark.
    assert empty == {".pages.states.sent"}
    assert not any("<" in text for text in _texts(language).values())


def test_chinese_is_chinese_and_addresses_everybody_alike() -> None:
    chinese = _texts(ReaderLanguage.ZH)

    unlike = {
        path
        for path, text in chinese.items()
        if re.search(r"[\u4e00-\u9fff]", text) is None
    }

    assert unlike == {
        ".language",
        ".digest.count_joiner",
        ".pages.consent_version",
        ".pages.states.sent",
    }

    assert not any("\u60a8" in text for text in chinese.values())


@pytest.mark.parametrize("language", ReaderLanguage)
def test_everything_that_can_be_shown_has_a_word(language: ReaderLanguage) -> None:
    wording: Texts = texts.texts_in(language)

    assert set(wording.sections) == set(DigestSection)
    assert set(wording.topics) == set(Topic)
    assert set(wording.questions) == set(QuizQuestion)
    assert set(wording.pages.styles) == set(DigestStyle)
    assert set(wording.pages.style_hints) == set(DigestStyle)
    assert set(wording.pages.source_groups) == set(SourceCategory)


def test_a_date_is_written_as_the_language_writes_it() -> None:
    english, chinese = (
        texts.long_date("2026-12-06", language) for language in ReaderLanguage
    )

    assert (english, chinese) == (
        "Sunday, 6 December",
        "12\u67086\u65e5 \u661f\u671f\u65e5",
    )
