"""Logins at the identity provider that arrive at the same moment at eight processes."""

import asyncio
import dataclasses
from collections.abc import AsyncGenerator
from collections.abc import Sequence

import httpx
import pytest

from app import settings
from app.adapters.id_token import Claims
from app.adapters.postgres import PostgresDatabase
from app.models import ReaderLanguage
from app.result import OnSuccess
from app.result import is_error
from app.web import access
from app.web import account
from app.web import oidc
from app.web import tokens
from app.web.oidc import Entered
from app.web.oidc import Intent
from app.web.oidc import OidcError
from tests.fakes import identity_provider as fake
from tests.web import company as companies
from tests.web.company import Company
from tests.web.site import ANN
from tests.web.site import BASE_URL
from tests.web.site import Site
from tests.web.site import open_site
from tests.web.site import set_cookie

pytestmark = pytest.mark.postgres

_ROUNDS = 5


@pytest.fixture
async def sites(
    rivals: list[PostgresDatabase], monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[list[Site]]:
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", BASE_URL)
    opened = [open_site(rival) for rival in rivals]

    yield [await site.__aenter__() for site in opened]

    for site in opened:
        await site.__aexit__(None, None, None)


@pytest.fixture
async def company(
    sites: list[Site], monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Company]:
    async with fake.running() as provider:
        companies.switch_on(monkeypatch, provider.issuer)

        async with companies.company_of(sites[0], provider) as opened:
            for site in sites[1:]:
                site.ctx = dataclasses.replace(
                    site.ctx, identity_provider=sites[0].ctx.identity_provider
                )

            yield opened


def _claims(subject: str, email: str = ANN) -> Claims:
    return Claims(
        issuer="https://login.example.org",
        subject=subject,
        authenticated_at=None,
        email=email,
        email_verified=True,
        is_domain_verified=None,
        hosted_domain=None,
        tenant=None,
        home_provider=None,
        account_kind=None,
    )


async def _enter(
    sites: Sequence[Site], subjects: Sequence[str], email: str
) -> list[OnSuccess[Entered]]:
    return await asyncio.gather(
        *(
            oidc.enter(
                site.ctx,
                _claims(subject, email),
                intent=Intent.DIGEST,
                language=ReaderLanguage.EN,
                login_nonce=tokens.new(),
                replaces=None,
            )
            for site, subject in zip(sites, subjects, strict=True)
        )
    )


async def test_of_many_callbacks_with_one_state_one_goes_on(
    sites: list[Site], company: Company
) -> None:
    who = fake.person("ann-1", ANN)
    await company.join(who)

    for number in range(2, _ROUNDS + 2):
        first = company.site.browser()
        url = company.provider.log_in(await company.press(first), who)
        flow = first.cookies[access.FLOW_COOKIE]
        browsers = [site.browser() for site in sites]

        for browser in browsers:
            set_cookie(browser, access.FLOW_COOKIE, flow)

        answers: list[httpx.Response] = await asyncio.gather(
            *(browser.get(url) for browser in browsers)
        )

        assert sorted(answer.headers["location"] for answer in answers) == [
            *["/login?refused=start_again"] * 7,
            "/preferences",
        ]

        assert company.provider.asked[fake.TOKEN] == number
        assert await company.site.value("SELECT count(*) FROM sessions") == number


async def test_two_identities_with_one_address_do_not_share_an_account(
    sites: list[Site],
) -> None:
    for number in range(_ROUNDS):
        email = f"reader{number}@example.org"
        subjects = [f"{index}-{number}" for index in range(len(sites))]

        entered = await _enter(sites, subjects, email)

        assert sum(not is_error(one) for one in entered) == 1
        assert entered.count(OidcError.ADDRESS_TAKEN) == len(sites) - 1
        count = "SELECT count(*) FROM identities"
        assert await sites[0].value(count) == number + 1


async def test_one_person_in_many_windows_gets_one_account(sites: list[Site]) -> None:
    entered = await _enter(sites, ["ann-1"] * len(sites), ANN)

    assert not any(is_error(one) for one in entered)
    assert await sites[0].value("SELECT count(*) FROM users") == 1
    assert await sites[0].value("SELECT count(*) FROM identities") == 1


async def test_a_deletion_at_the_same_moment_leaves_nothing_half_done(
    sites: list[Site],
) -> None:
    """Whichever is first: no session and no identity points at a deleted account."""

    for number in range(_ROUNDS):
        email = f"reader{number}@example.org"
        await _enter(sites[:1], [f"s-{number}"], email)
        user_id = await sites[0].user_id(email)

        await asyncio.gather(
            _enter(sites[1:], [f"s-{number}"] * 7, email),
            account.delete(sites[0].ctx, user_id),
        )

        for table in ("sessions", "identities", "login_tokens"):
            left = f"SELECT count(*) FROM {table} WHERE user_id = ?"
            assert await sites[0].value(left, user_id) == 0


async def test_two_people_who_get_one_address_at_once_do_not_both_have_it(
    sites: list[Site],
) -> None:
    subjects = [f"person-{index}" for index in range(len(sites))]

    for site, subject in zip(sites, subjects, strict=True):
        await _enter([site], [subject], f"{subject}@example.org")

    entered = await _enter(sites, subjects, "shared@example.org")

    assert not any(is_error(one) for one in entered)
    having = "SELECT count(*) FROM users WHERE email = ?"
    assert await sites[0].value(having, "shared@example.org") == 1
    assert await sites[0].value("SELECT count(*) FROM users") == len(sites)
