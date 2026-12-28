"""What the pages do for the reader: the language, the hour asked at the sign-up, and
that a refused form gives back what was typed."""

import re

import httpx
import pytest

from app import settings
from app import texts
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.web import access
from tests.instrumentation import accessibility
from tests.web.site import ANN
from tests.web.site import ORIGIN
from tests.web.site import Site

_ZH = texts.texts_in(ReaderLanguage.ZH)
_BROWSER = {"accept": "text/html,application/xhtml+xml"}


def _language(answer: httpx.Response) -> str:
    found = re.search(r'<html lang="(\w+)">', answer.text)
    assert found is not None

    return found[1]


async def _subscribing(
    site: Site, language: str = "en"
) -> tuple[httpx.AsyncClient, str]:
    browser = site.browser()
    browser.headers["accept-language"] = language
    await site.ask(browser, "/signup", ANN)

    return browser, await site.mail(ANN)


async def _subscribe(
    browser: httpx.AsyncClient, url: str, *, hour: str, timezone: str
) -> httpx.Response:
    page = (await browser.get(url)).text

    hidden = dict(
        re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', page)
    )

    return await browser.post(
        "/confirm",
        data={**hidden, "delivery_hour": hour, "timezone": timezone},
        headers=ORIGIN,
    )


class TestLanguage:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ("", "en"),
            ("zh-CN,zh;q=0.9,en;q=0.8", "zh"),
            ("en-GB,en;q=0.9,zh;q=0.8", "en"),
            ("fr,zh-TW;q=0.5", "zh"),
            ("zh;q=0,en;q=0.1", "en"),
            ("en;q=0.5,zh;q=0.7", "zh"),
            ("fr;q=nan, ;;;=,", "en"),
        ],
    )
    async def test_the_browser_decides_first(
        self, site: Site, header: str, expected: str
    ) -> None:
        answer = await site.browser().get("/", headers={"accept-language": header})

        assert _language(answer) == expected

    async def test_a_choice_stays_in_the_browser(self, site: Site) -> None:
        browser = site.browser()

        assert _language(await browser.get("/?lang=zh")) == "zh"
        assert _language(await browser.get("/login")) == "zh"
        assert _language(await browser.get("/?lang=xx")) == "zh"

    async def test_the_link_to_the_other_language_keeps_the_token(
        self, site: Site
    ) -> None:
        browser, url = await _subscribing(site)
        page = await browser.get(url)
        switch = re.search(r'href="(/confirm\?[^"]*lang=zh)"', page.text)
        assert switch is not None

        other = await browser.get(switch[1].replace("&amp;", "&"))

        assert _language(other) == "zh"
        assert _ZH.pages.consent in other.text

    async def test_the_language_of_the_sign_up_becomes_that_of_the_account(
        self, site: Site
    ) -> None:
        browser, url = await _subscribing(site, "zh-CN")
        await _subscribe(browser, url, hour="7", timezone="Asia/Shanghai")

        browser.headers["accept-language"] = "en"

        assert await site.value("SELECT language FROM users") == "zh"

        assert await site.value("SELECT text_version FROM consents") == (
            _ZH.pages.consent_version
        )

        assert _language(await browser.get("/account")) == "zh"

    async def test_a_link_in_a_mail_opens_in_the_language_of_the_reader(
        self, site: Site
    ) -> None:
        browser = await site.member()
        form = await site.form(browser, language="zh")
        await browser.post("/preferences", data=form, headers=ORIGIN)
        token = site.unsubscribe_token(await site.user_id())

        page = await site.browser().get("/unsubscribe", params={"token": token})

        assert _language(page) == "zh"


class TestSchedule:
    async def test_the_sign_up_asks_for_the_hour_and_the_timezone(
        self, site: Site
    ) -> None:
        browser, url = await _subscribing(site)

        answer = await _subscribe(browser, url, hour="21", timezone="Asia/Tokyo")

        row = await site.store.fetch_one(
            "SELECT delivery_hour, timezone, status FROM users"
        )

        assert answer.headers["location"] == "/preferences"

        assert row == {
            "delivery_hour": 21,
            "timezone": "Asia/Tokyo",
            "status": "active",
        }

    @pytest.mark.parametrize(
        ("hour", "timezone"),
        [("21", ""), ("24", "Asia/Tokyo"), ("", "Asia/Tokyo"), ("21", "Mars/Base")],
    )
    async def test_a_wrong_choice_subscribes_nobody_and_keeps_the_other_one(
        self, site: Site, hour: str, timezone: str
    ) -> None:
        browser, url = await _subscribing(site)

        answer = await _subscribe(browser, url, hour=hour, timezone=timezone)

        assert answer.status_code == 400
        assert await site.value("SELECT status FROM users") == "pending"
        assert ('value="21" selected' in answer.text) == (hour == "21")

        assert ('value="Asia/Tokyo" selected' in answer.text) == (
            timezone == "Asia/Tokyo"
        )

        # The link still works.
        again = await _subscribe(browser, url, hour="7", timezone="Asia/Tokyo")
        assert again.status_code == 303


