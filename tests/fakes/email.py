from typing import override

import pydantic

from app.adapters.email import EmailError
from app.adapters.email import ImplementsEmail
from app.result import OnSuccess


class SentEmail(pydantic.BaseModel):
    to: str
    subject: str
    html: str
    text: str
    idempotency_key: str


class RecordingEmail(ImplementsEmail):
    """Records every send. `attempts` holds each call; `delivered` holds one entry per
    idempotency key, which is what the owner's inbox would show, since the provider
    does not send a repeated key twice.

    `fail_next` makes the next calls return an error without delivering. `lose_reply`
    makes the next call deliver and still return an error, which is a timeout after
    the provider accepted the message."""

    __slots__ = ("_failures", "_lost_replies", "attempts", "delivered")

    def __init__(self) -> None:
        self.attempts: list[SentEmail] = []
        self.delivered: list[SentEmail] = []
        self._failures: list[EmailError] = []
        self._lost_replies = 0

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
