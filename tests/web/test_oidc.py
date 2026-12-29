"""Login at the identity provider, tested as an attacker would try it. The provider is a
fake that runs on this machine; every other part is the real one."""

import re
from collections.abc import AsyncGenerator
from datetime import timedelta
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlsplit

import httpx
import pytest

from app import metrics
from app import settings
from app import texts
from app.adapters.id_token import Claims
from app.models import ReaderLanguage
from app.repositories.system_flags import SystemFlag
from app.web import access
from app.web import account_mail
from app.web import oidc
from app.web.account_mail import AccountMailError
from app.web.account_mail import MailReason
from app.web.oidc import OidcError
from tests.fakes import identity_provider as fake
from tests.fakes.identity_provider import person
from tests.instrumentation import accessibility
from tests.instrumentation import logs
from tests.web import company as companies
from tests.web.company import Company
from tests.web.site import ANN
from tests.web.site import BASE_URL
from tests.web.site import BOB
from tests.web.site import ORIGIN
from tests.web.site import Site
from tests.web.site import set_cookie
from tests.web.site import suppress

ANNS = person("ann-1", ANN)
BOBS = person("bob-1", BOB)


@pytest.fixture
async def company(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Company]:
    async with fake.running() as provider:
        companies.switch_on(monkeypatch, provider.issuer)

        async with companies.company_of(site, provider) as opened:
            yield opened


def _refused(answer: httpx.Response, error: OidcError) -> bool:
    return (
        answer.status_code == 303
        and answer.headers["location"] == f"/login?refused={error.value}"
        and access.SESSION_COOKIE not in answer.cookies
    )


async def _by_mail(
    company: Company, monkeypatch: pytest.MonkeyPatch, email: str
) -> httpx.AsyncClient:
    """Somebody who signed up while the login still went by mail."""

    issuer = settings.OIDC_ISSUER
    monkeypatch.setattr(settings, "OIDC_ISSUER", "")
    browser = await company.site.member(email)
    monkeypatch.setattr(settings, "OIDC_ISSUER", issuer)

    return browser


def _tampered(url: str, /, **changes: str) -> str:
    base, _, query = url.partition("?")

    return f"{base}?{urlencode({**dict(parse_qsl(query)), **changes})}"


