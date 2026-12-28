import asyncio
import time
from collections.abc import Sequence
from datetime import UTC
from datetime import datetime
from datetime import timedelta

from app import logging
from app import settings
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.delivery import pace
from app.delivery import sending
from app.delivery._common import DeliveryContext
from app.delivery._common import pause
from app.models import Model
from app.outbox_payload import OutboxPayload
from app.pipeline import render
from app.repositories.outbox_sending import OutboxMail

logger = logging.get_logger(__name__)

_CLAIM_LIMIT = 10
_KEEP_SECONDS = 3_600.0
_PURGE_SECONDS = 60.0


class _Wording(Model):
    subject: str
    request: str
    action: str
    limits: str


_SAME_BROWSER = (
    "The link works once, until {time} UTC, in the browser you asked for it with."
)
_WORDING = {
    "confirm": _Wording(
        subject=f"Confirm your subscription to {render.DIGEST_NAME}",
        request=f"Somebody asked to send {render.DIGEST_NAME} to this address. "
        "Confirm it with this link:",
        action="Confirm the subscription",
        limits=_SAME_BROWSER,
    ),
    "login": _Wording(
        subject=f"Log in to {render.DIGEST_NAME}",
        request=f"Somebody asked to log in to {render.DIGEST_NAME} with this address. "
        "Log in with this link:",
        action="Log in",
        limits=_SAME_BROWSER,
    ),
    "unsubscribe": _Wording(
        subject=f"Unsubscribe from {render.DIGEST_NAME}",
        request=f"Somebody asked to stop {render.DIGEST_NAME} to this address. "
        "Stop it with this link:",
        action="Unsubscribe",
        limits="The link works until {time} UTC.",
    ),
}


def mails_per_second() -> float:
    """What this worker may send of the share that the digests leave."""

    return (
        settings.EMAIL_SENDS_PER_SECOND
        * settings.TRANSACTIONAL_SHARE
        / settings.DELIVERY_WORKERS
    )


def message_for(mail: OutboxMail) -> EmailMessage:
    """Equal mails give equal bytes, since a mail can be asked for twice."""

    payload = OutboxPayload.model_validate_json(mail.payload_json)
    wording = _WORDING[mail.kind]

    limits = wording.limits.format(
        time=f"{payload.expires_at.astimezone(UTC):%H:%M on %Y-%m-%d}"
    )

    address = render.clean_line(settings.COMPANY_ADDRESS)

    html = render.ENVIRONMENT.get_template("account_mail.html.j2").render(
        subject=wording.subject,
        request=wording.request,
        action=wording.action,
        limits=limits,
        url=payload.url,
        company_address=address,
    )

    return EmailMessage(
        sender=settings.EMAIL_FROM_TRANSACTIONAL,
        to=mail.email,
        subject=wording.subject,
        html=html,
        text="\n\n".join(
            [
                f"{wording.request}\n{payload.url}",
                limits,
                "If you did not ask for this, ignore this email. Nothing changes "
                "without the link.",
                address,
            ]
        )
        + "\n",
    )


