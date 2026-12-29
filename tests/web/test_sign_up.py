import hashlib
import json
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from html import unescape
from typing import override

import httpx
import pytest

from app import keys
from app import mail_budgets
from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.database import Params
from app.adapters.database import Row
from app.mail_budgets import MailBudget
from app.repositories.suppressions import SuppressionReason
from app.repositories.system_flags import SystemFlag
from app.web import access
from app.web import account
from app.web import account_mail
from app.web import privacy
from tests.fakes.database import FaultyDatabase
from tests.instrumentation import logs
from tests.web.site import ANN
from tests.web.site import BOB
from tests.web.site import CONSENT
from tests.web.site import CONSENT_VERSION
from tests.web.site import ORIGIN
from tests.web.site import Site
from tests.web.site import open_site
from tests.web.watch import Lines

_STATES = ("unknown", "pending", "active", "unsubscribed", "suspended", "suppressed")


class StatementLog(FaultyDatabase):
    """Keeps the text of every statement."""

    def __init__(self, inner: ImplementsDatabase) -> None:
        super().__init__(inner)
        self.statements: list[str] = []

    @override
    async def execute(self, sql: str, params: Params = ()) -> int:
        self.statements.append(sql)

        return await super().execute(sql, params)

    @override
    async def execute_returning(self, sql: str, params: Params = ()) -> list[Row]:
        self.statements.append(sql)

        return await super().execute_returning(sql, params)

    @override
    async def fetch_one(self, sql: str, params: Params = ()) -> Row | None:
        self.statements.append(sql)

        return await super().fetch_one(sql, params)


async def _mails_of(site: Site, kind: str) -> int:
    found = await site.value("SELECT count(*) FROM outbox WHERE kind = ?", kind)

    return int(str(found))


async def _log_out(site: Site, browser: httpx.AsyncClient) -> None:
    await browser.post(
        "/logout", data={"csrf": await site.csrf(browser)}, headers=ORIGIN
    )

    assert access.SESSION_COOKIE not in browser.cookies


async def _with_every_state(site: Site) -> None:
    """One address for each state an address can be in, named after it."""

    for state in _STATES[1:]:
        status = "active" if state == "suppressed" else state
        email = f"{state}@example.org"

        await site.ctx.users.add_pending(
            state, email=email, timezone="UTC", delivery_hour=8, jitter_slot=0
        )

        await site.store.execute(
            "UPDATE users SET status = ? WHERE id = ?", (status, state)
        )

    await site.ctx.suppressions.add(
        # Under the older key: a lookup tries all of them.
        keys.mac(site.ctx.keys.email[1], "suppressed@example.org"),
        SuppressionReason.COMPLAINT,
    )


