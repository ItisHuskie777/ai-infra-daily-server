from datetime import timedelta
from urllib.parse import quote

import pytest

from app import keys
from app import settings
from app.models import FeedbackSignal
from app.repositories.system_flags import SystemFlag
from app.web import access
from app.web import context
from app.web import preferences
from tests.web.site import ANN
from tests.web.site import BOB
from tests.web.site import ORIGIN
from tests.web.site import Site

_ONE_CLICK = b"List-Unsubscribe=One-Click"
_FORM = {"content-type": "application/x-www-form-urlencoded"}


async def _reader(site: Site) -> tuple[str, str]:
    """A subscribed reader with one digest: the ids of both."""

    await site.member()
    user_id = await site.user_id()

    return user_id, await site.add_delivery(user_id)


def _multipart(name: str, value: str) -> tuple[bytes, dict[str, str]]:
    body = (
        f'--b\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n--b--\r\n"
    )

    return body.encode(), {"content-type": "multipart/form-data; boundary=b"}


class TestOneClick:
    @pytest.mark.parametrize("is_multipart", [False, True])
    async def test_a_mail_client_posts_without_cookie_or_origin(
        self, site: Site, *, is_multipart: bool
    ) -> None:
        """RFC 8058, section 3.1: the answer must not be a redirect."""

        user_id, _ = await _reader(site)
        await site.add_delivery(user_id, date="2026-12-25", state="queued")

        body, headers = (
            _multipart("List-Unsubscribe", "One-Click")
            if is_multipart
            else (_ONE_CLICK, _FORM)
        )

        answer = await site.browser().post(
            f"/unsubscribe?token={quote(site.unsubscribe_token(user_id))}",
            content=body,
            headers=headers,
        )

        states = await site.store.fetch_all(
            "SELECT state FROM deliveries ORDER BY local_date"
        )

        assert answer.status_code == 200
        assert "set-cookie" not in answer.headers
        assert await site.value("SELECT status FROM users") == "unsubscribed"
        assert [row["state"] for row in states] == ["sent", "cancelled"]

    async def test_it_works_after_the_delivery_is_gone_and_the_key_has_changed(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_id, _ = await _reader(site)
        token = site.unsubscribe_token(user_id)
        await site.store.execute("DELETE FROM deliveries")

        rotated = keys.create_keyrings(
            secret_keys=("a new key of more than 32 characters", *settings.SECRET_KEYS),
            email_hmac_keys=settings.EMAIL_HMAC_KEYS,
        )

        after = Site(
            ctx=context.create_context(
                site.store,
                clock=site.ctx.clock,
                ids=site.ctx.ids,
                keyrings=rotated,
            ),
            store=site.store,
        )

        shown = await after.browser().get("/unsubscribe", params={"token": token})
        answer = await after.browser().post("/unsubscribe", data={"token": token})
        await after.close()

        assert rotated.link[0] != site.ctx.keys.link[0]
        assert (shown.status_code, answer.status_code) == (200, 200)
        assert await site.value("SELECT status FROM users") == "unsubscribed"

    async def test_a_second_use_and_an_unknown_user_get_the_same_answer(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        browser = site.browser()

        answers = [
            await browser.post(
                "/unsubscribe", data={"token": site.unsubscribe_token(name)}
            )
            for name in (user_id, user_id, "nobody")
        ]

        assert {(answer.status_code, answer.text) for answer in answers} == {
            (200, answers[0].text)
        }

        assert (
            await site.value(
                "SELECT count(*) FROM audit_log WHERE action = 'user.unsubscribe'"
            )
            == 1
        )

    async def test_a_changed_token_is_refused(self, site: Site) -> None:
        user_id, _ = await _reader(site)
        token = site.unsubscribe_token(user_id)

        for bad in (token[:-4] + "AAAA", "x", f"{token}.x", "\u00e9"):
            answer = await site.browser().post("/unsubscribe", data={"token": bad})
            assert answer.status_code == 400

        assert await site.value("SELECT status FROM users") == "active"


class TestUnsubscribeWithoutToken:
    async def test_the_page_mails_a_link_that_works(self, site: Site) -> None:
        await _reader(site)
        browser = site.browser()

        await site.ask(browser, "/unsubscribe", ANN)
        token = (await site.mail(ANN)).partition("token=")[2]
        unchanged = await site.value("SELECT status FROM users")
        await browser.post("/unsubscribe", data={"token": token})

        assert unchanged == "active"
        assert await site.value("SELECT status FROM users") == "unsubscribed"

    async def test_it_works_while_sign_up_is_paused(self, site: Site) -> None:
        await _reader(site)

        await site.ctx.system_flags.change(
            SystemFlag.SIGNUP_PAUSED, is_set=True, actor="ops"
        )

        await site.ask(site.browser(), "/unsubscribe", ANN)

        assert "/unsubscribe?token=" in await site.mail(ANN)

    async def test_an_unsubscribed_reader_can_still_log_in_and_delete(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        browser = site.browser()

        await browser.post(
            "/unsubscribe", data={"token": site.unsubscribe_token(user_id)}
        )

        await site.ask(browser, "/login", ANN)
        await site.follow(browser, await site.mail(ANN))
        status = await site.value("SELECT status FROM users")

        await browser.post(
            "/account",
            data={
                "csrf": await site.csrf(browser),
                "action": "delete",
                "sure": "yes",
            },
            headers=ORIGIN,
        )

        # A login is no new consent.
        assert status == "unsubscribed"
        assert await site.value("SELECT status FROM users") == "deleted"


class TestFeedback:
    async def test_more_of_a_story_teaches_topic_words_and_source(
        self, site: Site
    ) -> None:
        user_id, delivery_id = await _reader(site)
        await site.add_story()
        await site.add_source()

        token = site.action_token(
            "feedback",
            "more_like_this",
            "event-1",
            "alpha",
            user_id=user_id,
            delivery_id=delivery_id,
        )

        answer = await site.browser().post("/feedback", data={"token": token})

        user = await site.ctx.users.find_by_id(user_id)
        assert user is not None
        assert answer.status_code == 200
        assert "quantised" in user.interests.keywords_include

        assert list(user.interests.topic_weights.values()) == [
            1 + settings.TOPIC_WEIGHT_STEP
        ]

        assert user.interests_version == 1

        assert (
            await site.value("SELECT weight FROM user_sources")
            == 1 + settings.SOURCE_WEIGHT_STEP_UP
        )

        # What one reader likes is not what the service thinks of the source.
        assert await site.value("SELECT weight FROM sources") == 1

    @pytest.mark.parametrize(
        ("purpose", "path", "scope"),
        [
            ("feedback", "/feedback", ("less_like_this", "event-1", "alpha")),
            ("feedback", "/feedback", ("mute_source", "event-1", "alpha")),
            ("quiz", "/quiz", ("depth", "more")),
        ],
    )
    async def test_a_link_is_applied_once(
        self, site: Site, purpose: str, path: str, scope: tuple[str, ...]
    ) -> None:
        user_id, delivery_id = await _reader(site)
        await site.add_story()
        await site.add_source()

        token = site.action_token(
            "quiz" if purpose == "quiz" else "feedback",
            *scope,
            user_id=user_id,
            delivery_id=delivery_id,
        )

        first = await site.browser().post(path, data={"token": token})
        once = await site.dump()
        second = await site.browser().post(path, data={"token": token})

        assert (first.status_code, second.status_code) == (200, 200)
        assert "Already done" in second.text
        assert await site.dump() == once
        assert len(once["reactions"]) == 1

    async def test_what_a_reader_teaches_stays_within_the_bounds(
        self, site: Site
    ) -> None:
        user_id, delivery_id = await _reader(site)
        await site.add_story()
        words = '","'.join(f"word{number}" for number in range(50))

        await site.store.execute(
            f'UPDATE users SET interests_json = \'{{"keywords_include":["{words}"]}}\''
        )

        token = site.action_token(
            "feedback",
            "more_like_this",
            "event-1",
            "",
            user_id=user_id,
            delivery_id=delivery_id,
        )

        await site.browser().post("/feedback", data={"token": token})

        user = await site.ctx.users.find_by_id(user_id)
        assert user is not None
        assert len(user.interests.keywords_include) == preferences.MAX_ENTRIES
        assert "quantised" in user.interests.keywords_include
        assert "word0" not in user.interests.keywords_include

    async def test_a_forged_and_a_foreign_and_an_unknown_link_look_the_same(
        self, site: Site
    ) -> None:
        user_id, delivery_id = await _reader(site)
        await site.member(BOB)
        bob = await site.user_id(BOB)
        scope = ("mute_source", "event-1", "alpha")

        good = site.action_token(
            "feedback", *scope, user_id=user_id, delivery_id=delivery_id
        )

        tokens = [
            good[:-4] + "AAAA",
            "nonsense",
            site.action_token("feedback", *scope, user_id=bob, delivery_id=delivery_id),
            site.action_token("feedback", *scope, user_id=user_id, delivery_id="no"),
            site.action_token("feedback", *scope, user_id="no", delivery_id="no"),
            site.action_token(
                "quiz", "depth", "more", user_id=user_id, delivery_id=delivery_id
            ),
            site.unsubscribe_token(user_id),
        ]

        before = await site.dump()

        answers = [
            await site.browser().post("/feedback", data={"token": token})
            for token in tokens
        ]

        assert {(answer.status_code, answer.text) for answer in answers} == {
            (400, answers[0].text)
        }

        assert await site.dump() == before

    @pytest.mark.parametrize(
        ("scope", "lifetime", "title"),
        [
            (("mute_source", "event-1", "alpha"), -1, "Link expired"),
            (("mute_source", "event-1", "missing"), 1, "Story not found"),
            (("more_like_this", "missing", "missing"), 1, "Story not found"),
            ((FeedbackSignal.PIN_THREAD.value, "event-1", ""), 1, "Invalid link"),
        ],
    )
    async def test_a_link_that_cannot_be_applied_changes_nothing(
        self, site: Site, scope: tuple[str, ...], lifetime: int, title: str
    ) -> None:
        user_id, delivery_id = await _reader(site)

        token = site.action_token(
            "feedback",
            *scope,
            user_id=user_id,
            delivery_id=delivery_id,
            lifetime=timedelta(days=lifetime),
        )

        before = await site.dump()

        answer = await site.browser().post("/feedback", data={"token": token})

        assert answer.status_code == 400
        assert title in answer.text
        assert await site.dump() == before


class TestReach:
    async def test_an_email_link_gives_no_session_export_or_deletion(
        self, site: Site
    ) -> None:
        user_id, delivery_id = await _reader(site)

        links = {
            "/feedback": site.action_token(
                "feedback",
                "mute_source",
                "event-1",
                "alpha",
                user_id=user_id,
                delivery_id=delivery_id,
            ),
            "/quiz": site.action_token(
                "quiz", "depth", "more", user_id=user_id, delivery_id=delivery_id
            ),
            "/unsubscribe": site.unsubscribe_token(user_id),
        }

        for path, token in links.items():
            browser = site.browser()
            used = await browser.post(path, data={"token": token})

            entered = await browser.post(
                "/confirm", data={"token": token}, headers=ORIGIN
            )

            bearer = {"authorization": f"Bearer {token}"}

            codes = [
                (await browser.request(method, route, headers=bearer)).status_code
                for method, route in (
                    ("GET", "/api/me"),
                    ("GET", "/api/me/export"),
                    ("DELETE", "/api/me"),
                )
            ]

            assert "set-cookie" not in used.headers
            assert access.SESSION_COOKIE not in browser.cookies
            assert entered.status_code == 400
            assert codes == [401, 401, 401]

        assert await site.value("SELECT count(*) FROM users WHERE email = ?", ANN) == 1
