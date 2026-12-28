"""The service of a company that has an identity provider, and browsers that go from one
to the other."""

import dataclasses
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
import pytest

from app import settings
from app.adapters import identity_provider
from tests.fakes import identity_provider as fake
from tests.fakes.identity_provider import Claims
from tests.fakes.identity_provider import FakeIdentityProvider
from tests.web.site import CONSENT_VERSION
from tests.web.site import ORIGIN
from tests.web.site import Site


@dataclass
class Company:
    site: Site
    provider: FakeIdentityProvider

    async def press(self, browser: httpx.AsyncClient, to: str = "digest") -> str:
        """The button on a page: the address at the provider it leads to."""

        answer = await browser.get("/oidc/start", params={"to": to})
        assert answer.status_code == 303
        self.site.private.update(browser.cookies.values())

        return answer.headers["location"]

    async def come_back(self, browser: httpx.AsyncClient, url: str) -> httpx.Response:
        self.site.private.add(url.partition("?")[2])

        return await browser.get(url)

    async def log_in(
        self, browser: httpx.AsyncClient, who: Claims, to: str = "digest"
    ) -> httpx.Response:
        url = await self.press(browser, to)

        return await self.come_back(browser, self.provider.log_in(url, who))

    async def subscribe(
        self, browser: httpx.AsyncClient, page: httpx.Response
    ) -> httpx.Response:
        """Agrees on the page that `page` redirects to."""

        location = page.headers["location"]
        assert location.startswith("/confirm?token=")

        return await browser.post(
            "/confirm",
            data={
                "token": location.partition("token=")[2],
                "consent": CONSENT_VERSION,
                "delivery_hour": "7",
                "timezone": "Europe/London",
            },
            headers=ORIGIN,
        )

    async def join(self, who: Claims) -> httpx.AsyncClient:
        """A browser of somebody who logged in for the first time and subscribed."""

        browser = self.site.browser()
        entered = await self.subscribe(browser, await self.log_in(browser, who))
        assert entered.headers["location"] == "/preferences"

        return browser


def switch_on(monkeypatch: pytest.MonkeyPatch, issuer: str) -> None:
    monkeypatch.setattr(settings, "OIDC_ISSUER", issuer)
    monkeypatch.setattr(settings, "OIDC_CLIENT_ID", fake.CLIENT_ID)
    monkeypatch.setattr(settings, "OIDC_ALLOW_PRIVATE_ADDRESS", True)


@asynccontextmanager
async def company_of(
    site: Site, provider: FakeIdentityProvider
) -> AsyncGenerator[Company]:
    """The settings MUST name the provider."""

    client = identity_provider.default()
    assert client is not None
    site.ctx = dataclasses.replace(site.ctx, identity_provider=client)

    yield Company(site, provider)

    await client.close()

    site.private.update(
        provider.issued,
        *(exchange.values() for exchange in provider.exchanges),
        {"access-token-that-is-never-read", "a text that nobody should repeat"},
    )

    site.private.discard("authorization_code")
    site.private.discard(f"{settings.PUBLIC_BASE_URL}/oidc/callback")