class TestSignUp:
    async def test_a_confirmed_sign_up_makes_an_active_user_with_a_consent(
        self, site: Site
    ) -> None:
        browser = site.browser()

        asked = await site.ask(browser, "/signup", "Ann@Example.org")
        pending = await site.value("SELECT status FROM users")
        opened = await browser.get(await site.mail(ANN))
        entered = await site.follow(browser, await site.mail(ANN))

        consent = await site.store.fetch_one("SELECT * FROM consents")
        assert (asked.status_code, asked.headers["location"]) == (303, "/signup/sent")
        assert pending == "pending"
        assert ANN in opened.text
        assert CONSENT in unescape(opened.text)
        assert ">Subscribe</button>" in opened.text
        assert entered.headers["location"] == "/preferences"
        assert await site.value("SELECT status FROM users") == "active"
        assert consent is not None
        assert consent["text_version"] == CONSENT_VERSION
        assert consent["ip"] == "203.0.113.7"
        assert consent["confirmed_at"] is not None

    async def test_the_consent_text_has_the_version_it_is_stored_with(self) -> None:
        """A changed text needs a new version; then change both values here."""

        digest = hashlib.sha256(CONSENT.encode()).hexdigest()

        assert (CONSENT_VERSION, digest[:12]) == (
            "2026-12-29",
            "efd1c4205fe5",
        )

    async def test_who_was_signed_up_by_a_stranger_agrees_for_themselves(
        self, site: Site
    ) -> None:
        await site.ask(site.browser(peer="198.51.100.9"), "/signup", BOB)
        assert await site.value("SELECT count(*) FROM consents") == 0

        bob = site.browser(peer="192.0.2.44")
        await site.ask(bob, "/login", BOB)
        link = await site.mail(BOB)
        assert CONSENT in unescape((await bob.get(link)).text)
        await site.follow(bob, link)

        assert await site.value("SELECT ip FROM consents") == "192.0.2.44"

    @pytest.mark.parametrize("consent", ["", "2026-12", "yes"])
    async def test_without_the_current_text_nobody_is_subscribed(
        self, site: Site, consent: str
    ) -> None:
        browser = site.browser()
        await site.ask(browser, "/signup", ANN)
        link = await site.mail(ANN)

        answer = await browser.post(
            "/confirm",
            data={"token": link.partition("token=")[2], "consent": consent},
            headers=ORIGIN,
        )

        assert CONSENT in unescape(answer.text)
        assert await site.value("SELECT status FROM users") == "pending"
        assert await site.value("SELECT count(*) FROM sessions") == 0
        assert (await site.follow(browser, link)).status_code == 303

    async def test_a_scanner_that_opens_the_link_subscribes_nobody(
        self, site: Site
    ) -> None:
        browser = site.browser()
        await site.ask(browser, "/signup", ANN)
        link = await site.mail(ANN)
        before = await site.dump()

        for client in (site.browser(peer="192.0.2.99"), browser):
            for method in ("GET", "HEAD"):
                await client.request(method, link)

        assert await site.dump() == before
        assert (await site.follow(browser, link)).status_code == 303

    @pytest.mark.parametrize(
        ("email", "status"),
        [("not an address", 400), ("eve@elsewhere.example", 400), ("", 400)],
    )
    async def test_a_bad_or_foreign_address_is_told_so_and_stores_nothing(
        self, site: Site, email: str, status: int
    ) -> None:
        answer = await site.ask(site.browser(), "/signup", email)

        assert answer.status_code == status
        assert 'role="alert"' in answer.text
        assert await site.value("SELECT count(*) FROM users") == 0

    async def test_a_star_opens_sign_up_to_every_domain(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_ALLOWED_DOMAINS", ("*",))

        answer = await site.ask(site.browser(), "/signup", "eve@elsewhere.example")

        assert answer.status_code == 303

    async def test_while_sign_up_is_paused_nobody_is_added_and_login_works(
        self, site: Site
    ) -> None:
        await site.member(BOB)

        await site.ctx.system_flags.change(
            SystemFlag.SIGNUP_PAUSED, is_set=True, actor="ops"
        )

        assert (await site.ask(site.browser(), "/signup", ANN)).status_code == 503
        assert (await site.ask(site.browser(), "/login", BOB)).status_code == 303
        assert await site.value("SELECT count(*) FROM users") == 1

    async def test_while_sign_up_is_paused_no_page_sends_a_confirmation(
        self, site: Site
    ) -> None:
        """A flood of invented addresses would go on by way of the login page."""

        await site.ask(site.browser(), "/signup", ANN)
        await site.member(BOB)

        await site.ctx.system_flags.change(
            SystemFlag.SIGNUP_PAUSED, is_set=True, actor="ops"
        )

        before = await _mails_of(site, "confirm")
        logins = await _mails_of(site, "login")
        pending = await site.ask(site.browser(), "/login", ANN)
        member = await site.ask(site.browser(), "/login", BOB)

        assert await _mails_of(site, "confirm") == before
        assert await _mails_of(site, "login") == logins + 1
        assert (pending.status_code, pending.text) == (member.status_code, member.text)

    async def test_an_unsubscribed_reader_can_start_again_with_a_new_consent(
        self, site: Site
    ) -> None:
        await site.member()
        await site.store.execute("UPDATE users SET status = 'unsubscribed'")

        await site.member()

        assert await site.value("SELECT status FROM users") == "active"
        assert await site.value("SELECT count(*) FROM consents") == 2


class TestEqualAnswers:
    @pytest.mark.parametrize("path", ["/signup", "/login", "/unsubscribe"])
    async def test_every_address_gets_the_same_answer_for_the_same_work(
        self, store: ImplementsDatabase, path: str
    ) -> None:
        """The work is the list of statements: equal texts in an equal order, inside
        one transaction that writes. The timing is measured by
        `scripts/measure_equal_answers.py`."""

        watched = StatementLog(store)

        async with open_site(watched) as site:
            await _with_every_state(site)
            seen: set[tuple[object, ...]] = set()

            for state in _STATES:
                watched.statements.clear()
                answer = await site.ask(site.browser(), path, f"{state}@example.org")

                seen.add(
                    (
                        answer.status_code,
                        answer.text,
                        answer.headers.get("location"),
                        len(answer.headers.get("set-cookie", "")),
                        tuple(watched.statements),
                    )
                )

        assert len(seen) == 1

    @pytest.mark.parametrize("is_paused", [False, True])
    @pytest.mark.parametrize("path", ["/signup", "/login", "/unsubscribe"])
    async def test_a_spent_budget_gives_every_address_one_answer_and_no_mail(
        self,
        store: ImplementsDatabase,
        monkeypatch: pytest.MonkeyPatch,
        path: str,
        *,
        is_paused: bool,
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 1)
        watched = StatementLog(store)

        async with open_site(watched) as site:
            await _with_every_state(site)

            for budget in MailBudget:
                await site.ctx.rate_limits.add(
                    keys.mac(
                        site.ctx.keys.rate_limit[0],
                        mail_budgets.bucket(*mail_budgets.of_all_mail(budget)),
                    ),
                    window=datetime.now(UTC).replace(minute=0, second=0, microsecond=0),
                    amount=1,
                )

            await site.ctx.system_flags.change(
                SystemFlag.SIGNUP_PAUSED, is_set=is_paused, actor="ops"
            )

            seen: set[tuple[object, ...]] = set()

            for state in _STATES:
                watched.statements.clear()
                answer = await site.ask(site.browser(), path, f"{state}@example.org")

                seen.add(
                    (
                        answer.status_code,
                        answer.text,
                        answer.headers.get("set-cookie"),
                        tuple(watched.statements),
                    )
                )

            mails = await site.value("SELECT count(*) FROM outbox")

        assert len(seen) == 1
        assert next(iter(seen))[0] in {429, 503}
        assert mails == 0

    async def test_a_login_says_nothing_of_the_spent_budget_of_sign_ups(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only an address that never confirmed needs that budget for a login."""

        await _with_every_state(site)
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 1)
        await site.ask(site.browser(), "/signup", ANN)

        answers = [
            await site.ask(site.browser(), "/login", f"{state}@example.org")
            for state in ("unknown", "pending", "active")
        ]

        assert [answer.status_code for answer in answers] == [303, 303, 303]
        assert len({answer.text for answer in answers}) == 1

    async def test_a_login_that_the_spent_budget_of_sign_ups_stops_leaves_no_trace(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The link that the address got before still works, and the automatic pause
        takes the count for mails that were sent."""

        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 1)
        await site.ask(site.browser(), "/signup", ANN)
        links = await site.store.fetch_all("SELECT token_hash FROM login_tokens")

        await site.ask(site.browser(), "/login", ANN)

        budgets = mail_budgets.buckets_of_all_mail(site.ctx.keys.rate_limit)
        hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)

        counts = [
            await site.ctx.rate_limits.find(name, window=hour) for name in budgets
        ]

        assert await _mails_of(site, "confirm") == 1
        assert sum(counts) == 1

        assert (
            await site.store.fetch_all("SELECT token_hash FROM login_tokens") == links
        )

    async def test_the_page_tells_everybody_why_a_mail_may_not_come(
        self, site: Site
    ) -> None:
        await _with_every_state(site)
        browser = site.browser()
        await site.ask(browser, "/login", "suppressed@example.org")

        page = await browser.get("/signup/sent")

        assert await site.value("SELECT count(*) FROM outbox") == 0
        assert "reported one as spam" in page.text
        assert f"mailto:{settings.SUPPORT_EMAIL}" in page.text

    @pytest.mark.parametrize(
        ("path", "mailed"),
        [
            (
                "/signup",
                {
                    # An unknown address becomes a pending user, who has to confirm.
                    "unknown": "confirm",
                    "pending": "confirm",
                    "active": "login",
                    "unsubscribed": "confirm",
                },
            ),
            (
                "/login",
                {"pending": "confirm", "active": "login", "unsubscribed": "login"},
            ),
            ("/unsubscribe", {"active": "unsubscribe"}),
        ],
    )
    async def test_only_an_address_that_may_get_mail_gets_it(
        self, site: Site, path: str, mailed: dict[str, str]
    ) -> None:
        await _with_every_state(site)

        for state in _STATES:
            await site.ask(site.browser(), path, f"{state}@example.org")

        rows = await site.store.fetch_all("SELECT email, kind FROM outbox")
        found = {str(row["email"]).partition("@")[0]: row["kind"] for row in rows}
        assert found == mailed

        assert await site.value("SELECT count(*) FROM login_tokens") == (
            0 if path == "/unsubscribe" else len(mailed)
        )


