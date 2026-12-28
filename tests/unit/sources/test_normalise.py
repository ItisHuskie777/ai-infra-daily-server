"""Grammar-based properties for item identity and feed dates (FR2.1, FR1.5).

An item id is the hash of the canonical address, so the requirement is a set of
equivalences between addresses and one fixed point, both stated over all addresses.
A grammar generates addresses with the parts the function rewrites (case, ports,
tracking parameters, slashes, spaces, fragments). A second grammar generates the two
date formats the parser accepts, with the years at both ends of the calendar, because
every accepted date is later written to the database.
"""

import hashlib
import re
import time
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from urllib.parse import parse_qsl
from urllib.parse import urlsplit

import pytest
from hypothesis import assume
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app.models import Comment
from app.models import Engagement
from app.models import ItemKind
from app.models import Language
from app.models import SourceItem
from app.repositories._common import from_iso
from app.repositories._common import to_iso
from app.sources import normalise
from app.sources.normalise import NormaliseError
from tests.unit.sources.grammars import DATE_COVER
from tests.unit.sources.grammars import URL_COVER
from tests.unit.sources.grammars import dates
from tests.unit.sources.grammars import pinned
from tests.unit.sources.grammars import urls

FALLBACK = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
PARTS = re.compile(
    r"^(?P<scheme>[A-Za-z]+)://(?P<host>[^:/?#]+)(?P<port>:\d+)?(?P<path>[^?#]*)"
    r"(?P<query>\?[^#]*)?(?P<fragment>#.*)?$"
)
TRACKING = {
    "fbclid", "gclid", "dclid", "yclid", "twclid", "igshid", "mc_cid", "mc_eid",
    "ref", "ref_src", "source", "_hsenc", "_hsmi",
}  # fmt: skip
NBSP = chr(0xA0)
HAN = "中"


def item_id(url: str) -> str:
    return normalise.item_id_for(normalise.canonicalise_url(url))


def parts_of(url: str) -> dict[str, str]:
    match = PARTS.match(url)
    assert match is not None

    return {name: value or "" for name, value in match.groupdict().items()}


def joined(parts: dict[str, str]) -> str:
    return (
        f"{parts['scheme']}://{parts['host']}{parts['port']}{parts['path']}"
        f"{parts['query']}{parts['fragment']}"
    )


def settles(*addresses: str) -> bool:
    """False for an address with outer white space, which is trimmed by design; the
    equivalence properties leave those out."""

    return all(address == address.strip() for address in addresses)


def is_tracking(name: str) -> bool:
    return name.lower().startswith("utm_") or name.lower() in TRACKING


def is_representable_in_utc(moment: datetime) -> bool:
    try:
        moment.astimezone(UTC)
    except OverflowError:
        return False

    return True


