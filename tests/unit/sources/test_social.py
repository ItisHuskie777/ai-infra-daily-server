"""Grammar-based and partition tests for the helpers of the browser-read sources.

The Playwright adapters cannot run in a test, so their pure helpers are tested alone.
Display counts form a small language (`1,234`, `1.2K`, `3.4万`), generated from a
grammar and checked against the value computed from the parts. The login-wall check
is a decision over three conditions and gets a decision table.
"""

import math
from datetime import UTC
from datetime import datetime

import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import strategies as st

from app.adapters.browser import RenderedPage
from app.sources import _social
from app.sources._social import AriaCounts
from tests.unit.sources.grammars import COUNT_COVER
from tests.unit.sources.grammars import counts
from tests.unit.sources.grammars import pinned

FALLBACK = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
MAX_EPOCH_MILLISECONDS = 4_102_444_800_000
MULTIPLIERS = {
    "": 1,
    "k": 1_000,
    "m": 1_000_000,
    "w": 10_000,
    "万": 10_000,
    "亿": 10**8,
}


def page(final_url: str, html: str) -> RenderedPage:
    return RenderedPage(
        url="https://site.example/start", final_url=final_url, html=html
    )


class TestParseCount:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("0", 0),
            ("7", 7),
            ("1,234", 1_234),
            ("1,234,567", 1_234_567),
            ("1.2K", 1_200),
            ("1.2k", 1_200),
            ("3.4万", 34_000),
            ("2亿", 200_000_000),
            ("5w", 50_000),
            ("5W", 50_000),
            ("2.5M", 2_500_000),
            ("12 K", 12_000),
            ("likes 45", 45),
            ("赞 1.5万", 15_000),
            ("12 replies", 12),
            ("3 and 9", 3),
            ("0.4", 0),
            ("0.6", 1),
            ("", None),
            ("no digits", None),
            ("万", None),
            (None, None),
            (True, None),
            (False, None),
            (17, 17),
            (0, 0),
            (-1, None),
            (2.6, 3),
            (-0.5, None),
            (float("inf"), None),
            (float("nan"), None),
        ],
    )
    def test_examples(self, raw: str | float | None, expected: int | None) -> None:
        assert _social.parse_count(raw) == expected

    @given(text=counts)
    @pinned("text", COUNT_COVER)
    def test_a_generated_count_is_its_number_times_its_suffix(self, text: str) -> None:
        compact = text.replace(",", "").replace("likes", "").replace("赞", "").strip()
        number = compact.rstrip("kKmMwW万亿 ")
        suffix = compact[len(number) :].strip().lower()

        parsed = _social.parse_count(text)

        assert parsed == round(float(number) * MULTIPLIERS[suffix])
        assert parsed is not None
        assert parsed >= 0

    @given(
        raw=st.text(max_size=50)
        | st.floats()
        | st.integers(-(10**300), 10**300)
        | st.booleans()
    )
    def test_any_value_gives_nothing_or_a_count_that_is_not_negative(
        self, raw: str | float | bool
    ) -> None:
        parsed = _social.parse_count(raw)

        assert parsed is None or (isinstance(parsed, int) and parsed >= 0)

    @given(digits=st.integers(min_value=310, max_value=600))
    @example(digits=310)
    @example(digits=400)
    def test_a_very_long_digit_string_does_not_raise(self, digits: int) -> None:
        parsed = _social.parse_count("9" * digits)

        assert parsed is None or parsed >= 0

    @pytest.mark.parametrize("raw", [10**400, -(10**400)])
    def test_a_very_large_integer_does_not_raise(self, raw: int) -> None:
        parsed = _social.parse_count(raw)

        assert parsed is None or parsed >= 0


class TestParseAriaCounts:
    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            (
                "12 replies, 3 reposts, 45 likes",
                AriaCounts(replies=12, reposts=3, likes=45),
            ),
            ("1 reply, 1 repost, 1 like", AriaCounts(replies=1, reposts=1, likes=1)),
            ("2 Retweets", AriaCounts(reposts=2)),
            ("1 retweet", AriaCounts(reposts=1)),
            ("1.2K Likes", AriaCounts(likes=1_200)),
            ("3,456 likes", AriaCounts(likes=3_456)),
            ("5 likes, 9 likes", AriaCounts(likes=9)),
            ("7 views, 2 bookmarks", AriaCounts()),
            ("likes", AriaCounts()),
            ("", AriaCounts()),
        ],
    )
    def test_examples(self, label: str, expected: AriaCounts) -> None:
        assert _social.parse_aria_counts(label) == expected

    @given(
        replies=st.integers(0, 10**6),
        reposts=st.integers(0, 10**6),
        likes=st.integers(0, 10**6),
    )
    def test_three_plain_counts_are_read_back(
        self, replies: int, reposts: int, likes: int
    ) -> None:
        label = f"{replies} replies, {reposts} reposts, {likes:,} likes, 4 views"

        assert _social.parse_aria_counts(label) == AriaCounts(
            replies=replies, reposts=reposts, likes=likes
        )

    @given(label=st.text(max_size=60))
    def test_any_label_gives_counts(self, label: str) -> None:
        parsed = _social.parse_aria_counts(label)

        assert all(
            value is None or value >= 0
            for value in (parsed.replies, parsed.reposts, parsed.likes)
        )


