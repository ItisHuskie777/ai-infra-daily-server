"""The accessibility checks are test code that the QR4 tests rest on, so they are
tested first: the colour arithmetic against pairs whose ratio is published, and each
check against a page that has the problem and a page that does not."""

import pytest

from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page


class TestContrastRatio:
    @pytest.mark.parametrize(
        ("text", "background", "ratio"),
        [
            ("#000000", "#ffffff", 21.0),
            ("#ffffff", "#ffffff", 1.0),
            ("#777777", "#ffffff", 4.48),
            ("#767676", "#ffffff", 4.54),
            ("#ff0000", "#ffffff", 4.0),
            ("#0000ff", "#ffffff", 8.59),
            ("#00ff00", "#000000", 15.3),
        ],
    )
    def test_known_pairs_have_their_published_ratio(
        self, text: str, background: str, ratio: float
    ) -> None:
        assert round(accessibility.contrast_ratio(text, background), 2) == ratio

    def test_the_two_greys_around_the_limit_fall_on_either_side_of_it(self) -> None:
        """#767676 is the lightest grey that passes on white; one step lighter in
        each channel fails. A formula that is slightly off moves this boundary."""

        assert accessibility.contrast_ratio("#767676", "#fff") >= 4.5
        assert accessibility.contrast_ratio("#777777", "#fff") < 4.5

    def test_the_ratio_does_not_depend_on_which_colour_is_the_text(self) -> None:
        assert accessibility.contrast_ratio(
            "#1f2937", "#f9fafb"
        ) == accessibility.contrast_ratio("#f9fafb", "#1f2937")

    def test_luminance_runs_from_black_to_white(self) -> None:
        assert accessibility.relative_luminance("#000") == 0.0
        assert accessibility.relative_luminance("#FFF") == pytest.approx(1.0)

        # Green carries most of the weight, blue the least.
        assert (
            accessibility.relative_luminance("#00ff00")
            > accessibility.relative_luminance("#ff0000")
            > accessibility.relative_luminance("#0000ff")
        )

    def test_the_dark_end_of_a_channel_is_linear(self) -> None:
        """Below 0.03928 the transfer function is a straight line; #0a0a0a is there."""

        assert accessibility.relative_luminance("#0a0a0a") == pytest.approx(
            10 / 255 / 12.92
        )

    @pytest.mark.parametrize(
        ("colour", "expected"),
        [
            ("#abc", (170, 187, 204)),
            ("#AABBCC", (170, 187, 204)),
            (" #1f2937 ", (31, 41, 55)),
        ],
    )
    def test_three_and_six_digits_are_read(
        self, colour: str, expected: tuple[int, int, int]
    ) -> None:
        assert accessibility.channels(colour) == expected

    @pytest.mark.parametrize(
        "colour", ["red", "rgb(0,0,0)", "#12", "#1234", "#gggggg", "", "inherit"]
    )
    def test_a_colour_the_checker_cannot_read_is_an_error_and_not_a_pass(
        self, colour: str
    ) -> None:
        with pytest.raises(ValueError, match="not a hex colour"):
            accessibility.channels(colour)


class TestEffectiveColours:
    def test_an_element_without_a_colour_takes_its_parents(self) -> None:
        page = Page(
            '<div style="color:#111111;background-color:#eeeeee">'
            '<p><span style="font-size:12px">text</span></p></div>'
        )

        (span,) = [node for node in page.nodes if node.tag == "span"]

        assert (page.text_colour(span), page.background(span)) == ("#111111", "#eeeeee")

    def test_the_nearest_declaration_wins(self) -> None:
        page = Page(
            '<div style="color:#111111;background:#eeeeee">'
            '<p style="color:#222222"><span style="background-color:#dddddd">text'
            "</span></p></div>"
        )

        (span,) = [node for node in page.nodes if node.tag == "span"]

        assert (page.text_colour(span), page.background(span)) == ("#222222", "#dddddd")

    def test_nothing_declared_is_black_on_white(self) -> None:
        page = Page("<p>text</p>")
        (paragraph,) = [node for node in page.nodes if node.tag == "p"]

        assert page.text_colour(paragraph) == "#000000"
        assert page.background(paragraph) == "#ffffff"

    def test_a_rule_of_the_style_block_applies_and_the_inline_style_overrides_it(
        self,
    ) -> None:
        page = Page(
            "<html><head><style>p{color:#999999} body { background-color:#000000 }"
            '</style></head><body><p>grey</p><p style="color:#ffffff">white</p>'
            "</body></html>"
        )

        assert accessibility.contrast_pairs(page) == {
            ("#999999", "#000000"): pytest.approx(7.37, abs=0.01),
            ("#ffffff", "#000000"): pytest.approx(21.0),
        }

    def test_a_void_element_does_not_swallow_what_follows_it(self) -> None:
        page = Page('<p style="color:#111111">one<br>two<img src="x" alt="x"></p>after')

        assert sorted((node.tag, text) for node, text in page.texts()) == [
            ("#document", "after"),
            ("p", "one"),
            ("p", "two"),
        ]

    def test_text_in_the_head_is_not_text_a_reader_sees(self) -> None:
        page = Page(
            "<html><head><title>Subject</title><style>p{color:#fff}</style></head>"
            "<body><p>seen</p></body></html>"
        )

        assert [text for _node, text in page.texts()] == ["seen"]


