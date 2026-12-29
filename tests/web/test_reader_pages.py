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
from app.pipeline import render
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

    @pytest.mark.parametrize("language", ReaderLanguage)
    @pytest.mark.parametrize(
        ("change", "id", "label"),
        [
            ({"keywords_include": "7" * 101}, "keywords_include", "words_more"),
            (
                {"keywords_exclude": "a\n" * 3 + "\u200e"},
                "keywords_exclude",
                "words_less",
            ),
            ({"timezone": "Mars"}, "timezone", "timezone"),
            ({"delivery_hour": "24"}, "delivery_hour", "hour"),
        ],
    )
    async def test_the_message_leads_to_the_field_at_fault(
        self,
        site: Site,
        change: dict[str, str],
        id: str,
        label: str,
        language: ReaderLanguage,
    ) -> None:
        browser = await site.member()
        await site.store.execute("UPDATE users SET language = ?", (language.value,))
        form = await site.form(browser, **change)

        answer = await browser.post("/preferences", data=form, headers=ORIGIN)

        alert = answer.text.partition('role="alert"')[2].partition("</p>")[0]
        name = getattr(texts.texts_in(language).pages, label)
        assert re.findall(r'<a href="#(\w+)">([^<]+)</a>', alert) == [(id, name)]
        assert f' id="{id}"' in answer.text
        assert accessibility.problems(answer.text) == []

    async def test_a_wide_space_or_a_tab_between_words_is_a_plain_one(
        self, site: Site
    ) -> None:
        browser = await site.member()
        form = await site.form(browser, keywords_include="open\u3000weights\nKV\tcache")

        await browser.post("/preferences", data=form, headers=ORIGIN)
        user = await site.ctx.users.find_by_id(await site.user_id())

        assert user is not None
        assert user.interests.keywords_include == ("open weights", "KV cache")

    async def test_a_conflict_keeps_the_typed_words_and_shows_the_stored_ones(
        self, site: Site
    ) -> None:
        browser = await site.member()

        first = await site.form(
            browser, keywords_exclude="London, Ontario\n<b>x</b>", delivery_hour="6"
        )

        second = await site.form(
            browser, keywords_include="kernel fusion", delivery_hour="9"
        )

        await browser.post("/preferences", data=first, headers=ORIGIN)

        answer = await browser.post("/preferences", data=second, headers=ORIGIN)

        assert answer.status_code == 409
        assert ">\nkernel fusion</textarea>" in answer.text

        assert re.findall(r"<li>(.*)</li>", _stored(answer, "exclude")) == [
            "London, Ontario",
            "&lt;b&gt;x&lt;/b&gt;",
        ]

        assert "Stored now: nothing" in _stored(answer, "include")
        assert ("delivery_hour", "6") in await answer_form(answer)
        assert accessibility.problems(answer.text) == []

    @pytest.mark.parametrize("language", ReaderLanguage)
    @pytest.mark.parametrize("box", ["include", "exclude"])
    async def test_a_conflict_says_that_another_tab_has_emptied_a_list(
        self, site: Site, box: str, language: ReaderLanguage
    ) -> None:
        """Saving again would bring the deleted words back."""

        name = f"keywords_{box}"
        browser = await site.member()
        await site.store.execute("UPDATE users SET language = ?", (language.value,))
        full = await site.form(browser, **{name: "crypto"})
        await browser.post("/preferences", data=full, headers=ORIGIN)
        open_before = await site.form(browser, delivery_hour="9")
        emptied = await site.form(browser, **{name: ""})
        await browser.post("/preferences", data=emptied, headers=ORIGIN)

        answer = await browser.post("/preferences", data=open_before, headers=ORIGIN)

        said = texts.texts_in(language).pages
        assert answer.status_code == 409
        assert said.words_none in _stored(answer, box)
        assert answer.text.count(said.words_none) == 1
        assert f' stored-{box}"' in answer.text

    @pytest.mark.parametrize(
        ("language", "joiner"),
        [(ReaderLanguage.EN, ", "), (ReaderLanguage.ZH, "\u3001")],
    )
    async def test_two_fields_at_fault_are_joined_as_the_language_does(
        self, site: Site, language: ReaderLanguage, joiner: str
    ) -> None:
        browser = await site.member()
        await site.store.execute("UPDATE users SET language = ?", (language.value,))
        long = "7" * 101
        form = await site.form(browser, keywords_include=long, keywords_exclude=long)

        answer = await browser.post("/preferences", data=form, headers=ORIGIN)

        assert f'</a>{joiner}<a href="#keywords_exclude">' in answer.text

    async def test_a_refused_form_still_notices_what_changed_in_the_meantime(
        self, site: Site
    ) -> None:
        browser = await site.member()
        first = await site.form(browser, delivery_hour="6")
        wrong = await site.form(browser, keywords_include="x" * 101)
        await browser.post("/preferences", data=first, headers=ORIGIN)

        refused = await browser.post("/preferences", data=wrong, headers=ORIGIN)
        version = re.search(r'name="version" value="(\d+)"', refused.text)
        assert version is not None
        mended = {**wrong, "keywords_include": "x", "version": version[1]}
        answer = await browser.post("/preferences", data=mended, headers=ORIGIN)

        assert answer.status_code == 409
        assert await site.value("SELECT delivery_hour FROM users") == 6

    @pytest.mark.parametrize("language", ReaderLanguage)
    async def test_a_browser_gets_a_page_for_a_form_that_cannot_be_read(
        self, site: Site, language: ReaderLanguage
    ) -> None:
        browser = site.browser()
        browser.headers.update({**_BROWSER, "accept-language": language.value})
        long = {"email": "x" * settings.MAX_REQUEST_BYTES}

        too_long = await browser.post("/signup", data=long, headers=ORIGIN)

        a_file = await browser.post(
            "/signup", files={"email": ("a.txt", b"x")}, headers=ORIGIN
        )

        said = texts.texts_in(language).pages
        assert (too_long.status_code, a_file.status_code) == (413, 422)
        assert too_long.headers["connection"] == "close"

        for page in (too_long, a_file):
            assert f"<h1>{said.unreadable_title}</h1>" in page.text
            assert "default-src 'none'" in page.headers["content-security-policy"]
            assert accessibility.problems(page.text) == []

    async def test_a_script_still_gets_json_for_such_a_form(self, site: Site) -> None:
        browser = site.browser()
        long = {"email": "x" * settings.MAX_REQUEST_BYTES}

        answers = [
            await browser.post("/signup", data=long),
            await browser.post("/signup", files={"email": ("a.txt", b"x")}),
            await browser.put("/api/me", data=long, headers=_BROWSER),
        ]

        assert [answer.status_code for answer in answers] == [413, 422, 413]
        assert all("error" in answer.json() for answer in answers)


