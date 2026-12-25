"""State machine for the links of one digest, through the HTTP API (FR7.2, FR7.2b).

A digest is built and sent by the pipeline, and nine links are signed for it as the
composer signs them: five quiz answers, a topic answer, "more" and "less" for one
event, and "mute" for one source. The rules open links, press their buttons in any
order and any number of times, alter tokens and move the clock toward the 14 day
expiry. A model holds what the owner's preferences must be if every link acted once;
the stored profile, interests and sources must equal it after every step."""

from contextlib import AsyncExitStack
from datetime import timedelta
from typing import NamedTuple

import httpx
import pytest
from hypothesis import strategies as st
from hypothesis.stateful import invariant
from hypothesis.stateful import rule

from app import settings
from app.models import DigestStyle
from app.models import Interests
from app.models import Profile
from app.models import Source
from app.models import TechnicalDepth
from app.models import Topic
from app.pipeline import feedback_token
from app.result import is_error
from tests.fakes.api import api_client
from tests.stateful.runner import AsyncMachine
from tests.stateful.runner import machine_settings

_STYLES = (DigestStyle.BRIEF, DigestStyle.BALANCED, DigestStyle.DEEP)
_DEPTHS = (TechnicalDepth.HIGH_LEVEL, TechnicalDepth.PRACTICAL, TechnicalDepth.DEEP)
_LADDER_STEPS = {"less": -1, "same": 0, "more": 1}


class Link(NamedTuple):
    name: str
    path: str
    # What may act once: quiz links share a key per question, as the service allows
    # one answer per digest and question.
    once_key: str
    fields: dict[str, str]


def _clamped(value: float, low: float, high: float) -> float:
    return min(high, max(low, round(value, 3)))


class Preferences:
    """What the nine links may change, with the arithmetic of the requirements."""

    def __init__(self) -> None:
        self.style = 1
        self.depth = 1
        self.topic_weight = 1.0
        self.source_weight = 1.0
        self.muted = False

    def apply(self, link: Link) -> None:
        answer = link.fields.get("answer", "")

        match link.name.split(":")[0]:
            case "length":
                self.style = min(2, max(0, self.style + _LADDER_STEPS[answer]))
            case "depth":
                self.depth = min(2, max(0, self.depth + _LADDER_STEPS[answer]))
            case "topics":
                self._move_topic(settings.TOPIC_WEIGHT_QUIZ_STEP)
            case "more":
                self._move_topic(settings.TOPIC_WEIGHT_STEP)
                self._move_source(settings.SOURCE_WEIGHT_STEP_UP)
            case "less":
                self._move_topic(-settings.TOPIC_WEIGHT_STEP)
                self._move_source(-settings.SOURCE_WEIGHT_STEP_DOWN)
            case _:
                self.muted = True

    def _move_topic(self, step: float) -> None:
        self.topic_weight = _clamped(
            self.topic_weight + step,
            settings.TOPIC_WEIGHT_MIN,
            settings.TOPIC_WEIGHT_MAX,
        )

    def _move_source(self, step: float) -> None:
        self.source_weight = _clamped(self.source_weight + step, 0.2, 2.0)


