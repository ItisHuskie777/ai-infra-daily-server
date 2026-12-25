from collections.abc import Sequence
from typing import override

import pydantic

from app.adapters.email import MAX_BATCH_MESSAGES
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.adapters.email import ImplementsEmail
from app.adapters.email import SentBatch
from app.result import OnSuccess


class SentEmail(pydantic.BaseModel):
    to: str
    subject: str
    html: str
    text: str
    idempotency_key: str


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
    """Records every send. `attempts` holds each call; `delivered` holds one entry per
    idempotency key, which is what the owner's inbox would show, since the provider
    does not send a repeated key twice.

    `fail_next` makes the next calls return an error without delivering. `lose_reply`
    makes the next call deliver and still return an error, which is a timeout after
    the provider accepted the message.

    `batches` is the batch endpoint, which is scripted and read apart."""

    __slots__ = ("_failures", "_lost_replies", "attempts", "batches", "delivered")

    def __init__(self) -> None:
        self.attempts: list[SentEmail] = []
        self.delivered: list[SentEmail] = []
        self._failures: list[EmailError] = []
        self._lost_replies = 0
        self.batches = BatchRecorder()

    def fail_next(self, count: int = 1, error: EmailError = EmailError.NETWORK) -> None:
        self._failures.extend([error] * count)

    def fail_always(self, error: EmailError = EmailError.NETWORK) -> None:
        self.fail_next(1_000_000, error)

    def recover(self) -> None:
        self._failures.clear()
        self._lost_replies = 0

    def lose_reply(self, count: int = 1) -> None:
        self._lost_replies += count

    @property
    def delivered_keys(self) -> list[str]:
        return [message.idempotency_key for message in self.delivered]

    @override
    async def send(
        self, *, to: str, subject: str, html: str, text: str, idempotency_key: str
    ) -> OnSuccess[str]:
        message = SentEmail(
            to=to,
            subject=subject,
            html=html,
            text=text,
            idempotency_key=idempotency_key,
        )

        self.attempts.append(message)

        if self._failures:
            return self._failures.pop(0)

        if idempotency_key not in self.delivered_keys:
            self.delivered.append(message)

        if self._lost_replies > 0:
            self._lost_replies -= 1

            return EmailError.NETWORK

        return f"msg-{idempotency_key}"

    @override
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        return self.batches.send(messages, idempotency_key)