@pytest.mark.requirement("FR2.1")
class TestCanonicaliseUrl:
    @pytest.mark.parametrize(
        ("url", "canonical"),
        [
            ("https://Example.ORG/Path", "https://example.org/Path"),
            ("HTTPS://example.org/a", "https://example.org/a"),
            ("https://example.org/a/", "https://example.org/a"),
            ("https://example.org/a//", "https://example.org/a"),
            ("http://example.org/a", "https://example.org/a"),
            ("http://example.org:443/a", "https://example.org/a"),
            ("https://www.example.org/a", "https://example.org/a"),
            ("https://www.www.example.org/a", "https://example.org/a"),
            ("https://www.com/a", "https://www.com/a"),
            (
                "https://arxiv.org/pdf/2401.01234v3.pdf",
                "https://arxiv.org/abs/2401.01234",
            ),
            (
                "http://www.arxiv.org/abs/2401.01234v1",
                "https://arxiv.org/abs/2401.01234",
            ),
            (
                "https://arxiv.org/html/2401.01234v2#S1",
                "https://arxiv.org/abs/2401.01234",
            ),
            (
                "https://export.arxiv.org/abs/cs/0112017v1",
                "https://arxiv.org/abs/cs/0112017",
            ),
            (
                "https://arxiv.org/pdf/math.GT/0309136",
                "https://arxiv.org/abs/math.GT/0309136",
            ),
            ("https://arxiv.org/list/cs.AI/new", "https://arxiv.org/list/cs.AI/new"),
            (
                "https://evil.example/pdf/2401.01234",
                "https://evil.example/pdf/2401.01234",
            ),
            # One step of a recursion for each slash ended the run.
            pytest.param(
                f"https://example.org/a{' /' * 5_000}",
                "https://example.org/a",
                id="deep",
            ),
            ("https://example.org/a#section", "https://example.org/a"),
            ("https://example.org/a?b=2&a=1", "https://example.org/a?a=1&b=2"),
            ("https://example.org/a?utm_source=x&id=7", "https://example.org/a?id=7"),
            ("https://example.org/a?UTM_Medium=x", "https://example.org/a"),
            (
                "https://example.org/a?fbclid=1&ref=hn&Ref_Src=t",
                "https://example.org/a",
            ),
            ("https://example.org/a?reference=1", "https://example.org/a?reference=1"),
            ("https://example.org/a?flag", "https://example.org/a?flag="),
            ("https://example.org/a?a=2&a=1", "https://example.org/a?a=1&a=2"),
            ("  https://example.org/a  ", "https://example.org/a"),
            ("https://example.org/", "https://example.org/"),
            ("https://example.org", "https://example.org/"),
            ("https://example.org:8443/a", "https://example.org:8443/a"),
            ("not a url", "not a url"),
            ("  /relative/path/  ", "/relative/path/"),
            ("example.org/a?utm_source=x", "example.org/a?utm_source=x"),
            ("mailto:someone@example.org", "mailto:someone@example.org"),
            ("", ""),
        ],
    )
    def test_examples(self, url: str, canonical: str) -> None:
        assert normalise.canonicalise_url(url) == canonical

    @given(url=urls)
    @pinned("url", URL_COVER)
    @example(url="https://a.b/x?a=%20")
    @example(url="https://a.b/x? a=1")
    def test_canonicalising_twice_changes_nothing_more(self, url: str) -> None:
        once = normalise.canonicalise_url(url)

        assert normalise.canonicalise_url(once) == once

    @given(url=urls)
    @pinned("url", URL_COVER)
    @example(url="https://a.b/x /")
    def test_canonicalising_twice_changes_nothing_more_for_any_address(
        self, url: str
    ) -> None:
        once = normalise.canonicalise_url(url)

        assert normalise.canonicalise_url(once) == once

    @given(url=urls)
    @pinned("url", URL_COVER)
    def test_scheme_and_host_are_lower_case_and_the_fragment_is_gone(
        self, url: str
    ) -> None:
        given_parts = parts_of(url)
        tidied = urlsplit(normalise.tidy_url(url))

        assert tidied.scheme == given_parts["scheme"].lower()
        default_port = {"http": ":80", "https": ":443"}[tidied.scheme]
        port = "" if given_parts["port"] == default_port else given_parts["port"]
        assert tidied.netloc == (given_parts["host"] + port).lower()
        assert "#" not in normalise.tidy_url(url)

    @given(url=urls)
    @pinned("url", URL_COVER)
    def test_the_name_of_a_page_is_that_of_its_tidy_address(self, url: str) -> None:
        tidied = normalise.tidy_url(url)
        secure = tidied.replace("http://", "https://", 1)

        assert normalise.canonicalise_url(tidied) == normalise.canonicalise_url(url)
        assert urlsplit(normalise.canonicalise_url(url)).scheme == "https"
        assume(not urlsplit(tidied).netloc.endswith((":80", ":443")))
        assert normalise.canonicalise_url(secure) == normalise.canonicalise_url(url)

    @given(url=urls)
    @pinned("url", URL_COVER)
    @example(url="https://a.b/x?utm_source=1&UTM_Campaign=2&fbclid=3&id=4")
    def test_tracking_parameters_are_dropped_and_all_others_kept(
        self, url: str
    ) -> None:
        # Outer white space is trimmed by design, so a value ending the address in a
        # space is not kept as it is.
        assume(url == url.strip())
        before = parse_qsl(parts_of(url)["query"][1:], keep_blank_values=True)

        after = parse_qsl(
            urlsplit(normalise.canonicalise_url(url)).query, keep_blank_values=True
        )

        assert after == sorted(pair for pair in before if not is_tracking(pair[0]))

    @given(url=urls, tracking=st.sampled_from(["utm_content=9", "gclid=abc", "REF=x"]))
    @pinned("url", URL_COVER, tracking="utm_content=9")
    def test_an_added_tracking_parameter_does_not_change_the_id(
        self, url: str, tracking: str
    ) -> None:
        parts = parts_of(url)
        query = f"{parts['query']}&{tracking}" if parts["query"] else f"?{tracking}"
        tracked = joined({**parts, "query": query})
        assume(settles(url, tracked))

        assert item_id(tracked) == item_id(url)

    @given(url=urls)
    @pinned("url", URL_COVER)
    def test_parameter_order_does_not_change_the_id(self, url: str) -> None:
        parts = parts_of(url)
        assume(parts["query"] != "")
        reversed_query = "?" + "&".join(reversed(parts["query"][1:].split("&")))
        reordered = joined({**parts, "query": reversed_query})
        assume(settles(url, reordered))

        assert item_id(reordered) == item_id(url)

    @given(url=urls, fragment=st.sampled_from(["", "#", "#top", "#a?b=c"]))
    @pinned("url", URL_COVER, fragment="#top")
    def test_the_fragment_does_not_change_the_id(self, url: str, fragment: str) -> None:
        other = joined({**parts_of(url), "fragment": fragment})
        assume(settles(url, other))

        assert item_id(other) == item_id(url)

    @given(url=urls)
    @pinned("url", URL_COVER)
    def test_the_case_of_scheme_and_host_does_not_change_the_id(self, url: str) -> None:
        parts = parts_of(url)

        shouted = {
            **parts,
            "scheme": parts["scheme"].upper(),
            "host": parts["host"].upper(),
        }

        assume(settles(url))

        assert item_id(joined(shouted)) == item_id(url)

    @given(url=urls)
    @pinned("url", URL_COVER)
    def test_one_trailing_slash_on_a_path_does_not_change_the_id(
        self, url: str
    ) -> None:
        parts = parts_of(url)
        without = {**parts, "path": parts["path"].rstrip("/")}
        with_slash = {**without, "path": without["path"] + "/"}
        assume(settles(joined(with_slash), joined(without)))

        assert item_id(joined(with_slash)) == item_id(joined(without))

    def test_a_slash_after_the_host_does_not_change_the_id(self) -> None:
        assert item_id("https://example.org/") == item_id("https://example.org")

    @pytest.mark.parametrize(
        ("with_port", "without_port"),
        [
            ("http://example.org:80/a", "http://example.org/a"),
            ("https://example.org:443/a", "https://example.org/a"),
        ],
    )
    def test_the_default_port_does_not_change_the_id(
        self, with_port: str, without_port: str
    ) -> None:
        assert item_id(with_port) == item_id(without_port)

    @given(url=urls)
    @pinned("url", URL_COVER)
    def test_a_different_path_gives_a_different_id(self, url: str) -> None:
        parts = parts_of(url)
        other = {**parts, "path": parts["path"].rstrip("/") + "/zz"}

        assert item_id(joined(other)) != item_id(url)

    @given(url=st.text(max_size=30).map(lambda tail: f"https://{tail}"))
    @example(url="https://[broken/x")
    @example(url="http://[not-an-address]/y")
    @example(url=f"http://a{chr(0xFF03)}b/")
    def test_any_text_gives_a_text(self, url: str) -> None:
        assert isinstance(normalise.canonicalise_url(url), str)

    def test_the_id_is_the_sha256_of_the_canonical_address(self) -> None:
        assert (
            normalise.item_id_for("https://example.org/a")
            == hashlib.sha256(b"https://example.org/a").hexdigest()
        )


