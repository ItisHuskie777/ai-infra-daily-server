import re

from app.pipeline import render

# Where an address in running text ends, also in Chinese, which puts no space after it:
# quotation marks, brackets and full-width marks.
_END = (
    r"\s<>()\"'\u2018\u2019\u201c\u201d\u3001\u3002\u300a\u300b\u3010\u3011"
    r"\uff01\uff08\uff09\uff0c\uff1a\uff1b\uff1f"
)
# NOTE: Not `\b`: a Chinese character counts as part of a word, so there is no such
# boundary between it and the address that follows.
_START = "(?<![a-z0-9])"
_DOT = r"[.\uff0e\uff61]"
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_ADDRESS = re.compile(
    rf"{_START}[a-z][a-z0-9+.-]*://[^{_END}]*"
    rf"|{_START}(?:mailto|javascript):[^{_END}]+"
    rf"|{_START}tel:\+?\d[^{_END}]*"
    # With the type of the content: `data:quality` is no address.
    rf"|{_START}data:[a-z]+/[a-z0-9.+-]+[;,][^{_END}]*"
    rf"|{_START}[a-z0-9._%+-]+@[^{_END}@]+{_DOT}[^{_END}@]+"
    rf"|{_START}www{_DOT}[^{_END}]+",
    re.IGNORECASE,
)
# Telephones make a call of a number that is written like one. An amount or a date is
# not: these need a country code, an area code or a prefix that is only for telephones.
_DIGITS_GAP = r"[\s.\-\u2010-\u2013]?"
_PHONE = re.compile(
    r"(?<![a-z0-9+.,])(?:"
    rf"\+(?=(?:\D?\d){{8}})\d{{1,3}}(?:{_DIGITS_GAP}\(?\d{{1,4}}\)?){{2,6}}"
    rf"|(?:1{_DIGITS_GAP})?\(\d{{3}}\)\s?\d{{3}}{_DIGITS_GAP}\d{{4}}"
    r"|(?:1[.\-])?\d{3}([.\-])\d{3}\1\d{4}"
    r"|(?:1\s)?8(?:00|33|44|55|66|77|88)\s\d{3}\s\d{4}"
    r"|[48]00-?\d{3}-?\d{4}"
    r"|0\d{2,3}[\s\-]\d{7,8}"
    # A round number of eleven digits is an amount.
    r"|1[3-9](?!\d*0{6})\d[\s\-]?\d{4}[\s\-]?\d{4}"
    r")(?![a-z0-9%])",
    re.IGNORECASE,
)
_LABEL = "[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?"
_DOMAIN = re.compile(
    rf"{_START}(?P<name>{_LABEL}(?:{_DOT}{_LABEL})*){_DOT}"
    rf"(?P<suffix>xn--[a-z0-9-]+|[a-z]{{2,}})(?P<rest>(?::\d+)?/[^{_END}]*)?"
    r"(?![a-z0-9])",
    re.IGNORECASE,
)
# The same after a letter, a mark or a joiner outside ASCII: the name can imitate one in
# ASCII, and where it begins cannot be told in a language without spaces.
_DOMAIN_AFTER_OTHER_SCRIPT = re.compile(
    rf"(?<=[^\x00-\x7f\s]){_DOT}(?P<suffix>xn--[a-z0-9-]+|[a-z]{{2,}})"
    rf"(?P<rest>(?::\d+)?/[^{_END}]*)?(?![a-z0-9])",
    re.IGNORECASE,
)
# No ending of a domain begins with a digit, so the dot of `v2.0` can stay.
_DOT_BEFORE_LETTER = re.compile(rf"{_DOT}(?!\d)")
# Four numbers alone are a version; with a port or a path they are a host.
_NUMERIC_HOST = re.compile(
    rf"(?<![\w.])\d{{1,3}}(?:{_DOT}\d{{1,3}}){{3}}(?::\d+(?:/[^{_END}]*)?|/[^{_END}]*)"
)
# Characters that look like a dot and that a client may read as one.
_AS_DOT = str.maketrans({"\u2024": ".", "\ufe52": "."})
# Browsers take the Chinese full stop for a dot too. A space after it is no harm.
_FULL_STOP_IN_ASCII = re.compile(r"(?<=[a-z0-9])\u3002(?=[a-z0-9])", re.IGNORECASE)
# Joiners belong into words of some scripts and into emoji, never beside these.
_JOINER_IN_ASCII = re.compile(
    r"(?<=[a-z0-9.\uff0e\uff61])[\u200c\u200d]+|[\u200c\u200d]+(?=[a-z0-9.\uff0e\uff61])",
    re.IGNORECASE,
)
# A dot before a letter outside ASCII: a domain in another script, or no address at all.
_DOT_BEFORE_OTHER_SCRIPT = re.compile(rf"(?<=\w){_DOT}(?=[^\W\d_a-zA-Z])")
# Endings that name a file or a project and that no registry sells, so no mail client
# turns `llama.cpp` into a link.
_NOT_REGISTERED = frozenset(
    {
        "cpp",
        "csv",
        "exe",
        "gguf",
        "hpp",
        "html",
        "ipynb",
        "js",
        "json",
        "jsonl",
        "jsx",
        "onnx",
        "parquet",
        "safetensors",
        "toml",
        "ts",
        "tsx",
        "txt",
        "yaml",
        "yml",
    }
)
_EMPTY_BRACKETS = re.compile(r"\(\s*\)|\uff08\s*\uff09|\[\s*\]|<\s*>")
_SPACE_BEFORE_MARK = re.compile(r"\s+([,.;:!?)])")


def _without_domain(match: re.Match[str]) -> str:
    if match["suffix"].lower() in _NOT_REGISTERED and match["rest"] is None:
        return match[0]

    if match["rest"] is not None:
        return ""

    # NOTE: Many products and modules are named like an address (Character.AI,
    # torch.cuda.amp). Words in place of the dots keep the sentence whole and are a link
    # for no mail client.
    return f"{_DOT_BEFORE_LETTER.sub(' ', match['name'])} {match['suffix']}"


def _without_dot(match: re.Match[str]) -> str:
    if match["suffix"].lower() in _NOT_REGISTERED and match["rest"] is None:
        return match[0]

    return f" {match['suffix']}"


def _without_addresses(line: str) -> str:
    line = _JOINER_IN_ASCII.sub("", line)
    line = _MARKDOWN_LINK.sub(r"\1", line)
    line = _ADDRESS.sub("", line)
    line = _NUMERIC_HOST.sub("", line)
    line = _PHONE.sub("", line)
    line = _DOMAIN.sub(_without_domain, line)
    line = _DOMAIN_AFTER_OTHER_SCRIPT.sub(_without_dot, line)
    line = _FULL_STOP_IN_ASCII.sub("\u3002 ", line)
    line = _DOT_BEFORE_OTHER_SCRIPT.sub(" ", line)
    line = _EMPTY_BRACKETS.sub("", line)

    return _SPACE_BEFORE_MARK.sub(r"\1", " ".join(line.split())).strip()


def clean_text(text: str) -> str:
    """What the model wrote, on one line, without anything a mail client could turn into
    a link and without control or bidirectional characters. The model reads pages of
    strangers, and an address one of them put into its text would reach every reader
    under the name of the digest."""

    line = render.clean_line(text).translate(_AS_DOT)

    # NOTE: Until nothing changes, since what is left on both sides of a removed part
    # can be an address of its own. Every pass makes the line shorter, takes out dots or
    # parts a full stop from what follows it.
    while (cleaned := _without_addresses(line)) != line:
        line = cleaned

    return line
