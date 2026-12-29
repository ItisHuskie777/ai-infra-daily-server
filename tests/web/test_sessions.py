import re

import httpx
import pytest

from app.web import access
from app.web import tokens
from tests.web.site import ANN
from tests.web.site import BASE_URL
from tests.web.site import BOB
from tests.web.site import ORIGIN
from tests.web.site import Site
from tests.web.site import set_cookie

_FORMS = ("/logout", "/logout-all", "/preferences", "/account")


def _cookies(answer: httpx.Response) -> dict[str, str]:
    lines = answer.headers.get_list("set-cookie")

    return {line.partition("=")[0]: line for line in lines}


async def _linked(site: Site) -> tuple[httpx.AsyncClient, str]:
    browser = site.browser()
    await site.ask(browser, "/signup", ANN)

    return browser, await site.mail(ANN)


class TestLoginLink:
    async def test_it_works_once(self, site: Site) -> None:
        browser, link = await _linked(site)
        nonce = browser.cookies[access.LOGIN_COOKIE]
        first = await site.follow(browser, link)
        set_cookie(browser, access.LOGIN_COOKIE, nonce)

        second = await site.follow(browser, link)

        assert (first.status_code, second.status_code) == (303, 400)
        assert await site.value("SELECT count(*) FROM sessions") == 1

    async def test_it_is_refused_in_another_browser_and_names_no_account(
        self, site: Site
    ) -> None:
        browser, link = await _linked(site)
        other = site.browser()
        # The other browser has asked for a link of its own.
        await site.ask(other, "/signup", BOB)

        shown = await other.get(link)
        refused = await site.follow(other, link)

        assert (shown.status_code, refused.status_code) == (400, 400)
        assert ANN not in shown.text
        assert await site.value("SELECT count(*) FROM sessions") == 0
        assert (await site.follow(browser, link)).status_code == 303

    async def test_it_ends_after_its_time(self, site: Site) -> None:
        browser, link = await _linked(site)
        await site.expire("login_tokens")

        assert (await browser.get(link)).status_code == 400
        assert (await site.follow(browser, link)).status_code == 400

    async def test_a_new_link_ends_the_one_before_it(self, site: Site) -> None:
        browser, link = await _linked(site)
        nonce = browser.cookies[access.LOGIN_COOKIE]
        await site.ask(browser, "/login", ANN)
        set_cookie(browser, access.LOGIN_COOKIE, nonce)

        assert (await site.follow(browser, link)).status_code == 400

    async def test_a_suspended_user_cannot_use_one(self, site: Site) -> None:
        browser, link = await _linked(site)
        await site.store.execute("UPDATE users SET status = 'suspended'")

        assert (await site.follow(browser, link)).status_code == 400
        assert await site.value("SELECT status FROM users") == "suspended"
        assert await site.value("SELECT count(*) FROM sessions") == 0

    async def test_the_store_has_hashes_only(self, site: Site) -> None:
        browser, link = await _linked(site)
        nonce = browser.cookies[access.LOGIN_COOKIE]
        row = await site.store.fetch_one("SELECT * FROM login_tokens")

        assert row is not None
        assert row["token_hash"] == tokens.digest(link.partition("token=")[2])
        assert row["nonce_hash"] == tokens.digest(nonce)


class TestCookies:
    async def test_both_cookies_have_every_protection(self, site: Site) -> None:
        browser = site.browser()
        asked = await site.ask(browser, "/signup", ANN)
        entered = await site.follow(browser, await site.mail(ANN))

        lines = [
            _cookies(asked)["__Host-login"],
            _cookies(entered)["__Host-session"],
        ]

        for line in lines:
            assert "; HttpOnly" in line
            assert "; Secure" in line
            assert "; SameSite=lax" in line
            assert "; Path=/" in line
            assert "Domain" not in line
            assert len(line.partition("=")[2].partition(";")[0]) == 43

    async def test_a_login_ends_the_session_of_that_browser_and_has_a_new_id(
        self, site: Site
    ) -> None:
        browser = await site.member()
        before = browser.cookies[access.SESSION_COOKIE]
        await site.ask(browser, "/login", ANN)
        await site.follow(browser, await site.mail(ANN))

        assert browser.cookies[access.SESSION_COOKIE] != before
        assert await site.value("SELECT count(*) FROM sessions") == 1


