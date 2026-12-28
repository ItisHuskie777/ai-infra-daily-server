import pytest

from app.pipeline import _words


@pytest.mark.parametrize(
    ("keyword", "text", "is_about"),
    [
        ("agent", "Agents at work", True),
        ("agent", "A reagent", False),
        ("rag", "RAG, again", True),
        ("rag", "Two RAGs", True),
        ("rag", "Ragged storage", False),
        ("open-source", "An open source model", True),
        ("GPT 5", "GPT-5 is out", True),
        ("\u82af\u7247", "\u65b0\u82af\u7247\u53d1\u5e03", True),
        ("  ", "Anything", False),
        ("++", "C++", False),
    ],
)
def test_a_word_counts_from_its_beginning(
    keyword: str, text: str, *, is_about: bool
) -> None:
    looked_in = _words.text_of(text)

    assert any(needle in looked_in for needle in _words.needles(keyword)) is is_about
