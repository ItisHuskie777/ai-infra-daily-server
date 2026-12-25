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

from app.models import DigestStyle
from app.models import Interests
from app.models import QuizQuestion
from app.models import Topic
from app.pipeline import quiz
from app.pipeline import recommend
from app.pipeline.quiz import QuizError

pytestmark = pytest.mark.requirement("FR7.2b")

# An even and an odd ordinal.
DAY_FEWER = "2026-11-04"
DAY_LENGTH = "2026-11-03"


def resolve(
    question: QuizQuestion,
    answer: str,
    *,
    style: DigestStyle = DigestStyle.BALANCED,
    interests: Interests | None = None,
) -> object:
    return quiz.resolve_answer(
        question, answer, digest_style=style, interests=interests or Interests()
    )


class TestDatesUsed:
    def test_the_two_dates_cover_the_two_remainders(self) -> None:
        remainders = [
            date.fromisoformat(day).toordinal() % 2 for day in (DAY_FEWER, DAY_LENGTH)
        ]

        assert remainders == [0, 1]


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
        interests = Interests(topics=("serving",))

        outcome = resolve(QuizQuestion.LENGTH, answer, style=style, interests=interests)

        assert outcome == quiz.QuizOutcome(
            digest_style=expected,
            interests=interests,
            message=f"The digest edition is now {expected.value}.",
        )


class TestTopicAnswers:
    @pytest.mark.parametrize("topic", list(Topic))
    def test_more_of_a_topic_raises_its_weight_by_the_quiz_step(
        self, topic: Topic
    ) -> None:
        outcome = resolve(QuizQuestion.TOPICS, topic.value)

        label = recommend.TOPIC_LABELS[topic].lower()

        assert outcome == quiz.QuizOutcome(
            digest_style=DigestStyle.BALANCED,
            interests=Interests(topic_weights={topic: 1.3}),
            message=f"More on {label} from now on.",
        )

    @pytest.mark.parametrize("topic", list(Topic))
    def test_less_of_a_topic_lowers_its_weight_by_the_quiz_step(
        self, topic: Topic
    ) -> None:
        outcome = resolve(QuizQuestion.FEWER_TOPICS, topic.value)

        label = recommend.TOPIC_LABELS[topic].lower()

        assert outcome == quiz.QuizOutcome(
            digest_style=DigestStyle.BALANCED,
            interests=Interests(topic_weights={topic: 0.7}),
            message=f"Less on {label} from now on.",
        )

    def test_other_weights_are_kept(self) -> None:
        interests = Interests(topic_weights={Topic.POLICY: 0.55, Topic.MODELS: 1.5})

        outcome = resolve(QuizQuestion.TOPICS, "models", interests=interests)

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
        ],
    )
    def test_an_answer_outside_the_question_is_invalid(
        self, question: QuizQuestion, answer: str
    ) -> None:
        assert resolve(question, answer) is QuizError.INVALID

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
    )
    def test_any_text_gives_an_outcome_or_invalid_and_changes_no_input(
        self,
        question: QuizQuestion,
        answer: str,
        style: DigestStyle,
    ) -> None:
        interests = Interests(topic_weights={Topic.MODELS: 1.6})
        before = interests.model_dump()

        outcome = resolve(question, answer, style=style, interests=interests)

        assert interests.model_dump() == before

        valid = (
            answer in {topic.value for topic in Topic}
            if question in {QuizQuestion.TOPICS, QuizQuestion.FEWER_TOPICS}
            else answer in {"less", "same", "more"}
        )

        assert isinstance(outcome, quiz.QuizOutcome) is valid
        assert (outcome is QuizError.INVALID) is not valid

        if isinstance(outcome, quiz.QuizOutcome):  # smell: the other half is INVALID
            # One answer changes the style or the interests, never both.
            assert outcome.digest_style is style or outcome.interests == interests
            assert outcome.message != ""


class TestQuizzesForStories:
    @pytest.mark.parametrize("day", [DAY_FEWER, DAY_LENGTH])
    def test_without_two_topics_only_the_length_is_asked(self, day: str) -> None:
        for stories in ([], [(Topic.MODELS,), (Topic.MODELS,)]):
            asked = quiz.quizzes_for_stories(stories, date=day)

            assert [entry.question for entry in asked] == [QuizQuestion.LENGTH]

    @pytest.mark.parametrize(
        ("day", "second"),
        [(DAY_FEWER, QuizQuestion.FEWER_TOPICS), (DAY_LENGTH, QuizQuestion.LENGTH)],
    )
    def test_the_second_question_alternates_by_day(
        self, day: str, second: QuizQuestion
    ) -> None:
        asked = quiz.quizzes_for_stories([(Topic.MODELS,), (Topic.POLICY,)], date=day)

        assert [entry.question for entry in asked] == [QuizQuestion.TOPICS, second]

    def test_topic_options_are_the_four_most_common_in_order(self) -> None:
        stories = [
            (Topic.AGENTS, Topic.TOOLING),
            (Topic.AGENTS, Topic.MODELS),
            (Topic.AGENTS,),
            (Topic.MODELS,),
            (Topic.POLICY,),
            (Topic.BUSINESS,),
        ]

        more, fewer = quiz.quizzes_for_stories(stories, date=DAY_FEWER)

        assert [(option.answer, option.label) for option in more.options] == [
            ("agents", "Agents"),
            ("models", "Model releases"),
            ("tooling", "Developer tools"),
            ("policy", "Safety and policy"),
        ]

        assert fewer.options == more.options
        assert more.prompt == "Which of today's topics do you want more of?"
        assert fewer.prompt == "Which of today's topics do you want less of?"

    def test_the_length_offers_less_same_more(self) -> None:
        (length,) = quiz.quizzes_for_stories([], date=DAY_LENGTH)

        assert [(option.answer, option.label) for option in length.options] == [
            ("less", "Too long"),
            ("same", "About right"),
            ("more", "Too short"),
        ]

    @given(
        day=st.dates(min_value=date(2020, 1, 1), max_value=date(2035, 1, 1)),
        topics=st.lists(st.sampled_from(list(Topic)), max_size=6),
    )
    def test_every_offered_answer_is_one_resolve_answer_accepts(
        self, day: date, topics: list[Topic]
    ) -> None:
        stories = [(topic,) for topic in topics]

        asked = quiz.quizzes_for_stories(stories, date=day.isoformat())

        assert 1 <= len(asked) <= 2
        assert len({entry.question for entry in asked}) == len(asked)

        assert all(
            isinstance(resolve(entry.question, option.answer), quiz.QuizOutcome)
            for entry in asked
            for option in entry.options
        )