class TestToDatetime:
    @pytest.mark.parametrize("value", [None, True, False, -1, -0.001, "", "soon"])
    def test_values_that_are_not_a_time_give_the_fallback(
        self, value: str | float | None
    ) -> None:
        assert _social.to_datetime(value, fallback=FALLBACK) is FALLBACK

    @pytest.mark.parametrize(
        "value", [MAX_EPOCH_MILLISECONDS, MAX_EPOCH_MILLISECONDS + 1, 10**18, math.inf]
    )
    def test_a_number_from_the_year_2100_on_gives_the_fallback(
        self, value: float
    ) -> None:
        assert _social.to_datetime(value, fallback=FALLBACK) is FALLBACK

    def test_not_a_number_gives_the_fallback(self) -> None:
        assert _social.to_datetime(math.nan, fallback=FALLBACK) is FALLBACK

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (0, datetime(1970, 1, 1, tzinfo=UTC)),
            (1_000, datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)),
            (1_793_610_000_000, datetime(2026, 11, 2, 9, 0, tzinfo=UTC)),
            (1_793_610_000_500.0, datetime(2026, 11, 2, 9, 0, 0, 500_000, tzinfo=UTC)),
            (
                MAX_EPOCH_MILLISECONDS - 1,
                datetime(2099, 12, 31, 23, 59, 59, 999_000, tzinfo=UTC),
            ),
            ("2026-11-02T09:00:00Z", datetime(2026, 11, 2, 9, 0, tzinfo=UTC)),
        ],
    )
    def test_a_number_is_epoch_milliseconds_and_a_string_is_a_date(
        self, value: str | float, expected: datetime
    ) -> None:
        assert _social.to_datetime(value, fallback=FALLBACK) == expected

    @given(value=st.integers(0, MAX_EPOCH_MILLISECONDS - 1))
    def test_every_number_in_range_is_an_aware_utc_time(self, value: int) -> None:
        moment = _social.to_datetime(value, fallback=FALLBACK)

        assert moment.tzinfo is UTC
        assert round(moment.timestamp() * 1000) == value


class TestLoginWall:
    @pytest.mark.parametrize(
        "html",
        [
            "<div>登录后查看更多</div>",
            "<p>请完成验证</p>",
            '<div class="LOGIN-CONTAINER">',
            "<h1>Sign in to X</h1>",
            '<a data-testid="loginButton">',
            '<a href="/i/flow/login">',
            "Solve the CAPTCHA",
        ],
    )
    def test_a_page_with_a_wall_marker_looks_like_a_login_wall(self, html: str) -> None:
        assert _social.looks_like_login_wall(html)

    @pytest.mark.parametrize("html", ["", "<p>An ordinary post about models</p>"])
    def test_a_page_without_a_marker_does_not(self, html: str) -> None:
        assert not _social.looks_like_login_wall(html)

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://x.com/i/flow/login", True),
            ("https://site.example/LOGIN?next=/", True),
            ("https://site.example/captcha/check", True),
            ("https://www.xiaohongshu.com/website-login/error", True),
            ("https://x.com/home", False),
            ("https://x.com/logins-are-fun", True),
            ("", False),
        ],
    )
    def test_login_addresses(self, url: str, expected: bool) -> None:
        assert _social.looks_like_login_url(url) is expected

    @pytest.mark.parametrize(
        ("login_url", "has_content", "wall_text", "blocked"),
        [
            (True, True, True, True),
            (True, True, False, True),
            (True, False, True, True),
            (True, False, False, True),
            (False, True, True, False),
            (False, True, False, False),
            (False, False, True, True),
            (False, False, False, False),
        ],
    )
    def test_blocked_decision_table(
        self, login_url: bool, has_content: bool, wall_text: bool, blocked: bool
    ) -> None:
        rendered = page(
            "https://x.com/i/flow/login" if login_url else "https://x.com/home",
            "<p>captcha</p>" if wall_text else "<p>posts</p>",
        )

        assert _social.is_blocked(rendered, has_content=has_content) is blocked


class TestOptionalString:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [(None, None), ("", None), ("  \n", None), (" a b ", "a b"), ("x", "x")],
    )
    def test_blank_is_nothing_and_the_rest_is_trimmed(
        self, value: str | None, expected: str | None
    ) -> None:
        assert _social.optional_string(value) == expected