class LinkMachine(AsyncMachine):
    name = "link"

    def __init__(self) -> None:
        super().__init__()
        self._stack = AsyncExitStack()

        self.client: httpx.AsyncClient = self.do(
            self._stack.enter_async_context(api_client(self.world))
        )

        self.links = self.do(self._send_a_digest_and_sign_its_links())
        self.expected = Preferences()
        self.used: set[str] = set()

    async def _send_a_digest_and_sign_its_links(self) -> dict[str, Link]:
        world = self.world
        world.new_items("alpha", 1)
        outcome = await world.run(force=True)
        assert outcome.digest_id is not None

        self.expires_at = world.clock.now() + timedelta(
            days=settings.FEEDBACK_TOKEN_DAYS
        )

        event_id = (await world.ctx.digests.list_placements(outcome.digest_id))[
            0
        ].event_id

        def signed(scope: str) -> str:
            return feedback_token.sign(
                settings.FEEDBACK_SECRET,
                digest_id=outcome.digest_id or "",
                expires_at=self.expires_at,
                scope=scope,
            )

        links: list[Link] = []

        for question, answers in (
            ("length", ("less", "same", "more")),
            ("depth", ("less", "more")),
            ("topics", (Topic.MODELS.value,)),
        ):
            links.extend(
                Link(
                    name=f"{question}:{answer}",
                    path="/quiz",
                    once_key=question,
                    fields={
                        "question": question,
                        "answer": answer,
                        "token": signed(feedback_token.quiz_scope(question, answer)),
                    },
                )
                for answer in answers
            )

        for name, signal in (("more", "more_like_this"), ("less", "less_like_this")):
            scope = feedback_token.feedback_scope(signal, event_id, None, None)

            links.append(
                Link(
                    name=name,
                    path="/feedback",
                    once_key=name,
                    fields={
                        "signal": signal,
                        "event": event_id,
                        "token": signed(scope),
                    },
                )
            )

        scope = feedback_token.feedback_scope("mute_source", None, "beta", None)

        links.append(
            Link(
                name="mute",
                path="/feedback",
                once_key="mute",
                fields={
                    "signal": "mute_source",
                    "source": "beta",
                    "token": signed(scope),
                },
            )
        )

        return {link.name: link for link in links}

    def _expired(self) -> bool:
        return self.world.clock.now() >= self.expires_at.replace(microsecond=0)

    @staticmethod
    def _title(response: httpx.Response) -> str:
        return response.text.split("<h1>")[1].split("</h1>")[0]

    _NAMES = st.sampled_from(
        [
            "length:less",
            "length:same",
            "length:more",
            "depth:less",
            "depth:more",
            f"topics:{Topic.MODELS.value}",
            "more",
            "less",
            "mute",
        ]
    )

    @rule(name=_NAMES)
    def open_the_link(self, name: str) -> None:
        self.steps += 1
        link = self.links[name]

        response = self.do(self.client.get(link.path, params=link.fields))

        assert response.status_code == 200
        assert self._title(response) == "Confirm"

    @rule(name=_NAMES)
    def press_the_button(self, name: str) -> None:
        self.steps += 1
        link = self.links[name]

        response = self.do(self.client.post(link.path, data=link.fields))

        if self._expired():
            assert self._title(response) == "Link expired"
        elif link.once_key in self.used:
            assert self._title(response) == "Already done"
        else:
            assert self._title(response) == "Thanks, noted"
            self.used.add(link.once_key)
            self.expected.apply(link)

    @rule(name=_NAMES, position=st.integers(min_value=0, max_value=42))
    def press_the_button_of_an_altered_link(self, name: str, position: int) -> None:
        self.steps += 1
        link = self.links[name]
        body, signature = link.fields["token"].split(".")
        swapped = "A" if signature[position] != "A" else "B"
        altered = f"{body}.{signature[:position]}{swapped}{signature[position + 1 :]}"

        response = self.do(
            self.client.post(link.path, data={**link.fields, "token": altered})
        )

        assert response.status_code == 400
        assert self._title(response) == "Invalid link"

    @rule(name=_NAMES, other=_NAMES)
    def press_the_button_with_the_token_of_another_link(
        self, name: str, other: str
    ) -> None:
        self.steps += 1
        link = self.links[name]
        borrowed = self.links[other].fields["token"]

        if name == other:
            return

        response = self.do(
            self.client.post(link.path, data={**link.fields, "token": borrowed})
        )

        assert response.status_code == 400

    @rule(days=st.integers(min_value=1, max_value=6))
    def days_pass(self, days: int) -> None:
        self.steps += 1
        self.world.clock.advance(timedelta(days=days))

    @invariant()
    def the_stored_preferences_equal_the_model(self) -> None:
        profile, interests, alpha, beta = self.do(self._stored())

        assert profile.digest_style is _STYLES[self.expected.style]
        assert interests.technical_depth is _DEPTHS[self.expected.depth]

        assert interests.topic_weights.get(Topic.MODELS, 1.0) == pytest.approx(
            self.expected.topic_weight
        )

        assert alpha.weight == pytest.approx(self.expected.source_weight)
        assert beta.enabled is not self.expected.muted
        assert ("beta" in interests.blocked_sources) is self.expected.muted

    async def _stored(self) -> tuple[Profile, Interests, Source, Source]:
        ctx = self.world.ctx
        alpha = await ctx.sources.find_by_id("alpha")
        beta = await ctx.sources.find_by_id("beta")
        assert not is_error(alpha)
        assert not is_error(beta)

        return (
            await ctx.preferences.profile(),
            await ctx.preferences.interests(),
            alpha,
            beta,
        )

    @invariant()
    def every_link_acted_at_most_once(self) -> None:
        answers = self.do(
            self.world.database.fetch_all("SELECT question FROM quiz_answers")
        )

        feedback = self.do(self.world.database.fetch_all("SELECT signal FROM feedback"))

        assert len(answers) + len(feedback) == len(self.used)

    def teardown(self) -> None:
        self.do(self._stack.aclose())
        super().teardown()


LinkMachine.TestCase.settings = machine_settings(fast_examples=15, fast_steps=20)


@pytest.mark.requirement("FR7.2")
@pytest.mark.requirement("FR7.2b")
@pytest.mark.model("link")
class TestLinkMachine(LinkMachine.TestCase):  # type: ignore[misc, name-defined]
    pass
