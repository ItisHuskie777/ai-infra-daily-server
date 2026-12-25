"""A decision table for quiz answers and state tests for the preference ladders.

`resolve_answer` is a decision over (question, answer); every valid cell and one
invalid answer per question is listed with the exact outcome. Digest length and
technical depth are three-step ladders that stop at their ends (model M7), so every
(position, step) pair is tested. `build_quizzes` rotates its second question on the
date's ordinal modulo 3, and three consecutive dates cover the three branches.
"""

from datetime import date

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.models import DigestEventPlacement
from app.models import DigestStyle
from app.models import Interests
from app.models import Profile
from app.models import QuizQuestion
from app.models import TechnicalDepth
from app.models import Topic
from app.pipeline import quiz
from app.pipeline import recommend
from app.pipeline.quiz import QuizError
from tests.fakes.world import World
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event

pytestmark = pytest.mark.requirement("FR7.2b")

# Ordinals 0, 1 and 2 modulo 3.
DAY_FEWER = "2026-11-03"
DAY_LENGTH = "2026-11-04"
DAY_DEPTH = "2026-11-05"


def profile(style: DigestStyle = DigestStyle.BALANCED) -> Profile:
    return Profile(
        email="owner@example.org",
        timezone="Europe/London",
        delivery_hour=8,
        digest_style=style,
    )


class TestDatesUsed:
    def test_the_three_dates_cover_the_three_remainders(self) -> None:
        remainders = [
            date.fromisoformat(day).toordinal() % 3
            for day in (DAY_FEWER, DAY_LENGTH, DAY_DEPTH)
        ]

        assert remainders == [0, 1, 2]


class TestStepped:
    @pytest.mark.parametrize(
        ("current", "step", "expected"),
        [
            ("a", -1, "a"),
            ("a", 0, "a"),
            ("a", 1, "b"),
            ("b", -1, "a"),
            ("b", 0, "b"),
            ("b", 1, "c"),
            ("c", -1, "b"),
            ("c", 0, "c"),
            ("c", 1, "c"),
            ("a", 5, "c"),
            ("c", -5, "a"),
        ],
    )
    def test_moves_one_rung_and_stops_at_the_ends(
        self, current: str, step: int, expected: str
    ) -> None:
        assert quiz._stepped(("a", "b", "c"), current, step) == expected


class TestLengthLadder:
    @pytest.mark.parametrize(
        ("style", "answer", "expected"),
        [
            (DigestStyle.BRIEF, "less", DigestStyle.BRIEF),
            (DigestStyle.BRIEF, "same", DigestStyle.BRIEF),
            (DigestStyle.BRIEF, "more", DigestStyle.BALANCED),
            (DigestStyle.BALANCED, "less", DigestStyle.BRIEF),
            (DigestStyle.BALANCED, "same", DigestStyle.BALANCED),
            (DigestStyle.BALANCED, "more", DigestStyle.DEEP),
            (DigestStyle.DEEP, "less", DigestStyle.BALANCED),
            (DigestStyle.DEEP, "same", DigestStyle.DEEP),
            (DigestStyle.DEEP, "more", DigestStyle.DEEP),
        ],
    )
    def test_every_rung_and_answer(
        self, style: DigestStyle, answer: str, expected: DigestStyle
    ) -> None:
        interests = Interests(technical_depth=TechnicalDepth.DEEP)

        outcome = quiz.resolve_answer(
            QuizQuestion.LENGTH, answer, profile(style), interests
        )

        assert outcome == quiz.QuizOutcome(
            profile=profile(expected),
            interests=interests,
            message=f"The digest edition is now {expected.value}.",
        )