class TestSignedIn:
    async def test_the_start_page_knows_who_is_logged_in(self, site: Site) -> None:
        browser = await site.member()
        page = (await browser.get("/")).text
        stranger = (await site.browser().get("/")).text

        menu = page.partition("<nav")[2].partition("</nav>")[0]
        assert re.findall(r'href="(/\w+)"', menu) == ["/preferences", "/account"]
        assert 'href="/login"' in stranger
        assert accessibility.problems(page) == []

    @pytest.mark.parametrize("language", ReaderLanguage)
    async def test_the_start_page_leads_a_reader_to_the_preferences(
        self, site: Site, language: ReaderLanguage
    ) -> None:
        """In the language of the account, whatever this browser chose earlier."""

        browser = await site.member()
        await browser.get("/login?lang=en")
        await site.store.execute("UPDATE users SET language = ?", (language.value,))

        answer = await browser.get("/")

        main = answer.text.partition("<main")[2]
        assert _language(answer) == language.value
        assert re.findall(r'class="button" href="([^"]*)"', main) == ["/preferences"]
        assert "<form" not in main
        assert "lang=" not in "".join(re.findall(r'href="([^"]*)"', answer.text))

    async def test_a_reader_who_stopped_the_digest_can_sign_up_on_the_start_page(
        self, site: Site
    ) -> None:
        browser = await site.member()
        csrf = await site.csrf(browser)

        await browser.post(
            "/account", data={"csrf": csrf, "action": "unsubscribe"}, headers=ORIGIN
        )

        account = (await browser.get("/account")).text
        page = (await browser.get("/")).text

        assert '<a href="/">Sign up again</a>' in account
        assert '<form method="post" action="/signup">' in page
        assert 'href="/account"' in page

    @pytest.mark.parametrize(
        ("zone", "language", "expected"),
        [
            ("America/New_York", ReaderLanguage.EN, "(New York)"),
            ("America/New_York", ReaderLanguage.ZH, "\u7ebd\u7ea6"),
            ("America/Argentina/Salta", ReaderLanguage.EN, "(Argentina, Salta)"),
            ("UTC", ReaderLanguage.EN, "(UTC)"),
        ],
    )
    async def test_the_account_names_the_place_of_the_timezone(
        self, site: Site, zone: str, language: ReaderLanguage, expected: str
    ) -> None:
        browser = await site.member()

        await site.store.execute(
            "UPDATE users SET timezone = ?, language = ?", (zone, language.value)
        )

        page = (await browser.get("/account")).text

        assert expected in page
        assert "/New_York" not in page

    async def test_the_list_of_emails_does_not_repeat_the_name_of_the_digest(
        self, site: Site
    ) -> None:
        browser = await site.member()
        await site.add_delivery(await site.user_id())
        subject = render.subject_for("2026-12-24", "A lab released a model")
        await site.store.execute("UPDATE deliveries SET subject = ?", (subject,))

        page = (await browser.get("/account")).text

        assert "<li>A lab released a model<" in page


def _stored(answer: httpx.Response, box: str) -> str:
    """What the page says is stored for a box, or an empty text."""

    return answer.text.partition(f'id="stored-{box}"')[2].partition("</div>")[0]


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