class TestLimits:
    async def test_the_fourth_mail_of_an_hour_to_one_address_is_dropped_in_silence(
        self, site: Site
    ) -> None:
        answers = [await site.ask(site.browser(), "/signup", ANN) for _ in range(5)]

        assert {answer.status_code for answer in answers} == {303}
        assert await site.value("SELECT count(*) FROM outbox") == 3

    async def test_what_follows_a_plus_sign_gives_nobody_more_mails(
        self, site: Site
    ) -> None:
        answers = [
            await site.ask(
                site.browser(peer=f"198.51.100.{number}"),
                "/signup",
                f"ann+{number}@example.org",
            )
            for number in range(settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY + 5)
        ]

        assert {answer.status_code for answer in answers} == {303}

        assert await site.value("SELECT count(*) FROM outbox") == (
            settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY
        )

        await site.ask(site.browser(), "/signup", "+ann@example.org")
        await site.ask(site.browser(), "/signup", BOB)

        assert await site.value("SELECT count(*) FROM outbox") == (
            settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY + 2
        )

    async def test_a_dropped_request_leaves_the_last_link_working(
        self, site: Site
    ) -> None:
        """Otherwise anyone could keep a reader out by asking in their name."""

        browser = site.browser()

        for _ in range(3):
            await site.ask(browser, "/signup", ANN)

        await site.ask(site.browser(), "/signup", ANN)
        await site.ask(browser, "/login", ANN)

        entered = await site.follow(browser, await site.mail(ANN))
        assert entered.headers["location"] == "/preferences"

    async def test_a_stranger_uses_up_neither_the_mails_nor_the_link_of_a_member(
        self, site: Site
    ) -> None:
        await site.member(ANN)
        elsewhere = site.browser(peer="192.0.2.44")
        await site.ask(elsewhere, "/login", ANN)
        link = await site.mail(ANN)

        for path in ("/login", "/unsubscribe", "/signup"):
            for _ in range(5):
                await site.ask(site.browser(peer="198.51.100.9"), path, ANN)

        assert (await site.follow(elsewhere, link)).status_code == 303

        for path, kind in (("/login", "login"), ("/unsubscribe", "unsubscribe")):
            before = await _mails_of(site, kind)
            await site.ask(site.browser(peer="192.0.2.45"), path, ANN)
            assert await _mails_of(site, kind) == before + 1

    async def test_a_day_has_a_limit_for_one_address_over_all_clients(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_ADDRESS_PER_DAY", 4)
        member = await site.member(ANN)
        sent = await _mails_of(site, "login")

        for number in range(8):
            await site.ask(site.browser(peer=f"198.51.100.{number}"), "/login", ANN)

        assert await _mails_of(site, "login") == sent + 4

        # The browser of the member has proved that it is theirs.
        await site.ask(member, "/login", ANN)
        assert await _mails_of(site, "login") == sent + 5

    async def test_the_proof_of_a_browser_is_for_one_address_only(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_ADDRESS_PER_HOUR", 1)
        await site.member(ANN)
        bob = await site.member(BOB)
        cookie = bob.cookies[access.KNOWN_BROWSER_COOKIE]

        for _ in range(3):
            await site.ask(bob, "/login", ANN)

        assert BOB not in cookie
        assert await _mails_of(site, "login") == 1

    async def test_an_old_browser_uses_up_only_its_own_mails_and_those_of_a_stranger(
        self, site: Site
    ) -> None:
        """Its proof outlives the logout: that is when a reader needs it."""

        old = await site.member(ANN)
        await _log_out(site, old)
        own = site.browser(peer="192.0.2.1")
        await site.ask(own, "/login", ANN)
        await site.follow(own, await site.mail(ANN))
        before = await _mails_of(site, "login")

        for _ in range(10):
            await site.ask(old, "/login", ANN)

        # Three of its own, and then the three any client gets.
        assert await _mails_of(site, "login") == before + 6

        await site.ask(own, "/login", ANN)
        await site.ask(site.browser(peer="192.0.2.77"), "/login", ANN)
        assert await _mails_of(site, "login") == before + 8

    async def test_the_first_hour_of_a_day_counts_no_mail_twice(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            account_mail, "_hour", lambda _: datetime(2027, 1, 1, tzinfo=UTC)
        )

        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_ADDRESS_PER_DAY", 3)
        member = await site.member(ANN)
        before = await _mails_of(site, "login")

        for _ in range(3):
            await site.ask(member, "/login", ANN)

        # None of them is counted as one of a stranger.
        for _ in range(3):
            await site.ask(site.browser(peer="198.51.100.9"), "/login", ANN)

        assert await _mails_of(site, "login") == before + 6

    async def test_a_browser_whose_mails_are_spent_is_a_stranger_like_any_other(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_ADDRESS_PER_DAY", 4)
        member = await site.member(ANN)

        for number in range(6):
            await site.ask(site.browser(peer=f"198.51.100.{number}"), "/login", ANN)

        before = await _mails_of(site, "login")

        for _ in range(8):
            await site.ask(member, "/login", ANN)

        assert before == 4

        assert await _mails_of(site, "login") == (
            before + settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR
        )

    async def test_the_proof_ends_with_the_account_and_nothing_tells(
        self, store: ImplementsDatabase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The client is over this limit all the time, for which strangers are refused.
        monkeypatch.setattr(settings, "SIGNUP_ADDRESSES_PER_IP_PER_HOUR", 1)
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_ADDRESS_PER_HOUR", 1)
        watched = StatementLog(store)

        async with open_site(watched) as site:
            old = await site.member(ANN)
            await _log_out(site, old)

            for number in range(2):
                await site.ask(site.browser(), "/login", f"reader{number}@example.org")

            seen: list[tuple[object, ...]] = []
            mails: list[int] = []

            async def ask_with_the_old_browser() -> None:
                watched.statements.clear()
                answer = await site.ask(old, "/login", ANN)

                seen.append((answer.status_code, answer.text, *watched.statements))
                mails.append(await _mails_of(site, "login"))

            await ask_with_the_old_browser()
            await account.delete(site.ctx, await site.user_id())
            await ask_with_the_old_browser()

            # The same address, and another account: the hour of a stranger is spent.
            await site.ctx.users.add_pending(
                "new", email=ANN, timezone="UTC", delivery_hour=8, jitter_slot=0
            )

            await site.ctx.users.activate("new")
            await ask_with_the_old_browser()

        assert len(set(seen)) == 1
        assert mails == [1, 0, 0]

    async def test_all_browsers_of_one_address_have_a_limit_together(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A reader can log in again and again for new proofs."""

        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_ADDRESS_PER_DAY", 3)
        browser = await site.member(ANN)

        for _ in range(6):
            await site.ask(browser, "/login", ANN)
            entered = await site.follow(browser, await site.mail(ANN))
            assert entered.headers["location"] == "/preferences"

        # Three with a proof, three as a stranger.
        await site.ask(browser, "/login", ANN)
        assert await _mails_of(site, "login") == 6

    async def test_repeats_of_one_client_do_not_use_up_the_day_of_the_address(
        self, site: Site
    ) -> None:
        await site.member(ANN)
        stranger = site.browser(peer="198.51.100.9")

        for _ in range(settings.SIGNUP_MAILS_PER_ADDRESS_PER_DAY + 5):
            await site.ask(stranger, "/login", ANN)

        await site.ask(site.browser(peer="192.0.2.45"), "/login", ANN)

        assert await _mails_of(site, "login") == (
            settings.SIGNUP_MAILS_PER_ADDRESS_PER_HOUR + 1
        )

    async def test_a_client_with_many_addresses_is_refused_whatever_they_are(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _with_every_state(site)
        monkeypatch.setattr(settings, "SIGNUP_ADDRESSES_PER_IP_PER_HOUR", 2)
        crowd = site.browser(peer="198.51.100.9")

        for number in range(2):
            answer = await site.ask(crowd, "/login", f"reader{number}@example.org")
            assert answer.status_code == 303

        for state in _STATES:
            answer = await site.ask(crowd, "/login", f"{state}@example.org")
            assert answer.status_code == 429

        assert await _mails_of(site, "login") == 0
        answer = await site.ask(site.browser(), "/login", "active@example.org")
        assert answer.status_code == 303
        assert await _mails_of(site, "login") == 1

    async def test_a_flood_of_sign_ups_leaves_the_mail_of_members_alone(
        self,
        site: Site,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 2)
        await site.member()

        for number in range(3):
            address = f"reader{number}@example.org"

            # The member had one of the two mails.
            for path, status in (
                ("/signup", 303 if number < 1 else 429),
                ("/login", 303),
            ):
                answer = await site.ask(site.browser(), path, address)
                assert answer.status_code == status

        assert await _mails_of(site, "confirm") == 2

        assert logs.interface_records(
            caplog, "Hourly limit of account mail reached."
        ) == [{"budget": "sign_up", "limit": 2}]

        await site.ask(site.browser(), "/login", ANN)
        await site.ask(site.browser(), "/unsubscribe", ANN)
        assert await _mails_of(site, "login") == 1
        assert await _mails_of(site, "unsubscribe") == 1

    async def test_a_flood_of_logins_leaves_the_browsers_of_members_alone(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        member = await site.member(ANN)
        await _with_every_state(site)
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 1)
        await site.ask(site.browser(), "/login", "active@example.org")

        refused = await site.ask(site.browser(), "/login", ANN)
        assert refused.status_code == 429
        dropped = await _mails_of(site, "login")
        await site.ask(member, "/login", ANN)

        assert (dropped, await _mails_of(site, "login")) == (1, 2)

    async def test_unknown_addresses_do_not_use_up_the_limit_of_all_mail(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_MAILS_PER_HOUR", 1)

        for number in range(3):
            await site.ask(site.browser(), "/login", f"nobody{number}@example.org")

        await site.ask(site.browser(), "/signup", ANN)

        assert await site.value("SELECT count(*) FROM outbox") == 1

    async def test_a_client_over_its_limit_is_refused_before_the_database(
        self, store: ImplementsDatabase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "SIGNUP_REQUESTS_PER_IP_PER_HOUR", 2)
        watched = StatementLog(store)

        async with open_site(watched) as site:
            browser = site.browser()
            await site.ask(browser, "/login", ANN)
            await site.ask(browser, "/unsubscribe", ANN)
            watched.statements.clear()

            answers = [
                await site.ask(browser, path, ANN)
                for path in ("/signup", "/login", "/unsubscribe")
            ]

        assert [answer.status_code for answer in answers] == [429] * 3
        assert answers[0].headers["retry-after"] == "3600"
        assert watched.statements == []

    async def test_the_buckets_hold_no_address(self, site: Site) -> None:
        await site.ask(site.browser(), "/signup", ANN)

        rows = await site.store.fetch_all("SELECT bucket_hmac FROM rate_limits")

        assert len(rows) == 4
        assert all(len(str(row["bucket_hmac"])) == 64 for row in rows)


class TestLog:
    async def test_an_address_is_a_keyed_hash_and_every_record_has_the_request_id(
        self, site: Site, log: Lines
    ) -> None:
        answer = await site.ask(site.browser(), "/signup", ANN)

        records = [json.loads(line) for line in log.lines if '"app.' in line]

        asked = [
            entry for entry in records if entry["message"] == "Account mail requested."
        ]

        assert asked[0]["address_hash"] == privacy.pseudonym(site.ctx.keys, ANN)
        assert _ids(records) == {answer.headers["x-request-id"]}

    async def test_an_unexpected_error_is_a_page_without_values(
        self, store: ImplementsDatabase, log: Lines, caplog: pytest.LogCaptureFixture
    ) -> None:
        faulty = FaultyDatabase(store)

        async with open_site(faulty) as site:
            faulty.fail_at(1)
            answer = await site.ask(site.browser(), "/signup", ANN)

        assert answer.status_code == 500
        assert "Something went wrong" in answer.text
        assert answer.headers["x-frame-options"] == "DENY"

        assert (
            logs.interface_record(caplog, "Request failed.")["error"] == "InjectedFault"
        )

        assert "write 1 failed" not in "\n".join(log.lines)


def _ids(records: Sequence[dict[str, object]]) -> set[object]:
    return {record["request_id"] for record in records if "request_id" in record}


async def test_origin_is_needed(site: Site) -> None:
    for headers in ({}, {"origin": "null"}, {"origin": "https://evil.example"}):
        for path in ("/signup", "/login", "/unsubscribe", "/confirm"):
            answer = await site.browser().post(
                path, data={"email": ANN}, headers=headers
            )

            assert answer.status_code == 403

    assert ORIGIN["origin"] == settings.PUBLIC_BASE_URL
    assert await site.value("SELECT count(*) FROM users") == 0