class TestJourney:
    async def test_the_first_login_asks_for_the_consent_and_then_subscribes(
        self, company: Company
    ) -> None:
        browser = company.site.browser()

        back = await company.log_in(browser, ANNS)
        page = await browser.get(back.headers["location"])
        before = await company.site.value("SELECT status FROM users")
        entered = await company.subscribe(browser, back)

        assert "Subscribe" in page.text
        assert before == "pending"
        assert entered.headers["location"] == "/preferences"
        assert await company.site.value("SELECT status FROM users") == "active"
        assert await company.site.value("SELECT delivery_hour FROM users") == 7
        assert await company.site.value("SELECT count(*) FROM consents") == 1

    async def test_a_later_login_opens_the_account_at_once(
        self, company: Company
    ) -> None:
        await company.join(ANNS)
        browser = company.site.browser()

        back = await company.log_in(browser, ANNS, to="")

        assert back.headers["location"] == "/preferences"
        assert (await browser.get("/preferences")).status_code == 200

    async def test_it_leads_back_to_the_account_page_when_asked_there(
        self, company: Company
    ) -> None:
        await company.join(ANNS)
        browser = company.site.browser()
        await browser.get("/login?to=account")

        back = await company.log_in(browser, ANNS, to="")

        assert back.headers["location"] == "/account"

    async def test_somebody_who_stopped_the_digest_logs_in_and_starts_it_with_consent(
        self, company: Company
    ) -> None:
        browser = await company.join(ANNS)
        csrf = await company.site.csrf(browser)

        await browser.post(
            "/account", data={"csrf": csrf, "action": "unsubscribe"}, headers=ORIGIN
        )

        plain = await company.log_in(company.site.browser(), ANNS, to="")
        status = await company.site.value("SELECT status FROM users")
        again = await company.log_in(company.site.browser(), ANNS)

        assert plain.headers["location"] == "/preferences"
        assert status == "unsubscribed"
        assert again.headers["location"].startswith("/confirm?token=")

    async def test_no_mail_leaves_and_no_token_of_the_provider_stays(
        self, company: Company
    ) -> None:
        await company.join(ANNS)

        stored = repr(await company.site.dump())
        assert await company.site.value("SELECT count(*) FROM outbox") == 0
        assert fake.ACCESS not in stored
        assert fake.REFRESH not in stored
        assert all(token not in stored for token in company.provider.issued)

    async def test_the_session_ends_with_the_working_day(
        self, company: Company, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        by_mail = await _by_mail(company, monkeypatch, BOB)
        browser = await company.join(ANNS)

        for hours, expected in ((9, 200), (11, 303)):
            await company.site.store.execute(
                "UPDATE sessions SET created_at = app_now_plus(?)", (-hours * 3_600,)
            )

            # Bob's was given 30 days before the login went to the provider.
            for one in (browser, by_mail):
                assert (await one.get("/preferences")).status_code == expected

    async def test_the_cookie_ends_with_the_session(self, company: Company) -> None:
        await company.join(ANNS)

        back = await company.log_in(company.site.browser(), ANNS)

        cookie = next(
            value
            for value in back.headers.get_list("set-cookie")
            if value.startswith(access.SESSION_COOKIE)
        )

        assert f"Max-Age={10 * 3_600};" in cookie
        assert "HttpOnly" in cookie
        assert "Secure" in cookie


class TestState:
    """The answer belongs to the browser that began, and counts once."""

    async def test_a_callback_counts_once(self, company: Company) -> None:
        await company.join(ANNS)
        browser = company.site.browser()
        url = company.provider.log_in(await company.press(browser), ANNS)
        flow = browser.cookies[access.FLOW_COOKIE]
        await company.come_back(browser, url)
        asked = company.provider.asked[fake.TOKEN]
        set_cookie(browser, access.FLOW_COOKIE, flow)

        again = await company.come_back(browser, url)

        assert _refused(again, OidcError.START_AGAIN)
        assert company.provider.asked[fake.TOKEN] == asked

    async def test_the_answer_for_an_attacker_does_not_log_the_victim_in(
        self, company: Company
    ) -> None:
        """Login CSRF: the victim would use, and fill, the account of the attacker."""

        await company.join(BOBS)
        attacker, victim = company.site.browser(), company.site.browser()
        url = company.provider.log_in(await company.press(attacker), BOBS)
        without = await company.come_back(victim, url)
        await company.press(victim)
        own_attempt = await company.come_back(victim, url)

        assert _refused(without, OidcError.START_AGAIN)
        assert _refused(own_attempt, OidcError.START_AGAIN)
        assert company.provider.asked[fake.TOKEN] == 1

    async def test_a_state_of_another_attempt_is_refused(
        self, company: Company
    ) -> None:
        browser = company.site.browser()
        first = company.provider.log_in(await company.press(browser), ANNS)
        await company.press(browser)

        assert _refused(await company.come_back(browser, first), OidcError.START_AGAIN)

    @pytest.mark.parametrize("state", ["", "x", "é"])
    async def test_a_state_that_is_none_is_refused(
        self, company: Company, state: str
    ) -> None:
        browser = company.site.browser()
        url = company.provider.log_in(await company.press(browser), ANNS)

        back = await company.come_back(browser, _tampered(url, state=state))

        assert _refused(back, OidcError.START_AGAIN)

    async def test_a_stolen_code_is_of_no_use_in_another_browser(
        self, company: Company
    ) -> None:
        """Code injection: the attacker puts the code of the victim into an attempt of
        their own. The provider sees that the verifier does not belong to it."""

        await company.join(ANNS)
        victim, attacker = company.site.browser(), company.site.browser()
        stolen = company.provider.log_in(await company.press(victim), ANNS)
        own = company.provider.log_in(await company.press(attacker), BOBS)
        code = dict(parse_qsl(urlsplit(stolen).query))["code"]

        back = await company.come_back(attacker, _tampered(own, code=code))

        assert _refused(back, OidcError.START_AGAIN)

    async def test_a_token_of_another_attempt_is_refused_by_its_nonce(
        self, company: Company
    ) -> None:
        """As above at a provider that does not look at the verifier."""

        company.provider.token_claims["nonce"] = "of-another-attempt"

        back = await company.log_in(company.site.browser(), ANNS)

        assert _refused(back, OidcError.MISCONFIGURED)

    async def test_an_attempt_ends_after_ten_minutes(self, company: Company) -> None:
        ctx = company.site.ctx
        flow = oidc.new_flow(ctx, oidc.Intent.LOGIN)
        old = flow.started_at - timedelta(minutes=10)

        cookies = [
            oidc.cookie_of(ctx, flow.model_copy(update={"started_at": moment}))
            for moment in (old, old + timedelta(seconds=30))
        ]

        assert oidc.read_cookie(ctx, cookies[0]) is None
        assert oidc.read_cookie(ctx, cookies[1]) is not None

    async def test_a_cookie_that_somebody_wrote_is_refused(
        self, company: Company
    ) -> None:
        browser = company.site.browser()
        url = company.provider.log_in(await company.press(browser), ANNS)
        flow = browser.cookies[access.FLOW_COOKIE]
        state = dict(parse_qsl(urlsplit(url).query))["state"]
        changed = flow.replace(".digest.", ".login.")

        for cookie in (changed, f"{state}.n.v.login.9999999999.{'0' * 64}", "x", ""):
            set_cookie(browser, access.FLOW_COOKIE, cookie)
            back = await company.come_back(browser, url)

            assert _refused(back, OidcError.START_AGAIN)

    async def test_the_cookie_is_for_this_browser_and_a_short_time(
        self, company: Company
    ) -> None:
        answer = await company.site.browser().get("/oidc/start")

        cookie = answer.headers["set-cookie"]
        assert cookie.startswith("__Host-oidc=")

        assert {"HttpOnly", "Secure", "Max-Age=600", "SameSite=lax", "Path=/"} <= set(
            cookie.split("; ")
        )

        assert "Domain" not in cookie


class TestToken:
    """The checks one by one are in `tests/unit/adapters/test_id_token.py`; here a token
    that fails one opens nothing."""

    @pytest.mark.parametrize(
        "claims",
        [
            {"iss": "https://evil.example"},
            {"aud": "another-client"},
            {"exp": 1},
            {"azp": "another-client"},
        ],
        ids=str,
    )
    async def test_a_token_that_is_not_for_us_opens_nothing(
        self, company: Company, claims: dict[str, object]
    ) -> None:
        await company.join(ANNS)
        company.provider.token_claims.update(claims)

        back = await company.log_in(company.site.browser(), ANNS)

        assert _refused(back, OidcError.MISCONFIGURED)

    @pytest.mark.parametrize("algorithm", ["none", "HS256"])
    async def test_a_token_that_anybody_could_sign_opens_nothing(
        self, company: Company, algorithm: str
    ) -> None:
        await company.join(ANNS)
        secret = fake.public_pem(company.provider.private)

        company.provider.forge = lambda claims: fake.signed(
            claims, secret if algorithm == "HS256" else b"", algorithm=algorithm
        )

        back = await company.log_in(company.site.browser(), ANNS)

        assert _refused(back, OidcError.MISCONFIGURED)


class TestFirstLink:
    async def test_an_account_from_the_time_of_mail_is_found_by_its_address(
        self, company: Company, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        old = await _by_mail(company, monkeypatch, ANN)
        user_id = await company.site.user_id()
        browser = company.site.browser()

        back = await company.log_in(browser, ANNS, to="")

        assert back.headers["location"] == "/preferences"
        assert await company.site.value("SELECT user_id FROM identities") == user_id
        # Whoever had the address before may still be logged in.
        assert (await old.get("/preferences")).status_code == 303
        assert (await browser.get("/preferences")).status_code == 200

        assert (
            await company.site.value(
                "SELECT target FROM audit_log WHERE action = 'user.link'"
            )
            == user_id
        )

    async def test_a_login_link_from_before_does_not_open_the_linked_account(
        self, company: Company, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whoever had the address before may still have the mail."""

        old = await _by_mail(company, monkeypatch, ANN)
        monkeypatch.setattr(settings, "OIDC_ISSUER", "")
        await company.site.ask(old, "/login", ANN)
        url = await company.site.mail(ANN)
        monkeypatch.setattr(settings, "OIDC_ISSUER", company.provider.issuer)
        await company.log_in(company.site.browser(), ANNS)

        entered = await company.site.follow(old, url)

        assert entered.status_code == 400
        assert access.SESSION_COOKIE not in entered.cookies
        assert await company.site.value("SELECT count(*) FROM login_tokens") == 0
        assert await company.site.value("SELECT count(*) FROM sessions") == 1

    async def test_after_that_the_address_opens_it_no_more(
        self, company: Company
    ) -> None:
        """A new employee with the address of somebody who left, or a second account at
        the provider that was given the address."""

        await company.join(ANNS)

        back = await company.log_in(company.site.browser(), person("new-ann", ANN))

        assert _refused(back, OidcError.ADDRESS_TAKEN)
        assert await company.site.value("SELECT subject FROM identities") == "ann-1"

    async def test_the_same_subject_of_another_provider_is_somebody_else(
        self, company: Company
    ) -> None:
        await company.join(ANNS)

        await company.site.store.execute(
            "UPDATE identities SET issuer = 'https://before.example.org'"
        )

        back = await company.log_in(company.site.browser(), ANNS)

        assert _refused(back, OidcError.ADDRESS_TAKEN)

    @pytest.mark.parametrize(
        ("claims", "error"),
        [
            ({}, OidcError.ADDRESS_MISSING),
            ({"email": "no address"}, OidcError.ADDRESS_MISSING),
            ({"email": 7}, OidcError.ADDRESS_MISSING),
            # The name for the login looks like an address and is none.
            ({"preferred_username": ANN, "upn": ANN}, OidcError.ADDRESS_MISSING),
            ({"email": ANN}, OidcError.ADDRESS_UNVERIFIED),
            ({"email": ANN, "email_verified": False}, OidcError.ADDRESS_UNVERIFIED),
            ({"email": ANN, "email_verified": "true"}, OidcError.ADDRESS_UNVERIFIED),
            ({"email": ANN, "xms_edov": False}, OidcError.ADDRESS_UNVERIFIED),
            (
                {"email": ANN, "email_verified": False, "xms_edov": True},
                OidcError.ADDRESS_UNVERIFIED,
            ),
            (
                {"email": "ann@elsewhere.example", "email_verified": True},
                OidcError.DOMAIN,
            ),
            (
                {"email": "ann@example.org.evil.example", "email_verified": True},
                OidcError.DOMAIN,
            ),
        ],
        ids=str,
    )
    async def test_an_address_that_nobody_vouches_for_opens_no_account(
        self,
        company: Company,
        monkeypatch: pytest.MonkeyPatch,
        claims: dict[str, object],
        error: OidcError,
    ) -> None:
        await _by_mail(company, monkeypatch, ANN)

        back = await company.log_in(
            company.site.browser(), {"sub": "mallory", **claims}
        )

        assert _refused(back, error)
        assert await company.site.value("SELECT count(*) FROM identities") == 0
        assert await company.site.value("SELECT count(*) FROM users") == 1

    async def test_an_account_that_an_operator_closed_stays_closed(
        self, company: Company
    ) -> None:
        browser = await company.join(ANNS)

        await company.site.store.execute("UPDATE users SET status = 'suspended'")

        for who in (ANNS, person("new-ann", ANN)):
            back = await company.log_in(browser, who)

            assert _refused(back, OidcError.CLOSED)

    async def test_an_address_that_refused_our_mail_gets_no_subscription(
        self, company: Company
    ) -> None:
        browser = await company.join(ANNS)
        await suppress(company.site, await company.site.user_id())

        again = await company.log_in(browser, ANNS)
        plain = await company.log_in(browser, ANNS, to="")

        assert _refused(again, OidcError.SUPPRESSED)
        assert plain.headers["location"] == "/preferences"

    async def test_a_paused_sign_up_takes_nobody_new(self, company: Company) -> None:
        await company.join(ANNS)

        await company.site.ctx.system_flags.change(
            SystemFlag.SIGNUP_PAUSED, is_set=True, actor="test"
        )

        new = await company.log_in(company.site.browser(), BOBS)
        known = await company.log_in(company.site.browser(), ANNS)

        assert _refused(new, OidcError.PAUSED)
        assert known.headers["location"] == "/preferences"
        assert await company.site.value("SELECT count(*) FROM users") == 1

    async def test_a_link_of_an_old_mail_opens_nothing(
        self, company: Company, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        browser = company.site.browser()
        monkeypatch.setattr(settings, "OIDC_ISSUER", "")
        await company.site.ask(browser, "/signup", ANN)
        url = await company.site.mail(ANN)
        monkeypatch.setattr(settings, "OIDC_ISSUER", company.provider.issuer)

        page = await browser.get(url)
        entered = await company.site.follow(browser, url)

        assert (page.status_code, entered.status_code) == (400, 400)
        assert 'href="/login"' in page.text
        assert await company.site.value("SELECT count(*) FROM sessions") == 0


async def _may_export(browser: httpx.AsyncClient) -> bool:
    answer = await browser.get("/api/me/export")
    assert answer.status_code in {200, 403}

    return answer.status_code == 200


class TestRecentProof:
    """An export and a deletion need somebody who proved a moment ago who they are, and
    a provider logs a browser in again without a question."""

    @pytest.fixture
    async def ann(self, company: Company) -> httpx.AsyncClient:
        """Her browser, an hour after she typed her password."""

        company.provider.typed_at -= 3_600

        return await company.join(ANNS)

    async def _delete(
        self, company: Company, browser: httpx.AsyncClient
    ) -> httpx.Response:
        return await browser.post(
            "/account",
            data={
                "csrf": await company.site.csrf(browser),
                "action": "delete",
                "sure": "yes",
            },
            headers=ORIGIN,
        )

    @pytest.mark.parametrize("to", ["", "digest", "account"])
    async def test_a_login_without_a_question_is_none(
        self, company: Company, ann: httpx.AsyncClient, to: str
    ) -> None:
        back = await company.log_in(ann, ANNS, to=to)
        refused = await self._delete(company, ann)

        assert back.headers["location"] == "/preferences"
        assert not await _may_export(ann)
        assert refused.headers["location"] == "/login?to=account"
        assert await company.site.value("SELECT status FROM users") == "active"

    async def test_nor_is_a_new_consent(
        self, company: Company, ann: httpx.AsyncClient
    ) -> None:
        csrf = await company.site.csrf(ann)

        await ann.post(
            "/account", data={"csrf": csrf, "action": "unsubscribe"}, headers=ORIGIN
        )

        await company.subscribe(ann, await company.log_in(ann, ANNS))

        assert await company.site.value("SELECT status FROM users") == "active"
        assert not await _may_export(ann)

    async def test_the_way_from_the_account_page_asks_for_the_password(
        self, company: Company, ann: httpx.AsyncClient
    ) -> None:
        await ann.get("/login?to=account")
        url = await company.press(ann, to="")
        back = await company.come_back(ann, company.provider.log_in(url, ANNS))
        may_export = await _may_export(ann)
        deleted = await self._delete(company, ann)

        assert dict(parse_qsl(urlsplit(url).query))["max_age"] == "300"
        assert back.headers["location"] == "/account"
        assert may_export
        assert deleted.status_code == 200
        assert await company.site.value("SELECT status FROM users") == "deleted"

    @pytest.mark.parametrize(
        ("is_time_told", "error"),
        [(False, OidcError.MISCONFIGURED), (True, OidcError.START_AGAIN)],
    )
    async def test_a_browser_that_takes_the_wish_out_gains_nothing(
        self,
        company: Company,
        ann: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
        error: OidcError,
        *,
        is_time_told: bool,
    ) -> None:
        if is_time_told:
            company.provider.token_claims = {"auth_time": company.provider.typed_at}

        await ann.get("/login?to=account")
        url = (await company.press(ann, to="")).replace("&max_age=300", "")
        back = await company.come_back(ann, company.provider.log_in(url, ANNS))

        warnings = logs.interface_records(
            caplog, "The identity provider does not say when somebody logged in."
        )

        assert _refused(back, error)
        assert not await _may_export(ann)
        assert len(warnings) == (0 if is_time_told else 1)

    async def test_after_a_refused_login_for_the_account_page_a_plain_one_succeeds(
        self, company: Company
    ) -> None:
        """This provider promises the time of the login and then leaves it out."""

        await company.join(ANNS)
        company.provider.token_claims = {"auth_time": None}
        browser = company.site.browser()
        await browser.get("/login?to=account")

        refused = await company.log_in(browser, ANNS, to="")
        again = await company.press(browser, to="")
        back = await company.come_back(browser, company.provider.log_in(again, ANNS))

        assert _refused(refused, OidcError.MISCONFIGURED)
        assert "max_age" not in again
        assert back.headers["location"] == "/preferences"
        assert (await browser.get("/preferences")).status_code == 200

    async def test_where_the_provider_cannot_tell_readers_can_still_delete(
        self, company: Company
    ) -> None:
        """As at Google, which has neither `max_age` nor the claim."""

        company.provider.discovery = {"claims_supported": ["sub", "email"]}
        company.provider.token_claims = {"auth_time": None}
        browser = await company.join(ANNS)
        await browser.get("/login?to=account")

        await company.log_in(browser, ANNS, to="")

        assert await _may_export(browser)
        assert (await self._delete(company, browser)).status_code == 200


def _claims(**changes: object) -> Claims:
    return Claims.model_validate(
        {
            "issuer": "https://login.example.org",
            "subject": "s",
            "authenticated_at": None,
            "email": ANN,
            "email_verified": None,
            "is_domain_verified": None,
            "hosted_domain": None,
            "tenant": None,
            "home_provider": None,
            "account_kind": None,
            **changes,
        }
    )


class TestTrustedAddress:
    """What each provider says of an address, by its documentation."""

    MICROSOFT = "https://login.microsoftonline.com/tenant-1/v2.0"
    GOOGLE = "https://accounts.google.com"

    @pytest.mark.parametrize("value", [True, "true", "1", 1])
    def test_microsoft_vouches_for_the_domain(self, value: object) -> None:
        claims = _claims(issuer=self.MICROSOFT, is_domain_verified=value)

        assert oidc.trusted_address(claims) == ANN

    @pytest.mark.parametrize(
        ("changes", "is_trusted"),
        [
            ({"account_kind": 0}, True),
            ({"account_kind": "0"}, True),
            ({"account_kind": 0, "home_provider": MICROSOFT}, True),
            (
                {
                    "account_kind": 0,
                    "home_provider": "https://sts.windows.net/tenant-1/",
                },
                True,
            ),
            # Nothing says whether it is a member: the claims are optional.
            ({}, False),
            ({"home_provider": MICROSOFT}, False),
            ({"account_kind": False}, False),
            ({"account_kind": 1}, False),
            (
                {
                    "account_kind": 0,
                    "home_provider": "https://sts.windows.net/tenant-2/",
                },
                False,
            ),
            ({"account_kind": 0, "home_provider": "live.com"}, False),
            ({"account_kind": 0, "email_verified": False}, False),
            # Another provider has neither tenants nor these claims.
            ({"tenant": None}, True),
        ],
        ids=str,
    )
    def test_the_word_of_the_operator_does_not_cover_guests(
        self,
        monkeypatch: pytest.MonkeyPatch,
        changes: dict[str, object],
        *,
        is_trusted: bool,
    ) -> None:
        monkeypatch.setattr(settings, "OIDC_TRUST_EMAIL", True)
        claims = _claims(**{"issuer": self.MICROSOFT, "tenant": "tenant-1", **changes})

        expected = ANN if is_trusted else OidcError.ADDRESS_UNVERIFIED
        assert oidc.trusted_address(claims) == expected

    @pytest.mark.parametrize(
        ("domain", "expected"),
        [
            ("example.org", ANN),
            # A private account that was made with the address of the company.
            (None, OidcError.ADDRESS_UNVERIFIED),
            ("elsewhere.example", OidcError.DOMAIN),
        ],
    )
    def test_google_has_to_name_the_company(
        self, domain: str | None, expected: str
    ) -> None:
        claims = _claims(issuer=self.GOOGLE, email_verified=True, hosted_domain=domain)

        assert oidc.trusted_address(claims) == expected

    def test_where_everybody_may_sign_up_google_answers_for_its_own_addresses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_ALLOWED_DOMAINS", ("*",))
        private = {"issuer": self.GOOGLE, "email_verified": True}

        own = oidc.trusted_address(_claims(**private, email="ann@gmail.com"))
        foreign = oidc.trusted_address(_claims(**private))

        assert own == "ann@gmail.com"
        assert foreign is OidcError.ADDRESS_UNVERIFIED


class TestChanges:
    async def test_the_digest_follows_the_address(self, company: Company) -> None:
        await company.join(ANNS)
        user_id = await company.site.user_id()

        back = await company.log_in(
            company.site.browser(), person("ann-1", "ann.lee@example.org")
        )

        assert back.headers["location"] == "/preferences"
        assert await company.site.user_id("ann.lee@example.org") == user_id

    @pytest.mark.parametrize(
        "now",
        [
            person("ann-1", BOB),
            person("ann-1", "ann@elsewhere.example"),
            person("ann-1", "ann.lee@example.org", email_verified=False),
            person("ann-1"),
        ],
        ids=str,
    )
    async def test_an_address_that_is_taken_or_not_trusted_changes_nothing(
        self, company: Company, now: fake.Claims
    ) -> None:
        await company.join(ANNS)
        await company.join(BOBS)
        user_id = await company.site.user_id()
        bobs = await company.site.user_id(BOB)

        back = await company.log_in(company.site.browser(), now)

        assert back.headers["location"] == "/preferences"
        assert await company.site.user_id() == user_id
        assert await company.site.user_id(BOB) == bobs

    async def test_somebody_who_comes_back_after_deleting_begins_anew(
        self, company: Company
    ) -> None:
        browser = await company.join(ANNS)
        before = await company.site.user_id()
        await browser.get("/login?to=account")
        await company.log_in(browser, ANNS, to="")
        csrf = await company.site.csrf(browser)

        await browser.post(
            "/account",
            data={"csrf": csrf, "action": "delete", "sure": "yes"},
            headers=ORIGIN,
        )

        left = await company.site.value("SELECT count(*) FROM identities")
        back = await company.log_in(company.site.browser(), ANNS)

        assert left == 0
        assert back.headers["location"].startswith("/confirm?token=")
        assert await company.site.user_id() != before


class TestRefusals:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            ("access_denied", OidcError.CANCELLED),
            ("temporarily_unavailable", OidcError.UNAVAILABLE),
            ("server_error", OidcError.UNAVAILABLE),
        ],
    )
    async def test_an_error_of_the_provider_has_a_page(
        self, company: Company, error: str, expected: OidcError
    ) -> None:
        browser = company.site.browser()

        url = company.provider.answer_to(
            await company.press(browser),
            error=error,
            error_description="<b>a text that nobody should repeat</b>",
        )

        back = await company.come_back(browser, url)
        page = await browser.get(back.headers["location"])

        assert _refused(back, expected)
        assert "nobody should repeat" not in page.text
        assert company.provider.asked[fake.TOKEN] == 0

    async def test_an_error_that_no_reader_causes_is_for_the_operator(
        self, company: Company, caplog: pytest.LogCaptureFixture
    ) -> None:
        browser = company.site.browser()
        url = await company.press(browser)

        back = await company.come_back(
            browser, company.provider.answer_to(url, error="invalid_scope")
        )

        assert _refused(back, OidcError.MISCONFIGURED)

        logs.interface_record(caplog, "The identity provider refused a login request.")

    async def test_a_provider_that_is_down_stops_logins_and_nothing_else(
        self, company: Company
    ) -> None:
        member = await company.join(ANNS)
        down = companies.Company(company.site, company.provider)

        await company.site.ctx.identity_provider.close()  # type: ignore[union-attr]  # It is there.

        async with companies.company_of(company.site, company.provider):
            company.provider.status = 503
            browser = down.site.browser()
            refused = await browser.get("/oidc/start")
            page = await browser.get(refused.headers["location"])

            ready = await browser.get("/readyz")
            preferences = await member.get("/preferences")

        assert _refused(refused, OidcError.UNAVAILABLE)
        assert "does not answer" in page.text
        assert (page.status_code, ready.status_code) == (200, 200)
        assert preferences.status_code == 200

    @pytest.mark.parametrize("language", list(ReaderLanguage))
    @pytest.mark.parametrize("error", list(OidcError))
    async def test_every_refusal_is_a_page_in_both_languages(
        self, company: Company, error: OidcError, language: ReaderLanguage
    ) -> None:
        page = await company.site.browser().get(
            "/login", params={"refused": error.value, "lang": language.value}
        )

        said = texts.texts_in(language).pages
        assert said.refusals[error.value] in page.text
        assert f"<h1>{said.refused_title}</h1>" in page.text
        assert accessibility.problems(page.text) == []

    @pytest.mark.parametrize(
        ("error", "leads_to"),
        [
            (OidcError.CLOSED, "mailto:"),
            (OidcError.ADDRESS_TAKEN, "mailto:"),
            (OidcError.ADDRESS_UNVERIFIED, "mailto:"),
            (OidcError.MISCONFIGURED, "mailto:"),
            (OidcError.PAUSED, "mailto:"),
            (OidcError.SUPPRESSED, "mailto:"),
            (OidcError.CANCELLED, "/oidc/start"),
            (OidcError.START_AGAIN, "/oidc/start"),
            (OidcError.DOMAIN, "/oidc/start"),
        ],
    )
    async def test_the_button_is_what_can_help(
        self, company: Company, error: OidcError, leads_to: str
    ) -> None:
        page = await company.site.browser().get(
            "/login", params={"refused": error.value}
        )

        (button,) = re.findall(r'class="button" href="([^"]+)"', page.text)
        assert button.startswith(leads_to)
        # Somebody with a second account can still use it.
        assert 'href="/oidc/start"' in page.text

    async def test_a_reason_that_somebody_made_up_is_not_shown(
        self, company: Company
    ) -> None:
        page = await company.site.browser().get(
            "/login", params={"refused": "Call 555-0100 now"}
        )

        assert "555-0100" not in page.text.partition("<main")[2]
        assert "Log in with your company account" in page.text

    def test_every_end_of_a_login_is_counted(self) -> None:
        assert set(metrics.OIDC_OUTCOMES) == {
            "session",
            "consent",
            *(error.value for error in OidcError),
        }


class TestFloodAndRedirects:
    async def test_a_flood_of_callbacks_reaches_neither_provider_nor_database(
        self, company: Company
    ) -> None:
        browser = company.site.browser()
        before = await company.site.dump()

        for index in range(50):
            back = await browser.get(
                "/oidc/callback", params={"state": f"s{index}", "code": "c"}
            )

            assert _refused(back, OidcError.START_AGAIN)

        assert company.provider.asked.total() == 0
        assert await company.site.dump() == before

    async def test_one_address_has_a_limit_of_attempts(
        self, company: Company, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_REQUESTS_PER_IP_PER_HOUR", 3)
        browser = company.site.browser()

        answers = [
            await company.come_back(
                browser,
                company.provider.answer_to(
                    await company.press(browser), code="made-up"
                ),
            )
            for _ in range(5)
        ]

        assert [_refused(answer, OidcError.BUSY) for answer in answers] == [
            False,
            False,
            False,
            True,
            True,
        ]

        assert company.provider.asked[fake.TOKEN] == 3

    async def test_nothing_in_the_address_leads_to_another_site(
        self, company: Company
    ) -> None:
        await company.join(ANNS)
        evil = "https://evil.example/"
        names = ("to", "next", "redirect_uri", "return_to", "url")
        browser = company.site.browser()

        begun = await browser.get("/oidc/start", params=dict.fromkeys(names, evil))

        asked = dict(parse_qsl(urlsplit(begun.headers["location"]).query))
        url = company.provider.log_in(begun.headers["location"], ANNS)
        set_cookie(browser, access.RETURN_COOKIE, evil)

        back = await company.come_back(
            browser, _tampered(url, **dict.fromkeys(names, evil))
        )

        assert begun.headers["location"].startswith(f"{company.provider.issuer}/")
        assert asked["redirect_uri"] == f"{BASE_URL}/oidc/callback"
        assert "evil" not in begun.headers["location"]
        assert back.headers["location"] == "/preferences"


class TestWithoutMail:
    """With an identity provider no stranger makes the service send a mail."""

    @pytest.mark.parametrize("path", ["/signup", "/login", "/code"])
    async def test_the_forms_are_gone(self, company: Company, path: str) -> None:
        answer = await company.site.browser().post(
            path, data={"email": ANN, "code": "ABCD-EFGH"}, headers=ORIGIN
        )

        assert (answer.status_code, answer.headers["location"]) == (303, "/login")
        assert await company.site.value("SELECT count(*) FROM outbox") == 0
        assert await company.site.value("SELECT count(*) FROM users") == 0

    @pytest.mark.parametrize("reason", [MailReason.SIGN_UP, MailReason.LOGIN])
    async def test_whoever_asks_for_such_a_mail_gets_none(
        self, company: Company, reason: MailReason
    ) -> None:
        """Also a route that somebody adds later."""

        asked = await account_mail.request(
            company.site.ctx, reason=reason, email=ANN, ip="192.0.2.1", nonce="n"
        )

        assert asked is AccountMailError.SWITCHED_OFF
        assert await company.site.value("SELECT count(*) FROM outbox") == 0

    @pytest.mark.parametrize("path", ["/", "/login"])
    async def test_the_pages_have_one_button(self, company: Company, path: str) -> None:
        page = await company.site.browser().get(path)

        assert re.findall(r'class="button" href="([^"?]+)', page.text) == [
            "/oidc/start"
        ]

        assert "<form" not in page.text
        assert "<input" not in page.text
        assert accessibility.problems(page.text) == []

    async def test_the_form_to_unsubscribe_still_sends_its_link(
        self, company: Company
    ) -> None:
        await company.join(ANNS)
        browser = company.site.browser()

        await company.site.ask(browser, "/unsubscribe", ANN)
        url = await company.site.mail(ANN)
        token = url.partition("token=")[2]
        done = await browser.post("/unsubscribe", data={"token": token})

        assert "/unsubscribe?token=" in url
        assert done.status_code == 200
        assert await company.site.value("SELECT status FROM users") == "unsubscribed"

    @pytest.mark.parametrize("language", list(ReaderLanguage))
    async def test_who_stopped_the_digest_starts_it_again_with_the_company_account(
        self, company: Company, language: ReaderLanguage
    ) -> None:
        said = texts.texts_in(language).pages
        browser = await company.join(ANNS)

        await company.site.store.execute(
            "UPDATE users SET language = ?", (language.value,)
        )

        token = company.site.unsubscribe_token(await company.site.user_id())
        done = await browser.post("/unsubscribe", data={"token": token})
        account = await browser.get("/account")

        assert said.provider_unsubscribed[1] in done.text
        assert said.provider_is_off in account.text

        for page in (done, account):
            assert 'href="/oidc/start?to=digest"' in page.text
            assert 'href="/">' + said.sign_up_again not in page.text
            assert accessibility.problems(page.text) == []

    async def test_without_a_provider_the_routes_are_not_there(
        self, site: Site
    ) -> None:
        for path in ("/oidc/start", "/oidc/callback"):
            assert (await site.browser().get(path)).status_code == 404


@pytest.mark.parametrize("language", list(ReaderLanguage))
def test_every_refusal_has_a_text(language: ReaderLanguage) -> None:
    assert set(texts.texts_in(language).pages.refusals) == {
        error.value for error in OidcError
    }


def test_the_challenge_is_that_of_the_standard() -> None:
    """The example of RFC 7636, appendix B."""

    flow = oidc.Flow(
        state="s",
        nonce="n",
        verifier="dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
        intent=oidc.Intent.LOGIN,
        started_at="2026-12-29T12:00:00Z",  # type: ignore[arg-type]  # Pydantic reads it.
    )

    assert flow.challenge == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
