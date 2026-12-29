"""Generated pages and partition tests for the article reader.

`read_page` takes markup from any site, so it must return a page for every input and
every link it returns must be safe to fetch and to store. Hypothesis builds nested
markup from the tags the reader treats differently (text, page furniture, article)
and from link targets of each class (other site, same site, home page, file, non-web
scheme). The rules about which part of a page counts are checked by example.
"""

from urllib.parse import urlsplit

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.sources import normalise
from app.sources import page

BASE = "https://news.example.org/2026/story"
FILLER = "Body text of the article. " * 10

hrefs = st.sampled_from(
    [
        "https://other.example.com/report",
        "https://other.example.com/report?utm_source=x#top",
        "HTTPS://Other.Example.com/report/",
        "http://third.example.net/a/b.html",
        "https://other.example.com/",
        "https://other.example.com",
        "https://other.example.com/?id=3",
        "https://other.example.com/logo.PNG",
        "https://cdn.example.net/app.js",
        "https://news.example.org/another",
        "https://www.news.example.org/another",
        "https://sub.news.example.org/another",
        "/relative/page",
        "another.html",
        "#section",
        "",
        "mailto:someone@example.com",
        "javascript:alert(1)",
        "ftp://files.example.com/a",
        "//protocol-relative.example.com/x",
    ]
)
words = st.sampled_from(
    [
        "text",
        "more words",
        "see https://written.example.com/out.",
        "(http://paren.example.com/p)",
        "链接https://cn.example.com/a后面",
        "<",
        "&amp;",
        "",
    ]
)
tags = st.sampled_from(
    ["p", "div", "li", "blockquote", "h2", "span", "nav", "footer", "aside",
     "article", "main", "script", "title"]
)  # fmt: skip


def element(children: st.SearchStrategy[str]) -> st.SearchStrategy[str]:
    wrapped = st.builds(
        lambda tag, inner, closed: (
            f"<{tag}>{''.join(inner)}" + (f"</{tag}>" if closed else "")
        ),
        tags,
        st.lists(children, max_size=3),
        st.booleans(),
    )

    link = st.builds(
        lambda href, inner: f'<a href="{href}">{inner}</a>', hrefs, children
    )

    return wrapped | link


markup = st.lists(st.recursive(words, element, max_leaves=12), max_size=5).map("".join)


def link_urls(read: page.Page) -> list[str]:
    return [link.url for link in read.links]


def read(body: str) -> page.Page:
    return page.read_page(body, base_url=BASE)


class TestGeneratedPages:
    @given(body=markup)
    def test_every_link_is_a_stored_web_address_on_another_site(
        self, body: str
    ) -> None:
        for url in link_urls(read(body)):
            parts = urlsplit(url)

            assert parts.scheme in {"http", "https"}
            assert parts.hostname is not None
            assert not page.same_site(url, BASE)
            assert parts.path not in {"", "/"} or parts.query != ""
            assert not parts.path.lower().endswith((".png", ".js"))
            assert normalise.tidy_url(url) == url

    @given(body=markup)
    def test_links_are_unique(self, body: str) -> None:
        names = [normalise.canonicalise_url(url) for url in link_urls(read(body))]

        assert len(names) == len(set(names))

    @given(body=markup)
    def test_text_fields_are_flat(self, body: str) -> None:
        result = read(body)

        assert result.title == " ".join(result.title.split())
        assert all(line == " ".join(line.split()) for line in result.text.split("\n"))
        assert "" not in result.text.split("\n") or result.text == ""
        assert all(link.text == " ".join(link.text.split()) for link in result.links)

    @given(body=st.text(alphabet='<>/="a pthref!-&;#\n', max_size=80))
    def test_broken_markup_still_gives_a_page(self, body: str) -> None:
        assert isinstance(read(body), page.Page)

    @given(body=st.text(max_size=80))
    def test_any_text_gives_a_page(self, body: str) -> None:
        assert isinstance(read(body), page.Page)

    @pytest.mark.parametrize(
        "body",
        [
            '<p><a href="https://[broken">x</a></p>',
            "<p>see https://[::1/x for details</p>",
            '<p><a href="http://[not-an-address]/y">x</a></p>',
        ],
    )
    def test_a_malformed_address_in_a_link_still_gives_a_page(self, body: str) -> None:
        assert read(body).links == ()


