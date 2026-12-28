import asyncio
import time
from collections.abc import Sequence
from datetime import UTC

from app import logging
from app import settings
from app import texts
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.delivery import pace
from app.delivery import sending
from app.delivery._common import DeliveryContext
from app.delivery._common import pause
from app.outbox_payload import OutboxPayload
from app.pipeline import render
from app.repositories.outbox_sending import OutboxMail
from app.texts import WordedMail

logger = logging.get_logger(__name__)

_CLAIM_LIMIT = 10
_KEEP_SECONDS = 3_600.0
_PURGE_SECONDS = 60.0


def _filled(wording: WordedMail) -> WordedMail:
    return WordedMail(
        subject=wording.subject.format(name=render.DIGEST_NAME),
        request=wording.request.format(name=render.DIGEST_NAME),
        action=wording.action,
    )


def message_for(mail: OutboxMail) -> EmailMessage:
    """Equal mails give equal bytes, since a mail can be asked for twice."""

    payload = OutboxPayload.model_validate_json(mail.payload_json)
    said = texts.texts_in(payload.language).account_mail

    match mail.kind:
        case "confirm":
            wording, limits = _filled(said.confirm), said.limits
        case "login":
            wording, limits = _filled(said.login), said.limits
        case _:
            wording, limits = _filled(said.unsubscribe), said.unsubscribe_limits

    if payload.code != "":
        limits = said.code_limits

    until = payload.expires_at.astimezone(UTC)
    limits = limits.format(time=f"{until:%H:%M}", date=f"{until:%Y-%m-%d}")
    address = render.clean_line(settings.COMPANY_ADDRESS)
    code = [f"{said.code}\n{payload.code}\n{said.code_warning}"] if payload.code else []

    html = render.ENVIRONMENT.get_template("account_mail.html.j2").render(
        digest_name=render.DIGEST_NAME,
        language=payload.language.value,
        wording=wording,
        said=said,
        limits=limits,
        url=payload.url,
        code=payload.code,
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
                *code,
                limits,
                said.not_you,
                address,
            ]
        )
        + "\n",
    )


class OutboxLoop:
    """Goes on while digests are paused: the flag is about digests, and nobody could
    log in or leave otherwise."""

    __slots__ = ("_breaker", "_budget", "_ctx", "_purged_at", "_stop")

    def __init__(self, ctx: DeliveryContext, stop: asyncio.Event) -> None:
        self._ctx = ctx
        self._stop = stop
        # Apart from that of the digests: a refused digest domain or a digest rate that
        # is too high says nothing about these.
        self._breaker = pace.Breaker()

        per_second = (
            settings.EMAIL_SENDS_PER_SECOND
            * settings.TRANSACTIONAL_SHARE
            / settings.DELIVERY_WORKERS
        )

        self._budget = pace.SendBudget(
            per_second=per_second,
            capacity=max(1.0, per_second),
            now=time.monotonic(),
        )

        self._purged_at: float | None = None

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

            wait = self._budget.seconds_until(1, now=now)

            if wait <= 0:
                self._budget.take(1, now=now)

                return True

            await pause(self._stop, min(wait, self._ctx.timings.idle))

        return False

    async def _send(self, mail: OutboxMail) -> None:
        # It may have expired while it waited for the rate.
        if mail.expires_at <= await self._ctx.database.now():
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
            await self._failed(mail, outcome)

            return

        self._breaker.accepted()
        await self._store_end(mail)

    async def _store_end(self, mail: OutboxMail) -> None:
        await sending.stored(self._ctx, lambda: self._ctx.outbox.remove(mail))

    async def _failed(self, mail: OutboxMail, failure: BatchFailure) -> None:
        now = time.monotonic()
        wait = failure.retry_after_seconds

        match failure.error:
            case EmailError.CONFLICT:
                # The key was accepted for this mail before.
                await self._store_end(mail)

                return
            case EmailError.PERMANENT_BATCH:
                self._breaker.refused(now=now)

                await sending.suppress_if_invalid(
                    self._ctx,
                    mail.email,
                    failure,
                    now=await self._ctx.database.now(),
                )

                await self._ctx.outbox.fail(mail)

                return
            case EmailError.NOT_AUTHORISED | EmailError.NOT_CONFIGURED:
                wait = self._breaker.failed(now=now, wait=sending.LONG_WAIT_SECONDS)

                logger.error(
                    "The provider refuses the account mails; they wait.",
                    extra={"error": failure.error, "wait_seconds": wait},
                )
            case EmailError.QUOTA:
                wait = self._breaker.failed(
                    now=now, wait=wait or sending.LONG_WAIT_SECONDS
                )
            case _:
                wait = self._breaker.failed(now=now, wait=wait)

        await self._ctx.outbox.release(mail, delay_seconds=wait)
