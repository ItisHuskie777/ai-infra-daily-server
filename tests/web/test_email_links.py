from collections.abc import Mapping
from collections.abc import Sequence
from datetime import timedelta
from urllib.parse import quote

import pytest

from app import keys
from app import links
from app import settings
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import FeedbackSignal
from app.models import QuizQuestion
from app.models import ReaderLanguage
from app.repositories.system_flags import SystemFlag
from app.web import access
from app.web import context
from app.web import preferences
from app.web import story_names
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
            operated=site.operated,
        )

        shown = await after.browser().get("/unsubscribe", params={"token": token})
        answer = await after.browser().post("/unsubscribe", data={"token": token})
        await after.close()

        assert rotated.link[0] != site.ctx.keys.link[0]
        assert (shown.status_code, answer.status_code) == (200, 200)
        assert await site.value("SELECT status FROM users") == "unsubscribed"

    async def test_a_second_use_gets_the_same_answer(self, site: Site) -> None:
        user_id, _ = await _reader(site)
        browser = site.browser()

        answers = [
            await browser.post(
                "/unsubscribe", data={"token": site.unsubscribe_token(user_id)}
            )
            for _ in range(2)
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
    async def test_more_of_a_story_teaches_its_topic_and_its_source(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        await site.add_story()
        await site.add_source()

        token = site.feedback_token(FeedbackSignal.MORE_LIKE_THIS, user_id=user_id)

        answer = await site.browser().post("/feedback", data={"token": token})

        user = await site.ctx.users.find_by_id(user_id)
        assert user is not None
        assert answer.status_code == 200
        # The lists of words are the reader's own.
        assert user.interests.keywords_include == ()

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
        ("path", "signal"),
        [
            ("/feedback", FeedbackSignal.LESS_LIKE_THIS),
            ("/feedback", FeedbackSignal.MUTE_SOURCE),
            ("/quiz", None),
        ],
    )
    async def test_a_link_is_applied_once(
        self, site: Site, path: str, signal: FeedbackSignal | None
    ) -> None:
        user_id, _ = await _reader(site)
        await site.add_story()
        await site.add_source()

        token = (
            site.quiz_token(QuizQuestion.LENGTH, "more", user_id=user_id)
            if signal is None
            else site.feedback_token(signal, user_id=user_id)
        )

        first = await site.browser().post(path, data={"token": token})
        once = await site.dump()
        second = await site.browser().post(path, data={"token": token})

        assert (first.status_code, second.status_code) == (200, 200)
        assert "Already done" in second.text
        assert await site.dump() == once
        assert len(once["reactions"]) == 1

    @pytest.mark.parametrize(
        ("signal", "bound"),
        [
            (FeedbackSignal.MORE_LIKE_THIS, SOURCE_WEIGHT_MAX),
            (FeedbackSignal.LESS_LIKE_THIS, SOURCE_WEIGHT_MIN),
        ],
    )
    async def test_every_weight_that_clicks_reach_can_be_saved_on_the_page(
        self, site: Site, signal: FeedbackSignal, bound: float
    ) -> None:
        """The page refuses a weight out of bounds, and one without a choice of its own
        would be changed by a reader who only wanted another hour."""

        reader = await site.member()
        user_id = await site.user_id()
        await site.add_story()
        await site.add_source()
        weights: list[object] = []

        for day in range(1, 19):
            date = f"2026-12-{day:02}"
            await site.add_delivery(user_id, date=date)
            token = site.feedback_token(signal, user_id=user_id, date=date)
            await site.browser().post("/feedback", data={"token": token})
            weights.append(await site.value("SELECT weight FROM user_sources"))

            saved = await reader.post(
                "/preferences", data=await site.form(reader), headers=ORIGIN
            )

            assert saved.headers.get("location") == "/preferences?saved=1"
            assert await site.value("SELECT weight FROM user_sources") == weights[-1]

        assert weights[-1] == bound
        # Enough clicks to pass the bound, had nothing held them.
        assert weights.count(bound) > 1

    async def test_what_a_reader_teaches_stays_within_the_bounds(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        await site.add_story()
        words = '","'.join(f"word{number}" for number in range(50))

        await site.store.execute(
            f'UPDATE users SET interests_json = \'{{"keywords_include":["{words}"]}}\''
        )

        token = site.feedback_token(
            FeedbackSignal.MORE_LIKE_THIS, source_id=None, user_id=user_id
        )

        await site.browser().post("/feedback", data={"token": token})

        user = await site.ctx.users.find_by_id(user_id)
        assert user is not None
        assert len(user.interests.keywords_include) == preferences.MAX_ENTRIES

    async def test_a_forged_and_a_foreign_and_an_unknown_link_look_the_same(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        await site.member(BOB)
        bob = await site.user_id(BOB)
        mute = FeedbackSignal.MUTE_SOURCE
        good = site.feedback_token(mute, user_id=user_id)

        tokens = [
            good[:-4] + "AAAA",
            "nonsense",
            # Neither has a delivery of that day.
            site.feedback_token(mute, user_id=bob),
            site.feedback_token(mute, user_id=user_id, date="2026-12-01"),
            site.feedback_token(mute, user_id="no"),
            site.quiz_token(QuizQuestion.LENGTH, "more", user_id=user_id),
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
        ("signal", "source_id", "lifetime", "title"),
        [
            (FeedbackSignal.MUTE_SOURCE, "alpha", -1, "Link expired"),
            (FeedbackSignal.MUTE_SOURCE, "gone", 1, "Story not found"),
            (FeedbackSignal.MORE_LIKE_THIS, "gone", 1, "Story not found"),
        ],
    )
    async def test_a_link_that_cannot_be_applied_changes_nothing(
        self,
        site: Site,
        signal: FeedbackSignal,
        source_id: str,
        *,
        lifetime: int,
        title: str,
    ) -> None:
        user_id, _ = await _reader(site)

        token = site.feedback_token(
            signal,
            "gone",
            source_id,
            user_id=user_id,
            lifetime=timedelta(days=lifetime),
        )

        before = await site.dump()

        answer = await site.browser().post("/feedback", data={"token": token})

        assert answer.status_code == 400
        assert title in answer.text
        assert await site.dump() == before

    async def test_the_page_names_the_story_before_anything_is_pressed(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        await site.add_story()
        token = site.feedback_token(FeedbackSignal.LESS_LIKE_THIS, user_id=user_id)

        page = (await site.browser().get("/feedback", params={"token": token})).text

        assert "Quantised inference arrives" in page
        assert '<button type="submit">Less like this</button>' in page

    @pytest.mark.parametrize(
        ("question", "answer", "shown", "noted"),
        [
            (QuizQuestion.LENGTH, "less", "Too long", "now on: Short."),
            (QuizQuestion.TOPICS, "agents", "Agents", "More on this topic"),
            (QuizQuestion.FEWER_TOPICS, "agents", "Agents", "Less on this topic"),
        ],
    )
    async def test_the_pages_of_a_question_name_the_answer_and_its_effect(
        self, site: Site, question: QuizQuestion, answer: str, shown: str, noted: str
    ) -> None:
        user_id, _ = await _reader(site)
        token = site.quiz_token(question, answer, user_id=user_id)
        browser = site.browser()

        asked = await browser.get("/quiz", params={"token": token})
        saved = await browser.post("/quiz", data={"token": token})

        assert f"Your answer: {shown}" in asked.text
        assert noted in saved.text

    async def test_a_scanner_that_opens_every_link_costs_one_look_at_each_story(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Some thirty links in every email, and mail gateways open them all."""

        user_id, _ = await _reader(site)
        await site.add_story()

        given = [
            (
                "/feedback",
                site.feedback_token(FeedbackSignal.MORE_LIKE_THIS, user_id=user_id),
            ),
            (
                "/feedback",
                site.feedback_token(FeedbackSignal.LESS_LIKE_THIS, user_id=user_id),
            ),
            ("/quiz", site.quiz_token(QuizQuestion.LENGTH, "less", user_id=user_id)),
            ("/unsubscribe", site.unsubscribe_token(user_id)),
        ]

        browser = site.browser()
        asked: list[str] = []
        fetch_one = site.ctx.database.fetch_one

        async def counted(
            sql: str, params: Sequence[object] = ()
        ) -> Mapping[str, object] | None:
            asked.append(sql)

            return await fetch_one(sql, params)

        monkeypatch.setattr(site.ctx.database, "fetch_one", counted)

        pages = [
            await browser.get(
                path,
                params={"token": links.with_language(token, ReaderLanguage.ZH)},
            )
            for path, token in given
        ]

        assert [page.status_code for page in pages] == [200] * 4
        assert all('<html lang="zh">' in page.text for page in pages)
        assert len(asked) == 1
        assert "event_summaries" in asked[0]

    async def test_a_headline_is_kept_for_a_minute_and_no_longer(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1_000.0
        monkeypatch.setattr(story_names.time, "monotonic", lambda: now)
        monkeypatch.setattr(story_names, "_MAX_KEPT", 2)
        await site.add_story()
        names = story_names.StoryNames(site.ctx)

        first = await names.find("event-1")
        await site.store.execute("DELETE FROM event_summaries")
        kept = await names.find("event-1")
        now += 61
        gone = await names.find("event-1")

        for event_id in ("event-2", "event-3", "event-4"):
            assert await names.find(event_id) is None

        assert first == kept == ("Quantised inference arrives", "en")
        assert gone is None
        assert set(names._kept) == {"event-3", "event-4"}

    async def test_the_button_works_with_the_link_as_it_is_in_the_email(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)
        token = links.with_language(site.unsubscribe_token(user_id), ReaderLanguage.ZH)
        browser = site.browser()

        page = await browser.get("/unsubscribe", params={"token": token})
        assert f'value="{token}"' in page.text
        done = await browser.post("/unsubscribe", data={"token": token})

        assert '<html lang="zh">' in done.text
        assert await site.value("SELECT status FROM users") == "unsubscribed"

    async def test_a_link_opens_in_the_language_of_the_reader(self, site: Site) -> None:
        user_id, _ = await _reader(site)
        await site.add_story()
        await site.store.execute("UPDATE users SET language = 'zh'")
        token = site.feedback_token(FeedbackSignal.MORE_LIKE_THIS, user_id=user_id)

        page = (await site.browser().get("/feedback", params={"token": token})).text

        assert '<html lang="zh">' in page
        assert "多看这类内容" in page


class TestReach:
    async def test_an_email_link_gives_no_session_export_or_deletion(
        self, site: Site
    ) -> None:
        user_id, _ = await _reader(site)

        links = {
            "/feedback": site.feedback_token(
                FeedbackSignal.MUTE_SOURCE, user_id=user_id
            ),
            "/quiz": site.quiz_token(QuizQuestion.LENGTH, "more", user_id=user_id),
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
