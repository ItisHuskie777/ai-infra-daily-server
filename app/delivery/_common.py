import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass

from app import settings
from app.adapters.database import ImplementsDatabase
from app.adapters.email import ImplementsEmail
from app.adapters.ids import ImplementsIds
from app.delivery import pace
from app.keys import Keyrings
from app.repositories.deliveries import DeliveryRepository
from app.repositories.delivery_figures import DeliveryFigures
from app.repositories.edition_reader import EditionReader
from app.repositories.outbox_sending import OutboxSendingRepository
from app.repositories.recipients import RecipientRepository
from app.repositories.send_batches import SendBatchRepository
from app.repositories.system_flags import ImplementsSystemFlagRepository
from app.repositories.system_flags import SystemFlagRepository


@dataclass(frozen=True, slots=True)
class Timings:
    """In seconds. A test shortens them; the service runs with these."""

    # How long a worker may hold deliveries without a sign of life.
    claim: float = 180.0
    # The same for a batch. Longer than the provider may take to answer.
    batch: float = 180.0
    tick: float = 30.0
    idle: float = 1.0
    figures: float = 15.0
    sweep: float = 10.0
    after_failure: float = 5.0
    # How long a stop waits for the provider's answers. Below the 90 seconds after
    # which Kubernetes kills the process.
    stop: float = 75.0


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """All that `aid deliver` may use. There is no model and no HTTP client in it."""

    # Names this process in every claim it makes.
    worker: str
    database: ImplementsDatabase
    email: ImplementsEmail
    ids: ImplementsIds
    keyrings: Keyrings
    flags: ImplementsSystemFlagRepository
    deliveries: DeliveryRepository
    batches: SendBatchRepository
    recipients: RecipientRepository
    editions: EditionReader
    outbox: OutboxSendingRepository
    figures: DeliveryFigures
    timings: Timings
    # The provider counts requests over the whole account, so digests and account mails
    # share one budget of them.
    requests: pace.SendBudget


def create_context(
    *,
    worker: str,
    database: ImplementsDatabase,
    email: ImplementsEmail,
    ids: ImplementsIds,
    keyrings: Keyrings,
    timings: Timings | None = None,
) -> DeliveryContext:
    return DeliveryContext(
        worker=worker,
        database=database,
        email=email,
        ids=ids,
        keyrings=keyrings,
        flags=SystemFlagRepository(database),
        deliveries=DeliveryRepository(database),
        batches=SendBatchRepository(database),
        recipients=RecipientRepository(database),
        editions=EditionReader(database),
        outbox=OutboxSendingRepository(database),
        figures=DeliveryFigures(database),
        timings=Timings() if timings is None else timings,
        requests=pace.request_budget(
            per_second=settings.EMAIL_REQUESTS_PER_SECOND,
            workers=settings.DELIVERY_WORKERS,
            now=time.monotonic(),
        ),
    )


async def pause(stop: asyncio.Event, seconds: float) -> None:
    """Waits, but no longer than until the stop."""

    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)