class TestLinks:
    def test_a_link_in_a_paragraph_is_kept_with_its_words(self) -> None:
        result = read(
            '<p>See <a href="https://other.example.com/report">the  report</a></p>'
        )

        assert result.links == (
            page.PageLink(url="https://other.example.com/report", text="the report"),
        )

        assert result.text == "See the report"

    @pytest.mark.parametrize("tag", ["li", "blockquote", "h1", "h2", "h3"])
    def test_links_in_other_text_tags_are_kept(self, tag: str) -> None:
        result = read(f'<{tag}><a href="https://other.example.com/r">r</a></{tag}>')

        assert link_urls(result) == ["https://other.example.com/r"]

    @pytest.mark.parametrize(
        "body",
        [
            '<div><a href="https://other.example.com/r">outside text tags</a></div>',
            '<nav><p><a href="https://other.example.com/r">menu</a></p></nav>',
            '<footer><li><a href="https://other.example.com/r">foot</a></li></footer>',
            '<aside><p><a href="https://other.example.com/r">ad</a></p></aside>',
            '<p><a href="">empty</a></p>',
            "<p><a>no address</a></p>",
        ],
    )
    def test_links_outside_the_body_text_are_left_out(self, body: str) -> None:
        assert read(body).links == ()

    @pytest.mark.parametrize(
        "href",
        [
            "https://news.example.org/other",
            "https://www.news.example.org/other",
            "https://m.news.example.org/other",
            "/other",
            "other.html",
            "https://other.example.com/",
            "https://other.example.com",
            "https://other.example.com/photo.JPG",
            "https://other.example.com/app.apk",
            "mailto:a@other.example.com",
            "javascript:void(0)",
            "ftp://other.example.com/file",
        ],
    )
    def test_same_site_home_page_file_and_non_web_links_are_left_out(
        self, href: str
    ) -> None:
        assert read(f'<p><a href="{href}">x</a></p>').links == ()

    def test_a_home_page_with_a_query_is_a_page(self) -> None:
        result = read('<p><a href="https://other.example.com/?p=42">x</a></p>')

        assert link_urls(result) == ["https://other.example.com/?p=42"]

    def test_two_spellings_of_one_address_give_one_link_with_the_first_words(
        self,
    ) -> None:
        result = read(
            '<p><a href="https://Other.example.com/r/?utm_source=a">first</a>'
            '<a href="https://other.example.com/r#x">second</a></p>'
        )

        assert result.links == (
            page.PageLink(url="https://other.example.com/r", text="first"),
        )

    def test_an_address_written_out_in_the_text_is_a_link_without_words(self) -> None:
        result = read(
            "<p>Source: https://other.example.com/paper.pdf, and (http://b.example.net/x).</p>"
        )

        assert result.links == (
            page.PageLink(url="https://other.example.com/paper.pdf", text=""),
            page.PageLink(url="http://b.example.net/x", text=""),
        )

    def test_a_written_out_address_ends_at_the_first_chinese_character(self) -> None:
        result = read("<p>原文https://other.example.com/post发布于今天</p>")

        assert link_urls(result) == ["https://other.example.com/post"]

    def test_a_protocol_relative_address_takes_the_scheme_of_the_page(self) -> None:
        result = read('<p><a href="//other.example.com/r">x</a></p>')

        assert link_urls(result) == ["https://other.example.com/r"]


class TestArticlePart:
    def test_only_the_article_counts_when_it_is_long_enough(self) -> None:
        result = read(
            '<p><a href="https://menu.example.com/a">outside</a></p>'
            f'<article><p>{FILLER}<a href="https://other.example.com/r">in</a></p></article>'
            "<p>after</p>"
        )

        assert link_urls(result) == ["https://other.example.com/r"]
        assert "outside" not in result.text
        assert "after" not in result.text

    def test_main_marks_the_article_too(self) -> None:
        result = read(f"<p>outside</p><main><p>{FILLER}</p></main>")

        assert "outside" not in result.text

    def test_a_short_article_falls_back_to_the_whole_page(self) -> None:
        result = read(
            '<p><a href="https://menu.example.com/a">outside</a></p>'
            '<article><p>short<a href="https://other.example.com/r">in</a></p></article>'
        )

        assert link_urls(result) == [
            "https://menu.example.com/a",
            "https://other.example.com/r",
        ]

        assert result.text == "outside\nshortin"

    @pytest.mark.parametrize(("length", "article_only"), [(199, False), (200, True)])
    def test_the_article_needs_200_characters(
        self, length: int, article_only: bool
    ) -> None:
        result = read(f"<p>outside</p><article><p>{'x' * length}</p></article>")

        assert ("outside" not in result.text) is article_only