@pytest.mark.requirement("FR1.5")
class TestParseDatetime:
    @pytest.mark.parametrize(
        "value",
        [
            None,
            "",
            "   ",
            "yesterday",
            "2026-13-40",
            "12",
            f"Mon, 02 Nov 2026 08:00:00 +{'9' * 30}",
            "Mon, 02 Nov 2026 " * 100_000,
        ],
    )
    def test_a_missing_or_unreadable_date_gives_the_fallback(
        self, value: str | None
    ) -> None:
        assert normalise.parse_datetime(value, fallback=FALLBACK) is FALLBACK

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("2026-11-02T09:00:00Z", datetime(2026, 11, 2, 9, tzinfo=UTC)),
            ("2026-11-02T09:00:00+00:00", datetime(2026, 11, 2, 9, tzinfo=UTC)),
            ("2026-11-02T17:00:00+08:00", datetime(2026, 11, 2, 9, tzinfo=UTC)),
            ("2026-11-02T09:00:00", datetime(2026, 11, 2, 9, tzinfo=UTC)),
            (
                "  2026-11-02T09:00:00.250Z ",
                datetime(2026, 11, 2, 9, 0, 0, 250_000, UTC),
            ),
            ("2026-11-02", datetime(2026, 11, 2, tzinfo=UTC)),
            ("Mon, 02 Nov 2026 09:00:00 GMT", datetime(2026, 11, 2, 9, tzinfo=UTC)),
            ("Mon, 02 Nov 2026 04:00:00 -0500", datetime(2026, 11, 2, 9, tzinfo=UTC)),
            ("02 Nov 2026 09:00:00 +0000", datetime(2026, 11, 2, 9, tzinfo=UTC)),
        ],
    )
    def test_iso_8601_and_rfc_2822_dates_are_read_as_the_same_instant(
        self, value: str, expected: datetime
    ) -> None:
        parsed = normalise.parse_datetime(value, fallback=FALLBACK)

        assert parsed == expected
        assert parsed.tzinfo is not None

    @given(text=dates)
    @pinned("text", DATE_COVER)
    def test_every_date_of_the_grammar_is_read(self, text: str) -> None:
        parsed = normalise.parse_datetime(text, fallback=FALLBACK)

        assert parsed is not FALLBACK
        assert parsed.tzinfo is not None

    @given(text=st.text(max_size=40))
    def test_any_text_gives_an_aware_datetime(self, text: str) -> None:
        assert normalise.parse_datetime(text, fallback=FALLBACK).tzinfo is not None

    @given(text=dates)
    @pinned("text", DATE_COVER)
    @example(text="0001-01-01T00:00:00+00:00")
    @example(text="9999-12-31T23:59:59Z")
    def test_a_parsed_date_survives_storage(self, text: str) -> None:
        parsed = normalise.parse_datetime(text, fallback=FALLBACK)

        assert from_iso(to_iso(parsed)) == parsed

    @pytest.mark.parametrize(
        "text",
        [
            "0001-01-01T00:00:00+08:00",
            "9999-12-31T23:59:59-08:00",
            "0001-01-01 00:00:00+00:30",
        ],
    )
    def test_a_date_at_the_edge_of_the_calendar_can_be_stored(self, text: str) -> None:
        parsed = normalise.parse_datetime(text, fallback=FALLBACK)

        assert from_iso(to_iso(parsed)) == parsed


