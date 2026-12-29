import re

_SEPARATOR = re.compile(r"[\W_]+")
# Up to this length a word is looked for whole: "rag" is the beginning of no other word
# that a reader means by it.
_SHORT = 3
# Scripts that put no space between words.
_UNSPACED = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")


def text_of(*parts: str) -> str:
    """Lower case, with one space around every word: `needles` are looked for in it."""

    return f" {' '.join(_SEPARATOR.sub(' ', ' '.join(parts).lower()).split())} "


def needles(keyword: str) -> tuple[str, ...]:
    """A text of `text_of` is about the keyword when one of these is in it. A word
    counts from its beginning, so "agent" finds "agents" and "rag" does not find
    "storage". None for a keyword without a letter or a digit."""

    words = text_of(keyword).strip()

    if words == "":
        return ()

    if _UNSPACED.search(words) is not None:
        return (words,)

    if len(words) <= _SHORT:
        return (f" {words} ", f" {words}s ")

    return (f" {words}",)