class TestMetadata:
    def test_title_description_and_date_come_from_the_meta_tags(self) -> None:
        result = read(
            "<head><title> Page   title </title>"
            '<meta property="og:title" content=" Shared  title ">'
            '<meta name="description" content="Plain description">'
            '<meta property="OG:Description" content="Shared description">'
            '<meta property="article:published_time" content="2026-11-02T09:00:00Z">'
            "</head>"
        )

        assert result.title == "Shared title"
        assert result.description == "Shared description"
        assert result.published == "2026-11-02T09:00:00Z"

    def test_the_title_tag_and_plain_description_are_the_fallback(self) -> None:
        result = read(
            "<title> Page   title </title>"
            '<meta name="description" content="Plain description">'
            '<meta property="og:title" content="   ">'
        )

        assert result.title == "Page title"
        assert result.description == "Plain description"
        assert result.published is None

    def test_the_first_of_two_equal_meta_tags_wins(self) -> None:
        result = read(
            '<meta property="og:title" content="First">'
            '<meta property="og:title" content="Second">'
        )

        assert result.title == "First"

    @pytest.mark.parametrize(
        "tag",
        ['<meta name="description">', '<meta property="og:title" content>'],
    )
    def test_a_meta_tag_without_content_is_passed_over(self, tag: str) -> None:
        result = read(f"{tag}<title>Page title</title><p>kept</p>")

        assert (result.title, result.description) == ("Page title", "")
        assert result.text == "kept"

    def test_an_empty_page(self) -> None:
        assert read("") == page.Page(
            url=BASE, title="", description="", text="", published=None, links=()
        )

    def test_furniture_goes_on_after_a_nested_piece_of_furniture_closes(self) -> None:
        result = read(
            "<header><nav><p>menu</p></nav><p>still the header</p></header><p>kept</p>"
        )

        assert result.text == "kept"

    def test_script_text_is_not_body_text(self) -> None:
        result = read("<p>kept</p><script><p>var x = 1</p></script><p>also</p>")

        assert result.text == "kept\nalso"


class TestSameSite:
    @pytest.mark.parametrize(
        ("first", "second", "same"),
        [
            ("https://a.example.org/x", "https://a.example.org/y", True),
            ("https://www.a.example.org/x", "https://a.example.org/y", True),
            ("https://A.example.org/x", "http://a.example.org/", True),
            ("https://sub.a.example.org/x", "https://a.example.org/y", True),
            ("https://a.example.org/x", "https://sub.a.example.org/y", True),
            ("https://infoq.cn/x", "https://infoq.com/x", False),
            ("https://nota.example.org/x", "https://a.example.org/x", False),
            ("https://a.example.org/x", "https://b.example.org/x", False),
        ],
    )
    def test_examples(self, first: str, second: str, same: bool) -> None:
        assert page.same_site(first, second) is same

    def test_site_of_drops_www_and_case(self) -> None:
        assert page.site_of("https://WWW.Example.org:8080/a") == "example.org"
        assert page.site_of("not a url") == ""


def test_a_link_keeps_the_address_that_answers_and_counts_once() -> None:
    """The name of a page leaves `www.` out, and some sites answer only with it."""

    read = page.read_page(
        '<p><a href="http://www.other.example.net/a">a</a>'
        '<a href="https://other.example.net/a#top">b</a></p>',
        base_url="https://vendor.example.org/a",
    )

    assert [link.url for link in read.links] == ["http://www.other.example.net/a"]


def test_a_page_is_read_up_to_a_size_and_a_number_of_links() -> None:
    link = '<p><a href="https://other.example.net/{}">a</a></p>'
    markup = "".join(link.format(n) for n in range(100_000))

    read = page.read_page(markup, base_url="https://vendor.example.org/a")

    assert len(read.links) == 1_000

    hidden = "<!-- -->" * 400_000 + "<p>After the limit</p>"

    assert page.read_page(hidden, base_url="https://vendor.example.org/a").text == ""


@pytest.mark.requirement("QA2")
def test_a_link_no_item_could_have_and_an_endless_date_are_not_kept() -> None:
    read = page.read_page(
        f"<meta property='article:published_time' content='{'9' * 5_000}'>"
        f"<p><a href='https://a.example.com/{'x' * 3_000}'>Long</a>"
        "<a href='https://b.example.com/report'>Short</a>",
        base_url=BASE,
    )

    assert [link.url for link in read.links] == ["https://b.example.com/report"]
    assert read.published == "9" * 500
