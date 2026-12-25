"""A state model of an email link (fresh, applied, expired) exercised through the
real routes (FR7.2, FR7.2b), with boundary values at the expiry and a property for
HTML escaping on the confirm page.

The digest and its tokens come from a real pipeline run over fakes, and the quiz
links are read out of the email that run sent, so the tests follow the same path as
the owner's click. Every refused request is checked against a dump of the tables: a
refusal must change nothing.
"""

import html
import re
from datetime import timedelta
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import httpx
import pytest
from hypothesis import example
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from app import settings
from app.models import RunStatus
from app.pipeline import feedback_token
from app.result import is_error
from tests.api.conftest import dump
from tests.fakes.api import api_client
from tests.fakes.world import World
from tests.fakes.world import build_world

_HREF = re.compile(r'href="([^"]+)"')
_HIDDEN = re.compile(r'<input type="hidden" name="([^"]*)" value="([^"]*)">')


class Sent:
    """What one sent digest gives a test to click on."""

    def __init__(
        self, digest_id: str, event_id: str, source_id: str, item_id: str
    ) -> None:
        self.digest_id = digest_id
        self.event_id = event_id
        self.source_id = source_id
        self.item_id = item_id

    def token(self, scope: str, *, valid_for: timedelta, world: World) -> str:
        return feedback_token.sign(
            settings.FEEDBACK_SECRET,
            digest_id=self.digest_id,
            expires_at=world.clock.now() + valid_for,
            scope=scope,
        )

    def feedback_form(
        self, world: World, signal: str, *, signed_as: str | None = None
    ) -> dict[str, str]:
        scope = feedback_token.feedback_scope(
            signed_as or signal, self.event_id, self.source_id, self.item_id
        )

        return {
            "token": self.token(scope, valid_for=timedelta(days=14), world=world),
            "signal": signal,
            "event": self.event_id,
            "source": self.source_id,
            "item": self.item_id,
        }


async def send_digest(world: World) -> Sent:
    """One event from source alpha, sent in a digest."""

    (item,) = world.new_items("alpha", 1)
    world.new_items("beta", 1)
    outcome = await world.run()
    assert outcome.status is RunStatus.SENT
    assert outcome.digest_id is not None
    stored = await world.ctx.items.find_by_ids([item.id])
    assert stored[0].event_id is not None

    return Sent(outcome.digest_id, stored[0].event_id, "alpha", item.id)


def quiz_links(world: World) -> list[dict[str, str]]:
    """The query of every quiz link in the email, as the mail client would open it."""

    links = [
        html.unescape(link)
        for link in _HREF.findall(world.email.delivered[0].html)
        if "/quiz?" in link
    ]

    return [
        {name: values[0] for name, values in parse_qs(urlsplit(link).query).items()}
        for link in links
    ]


