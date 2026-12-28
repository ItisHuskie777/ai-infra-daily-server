"""Requests that arrive at the same moment at eight processes. Each rival has its own
connections, so every race here is decided by the server and not by the event loop."""

import asyncio
import base64
import hashlib
import hmac
import json
from collections.abc import AsyncGenerator
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from app.repositories.outbox_queue import OutboxQueueRepository
from app.repositories.suppressions import SuppressionReason
from app.web import access
from app.web import account
from app.web import account_mail
from app.web import lifting
from app.web import preferences
from app.web import sign_in
from app.web.account_mail import KnownBrowser
from app.web.account_mail import MailReason
from app.web.lifting import Lifted
from app.web.preferences import PreferenceError
from tests.fakes import stores
from tests.web.site import ANN
from tests.web.site import BASE_URL
from tests.web.site import ORIGIN
from tests.web.site import Site
from tests.web.site import open_site
from tests.web.site import set_cookie
from tests.web.site import suppress

pytestmark = pytest.mark.postgres

_ROUNDS = 5


@pytest.fixture(autouse=True)
def own_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", BASE_URL)


@pytest.fixture
async def sites(rivals: list[PostgresDatabase]) -> AsyncGenerator[list[Site]]:
    opened = [open_site(rival) for rival in rivals]

    yield [await site.__aenter__() for site in opened]

    for site in opened:
        await site.__aexit__(None, None, None)


async def _post(
    sites: Sequence[Site],
    path: str,
    *,
    cookie: tuple[str, str] | None = None,
    **data: str,
) -> list[httpx.Response]:
    """One request to each process, all at once."""

    browsers = [site.browser() for site in sites]

    for browser in browsers:
        if cookie is not None:
            set_cookie(browser, *cookie)

    return await asyncio.gather(
        *(browser.post(path, data=data, headers=ORIGIN) for browser in browsers)
    )


class TestLoginLink:
    async def test_of_many_requests_with_one_token_one_gets_a_session(
        self, sites: list[Site]
    ) -> None:
        site = sites[0]

        for number in range(1, _ROUNDS + 1):
            browser = site.browser()
            email = f"reader{number}@example.org"
            await site.ask(browser, "/signup", email)
            token = (await site.mail(email)).partition("token=")[2]
            nonce = browser.cookies[access.LOGIN_COOKIE]

            answers = await _post(
                sites,
                "/confirm",
                cookie=(access.LOGIN_COOKIE, nonce),
                token=token,
                consent=sign_in.CONSENT_TEXT_VERSION,
            )

            codes = sorted(answer.status_code for answer in answers)
            assert codes == [303] + [400] * 7
            assert await site.value("SELECT count(*) FROM sessions") == number
            assert await site.value("SELECT count(*) FROM consents") == number

    async def test_a_deletion_at_the_same_moment_leaves_no_session(
        self, sites: list[Site]
    ) -> None:
        """Both take the user first. In the other order they would wait for each other
        until the server ended one of them."""

        site = sites[0]

        for number in range(_ROUNDS * 2):
            browser = site.browser()
            email = f"reader{number}@example.org"
            await site.ask(browser, "/signup", email)
            url = await site.mail(email)
            user_id = await site.user_id(email)

            entered, deleted, _ = await asyncio.gather(
                site.follow(browser, url),
                account.delete(sites[1].ctx, user_id),
                account_mail.request(
                    sites[2].ctx,
                    reason=MailReason.LOGIN,
                    email=email,
                    ip="",
                    nonce="n",
                ),
            )

            assert deleted
            assert entered.status_code in {303, 400}
            assert await site.value("SELECT count(*) FROM sessions") == 0
            assert await site.value("SELECT count(*) FROM login_tokens") == 0
            assert await site.value("SELECT count(*) FROM outbox") == 0


class TestSignUp:
    async def test_one_address_becomes_one_user_and_gets_three_mails(
        self, sites: list[Site]
    ) -> None:
        answers = await _post(sites, "/signup", email=ANN)

        assert {answer.status_code for answer in answers} == {303}
        assert await sites[0].value("SELECT count(*) FROM users") == 1

        # One token for each mail, since each browser has a link of its own.
        for table in ("outbox", "login_tokens"):
            assert (
                await sites[0].value(f"SELECT count(*) FROM {table}")
                == settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR
            )

    async def test_the_limit_of_all_mail_is_exact(
        self, sites: list[Site], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 10)

        await asyncio.gather(
            *(
                site.ask(
                    site.browser(), "/signup", f"reader{number}-{turn}@example.org"
                )
                for turn, site in enumerate(sites)
                for number in range(3)
            )
        )

        assert await sites[0].value("SELECT count(*) FROM outbox") == 10
        assert await sites[0].value("SELECT count(*) FROM users") == 24