class TestDepthLadder:
    @pytest.mark.parametrize(
        ("depth", "answer", "expected"),
        [
            (TechnicalDepth.HIGH_LEVEL, "less", TechnicalDepth.HIGH_LEVEL),
            (TechnicalDepth.HIGH_LEVEL, "same", TechnicalDepth.HIGH_LEVEL),
            (TechnicalDepth.HIGH_LEVEL, "more", TechnicalDepth.PRACTICAL),
            (TechnicalDepth.PRACTICAL, "less", TechnicalDepth.HIGH_LEVEL),
            (TechnicalDepth.PRACTICAL, "same", TechnicalDepth.PRACTICAL),
            (TechnicalDepth.PRACTICAL, "more", TechnicalDepth.DEEP),
            (TechnicalDepth.DEEP, "less", TechnicalDepth.PRACTICAL),
            (TechnicalDepth.DEEP, "same", TechnicalDepth.DEEP),
            (TechnicalDepth.DEEP, "more", TechnicalDepth.DEEP),
        ],
    )
    def test_every_rung_and_answer(
        self, depth: TechnicalDepth, answer: str, expected: TechnicalDepth
    ) -> None:
        owner = profile(DigestStyle.BRIEF)

        outcome = quiz.resolve_answer(
            QuizQuestion.DEPTH, answer, owner, Interests(technical_depth=depth)
        )

        assert outcome == quiz.QuizOutcome(
            profile=owner,
            interests=Interests(technical_depth=expected),
            message=f"Technical depth is now {expected.value}.",
        )


class TestTopicAnswers:
    @pytest.mark.parametrize("topic", list(Topic))
    def test_more_of_a_topic_raises_its_weight_by_the_quiz_step(
        self, topic: Topic
    ) -> None:
        outcome = quiz.resolve_answer(
            QuizQuestion.TOPICS, topic.value, profile(), Interests()
        )

        label = recommend.TOPIC_LABELS[topic].lower()

        assert outcome == quiz.QuizOutcome(
            profile=profile(),
            interests=Interests(topic_weights={topic: 1.3}),
            message=f"More on {label} from now on.",
        )

    @pytest.mark.parametrize("topic", list(Topic))
    def test_less_of_a_topic_lowers_its_weight_by_the_quiz_step(
        self, topic: Topic
    ) -> None:
        outcome = quiz.resolve_answer(
            QuizQuestion.FEWER_TOPICS, topic.value, profile(), Interests()
        )

        label = recommend.TOPIC_LABELS[topic].lower()

        assert outcome == quiz.QuizOutcome(
            profile=profile(),
            interests=Interests(topic_weights={topic: 0.7}),
            message=f"Less on {label} from now on.",
        )

    def test_other_weights_are_kept(self) -> None:
        interests = Interests(topic_weights={Topic.POLICY: 0.55, Topic.MODELS: 1.5})

        outcome = quiz.resolve_answer(
            QuizQuestion.TOPICS, "models", profile(), interests
        )

        assert isinstance(outcome, quiz.QuizOutcome)

        assert outcome.interests.topic_weights == {
            Topic.POLICY: 0.55,
            Topic.MODELS: 1.6,
        }


class TestInvalidAnswers:
    @pytest.mark.parametrize(
        ("question", "answer"),
        [
            (QuizQuestion.TOPICS, "more"),
            (QuizQuestion.TOPICS, ""),
            (QuizQuestion.TOPICS, "MODELS"),
            (QuizQuestion.TOPICS, "cooking"),
            (QuizQuestion.FEWER_TOPICS, "same"),
            (QuizQuestion.FEWER_TOPICS, "models "),
            (QuizQuestion.LENGTH, "models"),
            (QuizQuestion.LENGTH, "MORE"),
            (QuizQuestion.LENGTH, ""),
            (QuizQuestion.LENGTH, "1"),
            (QuizQuestion.DEPTH, "agents"),
            (QuizQuestion.DEPTH, "deeper"),
            (QuizQuestion.DEPTH, ""),
        ],
    )
    def test_an_answer_outside_the_question_is_invalid(
        self, question: QuizQuestion, answer: str
    ) -> None:
        assert (
            quiz.resolve_answer(question, answer, profile(), Interests())
            is QuizError.INVALID
        )

    @given(
        question=st.sampled_from(list(QuizQuestion)),
        # Random text is never a valid answer, so text alone left the last three lines
        # of this test unexecuted on every run. Half the cases now draw a real answer.
        answer=st.one_of(
            st.text(max_size=12),
            st.sampled_from(
                [*(topic.value for topic in Topic), "less", "same", "more"]
            ),
        ),
        style=st.sampled_from(list(DigestStyle)),
        depth=st.sampled_from(list(TechnicalDepth)),
    )
    def test_any_text_gives_an_outcome_or_invalid_and_changes_no_input(
        self,
        question: QuizQuestion,
        answer: str,
        style: DigestStyle,
        depth: TechnicalDepth,
    ) -> None:
        owner = profile(style)
        interests = Interests(technical_depth=depth, topic_weights={Topic.MODELS: 1.6})
        before = (owner.model_dump(), interests.model_dump())

        outcome = quiz.resolve_answer(question, answer, owner, interests)

        assert (owner.model_dump(), interests.model_dump()) == before

        valid = (
            answer in {topic.value for topic in Topic}
            if question in {QuizQuestion.TOPICS, QuizQuestion.FEWER_TOPICS}
            else answer in {"less", "same", "more"}
        )

        assert isinstance(outcome, quiz.QuizOutcome) is valid
        assert (outcome is QuizError.INVALID) is not valid

        if isinstance(outcome, quiz.QuizOutcome):  # smell: the other half is INVALID
            # One answer changes the profile or the interests, never both.
            assert outcome.profile == owner or outcome.interests == interests
            assert outcome.message != ""


