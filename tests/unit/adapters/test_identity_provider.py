import asyncio
import json
import ssl
from collections.abc import AsyncGenerator
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

from app import settings
from app.adapters import http
from app.adapters import identity_provider
from app.adapters.http import HttpError
from app.adapters.id_token import Claims
from app.adapters.identity_provider import OidcProvider
from app.adapters.identity_provider import ProviderError
from app.result import OnSuccess
from app.result import is_error
from tests.fakes import certificates
from tests.fakes import identity_provider as fake
from tests.fakes.clock import SteppingClock
from tests.fakes.identity_provider import FakeIdentityProvider
from tests.instrumentation import logs
from tests.unit.adapters.http_doubles import resolve_to

REDIRECT = "https://news.example.org/oidc/callback"
VERIFIER = "v" * 43
ANN = fake.person("ann-1", "ann@example.org")


@pytest.fixture
async def remote() -> AsyncGenerator[FakeIdentityProvider]:
    async with fake.running() as provider:
        yield provider


@pytest.fixture
def clock() -> SteppingClock:
    return SteppingClock(datetime.now(tz=UTC))


def _open(
    remote: FakeIdentityProvider,
    clock: SteppingClock,
    *,
    secret: str = fake.CLIENT_SECRET,
    is_private_allowed: bool = True,
    ca_file: str = "",
) -> OidcProvider:
    return identity_provider.create(
        clock=clock,
        issuer=remote.issuer,
        client_id=fake.CLIENT_ID,
        client_secret=secret,
        redirect_uri=REDIRECT,
        is_private_allowed=is_private_allowed,
        ca_file=ca_file,
    )


@pytest.fixture
async def provider(
    remote: FakeIdentityProvider, clock: SteppingClock
) -> AsyncGenerator[OidcProvider]:
    opened = _open(remote, clock)

    yield opened

    await opened.close()


async def _start(provider: OidcProvider) -> OnSuccess[str]:
    return await provider.login_url(
        state="state", nonce="nonce", challenge=fake.challenge_of(VERIFIER)
    )


async def _login(
    provider: OidcProvider,
    remote: FakeIdentityProvider,
    *,
    sender: str | None = None,
    verifier: str = VERIFIER,
) -> OnSuccess[Claims]:
    url = await _start(provider)
    assert not is_error(url)
    code = remote.log_in(url, ANN).partition("code=")[2]

    return await provider.redeem(code, verifier=verifier, nonce="nonce", sender=sender)