class TestStyleBlocks:
    _CSS = (
        "<style>:root { --ink: #111111; --paper: #ffffff; } "
        "@media (prefers-color-scheme: dark) { :root { --ink: #eeeeee; } "
        ".note { background: #222222 !important; } } "
        "@media (min-width: 40rem) { .note { color: #ff0000; } } "
        "p { color: #333333; } .note p { color: var(--ink); } "
        "p:hover { color: #00ff00; }</style>"
    )
    _HTML = (
        _CSS + '<div class="note" style="background:#fafafa"><p>In</p></div><p>Out</p>'
    )

    def test_classes_and_variables_are_read_and_the_closer_selector_wins(self) -> None:
        assert set(accessibility.contrast_pairs(Page(self._HTML))) == {
            ("#111111", "#fafafa"),
            ("#333333", "#ffffff"),
        }

    def test_the_dark_scheme_has_its_own_colours(self) -> None:
        assert set(accessibility.contrast_pairs(Page(self._HTML, is_dark=True))) == {
            ("#eeeeee", "#222222"),
            ("#333333", "#ffffff"),
        }

    def test_a_problem_of_the_dark_scheme_alone_is_reported(self) -> None:
        html = (
            '<html lang="en"><style>@media (prefers-color-scheme: dark) '
            "{ body { background: #000000; } }</style>"
            '<body style="color:#222222"><h1>Title</h1></body></html>'
        )

        assert accessibility.problems(html) == [
            "in the dark scheme: <h1> 'Title': #222222 on #000000 is 1.32 to 1"
        ]


class TestLowContrast:
    def test_a_pair_under_the_limit_is_reported_with_its_ratio(self) -> None:
        page = Page('<p style="color:#777777">Too light</p>')

        assert accessibility.low_contrast(page) == [
            "<p> 'Too light': #777777 on #ffffff is 4.48 to 1"
        ]

    def test_a_pair_at_the_limit_passes(self) -> None:
        assert (
            accessibility.low_contrast(Page('<p style="color:#767676">Fine</p>')) == []
        )

    def test_a_dark_text_is_judged_against_the_background_it_stands_on(self) -> None:
        page = Page(
            '<div style="background-color:#1f2937"><p style="color:#374151">Dark on '
            "dark</p></div>"
        )

        assert len(accessibility.low_contrast(page)) == 1


class TestImages:
    def test_an_image_without_alt_is_reported(self) -> None:
        page = Page('<img src="a.png"><img src="b.png" alt="A chart">')

        assert accessibility.images_without_alternative(page) == [
            "image a.png has no alt attribute"
        ]

    def test_an_empty_alt_marks_decoration_unless_the_image_is_a_whole_link(
        self,
    ) -> None:
        page = Page(
            '<img src="rule.png" alt=""><a href="https://x.example"><img src="logo.png"'
            ' alt=""></a>'
        )

        assert accessibility.images_without_alternative(page) == [
            "image logo.png is the whole of a link and has no text"
        ]


class TestLinks:
    @pytest.mark.parametrize(
        ("anchor", "problem"),
        [
            (
                '<a href="https://x.example/a">https://x.example/a</a>',
                "link text is a bare address: https://x.example/a",
            ),
            (
                '<a href="https://x.example/a">www.x.example/a</a>',
                "link text is a bare address: www.x.example/a",
            ),
            (
                '<a href="https://x.example/a">Click here.</a>',
                "link text says nothing about its target: 'Click here.'",
            ),
            (
                '<a href="https://x.example/a"> here </a>',
                "link text says nothing about its target: 'here'",
            ),
            (
                '<a href="https://x.example/a"></a>',
                "link to https://x.example/a has no text",
            ),
            ('<a href="">A headline</a>', "link 'A headline' has no target"),
            ("<a>A headline</a>", "link 'A headline' has no target"),
        ],
    )
    def test_a_link_that_does_not_say_where_it_goes_is_reported(
        self, anchor: str, problem: str
    ) -> None:
        assert accessibility.unclear_links(Page(anchor)) == [problem]

    @pytest.mark.parametrize(
        "anchor",
        [
            '<a href="https://x.example/a">A lab releases a model</a>',
            '<a href="https://x.example/a">Read more about https://x.example</a>',
            '<a href="https://x.example/a"><img src="logo.png" alt="The lab"></a>',
            '<a href="https://x.example/a">more like this</a>',
        ],
    )
    def test_a_link_with_words_of_its_own_passes(self, anchor: str) -> None:
        assert accessibility.unclear_links(Page(anchor)) == []