def placements_with(*topic_lists: tuple[Topic, ...]) -> list[DigestEventPlacement]:
    return [
        placement(ranked_event(f"e{index}", topics=topics))
        for index, topics in enumerate(topic_lists)
    ]


class TestBuildQuizzes:
    def test_without_two_topics_only_the_rotating_question_is_asked(self) -> None:
        one_topic = placements_with((Topic.MODELS,), (Topic.MODELS,))

        assert [q.question for q in quiz.build_quizzes([], date=DAY_LENGTH)] == [
            QuizQuestion.LENGTH
        ]

        assert [q.question for q in quiz.build_quizzes(one_topic, date=DAY_DEPTH)] == [
            QuizQuestion.DEPTH
        ]

    def test_fewer_topics_falls_back_to_length_without_two_topics(self) -> None:
        one_topic = placements_with((Topic.MODELS,))

        quizzes = quiz.build_quizzes(one_topic, date=DAY_FEWER)

        assert [q.question for q in quizzes] == [QuizQuestion.LENGTH]

    @pytest.mark.parametrize(
        ("day", "second"),
        [
            (DAY_FEWER, QuizQuestion.FEWER_TOPICS),
            (DAY_LENGTH, QuizQuestion.LENGTH),
            (DAY_DEPTH, QuizQuestion.DEPTH),
        ],
    )
    def test_the_second_question_rotates_by_day(
        self, day: str, second: QuizQuestion
    ) -> None:
        two_topics = placements_with((Topic.MODELS,), (Topic.POLICY,))

        quizzes = quiz.build_quizzes(two_topics, date=day)

        assert [q.question for q in quizzes] == [QuizQuestion.TOPICS, second]

    def test_topic_options_are_the_four_most_common_in_order(self) -> None:
        placements = placements_with(
            (Topic.AGENTS, Topic.TOOLING),
            (Topic.AGENTS, Topic.MODELS),
            (Topic.AGENTS,),
            (Topic.MODELS,),
            (Topic.POLICY,),
            (Topic.BUSINESS,),
        )

        more, fewer = quiz.build_quizzes(placements, date=DAY_FEWER)

        assert [option.answer for option in more.options] == [
            "agents",
            "models",
            "tooling",
            "policy",
        ]

        assert [option.label for option in more.options] == [
            "Agents",
            "Model releases",
            "Developer tools",
            "Safety and policy",
        ]

        assert fewer.options == more.options
        assert more.prompt == "Which of today's topics do you want more of?"
        assert fewer.prompt == "Which of today's topics do you want less of?"

    def test_exactly_two_topics_is_enough_for_a_topic_question(self) -> None:
        placements = placements_with((Topic.AGENTS, Topic.MODELS))

        more = quiz.build_quizzes(placements, date=DAY_LENGTH)[0]

        assert [option.answer for option in more.options] == ["agents", "models"]

    def test_length_and_depth_offer_less_same_more(self) -> None:
        length = quiz.build_quizzes([], date=DAY_LENGTH)[0]
        depth = quiz.build_quizzes([], date=DAY_DEPTH)[0]

        assert [option.answer for option in length.options] == ["less", "same", "more"]
        assert [option.answer for option in depth.options] == ["less", "same", "more"]

        assert [option.label for option in length.options] == [
            "Too long",
            "About right",
            "Too short",
        ]

    @given(
        day=st.dates(min_value=date(2020, 1, 1), max_value=date(2035, 1, 1)),
        topics=st.lists(st.sampled_from(list(Topic)), max_size=6),
    )
    def test_every_offered_answer_is_one_resolve_answer_accepts(
        self, day: date, topics: list[Topic]
    ) -> None:
        placements = placements_with(*((topic,) for topic in topics))

        quizzes = quiz.build_quizzes(placements, date=day.isoformat())

        assert 1 <= len(quizzes) <= 2
        assert len({q.question for q in quizzes}) == len(quizzes)

        for asked in quizzes:
            for option in asked.options:
                outcome = quiz.resolve_answer(
                    asked.question, option.answer, profile(), Interests()
                )

                assert isinstance(outcome, quiz.QuizOutcome)