class OutboxLoop:
    """Goes on while digests are paused: the flag is about digests, and nobody could
    log in or leave otherwise."""

    __slots__ = (
        "_accepted_at",
        "_breaker",
        "_budget",
        "_ctx",
        "_purged_at",
        "_refused_at",
        "_stop",
    )

    def __init__(self, ctx: DeliveryContext, stop: asyncio.Event) -> None:
        self._ctx = ctx
        self._stop = stop
        # Apart from that of the digests: a refused digest domain or a digest rate that
        # is too high says nothing about these.
        self._breaker = pace.Breaker()
        per_second = mails_per_second()

        self._budget = pace.SendBudget(
            per_second=per_second,
            capacity=max(1.0, per_second),
            now=time.monotonic(),
        )

        self._purged_at: float | None = None
        # When this loop last made a request that was accepted, and when each mail was
        # first refused, by the clock of the database.
        self._accepted_at: datetime | None = None
        self._refused_at: dict[str, datetime] = {}

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                was_busy = await self.step()
            except Exception:
                logger.exception("The outbox loop failed; trying again.")
                await pause(self._stop, self._ctx.timings.after_failure)

                continue

            if not was_busy:
                await pause(self._stop, self._ctx.timings.idle)

    async def step(self) -> bool:
        now = time.monotonic()

        if self._purged_at is None or now - self._purged_at > _PURGE_SECONDS:
            self._purged_at = now
            await self._ctx.outbox.purge(keep_seconds=_KEEP_SECONDS)
            oldest = await self._ctx.database.now() - timedelta(seconds=_KEEP_SECONDS)

            self._refused_at = {
                id: at for id, at in self._refused_at.items() if at > oldest
            }

        if self._breaker.is_open(now=now):
            return False

        claimed = await self._ctx.outbox.claim(
            self._ctx.worker, limit=_CLAIM_LIMIT, seconds=self._ctx.timings.batch
        )

        done = 0

        try:
            for mail in claimed:
                if not await self._may_send():
                    break

                with logging.scoped(mail_id=mail.id):
                    await self._send(mail)

                done += 1
        except Exception:
            # The links in the others soon expire. The one that failed may have been
            # sent. It is asked for again under its key, and after them.
            await self._release(claimed[done + 1 :], delay_seconds=0)

            await self._release(
                claimed[done : done + 1],
                delay_seconds=self._ctx.timings.after_failure,
            )

            raise

        await self._release(claimed[done:], delay_seconds=0)

        return len(claimed) > 0

    async def _release(
        self, mails: Sequence[OutboxMail], *, delay_seconds: float
    ) -> None:
        for mail in mails:
            await self._ctx.outbox.release(mail, delay_seconds=delay_seconds)

    async def _may_send(self) -> bool:
        while not self._stop.is_set():
            now = time.monotonic()

            if self._breaker.is_open(now=now):
                return False

            wait = max(
                self._budget.seconds_until(1, now=now),
                self._ctx.requests.seconds_until(1, now=now),
            )

            if wait <= 0:
                self._budget.take(1, now=now)
                self._ctx.requests.take(1, now=now)

                return True

            await pause(self._stop, min(wait, self._ctx.timings.idle))

        return False

    async def _send(self, mail: OutboxMail) -> None:
        # It may have expired while it waited for the rate.
        now = await self._ctx.database.now()

        if mail.expires_at <= now:
            await self._ctx.outbox.remove(mail)

            return

        try:
            message = message_for(mail)
        except Exception:
            logger.exception("A mail could not be written.", extra={"mail_id": mail.id})
            await self._ctx.outbox.fail(mail)

            return

        started = time.monotonic()
        outcome = await self._ctx.email.send_batch([message], idempotency_key=mail.id)
        sending.count_answer(outcome, seconds=time.monotonic() - started)

        if isinstance(outcome, BatchFailure):
            await self._failed(mail, outcome, asked_at=started)

            return

        self._breaker.accepted()
        self._accepted_at = now
        await self._store_end(mail)

    async def _store_end(self, mail: OutboxMail) -> None:
        await sending.stored(self._ctx, lambda: self._ctx.outbox.remove(mail))

    async def _failed(
        self, mail: OutboxMail, failure: BatchFailure, *, asked_at: float
    ) -> None:
        now = time.monotonic()
        wait = failure.retry_after_seconds
        breaker = self._breaker

        match failure.error:
            case EmailError.CONFLICT:
                # The key was accepted for this mail before.
                await self._store_end(mail)

                return
            case EmailError.PERMANENT_BATCH:
                await self._refused(mail)

                return
            case EmailError.NOT_AUTHORISED | EmailError.NOT_CONFIGURED:
                wait = breaker.stopped(now=now)

                logger.error(
                    "The provider refuses the account mails; they wait.",
                    extra={"error": failure.error, "wait_seconds": wait},
                )
            case EmailError.QUOTA:
                wait = breaker.stopped(now=now, wait=wait)
            case EmailError.THROTTLED:
                wait = breaker.throttled(now=now, asked_at=asked_at, wait=wait)
            case _:
                wait = breaker.failed(now=now, asked_at=asked_at, wait=wait)

        await self._ctx.outbox.release(mail, delay_seconds=wait)

    async def _refused(self, mail: OutboxMail) -> None:
        """The mail is at fault only if this process has had another one accepted since
        it was refused first. Until then the key or the domain may be, and the mail
        waits for as long as its link works."""

        first = self._refused_at.get(mail.id)

        if first is None:
            self._refused_at[mail.id] = await self._ctx.database.now()

            if self._breaker.refused(now=time.monotonic()):
                sending.count_refusals()
                logger.error("The provider refuses every account mail; they wait.")
        elif self._accepted_at is not None and self._accepted_at > first:
            del self._refused_at[mail.id]
            await self._ctx.outbox.fail(mail)

            return

        await self._ctx.outbox.release(
            mail, delay_seconds=sending.wait_after_refusal(mail.attempts)
        )