class TestRefusedForms:
    async def test_a_refused_address_stays_in_its_field(self, site: Site) -> None:
        for path in ("/signup", "/login"):
            answer = await site.ask(site.browser(), path, "ann@@example.org")

            assert answer.status_code == 400
            assert 'value="ann@@example.org"' in answer.text

    async def test_refused_preferences_stay_as_they_were_typed(
        self, site: Site
    ) -> None:
        await site.add_source()
        browser = await site.member()

        form = await site.form(
            browser,
            keywords_include="HBM4\n" + "x" * 101,
            keywords_exclude="crypto <b>",
            delivery_hour="21",
            digest_style="deep",
        )

        form.pop("on:alpha")

        answer = await browser.post("/preferences", data=form, headers=ORIGIN)
        shown = await answer_form(answer)

        assert answer.status_code == 400
        assert "HBM4\n" + "x" * 101 in answer.text
        assert "crypto &lt;b&gt;" in answer.text
        assert shown >= {("delivery_hour", "21"), ("digest_style", "deep")}
        assert not any(name == "on:alpha" for name, _ in shown)

        assert await site.value("SELECT delivery_hour FROM users") != 21


async def answer_form(answer: httpx.Response) -> set[tuple[str, str]]:
    """What is chosen in the lists and boxes of the page."""

    page = accessibility.Page(answer.text)
    chosen: set[tuple[str, str]] = set()

    for node in page.nodes:
        if "checked" in node.attributes:
            chosen.add((node.attributes["name"], node.attributes["value"]))
        elif node.tag == "select":
            chosen.update(
                (node.attributes["name"], option.attributes["value"])
                for option in node.walk()
                if "selected" in option.attributes
            )

    return chosen


class TestPagesOfLinks:
    async def test_they_name_the_story_or_the_answer(self, site: Site) -> None:
        await site.member()
        await site.add_story()
        user_id = await site.user_id()
        feedback = site.feedback_token(FeedbackSignal.MORE_LIKE_THIS, user_id=user_id)
        quiz = site.quiz_token(QuizQuestion.LENGTH, "less", user_id=user_id)

        story = await site.browser().get("/feedback", params={"token": feedback})
        answer = await site.browser().get("/quiz", params={"token": quiz})

        assert "Quantised inference arrives" in story.text
        assert "Too long" in answer.text

    async def test_a_login_leads_back_to_the_page_that_asked_for_it(
        self, site: Site
    ) -> None:
        await site.member()
        browser = site.browser()

        turned = await browser.get("/account")
        await browser.get(turned.headers["location"])
        await site.ask(browser, "/login", ANN)
        entered = await site.follow(browser, await site.mail(ANN))

        assert entered.headers["location"] == "/account"

    async def test_a_browser_gets_a_page_for_an_unknown_address_and_a_script_json(
        self, site: Site
    ) -> None:
        page = await site.browser().get("/nothing", headers=_BROWSER)
        script = await site.browser().get("/nothing")

        assert (page.status_code, script.status_code) == (404, 404)
        assert "<h1>" in page.text
        assert script.headers["content-type"] == "application/json"

    async def test_the_example_on_the_landing_page_is_marked_as_one(
        self, site: Site
    ) -> None:
        page = await site.browser().get("/")

        assert "Example with invented stories" in page.text


class TestNoMailNow:
    @pytest.mark.parametrize("language", ReaderLanguage)
    @pytest.mark.parametrize("path", ["/signup", "/login", "/unsubscribe"])
    async def test_a_spent_budget_has_a_page_of_its_own(
        self,
        site: Site,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        language: ReaderLanguage,
    ) -> None:
        said = texts.texts_in(language).pages
        await site.member()
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 0)
        pages: set[str] = set()

        for email in (ANN, "unknown@example.org"):
            browser = site.browser()
            browser.headers["accept-language"] = language
            answer = await site.ask(browser, path, email)
            pages.add(answer.text)

            assert answer.status_code == 429
            assert answer.headers["retry-after"] == "3600"
            assert access.LOGIN_COOKIE not in browser.cookies

        (page,) = pages
        assert said.try_later in page
        assert said.too_many not in page
        assert accessibility.problems(page) == []


class TestOlderSubscription:
    @pytest.mark.parametrize("language", ReaderLanguage)
    async def test_its_link_says_that_it_stops_nothing_and_offers_a_new_one(
        self, site: Site, language: ReaderLanguage
    ) -> None:
        said = texts.texts_in(language).pages
        token = site.unsubscribe_token("0199a1b2-c3d4-7e5f-8a6b-7c8d9e0f1a2b")
        await site.member()
        browser = site.browser()

        answer = await browser.post(
            "/unsubscribe",
            data={"token": token},
            headers={**ORIGIN, "accept-language": language},
        )

        assert said.older_link_title in answer.text
        assert said.unsubscribed_title not in _headings(answer)
        assert 'name="email"' in answer.text
        assert accessibility.problems(answer.text) == []
        assert await site.value("SELECT status FROM users") == "active"

        await site.ask(browser, "/unsubscribe", ANN)
        assert "/unsubscribe?token=" in await site.mail(ANN)

    async def test_a_mail_program_that_posts_by_itself_gets_a_success(
        self, site: Site
    ) -> None:
        token = site.unsubscribe_token("0199a1b2-c3d4-7e5f-8a6b-7c8d9e0f1a2b")

        answer = await site.browser().post(
            "/unsubscribe",
            params={"token": token},
            data={"List-Unsubscribe": "One-Click"},
        )

        assert answer.status_code == 200


def _headings(answer: httpx.Response) -> list[str]:
    return re.findall(r"<h1>([^<]*)</h1>", answer.text)


async def test_the_chinese_pages_pass_the_checks(site: Site) -> None:
    await site.add_source()
    browser, url = await _subscribing(site, "zh")
    pages = [await browser.get(path) for path in ("/", "/login", "/signup/sent", url)]
    await _subscribe(browser, url, hour="7", timezone="Asia/Shanghai")
    pages += [await browser.get(path) for path in ("/preferences", "/account")]

    for page in pages:
        assert page.status_code == 200
        assert _language(page) == "zh"
        assert accessibility.problems(page.text) == []
