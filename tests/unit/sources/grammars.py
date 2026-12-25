"""Lark grammars for the inputs the source code parses: web addresses, feed dates and
the counts social sites display. Each grammar describes the language the parser claims
to accept, so the generated strings reach the deep branches of the parser instead of
being refused at its first check.

Alternatives of one terminal must not overlap. lark joins them into one regular
expression, the generator keeps a text only when that expression matches all of it,
and a regular expression stops at its first alternative that matches: with
`/[a-z]{1,6}/ | /[a-z]{1,3} /` the text `ab ` is matched as `ab` and thrown away. A
path segment ending in a space, the segment `a%2Fb` and a number of four or more digits
without commas were written as such alternatives and were never generated, which
`scripts/grammar_coverage.py` showed. They are terminals of their own now."""

from collections.abc import Callable
from collections.abc import Sequence

from hypothesis import example
from hypothesis.extra.lark import from_lark
from lark import Lark

URL = Lark(
    r"""
    start: SCHEME "://" host PORT? path query? FRAGMENT?
    host: LABEL ("." LABEL)+
    path: ("/" (SEGMENT | SPACED | ESCAPED))* "/"?
    query: "?" parameter ("&" parameter)*
    parameter: (NAME | TRACKING) ("=" VALUE?)?
    SCHEME: "http" | "https" | "HTTP" | "Https"
    LABEL: /[a-zA-Z][a-zA-Z0-9]{0,5}/
    PORT: ":80" | ":443" | ":8080"
    SEGMENT: /[a-zA-Z0-9._~-]{1,6}/
    SPACED: /[a-z]{1,3} /
    ESCAPED: "%20" | "a%2Fb"
    NAME: /[a-zA-Z_]{1,5}/
    TRACKING: "utm_source" | "utm_medium" | "UTM_Campaign" | "fbclid" | "gclid"
        | "ref" | "Ref_Src" | "source" | "mc_eid" | "_hsenc"
    VALUE: /[a-zA-Z0-9%+ ]{1,6}/
    FRAGMENT: "#" | /#[a-z0-9]{1,5}/
    """
)

DATE = Lark(
    r"""
    start: iso | rfc
    iso: YEAR "-" MONTH "-" DAY (SEPARATOR TIME FRACTION? zone?)?
    rfc: (WEEKDAY ", ")? DAY " " MONTH_NAME " " YEAR " " TIME " " (OFFSET_RFC | "GMT")
    zone: "Z" | OFFSET_ISO
    YEAR: "0001" | "0002" | "1969" | "1970" | "2026" | "9998" | "9999"
    MONTH: "01" | "02" | "06" | "12"
    DAY: "01" | "02" | "15" | "28"
    SEPARATOR: "T" | " "
    TIME: /([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]/
    FRACTION: /\.[0-9]{3}/ | /\.[0-9]{6}/
    OFFSET_ISO: /[+-](0[0-9]|1[0-4]):(00|30)/
    OFFSET_RFC: /[+-](0[0-9]|1[0-4])(00|30)/
    WEEKDAY: "Mon" | "Tue" | "Sat"
    MONTH_NAME: "Jan" | "Feb" | "Jun" | "Dec"
    """
)

COUNT = Lark(
    r"""
    start: PADDING? number SPACE? SUFFIX? PADDING?
    number: (WHOLE | GROUPED) ("." DECIMALS)?
    WHOLE: /[0-9]{1,12}/
    GROUPED: /[0-9]{1,3}(,[0-9]{3}){1,3}/
    DECIMALS: /[0-9]{1,2}/
    SUFFIX: "k" | "K" | "m" | "M" | "w" | "W" | "万" | "亿"
    SPACE: " "
    PADDING: " " | "likes " | " 赞"
    """
)

urls = from_lark(URL)
dates = from_lark(DATE)
counts = from_lark(COUNT)
iso_dates = from_lark(DATE, start="iso")

# One derivation or more for every production and every terminal alternative of each
# grammar, so that the tests meet production coverage whatever the generator draws.
# They were picked from generated strings by `scripts/grammar_coverage.py`'s counting,
# and `tests/unit/test_grammar_covers.py` fails when a grammar gains an alternative
# that none of them uses.
URL_COVER = (
    "HTTP://i.A.A.G/%20/?Pht&ref&ref=ts6EgZ#",
    "http://l.H:8080/w ?gclid=#",
    "https://A.R:443/0#0",
    "Https://F.A",
    "http://J.y:80/",
    "Https://A.e#",
    "http://m.A?A",
    "Https://A.A/a%2Fb/0/a /",
    "HTTP://S.A:443?A",
    "HTTP://V.i?source",
    "HTTP://K.y/?fbclid",
    "http://aa.R/0/a%2Fb",
    "http://N.d?utm_source",
    "HTTP://C.K:80?Ref_Src",
    "https://zq.Sl:80?_hsenc",
    "Https://A.A?UTM_Campaign",
    "http://xv.Q/?utm_medium=",
    "http://f.M?mc_eid=A#ufsma",
)
DATE_COVER = (
    "9998-12-01T00:00:15Z",
    "Mon, 02 Feb 1970 20:00:22 GMT",
    "0002-02-28",
    "0001-06-15",
    "9999-01-02 21:51:11.668-03:00",
    "2026-06-02",
    "1969-06-02",
    "01 Jan 1970 12:12:33 -1030",
    "0002-02-01T01:50:00",
    "28 Jun 1969 00:00:04 GMT",
    "9998-01-01T00:00:00.100000",
    "Tue, 15 Dec 2026 20:11:12 -0000",
    "Sat, 01 Jun 9998 20:10:03 GMT",
)
COUNT_COVER = (
    " 赞0.0 ",
    "4,000 ",
    "4K",
    "3亿 ",
    " 8m",
    "1 M",
    "0 万 ",
    "2",
    " 赞6 k",
    " 0",
    " 762w ",
    "0  ",
    "4 W",
    " 0  ",
    " 0 Klikes ",
    "2,200.2",
    "123456789012",
)


def pinned[Test: Callable[..., object]](
    name: str, texts: Sequence[str], **others: object
) -> Callable[[Test], Test]:
    """Gives a property test every text as an explicit example for its argument
    `name`. `others` are the fixed values of the arguments it has besides."""

    def decorate(test: Test) -> Test:
        for text in texts:
            test = example(**{name: text}, **others)(test)

        return test

    return decorate