class TestDiscovery:
    async def test_nothing_is_asked_before_somebody_logs_in(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        asked_at_start = remote.asked.total()

        claims = await _login(provider, remote)

        assert asked_at_start == 0
        assert not is_error(claims)
        assert remote.asked == {fake.DISCOVERY: 1, fake.KEYS: 1, fake.TOKEN: 1}

    @pytest.mark.parametrize(
        ("changes", "reason"),
        [
            ({"issuer": "https://evil.example"}, "discovery_issuer"),
            ({"token_endpoint": "http://evil.example/token"}, "discovery_endpoint"),
            ({"jwks_uri": "file:///etc/passwd"}, "discovery_endpoint"),
            ({"authorization_endpoint": "javascript:x"}, "discovery_endpoint"),
            ({"jwks_uri": None}, "discovery_malformed"),
        ],
        ids=str,
    )
    async def test_a_document_that_cannot_be_right_is_refused(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        caplog: pytest.LogCaptureFixture,
        changes: dict[str, object],
        reason: str,
    ) -> None:
        remote.discovery.update(changes)

        url = await _start(provider)

        assert url is ProviderError.UNAVAILABLE
        record = logs.interface_record(caplog, "The identity provider cannot be used.")
        assert record["reason"] == reason

    async def test_keys_behind_a_redirect_are_not_taken(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        keys = json.dumps(remote.documents()[fake.KEYS]).encode()
        remote.answers[fake.KEYS] = (302, f"{remote.issuer}/elsewhere".encode())
        remote.answers["/elsewhere"] = (200, keys)

        assert await _start(provider) is ProviderError.UNAVAILABLE

    async def test_a_document_that_is_too_large_is_refused(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        remote.discovery["filler"] = "x" * 600_000

        assert await _start(provider) is ProviderError.UNAVAILABLE


class TestKeysOverTime:
    async def test_a_new_key_is_read_when_a_token_has_it(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        clock: SteppingClock,
    ) -> None:
        await _login(provider, remote)
        remote.rotate("key-2")
        clock.advance(timedelta(seconds=31))

        claims = await _login(provider, remote)

        assert not is_error(claims)
        assert remote.asked[fake.KEYS] == 2

    async def test_tokens_with_unknown_keys_do_not_cause_a_request_each(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        remote.forge = lambda claims: fake.signed(
            claims, remote.private, key_id="unknown"
        )

        refused = [await _login(provider, remote)]
        record = logs.interface_record(caplog, "ID token refused.")
        refused += [await _login(provider, remote) for _ in range(9)]

        assert set(refused) == {ProviderError.TOKEN_REFUSED}
        assert remote.asked[fake.KEYS] == 1
        assert record["reason"] == "unknown_key"

    async def test_many_browsers_at_once_cause_one_request(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        await asyncio.gather(*(_start(provider) for _ in range(50)))

        assert remote.asked[fake.DISCOVERY] == 1

    async def test_what_is_known_is_used_for_a_day_without_the_provider(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        clock: SteppingClock,
    ) -> None:
        await _start(provider)
        remote.status = 503

        clock.advance(timedelta(hours=23))
        later = await _start(provider)
        clock.advance(timedelta(hours=1, minutes=1))
        too_late = await _start(provider)

        assert not is_error(later)
        assert too_late is ProviderError.UNAVAILABLE

    async def test_a_provider_that_is_away_is_asked_again_after_a_while(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        clock: SteppingClock,
    ) -> None:
        remote.status = 503
        failed = [await _start(provider) for _ in range(5)]
        asked_while_away = remote.asked[fake.DISCOVERY]
        remote.status = 200
        clock.advance(timedelta(seconds=31))

        url = await _start(provider)

        assert set(failed) == {ProviderError.UNAVAILABLE}
        assert asked_while_away == 1
        assert not is_error(url)


class TestExchange:
    async def test_a_code_needs_the_verifier_of_its_browser(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        claims = await _login(provider, remote, verifier="w" * 43)

        assert claims is ProviderError.CODE_REFUSED

    async def test_the_secret_goes_into_the_body_where_the_provider_wants_that(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        name = "token_endpoint_auth_methods_supported"
        remote.discovery[name] = ["client_secret_post"]

        claims = await _login(provider, remote)

        assert not is_error(claims)
        assert remote.exchanges[0]["client_secret"] == fake.CLIENT_SECRET

    async def test_a_wrong_secret_is_for_the_operator(
        self,
        remote: FakeIdentityProvider,
        clock: SteppingClock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        wrong = _open(remote, clock, secret="not the secret: of the client")

        claims = await _login(wrong, remote)
        await wrong.close()

        assert claims is ProviderError.CLIENT_REFUSED

        record = logs.interface_record(
            caplog, "The identity provider refuses this service."
        )

        assert record["error"] == "invalid_client"
        assert record["status"] == 401

    @pytest.mark.parametrize(
        ("is_announced", "sender", "is_accepted"),
        [
            (False, None, True),
            (False, "own", True),
            (True, "own", True),
            (True, None, False),
            (False, "https://evil.example", False),
            (True, "https://evil.example", False),
        ],
    )
    async def test_an_answer_of_another_provider_is_refused(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        *,
        is_announced: bool,
        sender: str | None,
        is_accepted: bool,
    ) -> None:
        name = "authorization_response_iss_parameter_supported"
        remote.discovery[name] = is_announced
        given = remote.issuer if sender == "own" else sender

        claims = await _login(provider, remote, sender=given)

        assert is_error(claims) is not is_accepted
        assert remote.asked[fake.TOKEN] == int(is_accepted)

    @pytest.mark.parametrize(
        "answer", [(500, b"{}"), (429, b"{}"), (200, b"<html>"), (302, b"/elsewhere")]
    )
    async def test_an_answer_that_is_none_means_that_the_provider_is_down(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        answer: tuple[int, bytes],
    ) -> None:
        remote.answers[fake.TOKEN] = answer

        assert await _login(provider, remote) is ProviderError.UNAVAILABLE

    async def test_a_flood_of_codes_takes_a_few_connections(
        self, provider: OidcProvider, remote: FakeIdentityProvider
    ) -> None:
        await _start(provider)
        remote.gate.clear()

        flood = [
            asyncio.create_task(
                provider.redeem(f"code-{index}", verifier="v", nonce="n", sender=None)
            )
            for index in range(300)
        ]

        # Whoever would be let in too much has the time to arrive.
        await asyncio.wait(flood, timeout=1)
        at_once = remote.asked[fake.TOKEN]
        remote.gate.set()
        answers = await asyncio.gather(*flood)

        assert at_once == 12
        assert answers.count(ProviderError.BUSY) == 200
        assert answers.count(ProviderError.CODE_REFUSED) == 100


class TestCertificate:
    async def test_the_authority_of_the_company_is_believed_only_when_named(
        self, tmp_path: Path, clock: SteppingClock
    ) -> None:
        authority, certificate, key = certificates.make(tmp_path / "tls")
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(certificate, key)

        async with fake.running(tls) as remote:
            named = _open(remote, clock, ca_file=str(authority))
            unnamed = _open(remote, clock)

            claims = await _login(named, remote)
            url = await _start(unnamed)
            await named.close()
            await unnamed.close()

        assert not is_error(claims)
        assert url is ProviderError.UNAVAILABLE


class TestTimeOfTheLogin:
    async def test_the_wish_for_a_new_proof_is_sent_only_when_there_is_one(
        self, provider: OidcProvider
    ) -> None:
        plain = await _start(provider)

        wished = await provider.login_url(
            state="state",
            nonce="nonce",
            challenge=fake.challenge_of(VERIFIER),
            max_age=timedelta(minutes=5),
        )

        assert not is_error(plain)
        assert "max_age" not in plain
        assert wished == f"{plain}&max_age=300"

    @pytest.mark.parametrize("is_claim_known", [True, False])
    async def test_only_a_provider_that_cannot_tell_is_believed_without_the_time(
        self,
        provider: OidcProvider,
        remote: FakeIdentityProvider,
        clock: SteppingClock,
        *,
        is_claim_known: bool,
    ) -> None:
        if not is_claim_known:
            remote.discovery = {"claims_supported": ["sub"]}

        claims = await _login(provider, remote)

        assert not is_error(claims)
        expected = None if is_claim_known else clock.now()
        assert claims.authenticated_at == expected


class TestPrivateAddress:
    """The host of the issuer may be inside the network, if the operator says so."""

    async def test_it_is_refused_unless_it_is_allowed(
        self, remote: FakeIdentityProvider, clock: SteppingClock
    ) -> None:
        strict = _open(remote, clock, is_private_allowed=False)

        url = await _start(strict)
        await strict.close()

        assert url is ProviderError.UNAVAILABLE
        assert remote.asked.total() == 0

    @pytest.mark.parametrize(
        ("url", "address", "is_reached"),
        [
            ("https://login.corp.example/keys", "10.1.2.3", True),
            ("https://login.corp.example/keys", "fd00::12", True),
            # Another host, port or scheme is not the one that was configured.
            ("https://wiki.corp.example/keys", "10.1.2.3", False),
            ("https://login.corp.example:8443/keys", "10.1.2.3", False),
            ("http://login.corp.example/keys", "10.1.2.3", False),
            # The metadata of a cloud machine, this machine, nobody and everybody.
            ("https://login.corp.example/keys", "169.254.169.254", False),
            ("https://login.corp.example/keys", "fd00:ec2::254", False),
            ("https://login.corp.example/keys", "168.63.129.16", False),
            ("https://login.corp.example/keys", "127.0.0.1", False),
            ("https://login.corp.example/keys", "::ffff:169.254.169.254", False),
            ("https://login.corp.example/keys", "0.0.0.0", False),
            ("https://login.corp.example/keys", "224.0.0.1", False),
        ],
    )
    async def test_it_is_that_host_alone(
        self,
        monkeypatch: pytest.MonkeyPatch,
        url: str,
        address: str,
        *,
        is_reached: bool,
    ) -> None:
        resolve_to(
            monkeypatch,
            {"login.corp.example": [address], "wiki.corp.example": [address]},
        )

        client = http.create(
            user_agent=settings.USER_AGENT,
            private_origins=("https://login.corp.example/realm",),
        )

        reached: list[str] = []

        async def send(*args: object, **others: object) -> HttpError:
            reached.append(url)

            return HttpError.TIMEOUT

        monkeypatch.setattr(http.HttpxClient, "_send_pinned", send)

        await client.get(url)
        await client.post_form(url, {"code": "c"})
        await client.close()

        assert reached == ([url, url] if is_reached else [])
