"""`aid deliver` that kills itself with SIGKILL at a chosen step.

    python -m tests.fakes.dying_worker STEP
    python -m tests.fakes.dying_worker digest:USER

The second one dies whenever it writes the digest of that user, and else goes on.

It is the real command in a process of its own; one method is replaced by one that does
the real work and then ends the process, as the kernel does when memory runs out."""

import asyncio
import os
import signal
import sys
from collections.abc import Sequence
from typing import NoReturn
from typing import cast

from app import cli
from app.adapters.email import BatchFailure
from app.adapters.email import EmailMessage
from app.adapters.email import ResendEmail
from app.adapters.email import SentBatch
from app.delivery import batches
from app.delivery import digests
from app.delivery.digests import DigestLoop
from app.repositories.deliveries import DeliveryRepository

STEPS = ("claimed", "built", "batch_created", "request_sent", "accepted")
# Within this the request is on its way, and before the fake provider accepts it.
_IN_THE_REQUEST_SECONDS = 0.3


def _die() -> NoReturn:
    os.kill(os.getpid(), signal.SIGKILL)

    while True:
        signal.pause()


def _die_after(owner: object, name: str) -> None:
    """After the first call that did something."""

    real = getattr(owner, name)

    async def replaced(*args: object, **kwargs: object) -> object:
        result = cast("object", await real(*args, **kwargs))

        if result:
            _die()

        return result

    setattr(owner, name, replaced)


def _die_while_asking() -> None:
    real = ResendEmail.send_batch

    async def replaced(
        self: ResendEmail, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        asking = asyncio.create_task(
            real(self, messages, idempotency_key=idempotency_key)
        )

        await asyncio.wait([asking], timeout=_IN_THE_REQUEST_SECONDS)
        assert not asking.done()
        _die()

    ResendEmail.send_batch = replaced  # type: ignore[method-assign]


def _die_of_the_digest(user_id: str) -> None:
    real = digests._make_one

    def replaced(order: digests._Order, *args: object) -> object:
        if order.delivery.user_id == user_id:
            _die()

        return real(order, *args)  # type: ignore[arg-type]

    digests._make_one = replaced  # type: ignore[assignment]


def main() -> None:
    step = sys.argv.pop()

    match step:
        case "claimed":
            _die_after(DeliveryRepository, "claim")
        case "built":
            _die_after(DigestLoop, "_store_builds")
        case "batch_created":
            _die_after(batches, "open_batch")
        case "request_sent":
            _die_while_asking()
        case "accepted":
            _die_after(ResendEmail, "send_batch")
        case _ if step.startswith("digest:"):
            _die_of_the_digest(step.removeprefix("digest:"))
        case _:
            sys.exit(f"unknown step: {step}")

    sys.argv = ["aid", "deliver"]
    cli.main()


if __name__ == "__main__":
    main()
