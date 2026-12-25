from collections.abc import Sequence
from typing import override

import pydantic

from app.adapters.email import MAX_BATCH_MESSAGES
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.adapters.email import ImplementsEmail
from app.adapters.email import SentBatch


class BatchAttempt(pydantic.BaseModel):
    messages: tuple[EmailMessage, ...]
    idempotency_key: str


class BatchRecorder:
    """The batch endpoint of the provider, with its memory of idempotency keys. A key
    used again with the same messages gives the first answer and sends nothing; with
    other messages it is a conflict.

    `script` queues the outcome of the next calls. A failure is returned and nothing is
    delivered. `lose_reply` queues a call that delivers and then times out."""

    __slots__ = ("_accepted", "_outcomes", "attempts", "delivered")

    def __init__(self) -> None:
        self.attempts: list[BatchAttempt] = []
        self.delivered: list[EmailMessage] = []
        self._outcomes: list[BatchFailure | None] = []
        self._accepted: dict[str, tuple[tuple[EmailMessage, ...], SentBatch]] = {}

    def script(self, *failures: BatchFailure | EmailError) -> None:
        self._outcomes.extend(
            BatchFailure(error=failure) if isinstance(failure, EmailError) else failure
            for failure in failures
        )

    def lose_reply(self, count: int = 1) -> None:
        self._outcomes.extend([None] * count)

    @property
    def recipients(self) -> list[str]:
        return [message.to for message in self.delivered]

    def forget_keys(self) -> None:
        """As the provider does after 24 hours."""

        self._accepted.clear()

    def _accept(
        self, messages: tuple[EmailMessage, ...], idempotency_key: str
    ) -> SentBatch | BatchFailure:
        if idempotency_key in self._accepted:
            first, answer = self._accepted[idempotency_key]

            return (
                answer
                if first == messages
                else BatchFailure(error=EmailError.CONFLICT, status=409)
            )

        answer = SentBatch(
            message_ids=tuple(
                f"msg-{idempotency_key}-{index}" for index in range(len(messages))
            )
        )

        self._accepted[idempotency_key] = (messages, answer)
        self.delivered.extend(messages)

        return answer

    def send(
        self, messages: Sequence[EmailMessage], idempotency_key: str
    ) -> SentBatch | BatchFailure:
        batch = tuple(messages)

        self.attempts.append(
            BatchAttempt(messages=batch, idempotency_key=idempotency_key)
        )

        if not 1 <= len(batch) <= MAX_BATCH_MESSAGES:
            return BatchFailure(error=EmailError.PERMANENT_BATCH, status=422)

        if not self._outcomes:
            return self._accept(batch, idempotency_key)

        failure = self._outcomes.pop(0)

        if failure is not None:
            return failure

        answer = self._accept(batch, idempotency_key)

        return (
            BatchFailure(error=EmailError.TIMEOUT)
            if isinstance(answer, SentBatch)
            else answer
        )


class RecordingEmail(ImplementsEmail):
    __slots__ = ("batches",)

    def __init__(self) -> None:
        self.batches = BatchRecorder()

    @override
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        return self.batches.send(messages, idempotency_key)