@pytest.mark.requirement("FR7.2b")
class TestConfirmPages:
    async def test_opening_a_feedback_link_shows_a_form_and_changes_nothing(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")
        before = await dump(world)

        response = await client.get("/feedback", params=form)

        assert response.status_code == 200
        assert '<form method="post" action="/feedback">' in response.text
        assert "Stop using the source of this story." in response.text
        assert dict(_HIDDEN.findall(response.text)) == form
        assert '<meta name="robots" content="noindex">' in response.text
        assert await dump(world) == before

    @pytest.mark.parametrize(
        ("signal", "label"),
        [
            ("more_like_this", "Show more stories like this one."),
            ("less_like_this", "Show fewer stories like this one."),
            ("pin_thread", "Keep following this story every day."),
            ("something_else", "Apply this feedback."),
            ("", "Apply this feedback."),
        ],
    )
    async def test_the_page_says_what_the_button_will_do(
        self, client: httpx.AsyncClient, signal: str, label: str
    ) -> None:
        response = await client.get("/feedback", params={"signal": signal})

        assert f"<p>{label}</p>" in response.text

    async def test_opening_a_quiz_link_shows_a_form_and_changes_nothing(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        await send_digest(world)
        link = quiz_links(world)[0]
        before = await dump(world)

        response = await client.get("/quiz", params=link)

        assert response.status_code == 200
        assert '<form method="post" action="/quiz">' in response.text
        assert dict(_HIDDEN.findall(response.text)) == link
        assert await dump(world) == before

    @pytest.mark.parametrize("path", ["/feedback", "/quiz"])
    async def test_opening_a_link_many_times_still_changes_nothing(
        self, world: World, client: httpx.AsyncClient, path: str
    ) -> None:
        sent = await send_digest(world)

        params = (
            sent.feedback_form(world, "more_like_this")
            if path == "/feedback"
            else quiz_links(world)[0]
        )

        before = await dump(world)

        for _ in range(3):
            await client.get(path, params=params)

        assert await dump(world) == before

    @pytest.mark.parametrize("path", ["/feedback", "/quiz"])
    # NOTE: Each example serves a request through the whole application.
    @hypothesis_settings(max_examples=30)
    @given(value=st.text(max_size=40))
    @example(value="<script>alert(1)</script>")
    @example(value='"><img src=x onerror=alert(1)>')
    @example(value="' onmouseover='x")
    @example(value="&lt;b&gt;")
    async def test_a_value_from_the_link_is_escaped_on_the_page(
        self, path: str, value: str
    ) -> None:
        world = await build_world()

        fields = (
            ("token", "signal", "event", "source", "item")
            if path == "/feedback"
            else ("token", "question", "answer")
        )

        async with api_client(world) as client:
            response = await client.get(path, params=dict.fromkeys(fields, value))

        hidden = _HIDDEN.findall(response.text)
        assert response.status_code == 200
        assert [name for name, _ in hidden] == list(fields)
        assert all(html.unescape(shown) == value for _, shown in hidden)
        assert response.text.count("<input") == len(fields)
        assert response.text.count("<script") == 0
        assert response.text.count("<img") == 0
        assert response.text.count("<") == response.text.count(">")


@pytest.mark.requirement("FR7.2")
class TestFeedbackLink:
    async def test_more_like_this_raises_the_source_weight_once(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "more_like_this")

        first = await client.post("/feedback", data=form)
        after_first = await dump(world)
        second = await client.post("/feedback", data=form)

        assert first.status_code == 200
        assert "Thanks, noted" in first.text
        assert "Tomorrow&#x27;s digest will take this into account." in first.text
        assert (await world.ctx.sources.find_by_id("alpha")).weight == 1.1
        assert (await world.ctx.sources.find_by_id("beta")).weight == 1.0
        assert len(after_first["feedback"]) == 1
        assert after_first["feedback"][0]["signal"] == "more_like_this"
        assert after_first["feedback"][0]["digest_id"] == sent.digest_id
        assert second.status_code == 200
        assert "Already done" in second.text
        assert "This link was used before; nothing changed." in second.text
        assert await dump(world) == after_first

    async def test_less_like_this_lowers_the_source_weight(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)

        response = await client.post(
            "/feedback", data=sent.feedback_form(world, "less_like_this")
        )

        assert response.status_code == 200
        assert (await world.ctx.sources.find_by_id("alpha")).weight == 0.85

    async def test_more_and_less_are_separate_links_that_each_act_once(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)

        for signal in ("more_like_this", "less_like_this", "more_like_this"):
            await client.post("/feedback", data=sent.feedback_form(world, signal))

        assert (await world.ctx.sources.find_by_id("alpha")).weight == 0.95
        assert len((await dump(world))["feedback"]) == 2

    async def test_mute_switches_the_source_off_and_blocks_it(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)

        response = await client.post(
            "/feedback", data=sent.feedback_form(world, "mute_source")
        )

        assert response.status_code == 200
        assert (await world.ctx.sources.find_by_id("alpha")).enabled is False
        assert (await world.ctx.sources.find_by_id("beta")).enabled is True
        assert (await world.ctx.preferences.interests()).blocked_sources == ("alpha",)

    @pytest.mark.requirement("FR4.2")
    async def test_pin_pins_the_thread_of_the_event(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        event = await world.ctx.events.find_by_id(sent.event_id)

        response = await client.post(
            "/feedback", data=sent.feedback_form(world, "pin_thread")
        )

        assert response.status_code == 200
        assert (await world.ctx.threads.find_by_id(event.thread_id)).pinned is True

    async def test_a_link_without_source_and_item_works_on_the_event(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)

        scope = feedback_token.feedback_scope(
            "more_like_this", sent.event_id, None, None
        )

        response = await client.post(
            "/feedback",
            data={
                "token": sent.token(scope, valid_for=timedelta(days=1), world=world),
                "signal": "more_like_this",
                "event": sent.event_id,
            },
        )

        assert response.status_code == 200
        assert "Thanks, noted" in response.text
        assert (await world.ctx.sources.find_by_id("alpha")).weight == 1.1


@pytest.mark.requirement("FR7.2d")
class TestLinkThatFails:
    """A link is applied wholly or not at all, seen from the owner's side: a click
    that hits a failing write gets an error and changes nothing, and the same click
    works afterwards. `tests/integration/test_links.py` fails every write in turn."""

    @pytest.mark.parametrize("failing", [2, 3])
    async def test_a_click_that_fails_can_be_repeated(
        self, world: World, failing: int
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "more_like_this")
        before = await dump(world)
        world.database.fail_at(failing)

        async with api_client(world, raise_server_errors=False) as client:
            failed = await client.post("/feedback", data=form)
            after_failure = await dump(world)
            again = await client.post("/feedback", data=form)
            alpha = await world.ctx.sources.find_by_id("alpha")
            feedback_rows = (await dump(world))["feedback"]

        assert failed.status_code == 500
        assert after_failure == before
        assert again.status_code == 200
        assert "Thanks, noted" in again.text
        assert not is_error(alpha)
        assert alpha.weight == 1.1
        assert len(feedback_rows) == 1


@pytest.mark.requirement("FR7.2")
class TestRefusedFeedbackLink:
    async def refused(
        self,
        world: World,
        client: httpx.AsyncClient,
        form: dict[str, str],
        *,
        title: str,
        message: str,
    ) -> None:
        before = await dump(world)

        response = await client.post("/feedback", data=form)

        assert response.status_code == 400
        assert f"<h1>{title}</h1>" in response.text
        assert message in response.text
        assert await dump(world) == before

    @pytest.mark.parametrize("position", [0, 5, -40, -20, -2])
    async def test_a_token_with_one_character_changed_is_refused(
        self, world: World, client: httpx.AsyncClient, position: int
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")
        token = form["token"]
        index = position % len(token)
        swapped = "A" if token[index] != "A" else "B"
        form["token"] = token[:index] + swapped + token[index + 1 :]

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    @pytest.mark.parametrize(
        "token", ["", "x", ".", "a.b", "a.b.c", "not-a-token", "é.é", " "]
    )
    async def test_text_that_is_not_a_token_is_refused(
        self, world: World, client: httpx.AsyncClient, token: str
    ) -> None:
        sent = await send_digest(world)
        form = {**sent.feedback_form(world, "mute_source"), "token": token}

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    async def test_a_token_signed_with_another_secret_is_refused(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")

        form["token"] = feedback_token.sign(
            "another-secret-0123456789",
            digest_id=sent.digest_id,
            expires_at=world.clock.now() + timedelta(days=1),
            scope=feedback_token.feedback_scope(
                "mute_source", sent.event_id, sent.source_id, sent.item_id
            ),
        )

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    @pytest.mark.parametrize(
        ("signed_as", "used_as"),
        [
            ("more_like_this", "less_like_this"),
            ("more_like_this", "mute_source"),
            ("less_like_this", "pin_thread"),
        ],
    )
    async def test_a_token_for_one_signal_does_not_work_for_another(
        self, world: World, client: httpx.AsyncClient, signed_as: str, used_as: str
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, used_as, signed_as=signed_as)

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    @pytest.mark.parametrize("field", ["event", "source", "item"])
    async def test_a_token_does_not_work_for_another_target(
        self, world: World, client: httpx.AsyncClient, field: str
    ) -> None:
        sent = await send_digest(world)
        other = {"event": "evt-other", "source": "beta", "item": "f" * 64}
        form = {**sent.feedback_form(world, "mute_source"), field: other[field]}

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    async def test_a_quiz_token_does_not_work_as_a_feedback_token(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")
        form["token"] = quiz_links(world)[0]["token"]

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    @pytest.mark.parametrize("signal", ["", "delete_everything", "MUTE_SOURCE"])
    async def test_an_unknown_signal_is_refused_even_with_a_matching_token(
        self, world: World, client: httpx.AsyncClient, signal: str
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, signal)

        await self.refused(
            world, client, form, title="Invalid link", message="not valid"
        )

    async def test_an_empty_form_is_refused(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        await send_digest(world)

        await self.refused(world, client, {}, title="Invalid link", message="not valid")

    async def test_a_link_works_one_second_before_it_expires(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")
        world.clock.advance(timedelta(days=14) - timedelta(seconds=1))

        response = await client.post("/feedback", data=form)

        assert response.status_code == 200
        assert "Thanks, noted" in response.text

    @pytest.mark.parametrize("late", [timedelta(0), timedelta(seconds=1)])
    async def test_a_link_is_refused_from_the_moment_it_expires(
        self, world: World, client: httpx.AsyncClient, late: timedelta
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")
        world.clock.advance(timedelta(days=14) + late)

        await self.refused(
            world, client, form, title="Link expired", message="has expired"
        )

    async def test_an_applied_link_that_has_since_expired_reports_expiry(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        form = sent.feedback_form(world, "mute_source")
        await client.post("/feedback", data=form)
        world.clock.advance(timedelta(days=15))

        await self.refused(
            world, client, form, title="Link expired", message="has expired"
        )

    async def test_a_token_for_a_digest_that_does_not_exist_is_refused(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        ghost = Sent("no-such-digest", sent.event_id, sent.source_id, sent.item_id)

        await self.refused(
            world,
            client,
            ghost.feedback_form(world, "mute_source"),
            title="Invalid link",
            message="no longer exists",
        )

    @pytest.mark.parametrize(
        ("event", "source", "item"),
        [
            ("evt-missing", "alpha", None),
            (None, "no-such-source", None),
            (None, "alpha", "0" * 64),
        ],
    )
    async def test_a_validly_signed_link_to_a_missing_target_is_refused(
        self,
        world: World,
        client: httpx.AsyncClient,
        event: str | None,
        source: str | None,
        item: str | None,
    ) -> None:
        sent = await send_digest(world)

        ghost = Sent(
            sent.digest_id,
            event or sent.event_id,
            source or sent.source_id,
            item or sent.item_id,
        )

        await self.refused(
            world,
            client,
            ghost.feedback_form(world, "mute_source"),
            title="Invalid link",
            message="no longer exists",
        )


@pytest.mark.requirement("FR7.2")
class TestQuizLink:
    async def test_every_quiz_link_in_the_email_has_the_three_fields(
        self, world: World
    ) -> None:
        await send_digest(world)

        links = quiz_links(world)

        assert len(links) >= 3
        assert all(set(link) == {"token", "question", "answer"} for link in links)

        assert {link["question"] for link in links} <= {
            "topics",
            "fewer_topics",
            "length",
            "depth",
        }

    async def test_each_question_in_the_email_can_be_answered_once(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        await send_digest(world)
        links = quiz_links(world)
        questions = list(dict.fromkeys(link["question"] for link in links))

        for question in questions:
            options = [link for link in links if link["question"] == question]
            first = await client.post("/quiz", data=options[0])
            after_first = await dump(world)
            again = await client.post("/quiz", data=options[0])
            other = await client.post("/quiz", data=options[-1])

            assert first.status_code == 200
            assert "Thanks, noted" in first.text
            assert again.status_code == 200
            assert "Already done" in again.text
            assert "Already done" in other.text
            assert await dump(world) == after_first

        answers = (await dump(world))["quiz_answers"]
        assert sorted(str(row["question"]) for row in answers) == sorted(questions)

    @pytest.mark.parametrize(
        ("answer", "style"),
        [("less", "brief"), ("same", "balanced"), ("more", "deep")],
    )
    async def test_a_length_answer_moves_the_digest_style(
        self, world: World, client: httpx.AsyncClient, answer: str, style: str
    ) -> None:
        sent = await send_digest(world)
        scope = feedback_token.quiz_scope("length", answer)

        form = {
            "token": sent.token(scope, valid_for=timedelta(days=1), world=world),
            "question": "length",
            "answer": answer,
        }

        response = await client.post("/quiz", data=form)

        assert response.status_code == 200
        assert f"The digest edition is now {style}." in response.text
        assert (await world.ctx.preferences.profile()).digest_style == style
        stored = await world.database.fetch_all("SELECT key FROM preferences")

        assert [row["key"] for row in stored] == (
            [] if answer == "same" else ["profile"]
        )

    async def test_a_token_for_one_answer_does_not_work_for_another(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)
        scope = feedback_token.quiz_scope("length", "less")

        form = {
            "token": sent.token(scope, valid_for=timedelta(days=1), world=world),
            "question": "length",
            "answer": "more",
        }

        before = await dump(world)

        response = await client.post("/quiz", data=form)

        assert response.status_code == 400
        assert "<h1>Invalid link</h1>" in response.text
        assert await dump(world) == before

    @pytest.mark.parametrize(
        ("question", "answer"),
        [
            ("length", "longer"),
            ("depth", ""),
            ("topics", "sports"),
            ("fewer_topics", "less"),
            ("colour", "blue"),
            ("", ""),
        ],
    )
    async def test_an_answer_the_question_does_not_offer_is_refused_and_not_recorded(
        self, world: World, client: httpx.AsyncClient, question: str, answer: str
    ) -> None:
        sent = await send_digest(world)
        scope = feedback_token.quiz_scope(question, answer)

        form = {
            "token": sent.token(scope, valid_for=timedelta(days=1), world=world),
            "question": question,
            "answer": answer,
        }

        before = await dump(world)

        response = await client.post("/quiz", data=form)

        assert response.status_code == 400
        assert "<h1>Invalid link</h1>" in response.text
        assert await dump(world) == before

    async def test_a_quiz_link_is_refused_once_it_has_expired(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        await send_digest(world)
        link = quiz_links(world)[0]
        world.clock.advance(timedelta(days=settings.FEEDBACK_TOKEN_DAYS))
        before = await dump(world)

        response = await client.post("/quiz", data=link)

        assert response.status_code == 400
        assert "<h1>Link expired</h1>" in response.text
        assert await dump(world) == before

    async def test_a_quiz_link_works_one_second_before_it_expires(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        await send_digest(world)
        link = quiz_links(world)[0]

        world.clock.advance(
            timedelta(days=settings.FEEDBACK_TOKEN_DAYS) - timedelta(seconds=1)
        )

        response = await client.post("/quiz", data=link)

        assert response.status_code == 200
        assert "Thanks, noted" in response.text

    async def test_a_feedback_token_does_not_work_as_a_quiz_token(
        self, world: World, client: httpx.AsyncClient
    ) -> None:
        sent = await send_digest(world)

        link = {
            **quiz_links(world)[0],
            "token": sent.feedback_form(world, "mute_source")["token"],
        }

        before = await dump(world)

        response = await client.post("/quiz", data=link)

        assert response.status_code == 400
        assert await dump(world) == before

    async def test_links_stop_working_when_the_secret_is_empty(
        self,
        world: World,
        client: httpx.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sent = await send_digest(world)
        quiz = quiz_links(world)[0]
        monkeypatch.setattr(settings, "FEEDBACK_SECRET", "")
        feedback = sent.feedback_form(world, "mute_source")
        before = await dump(world)

        responses = [
            await client.post("/quiz", data=quiz),
            await client.post("/feedback", data=feedback),
        ]

        assert [response.status_code for response in responses] == [400, 400]
        assert await dump(world) == before