class TestLocks:
    async def test_a_request_that_hangs_holds_up_no_other_address(
        self, sites: list[Site], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Also of the same client: a company can share one."""

        held = asyncio.Event()
        go_on = asyncio.Event()
        slow = sites[0].ctx.outbox
        add = OutboxQueueRepository.add

        async def hanging(
            self: OutboxQueueRepository, *args: Any, **kwargs: Any
        ) -> None:
            if self is slow:
                held.set()
                await go_on.wait()

            await add(self, *args, **kwargs)

        monkeypatch.setattr(OutboxQueueRepository, "add", hanging)

        answers: list[object] = []

        for reason in MailReason:
            held.clear()
            go_on.clear()

            async with asyncio.TaskGroup() as group:
                group.create_task(
                    account_mail.request(
                        sites[0].ctx, reason=reason, email=ANN, ip="", nonce="n"
                    )
                )

                await held.wait()

                async with asyncio.timeout(5):
                    for other in MailReason:
                        answers.append(
                            await account_mail.request(
                                sites[1].ctx,
                                reason=other,
                                email=f"{reason}@example.org",
                                ip="",
                                nonce="n",
                            )
                        )

                go_on.set()

        assert answers == [None] * 9

    async def test_requests_of_all_kinds_at_once_do_not_deadlock(
        self, sites: list[Site]
    ) -> None:
        asked = [
            account_mail.request(
                site.ctx,
                reason=reason,
                email=f"reader{(turn + number) % 3}@example.org",
                ip=f"192.0.2.{number % 2}",
                nonce=f"{turn}-{number}",
                browser=KnownBrowser(id=f"b{number}", user_id="gone"),
            )
            for turn, site in enumerate(sites)
            for number, reason in enumerate([*MailReason] * 4)
        ]

        assert await asyncio.gather(*asked) == [None] * len(asked)


class TestAnswers:
    async def test_a_link_opened_many_times_at_once_teaches_once(
        self, sites: list[Site]
    ) -> None:
        site = sites[0]
        await site.member()
        user_id = await site.user_id()
        await site.add_story()

        for day in range(1, _ROUNDS + 1):
            delivery_id = await site.add_delivery(user_id, date=f"2026-12-{day:02}")

            token = site.action_token(
                "feedback",
                "more_like_this",
                "event-1",
                "",
                user_id=user_id,
                delivery_id=delivery_id,
            )

            answers = await _post(sites, "/feedback", token=token)

            assert {answer.status_code for answer in answers} == {200}
            assert sum("Already done" in answer.text for answer in answers) == 7
            assert await site.value("SELECT count(*) FROM reactions") == day
            assert await site.value("SELECT interests_version FROM users") == day

    async def test_different_answers_at_once_all_count(self, sites: list[Site]) -> None:
        """Each reads the interests, adds to them and writes them back; none may
        overwrite what another one learned."""

        site = sites[0]
        await site.member()
        user_id = await site.user_id()
        await site.add_story()

        tokens = [
            site.action_token(
                "feedback",
                "more_like_this",
                "event-1",
                "",
                user_id=user_id,
                delivery_id=await site.add_delivery(user_id, date=f"2026-12-{day:02}"),
            )
            for day in range(1, 5)
        ]

        await asyncio.gather(
            *(
                rival.browser().post("/feedback", data={"token": token})
                for rival, token in zip(sites, tokens, strict=False)
            )
        )

        user = await site.ctx.users.find_by_id(user_id)
        assert user is not None
        assert user.interests_version == 4

        assert list(user.interests.topic_weights.values()) == [
            pytest.approx(1 + 4 * settings.TOPIC_WEIGHT_STEP)
        ]


class TestPreferences:
    async def test_of_many_saves_from_one_version_one_is_stored(
        self, sites: list[Site]
    ) -> None:
        site = sites[0]
        await site.member()
        user = await site.ctx.users.find_by_id(await site.user_id())
        assert user is not None

        outcomes = await asyncio.gather(
            *(
                preferences.save(
                    rival.ctx,
                    user.id,
                    preferences.Preferences(
                        timezone="UTC",
                        delivery_hour=hour,
                        digest_style=user.digest_style,
                        interests=user.interests,
                    ),
                    version=0,
                )
                for hour, rival in enumerate(sites)
            )
        )

        winners = [hour for hour, outcome in enumerate(outcomes) if outcome is None]
        assert outcomes.count(PreferenceError.VERSION_CONFLICT) == 7
        assert [await site.value("SELECT delivery_hour FROM users")] == winners


class TestWebhook:
    async def test_one_event_sent_many_times_at_once_counts_once(
        self, sites: list[Site], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key = b"a key of the webhook test"
        secret = f"whsec_{base64.b64encode(key).decode()}"
        monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRETS", (secret,))
        await sites[0].member()

        body = json.dumps(
            {
                "type": "email.bounced",
                "data": {"to": [ANN], "bounce": {"type": "Transient"}},
            }
        ).encode()

        timestamp = str(int(datetime.now(tz=UTC).timestamp()))
        mac = hmac.digest(key, f"m1.{timestamp}.".encode() + body, hashlib.sha256)

        headers = {
            "svix-id": "m1",
            "svix-timestamp": timestamp,
            "svix-signature": f"v1,{base64.b64encode(mac).decode()}",
        }

        answers = await asyncio.gather(
            *(
                site.browser().post("/webhooks/resend", content=body, headers=headers)
                for site in sites
            )
        )

        assert {answer.status_code for answer in answers} == {200}
        assert await sites[0].value("SELECT soft_bounces FROM users") == 1
        assert await sites[0].value("SELECT count(*) FROM email_events") == 1


class TestLoad:
    @pytest.mark.slow
    async def test_five_thousand_sign_ups_from_one_address_all_pass(
        self, sites: list[Site], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A whole company behind one address, through the default limit of requests.
        The limits of mail are raised: their defaults let 2,000 out in an hour, and
        1,000 of them for one client."""

        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 5_000)
        monkeypatch.setattr(settings, "SIGNUP_ADDRESSES_PER_IP_PER_HOUR", 5_000)
        browsers = [site.browser() for site in sites]

        async def sign_up(turn: int) -> set[int]:
            browser = browsers[turn]

            return {
                (
                    await browser.post(
                        "/signup",
                        data={"email": f"reader{number}@example.org"},
                        headers=ORIGIN,
                    )
                ).status_code
                for number in range(turn, 5_000, len(sites))
            }

        codes = await asyncio.gather(*(sign_up(turn) for turn in range(len(sites))))

        assert codes == [{303}] * len(sites)
        assert await sites[0].value("SELECT count(*) FROM outbox") == 5_000
        # Nobody has agreed to anything yet.
        assert await sites[0].value("SELECT count(*) FROM consents") == 0

    async def test_one_process_admits_as_many_requests_of_one_address(
        self, sites: list[Site]
    ) -> None:
        """The limiter counts in each process, so this is the case that counts most."""

        browser = sites[0].browser()

        codes = {
            (
                await browser.post("/login", data={"email": "x"}, headers=ORIGIN)
            ).status_code
            for _ in range(5_000)
        }

        # Not a valid address: past the limiter, and refused without a statement.
        assert codes == {400}


