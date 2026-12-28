"""The code in a login mail, typed on another device: it opens the browser that asked,
and nothing else tells anybody more than a wrong code does."""

import dataclasses
from datetime import timedelta

import httpx

from app import settings
from app.web import access
from tests.fakes.clock import SteppingClock
from tests.web.site import ANN
from tests.web.site import BOB
from tests.web.site import ORIGIN
from tests.web.site import Site

_WRONG = "BBBB-BBBB"


async def _type(browser: httpx.AsyncClient, code: str) -> httpx.Response:
    return await browser.post("/code", data={"code": code}, headers=ORIGIN)


async def _asked(site: Site, email: str = ANN) -> httpx.AsyncClient:
    """A browser of an existing reader that waits for the code."""

    await site.member(email)
    browser = site.browser()
    await site.ask(browser, "/login", email)

    return browser


class TestLogin:
    async def test_the_code_logs_in_the_browser_that_asked(self, site: Site) -> None:
        browser = await _asked(site)

        answer = await _type(browser, await site.code(ANN))

        assert answer.headers["location"] == "/preferences"
        assert (await browser.get("/preferences")).status_code == 200

    async def test_it_may_be_typed_small_with_spaces_and_without_the_dash(
        self, site: Site
    ) -> None:
        browser = await _asked(site)
        code = (await site.code(ANN)).lower().replace("-", "")

        answer = await _type(browser, f" {code[:3]} {code[3:]} ")

        assert answer.status_code == 303

    async def test_it_opens_no_other_browser(self, site: Site) -> None:
        """Not one without a cookie, and not one that waits for a code of its own."""

        await _asked(site)
        code = await site.code(ANN)
        waiting = await _asked(site, BOB)

        for browser in (site.browser(), waiting):
            answer = await _type(browser, code)

            assert answer.status_code == 400
            assert access.SESSION_COOKIE not in browser.cookies

    async def test_code_and_link_of_one_mail_work_once_together(
        self, site: Site
    ) -> None:
        browser = await _asked(site)
        code, url = await site.code(ANN), await site.mail(ANN)
        nonce = browser.cookies[access.LOGIN_COOKIE]
        assert (await _type(browser, code)).status_code == 303

        browser.cookies.set(access.LOGIN_COOKIE, nonce, domain="news.example.org")

        assert (await _type(browser, code)).status_code == 400
        assert "does not work here" in (await browser.get(url)).text

    async def test_an_expired_mail_has_no_code_any_more(self, site: Site) -> None:
        browser = await _asked(site)
        code = await site.code(ANN)
        await site.expire("login_tokens")

        assert (await _type(browser, code)).status_code == 400


class TestGuessing:
    async def test_after_five_attempts_the_right_code_is_refused_too(
        self, site: Site
    ) -> None:
        browser = await _asked(site)
        code = await site.code(ANN)
        nonce = browser.cookies[access.LOGIN_COOKIE]

        for _ in range(4):
            assert "does not match" in (await _type(browser, _WRONG)).text

        assert "does not match" not in (await _type(browser, _WRONG)).text
        assert access.LOGIN_COOKIE not in browser.cookies

        # Whoever kept the cookie gets no further.
        browser.cookies.set(access.LOGIN_COOKIE, nonce, domain="news.example.org")
        assert (await _type(browser, code)).status_code == 400
        assert access.SESSION_COOKIE not in browser.cookies

    async def test_a_full_hour_gives_no_new_attempts(self, site: Site) -> None:
        clock = SteppingClock(site.ctx.clock.now().replace(minute=59))
        site.ctx = dataclasses.replace(site.ctx, clock=clock)
        browser = await _asked(site)
        code = await site.code(ANN)
        nonce = browser.cookies[access.LOGIN_COOKIE]

        for _ in range(4):
            assert "does not match" in (await _type(browser, _WRONG)).text

        clock.advance(timedelta(minutes=2))

        assert "does not match" not in (await _type(browser, _WRONG)).text
        browser.cookies.set(access.LOGIN_COOKIE, nonce, domain="news.example.org")
        assert (await _type(browser, code)).status_code == 400
        assert access.SESSION_COOKIE not in browser.cookies

    async def test_a_known_and_an_unknown_address_answer_alike(
        self, site: Site
    ) -> None:
        known = await _asked(site)
        unknown = site.browser()
        await site.ask(unknown, "/login", BOB)

        for _ in range(6):
            answers = [await _type(browser, _WRONG) for browser in (known, unknown)]

            assert answers[0].status_code == answers[1].status_code
            assert answers[0].text == answers[1].text

    async def test_the_code_is_stored_only_as_a_keyed_hash(self, site: Site) -> None:
        await _asked(site)
        code = (await site.code(ANN)).replace("-", "")
        rows = (await site.dump())["login_tokens"]

        assert len(rows) > 0
        assert not any(code in value for row in rows for value in row)


class TestSignUp:
    async def test_the_code_leads_to_the_page_that_asks_for_the_consent(
        self, site: Site
    ) -> None:
        browser = site.browser()
        await site.ask(browser, "/signup", ANN)

        answer = await _type(browser, await site.code(ANN))
        page = await browser.get(answer.headers["location"])

        assert answer.headers["location"].startswith("/confirm?token=")
        assert 'name="consent"' in page.text
        assert await site.value("SELECT status FROM users") == "pending"
        assert await site.value("SELECT count(*) FROM sessions") == 0

    async def test_another_site_cannot_post_a_code(self, site: Site) -> None:
        browser = await _asked(site)
        code = await site.code(ANN)

        answer = await browser.post(
            "/code", data={"code": code}, headers={"origin": "https://evil.example"}
        )

        assert answer.status_code == 403
        assert settings.PUBLIC_BASE_URL not in answer.headers.get("location", "")
        assert access.SESSION_COOKIE not in browser.cookies