class TestHeadings:
    @pytest.mark.parametrize(
        ("markup", "problems"),
        [
            ("<h1>a</h1><h2>b</h2><h3>c</h3><h2>d</h2><h3>e</h3>", []),
            ("<h1>a</h1>", []),
            ("<h1>a</h1><h3>c</h3>", ["h3 'c' follows an h1"]),
            ("<h1>a</h1><h2>b</h2><h4>d</h4>", ["h4 'd' follows an h2"]),
            ("<h2>b</h2><h1>a</h1>", ["the email does not start with its one h1"]),
            (
                "<h1>a</h1><h2>b</h2><h1>c</h1>",
                ["the email does not start with its one h1"],
            ),
            ("<h1>a</h1><h2> </h2>", ["heading 2 is empty"]),
        ],
    )
    def test_the_levels_go_down_one_at_a_time_from_one_h1(
        self, markup: str, problems: list[str]
    ) -> None:
        assert accessibility.heading_problems(Page(markup)) == problems


class TestLanguage:
    def test_text_outside_any_declared_language_is_reported(self) -> None:
        assert accessibility.language_problems(Page("<p>Some words</p>")) == [
            "no language is declared for 'Some words'"
        ]

    def test_the_nearest_declaration_is_the_language_of_a_text(self) -> None:
        page = Page(
            '<html lang="en"><body><p>English words here</p><div lang="zh">'
            '<p>这是一个中文句子</p><p lang="en">Day 2 of this story</p></div>'
            "</body></html>"
        )

        assert accessibility.language_problems(page) == []

    def test_english_inside_a_chinese_block_is_reported_and_the_reverse(self) -> None:
        page = Page(
            '<html lang="en"><body><p>这是一个中文句子</p><div lang="zh">'
            "<span>Day 2 of this story</span></div></body></html>"
        )

        assert accessibility.language_problems(page) == [
            "'这是一个中文句子' is zh inside lang='en'",
            "'Day 2 of this story' is en inside lang='zh'",
        ]

    def test_a_text_too_short_to_tell_is_not_judged(self) -> None:
        page = Page('<div lang="zh"><p>GPT 5</p><p>· 3</p></div>')

        assert accessibility.language_problems(page) == []


class TestTextPart:
    _HTML = (
        "<h1>Daily</h1><h2>Models</h2>"
        '<h3><a href="https://a.example/post-1">A lab releases a model</a></h3>'
        '<p>Text. <a href="https://a.example/post-10">source</a></p>'
    )

    def test_a_text_part_with_every_heading_and_link_passes(self) -> None:
        text = (
            "Daily\n\nModels\n\nA lab releases a model\nhttps://a.example/post-1\n\n"
            "Text. source: https://a.example/post-10\n"
        )

        assert accessibility.text_part_problems(Page(self._HTML), text) == []

    def test_a_missing_heading_and_a_missing_link_are_reported(self) -> None:
        text = "Daily\n\nA lab releases a model\nhttps://a.example/post-10\n"

        assert accessibility.text_part_problems(Page(self._HTML), text) == [
            "heading 'Models' is not a line of the text part",
            "link target https://a.example/post-1 is in the text part 0 times, in "
            "the HTML part 1",
        ]

    def test_a_link_the_html_does_not_have_is_reported_too(self) -> None:
        text = (
            "Daily\nModels\nA lab releases a model\nhttps://a.example/post-1\n"
            "https://a.example/post-10\nhttps://tracker.example/pixel\n"
        )

        assert accessibility.text_part_problems(Page(self._HTML), text) == [
            "link target https://tracker.example/pixel is in the text part 1 times, "
            "in the HTML part 0"
        ]

    def test_markup_left_in_the_text_part_is_reported(self) -> None:
        text = (
            "Daily\nModels\nA lab releases a model\nhttps://a.example/post-1\n"
            "<p>Text.</p> https://a.example/post-10\n"
        )

        assert accessibility.text_part_problems(Page(self._HTML), text) == [
            "the text part contains markup"
        ]