class TestLifetime:
    @pytest.mark.parametrize(
        "change",
        [
            "expires_at = app_now_plus(-1)",
            # Fourteen days and a minute without a visit.
            "last_seen_at = app_now_plus(-1209660)",
        ],
    )
    async def test_a_session_ends_by_age_and_by_idleness(
        self, site: Site, change: str
    ) -> None:
        browser = await site.member()
        await site.store.execute(f"UPDATE sessions SET {change}")

        assert (await browser.get("/api/me")).status_code == 401
        assert (await browser.get("/preferences")).headers["location"] == "/login"

    async def test_the_last_visit_is_written_at_most_every_ten_minutes(
        self, site: Site
    ) -> None:
        browser = await site.member()
        stamp = "SELECT last_seen_at FROM sessions"
        first = await site.value(stamp)
        await browser.get("/api/me")
        unchanged = await site.value(stamp)

        await site.store.execute(
            "UPDATE sessions SET last_seen_at = app_now_plus(-660)"
        )

        old = await site.value(stamp)

        await browser.get("/api/me")

        assert unchanged == first
        assert str(await site.value(stamp)) > str(old)

    async def test_a_suspended_user_has_no_session(self, site: Site) -> None:
        browser = await site.member()
        await site.store.execute("UPDATE users SET status = 'suspended'")

        assert (await browser.get("/api/me")).status_code == 401


class TestLogout:
    async def test_it_ends_this_session_and_logout_all_ends_every_one(
        self, site: Site
    ) -> None:
        first, second, third = [await site.member() for _ in range(3)]
        stolen = first.cookies[access.SESSION_COOKIE]

        left = await first.post(
            "/logout", data={"csrf": await site.csrf(first)}, headers=ORIGIN
        )

        set_cookie(first, access.SESSION_COOKIE, stolen)

        after_one = [
            (await browser.get("/api/me")).status_code
            for browser in (first, second, third)
        ]

        await second.post(
            "/logout-all", data={"csrf": await site.csrf(second)}, headers=ORIGIN
        )

        assert left.headers["location"] == "/"
        assert after_one == [401, 200, 200]
        assert (await third.get("/api/me")).status_code == 401
        assert await site.value("SELECT count(*) FROM sessions") == 0


class TestCrossSite:
    @pytest.mark.parametrize("path", _FORMS)
    async def test_a_form_needs_the_own_origin_and_the_token_of_the_session(
        self, site: Site, path: str
    ) -> None:
        browser = await site.member()
        csrf = await site.csrf(browser)
        other = await site.csrf(await site.member(BOB))
        before = await site.dump()
        fields = {"action": "delete", "sure": "yes"}

        for headers, token in (
            ({}, csrf),
            ({"origin": "null"}, csrf),
            ({"origin": "https://evil.example"}, csrf),
            ({"origin": "http://news.example.org"}, csrf),
            ({"origin": f"{BASE_URL}.evil.example"}, csrf),
            ({"origin": f"{BASE_URL}:444"}, csrf),
            (ORIGIN, ""),
            (ORIGIN, other),
            (ORIGIN, "\u00e9"),
        ):
            answer = await browser.post(
                path, data={"csrf": token, **fields}, headers=headers
            )

            assert answer.status_code == 403

        assert await site.dump() == before

    async def test_the_api_needs_them_too_unless_a_bearer_token_is_used(
        self, site: Site
    ) -> None:
        browser = await site.member()
        me = (await browser.get("/api/me")).json()
        update = {"sources": []}
        with_token = {access.CSRF_HEADER: me["csrf_token"]}
        bearer = {"authorization": f"Bearer {browser.cookies[access.SESSION_COOKIE]}"}

        codes = [
            (
                await browser.patch("/api/me/sources", json=update, headers=headers)
            ).status_code
            for headers in (with_token, ORIGIN, {**ORIGIN, **with_token}, bearer)
        ]

        assert codes == [403, 403, 200, 200]

    async def test_with_an_authorization_header_the_cookie_is_ignored(
        self, site: Site
    ) -> None:
        browser = await site.member()

        for value in ("Bearer wrong", "Bearer ", "Basic abc", ""):
            answer = await browser.get("/api/me", headers={"authorization": value})
            assert answer.status_code == 401

    async def test_a_form_page_lets_the_browser_send_its_origin(
        self, site: Site
    ) -> None:
        """With `no-referrer` alone, a browser posts `Origin: null`. `same-origin` would
        send the address of the page, token included, to the next page of the site."""

        answer = await site.browser().get("/")

        assert answer.headers["referrer-policy"] == "no-referrer"
        assert re.search(r'<meta name="referrer" content="origin">', answer.text)


async def test_the_token_of_an_older_key_still_passes(site: Site) -> None:
    browser = await site.member()
    row = await site.value("SELECT token_hash FROM sessions")
    older = access.keys.mac(site.ctx.keys.csrf[1], str(row))

    answer = await browser.post("/logout", data={"csrf": older}, headers=ORIGIN)

    assert answer.status_code == 303