class TestApplyAnswer:
    async def _digest_id(self, world: World) -> str:
        world.new_items("alpha", 2)
        outcome = await world.run()
        assert outcome.digest_id is not None

        return outcome.digest_id

    async def test_a_valid_answer_is_recorded_and_returned(self, world: World) -> None:
        digest_id = await self._digest_id(world)

        outcome = await quiz.apply_answer(
            world.ctx,
            digest_id=digest_id,
            question=QuizQuestion.LENGTH,
            answer="more",
            profile=profile(),
            interests=Interests(),
            now=world.clock.now(),
        )

        assert isinstance(outcome, quiz.QuizOutcome)
        assert outcome.profile.digest_style is DigestStyle.DEEP

    async def test_the_same_question_cannot_be_answered_twice(
        self, world: World
    ) -> None:
        digest_id = await self._digest_id(world)

        async def answer(text: str) -> object:
            return await quiz.apply_answer(
                world.ctx,
                digest_id=digest_id,
                question=QuizQuestion.LENGTH,
                answer=text,
                profile=profile(),
                interests=Interests(),
                now=world.clock.now(),
            )

        assert isinstance(await answer("more"), quiz.QuizOutcome)
        assert await answer("more") is QuizError.ALREADY_ANSWERED
        assert await answer("less") is QuizError.ALREADY_ANSWERED

    async def test_an_invalid_answer_does_not_use_up_the_question(
        self, world: World
    ) -> None:
        digest_id = await self._digest_id(world)

        async def answer(text: str) -> object:
            return await quiz.apply_answer(
                world.ctx,
                digest_id=digest_id,
                question=QuizQuestion.DEPTH,
                answer=text,
                profile=profile(),
                interests=Interests(),
                now=world.clock.now(),
            )

        assert await answer("deeper") is QuizError.INVALID
        assert isinstance(await answer("more"), quiz.QuizOutcome)

    async def test_two_questions_of_one_digest_are_independent(
        self, world: World
    ) -> None:
        digest_id = await self._digest_id(world)

        for question in (QuizQuestion.LENGTH, QuizQuestion.DEPTH):
            outcome = await quiz.apply_answer(
                world.ctx,
                digest_id=digest_id,
                question=question,
                answer="same",
                profile=profile(),
                interests=Interests(),
                now=world.clock.now(),
            )

            assert isinstance(outcome, quiz.QuizOutcome)


class TestQuizzesForStories:
    def test_the_second_question_alternates_and_is_never_the_depth(self) -> None:
        stories = [(Topic.AGENTS, Topic.POLICY), (Topic.AGENTS,)]

        asked = [
            [entry.question for entry in quiz.quizzes_for_stories(stories, date=day)]
            for day in (DAY_FEWER, DAY_LENGTH, DAY_DEPTH)
        ]

        assert asked[0] == asked[2] != asked[1]
        assert all(questions[0] is QuizQuestion.TOPICS for questions in asked)

        assert {questions[1] for questions in asked} == {
            QuizQuestion.FEWER_TOPICS,
            QuizQuestion.LENGTH,
        }

    def test_without_two_topics_only_the_length_is_asked(self) -> None:
        asked = quiz.quizzes_for_stories([(Topic.AGENTS,)], date=DAY_FEWER)

        assert [entry.question for entry in asked] == [QuizQuestion.LENGTH]