class TestDetectLanguage:
    @pytest.mark.parametrize(
        ("text", "language"),
        [
            ("", Language.OTHER),
            ("12345 !?", Language.OTHER),
            ("Привет", Language.OTHER),
            ("hello world", Language.EN),
            ("café naïve", Language.EN),
            ("模型发布", Language.ZH),
            (HAN * 3 + "a" * 7, Language.ZH),
            (HAN * 2 + "a" * 8, Language.EN),
            (HAN * 29 + "a" * 71, Language.EN),
            (HAN * 30 + "a" * 70, Language.ZH),
        ],
    )
    def test_examples(self, text: str, language: Language) -> None:
        assert normalise.detect_language(text) is language

    @given(han=st.integers(0, 40), latin=st.integers(0, 40), digits=st.integers(0, 5))
    def test_chinese_from_three_han_letters_in_ten(
        self, han: int, latin: int, digits: int
    ) -> None:
        text = HAN * han + "a" * latin + "7" * digits

        if han + latin == 0:
            expected = Language.OTHER
        elif han * 10 >= (han + latin) * 3:
            expected = Language.ZH
        else:
            expected = Language.EN

        assert normalise.detect_language(text) is expected


class TestStripHtml:
    @pytest.mark.parametrize(
        ("markup", "text"),
        [
            ("plain", "plain"),
            ("<p>one</p><p>two</p>", "one\ntwo"),
            ("one<br>two<br/>three", "one\ntwo\nthree"),
            ("<div>a</div><li>b</li><h2>c</h2>d", "a\nb\nc\nd"),
            ("<b>bold</b> and <i>italic</i>", "bold and italic"),
            ("<script>alert(1)</script>kept", "kept"),
            ("<STYLE type='x'>p{}</STYLE>kept", "kept"),
            ("a<!-- hidden -->b", "a b"),
            ("<![CDATA[<p>inner</p>]]>", "inner"),
            ("<td>a</td><td>b</td>", "a b"),
            ("fish &amp; chips &lt;3", "fish & chips <3"),
            (f"a{NBSP}{NBSP}b\t\tc", "a b c"),
            ("  a  \n\n  b  ", "a\nb"),
            ("", ""),
            ("a <> b", "a <> b"),
            ("<img alt='5 > 3'>kept", "kept"),
            ("it's 1 < 2, isn't it", "it's 1 < 2, isn't it"),
            ("a <!-- open", "a <!-- open"),
            ("a <!-- <b>open</b>", "a open"),
            ("<script>open <b>end</b>", "open end"),
            ("a<!-- <script> -->b<script>c</script>", "a b"),
        ],
    )
    def test_examples(self, markup: str, text: str) -> None:
        assert normalise.strip_html(markup) == text

    @pytest.mark.parametrize(
        "piece",
        [
            "<!--",
            "<script>",
            "<style",
            "<![CDATA[",
            "<",
            "</",
            "<br ",
            "<td ",
            '<a x="',
            "<a x='>",
            "\r",
            "\u2003",
            "\n ",
            "&#",
        ],
    )
    def test_the_time_grows_with_the_length_alone(self, piece: str) -> None:
        """A quadratic search took minutes for half a million characters of any of
        these, and stood in the way of everything else the process did."""

        started = time.process_time()

        normalise.strip_html(piece * (450_000 // len(piece)))

        assert time.process_time() - started < 5

    def test_a_cut_in_a_tag_leaves_none_of_the_tag(self) -> None:
        markup = "word " + "<p>" * 200_000

        assert normalise.strip_html(markup) == "word"

    @given(markup=st.text(alphabet="ab <>/p&;\n", max_size=40))
    def test_the_result_has_no_outer_space_and_no_blank_line(self, markup: str) -> None:
        text = normalise.strip_html(markup)

        assert text == text.strip()
        assert "\n\n" not in text
        assert "  " not in text


class TestMakeTitle:
    @pytest.mark.parametrize(
        ("length", "expected_length", "shortened"),
        [(1, 1, False), (119, 119, False), (120, 120, False), (121, 120, True)],
    )
    def test_a_title_is_cut_above_120_characters(
        self, length: int, expected_length: int, shortened: bool
    ) -> None:
        title = normalise.make_title("x" * length)

        assert len(title) == expected_length
        assert title.endswith("…") is shortened
        assert title.rstrip("…") == "x" * (119 if shortened else length)

    def test_the_title_is_the_first_line_that_has_text(self) -> None:
        assert normalise.make_title("\n   \n  first line \nsecond") == "first line"
        assert normalise.make_title("") == ""
        assert normalise.make_title(" \n ") == ""

    def test_a_cut_title_does_not_end_in_a_space_before_the_ellipsis(self) -> None:
        assert normalise.make_title("abcd efgh", max_length=6) == "abcd…"


@pytest.mark.requirement("FR2.1")
class TestBuildItem:
    @staticmethod
    def build(**changes: object) -> SourceItem | NormaliseError:
        arguments: dict[str, object] = {
            "source_id": "alpha",
            "kind": ItemKind.MEDIA,
            "url": "https://Example.org/post/?utm_source=feed",
            "title": " A title ",
            "text": "Some English body text.",
            "published_at": FALLBACK,
        }

        built = normalise.build_item(**{**arguments, **changes})  # type: ignore[arg-type]
        assert isinstance(built, SourceItem | NormaliseError)

        return built

    def test_the_id_comes_from_the_canonical_address(self) -> None:
        item = self.build()

        assert isinstance(item, SourceItem)
        assert item.canonical_url == "https://example.org/post"
        assert item.id == normalise.item_id_for("https://example.org/post")
        assert item.url == "https://Example.org/post/?utm_source=feed"
        assert item.title == "A title"

    def test_the_content_address_gives_the_id_when_the_page_is_a_discussion(
        self,
    ) -> None:
        item = self.build(
            url="https://news.example.org/item?id=1",
            canonical_source="https://blog.example.org/story/",
        )

        assert isinstance(item, SourceItem)
        assert item.url == "https://news.example.org/item?id=1"
        assert item.canonical_url == "https://blog.example.org/story"

    @given(first=urls, second=urls)
    @pinned("first", URL_COVER, second=URL_COVER[0])
    def test_two_spellings_of_one_address_give_one_id(
        self, first: str, second: str
    ) -> None:
        one, other = self.build(url=first), self.build(url=second)
        assert isinstance(one, SourceItem)
        assert isinstance(other, SourceItem)

        assert (one.id == other.id) == (one.canonical_url == other.canonical_url)
        assert len(one.id) == 64

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://example.org/file",
            "javascript:alert(1)",
            "mailto:someone@example.org",
            "data:text/html,hello",
            "/relative/path",
            "example.org/no-scheme",
            "",
        ],
    )
    def test_an_address_that_is_not_a_web_link_is_refused(self, url: str) -> None:
        assert self.build(url=url) is NormaliseError.INVALID_ITEM
        assert self.build(canonical_source=url or "x:y") is NormaliseError.INVALID_ITEM

    @pytest.mark.parametrize("url", ["https://[broken/x", "http://[not-an-address]/y"])
    def test_an_address_that_cannot_be_split_is_refused(self, url: str) -> None:
        assert self.build(url=url) is NormaliseError.INVALID_ITEM

    @pytest.mark.parametrize("title", ["", "   ", "\n"])
    def test_an_empty_title_is_refused(self, title: str) -> None:
        assert self.build(title=title) is NormaliseError.INVALID_ITEM

    @pytest.mark.parametrize(
        ("author", "expected"),
        [(None, None), ("", None), ("  ", None), (" Ada ", "Ada")],
    )
    def test_a_blank_author_is_no_author(
        self, author: str | None, expected: str | None
    ) -> None:
        item = self.build(author=author)

        assert isinstance(item, SourceItem)
        assert item.author == expected

    @pytest.mark.parametrize(
        ("title", "text", "hint", "language"),
        [
            ("English title", "English body", Language.ZH, Language.EN),
            ("模型发布", "内容", Language.EN, Language.ZH),
            ("2026", "123", Language.ZH, Language.ZH),
            ("2026", "123", None, Language.OTHER),
            ("2026", HAN * 3 + "a" * 7, Language.EN, Language.ZH),
        ],
    )
    def test_the_hint_decides_only_when_detection_does_not(
        self, title: str, text: str, hint: Language | None, language: Language
    ) -> None:
        item = self.build(title=title, text=text, language_hint=hint)

        assert isinstance(item, SourceItem)
        assert item.language is language

    def test_the_origin_is_part_of_the_id_and_the_address_is_not_changed(self) -> None:
        ids: set[str] = set()

        for origin in ("hn", "vendor"):
            item = self.build(origin=origin)
            assert isinstance(item, SourceItem)
            assert item.canonical_url == "https://example.org/post"
            ids.add(item.id)

        assert len(ids) == 2

    def test_every_field_is_cut_and_a_second_pass_changes_nothing(self) -> None:
        long = "word\x00 \ud800" * 100_000

        # A model refuses half a surrogate pair by itself.
        said = long.replace("\ud800", "")

        comment = Comment(
            id=said, author=said, text=said, score=10**400, url="javascript:alert(1)"
        )

        item = self.build(
            title=long,
            author=long,
            text=long,
            tags=[long] * 500,
            comments=[comment] * 500,
            engagement=Engagement(score=10**400, likes=-(10**400)),
        )

        assert isinstance(item, SourceItem)
        assert len(item.model_dump_json()) < 100_000
        assert item.model_dump_json().encode().find(b"\x00") == -1
        assert len(item.title) <= 300
        assert len(item.text) <= 10_000
        assert (len(item.comments), len(item.tags)) == (20, 20)
        assert item.comments[0].url is None

        again = normalise.build_item(
            source_id=item.source_id,
            kind=item.kind,
            url=item.url,
            canonical_source=item.canonical_url,
            title=item.title,
            text=item.text,
            published_at=item.published_at,
            author=item.author,
            engagement=item.engagement,
            comments=item.comments,
            tags=item.tags,
        )

        assert again == item

    @pytest.mark.parametrize(
        "url", [f"https://example.org/{'a' * 2_000}", "https://example.org/a\x00b"]
    )
    def test_an_address_no_page_has_is_refused(self, url: str) -> None:
        assert self.build(url=url) is NormaliseError.INVALID_ITEM

    def test_the_other_fields_are_passed_through(self) -> None:
        engagement = Engagement(likes=3)

        item = self.build(
            engagement=engagement,
            tags=["a", "b"],
            published_at=FALLBACK - timedelta(hours=2),
        )

        assert isinstance(item, SourceItem)
        assert item.engagement == engagement
        assert item.tags == ("a", "b")
        assert item.comments == ()
        assert item.published_at == FALLBACK - timedelta(hours=2)
        assert item.source_id == "alpha"
        assert item.kind is ItemKind.MEDIA
        assert item.text == "Some English body text."
