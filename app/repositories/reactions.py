from enum import StrEnum

from app.adapters.database import ImplementsDatabase
from app.models import FeedbackSignal
from app.models import Model
from app.models import QuizQuestion
from app.models import Topic
from app.repositories._common import from_json


class ReactionKind(StrEnum):
    FEEDBACK = "feedback"
    QUIZ = "quiz"


class Reaction(Model):
    user_id: str
    delivery_id: str
    kind: ReactionKind
    event_id: str | None = None
    source_id: str | None = None
    question: QuizQuestion | None = None
    answer: str | None = None
    signal: FeedbackSignal | None = None


class EventTaste(Model):
    """What a reader's answer about a story teaches."""

    headline: str
    language: str
    topics: tuple[Topic, ...]


def _topics(value: object) -> tuple[Topic, ...]:
    listed = from_json(value)
    known = {topic.value for topic in Topic}

    if not isinstance(listed, list):
        return ()

    return tuple(Topic(name) for name in listed if name in known)


class ReactionRepository:
    __slots__ = ("_db",)

    def __init__(self, db: ImplementsDatabase) -> None:
        self._db = db

    async def add(self, reaction_id: str, reaction: Reaction) -> bool:
        """False when the reader has given this answer before. A quiz question counts
        as answered whatever the answer was."""

        # The bare form: the unique index is on expressions, which cannot be named.
        added = await self._db.execute(
            "INSERT INTO reactions (id, user_id, delivery_id, kind, event_id, "
            "source_id, question, answer, signal, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, app_now()) ON CONFLICT DO NOTHING",
            (
                reaction_id,
                reaction.user_id,
                reaction.delivery_id,
                reaction.kind,
                reaction.event_id,
                reaction.source_id,
                reaction.question,
                reaction.answer,
                reaction.signal,
            ),
        )

        return added == 1

    async def exists(self, reaction: Reaction) -> bool:
        """Compares what the unique index compares."""

        row = await self._db.fetch_one(
            "SELECT 1 AS found FROM reactions "
            "WHERE user_id = ? AND delivery_id = ? AND kind = ? "
            "AND COALESCE(event_id, '') = ? AND COALESCE(source_id, '') = ? "
            "AND COALESCE(question, '') = ? AND COALESCE(signal, '') = ?",
            (
                reaction.user_id,
                reaction.delivery_id,
                reaction.kind,
                reaction.event_id or "",
                reaction.source_id or "",
                reaction.question or "",
                reaction.signal or "",
            ),
        )

        return row is not None

    async def event_taste(self, event_id: str) -> EventTaste | None:
        """From the newest summary of the event, which outlives the edition."""

        row = await self._db.fetch_one(
            "SELECT headline, language, topics_json FROM event_summaries "
            "WHERE event_id = ? ORDER BY created_at DESC, signature LIMIT 1",
            (event_id,),
        )

        if row is None:
            return None

        return EventTaste(
            headline=str(row["headline"]),
            language=str(row["language"]),
            topics=_topics(row["topics_json"]),
        )