class TestRole:
    async def test_the_role_of_the_service_may_do_all_an_account_needs(
        self, postgres_url: str, database: PostgresDatabase
    ) -> None:
        name = postgres_url.rpartition("/")[2]

        limited = PostgresDatabase(
            stores.address_of(postgres_url, name, role="aid_api")
        )

        async with open_site(database) as owner:
            await owner.add_source()
            await owner.add_story()

        async with open_site(database, served=limited) as site:
            browser = await site.member()
            user_id = await site.user_id()

            token = site.action_token(
                "feedback",
                "more_like_this",
                "event-1",
                "alpha",
                user_id=user_id,
                delivery_id=await site.add_delivery(user_id),
            )

            codes = [
                (await browser.get("/readyz")).status_code,
                (await browser.post("/feedback", data={"token": token})).status_code,
                (await browser.get("/preferences")).status_code,
                (await browser.get("/api/me/export")).status_code,
                (
                    await browser.post(
                        "/unsubscribe", data={"token": site.unsubscribe_token(user_id)}
                    )
                ).status_code,
                (
                    await browser.post(
                        "/account",
                        data={
                            "csrf": await site.csrf(browser),
                            "action": "delete",
                            "sure": "yes",
                        },
                        headers=ORIGIN,
                    )
                ).status_code,
            ]

            flag = await site.scraper().post(
                "/internal/flags",
                json={"flag": "signup_paused", "value": True},
                headers={"authorization": f"Bearer {settings.OPERATOR_TOKENS[0]}"},
            )

        await limited.close()
        assert codes == [200] * 6
        assert flag.status_code == 200


class TestLifting:
    async def test_a_reader_who_leaves_at_that_moment_is_not_brought_back(
        self, sites: list[Site]
    ) -> None:
        """The lift has read the log before the reader's own wish is in it."""

        reader, operator, other = sites[0], sites[1], sites[2]
        await reader.member()
        user_id = await reader.user_id()
        await suppress(reader, user_id)
        now = await reader.ctx.database.now()
        has_left = asyncio.Event()
        may_commit = asyncio.Event()

        async def leave() -> None:
            async with reader.ctx.database.atomic():
                await account.unsubscribe(reader.ctx, user_id)
                has_left.set()
                await may_commit.wait()

        leaving = asyncio.create_task(leave())
        await has_left.wait()

        lift = asyncio.create_task(
            lifting.lift_suppressions(
                operator.ctx,
                SuppressionReason.HARD_BOUNCE,
                since=now - timedelta(hours=1),
                until=now + timedelta(hours=1),
                actor="operator",
            )
        )

        async with asyncio.timeout(10):
            while not await other.value(  # noqa: ASYNC110  # The server has no event.
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ):
                await asyncio.sleep(0)

        may_commit.set()
        await leaving

        assert await lift == Lifted(addresses=1, readers=0)
        assert await other.value("SELECT status FROM users") == "unsubscribed"
