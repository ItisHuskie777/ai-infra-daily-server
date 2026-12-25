from datetime import date as date_type
from datetime import datetime
from datetime import timedelta
from typing import NamedTuple

from app import logging
from app import metrics
from app import settings
from app.delivery import calendar
from app.delivery._common import DeliveryContext
from app.repositories import deliveries
from app.repositories.deliveries import Cohort
from app.repositories.deliveries import EnqueueSlot
from app.repositories.system_flags import SystemFlag

logger = logging.get_logger(__name__)

CHUNK = 2_000
_RESCAN = timedelta(minutes=5)
_FIRST_USER = ""


class _Scan(NamedTuple):
    cohort: Cohort
    local_date: str
    is_canary: bool


class Enqueuer:
    """Makes a delivery for every user whose digest is due. Every worker does this, as
    often as it likes: a user has one delivery for a date, whoever makes it."""

    __slots__ = ("_ctx", "_quiet_until")

    def __init__(self, ctx: DeliveryContext) -> None:
        self._ctx = ctx
        # When to look again at a cohort that had nobody left.
        self._quiet_until: dict[_Scan, datetime] = {}

    async def tick(self) -> int:
        """The number of deliveries made."""

        if await self._ctx.flags.is_set(SystemFlag.DELIVERY_PAUSED):
            return 0

        now = await self._ctx.database.now()

        self._quiet_until = {
            scan: until for scan, until in self._quiet_until.items() if until > now
        }

        made = 0

        for cohort in await self._ctx.deliveries.cohorts():
            for is_canary in (True, False):
                made += await self._enqueue(cohort, now, is_canary=is_canary)

        if made > 0:
            metrics.DELIVERIES.increment(made, state="queued")
            logger.info("Digests queued.", extra={"deliveries": made})

        return made

    async def _enqueue(self, cohort: Cohort, now: datetime, *, is_canary: bool) -> int:
        lead = timedelta(minutes=settings.CANARY_LEAD_MINUTES if is_canary else 0)
        made = 0

        days = calendar.due_days(
            now,
            timezone=cohort.timezone,
            hour=cohort.delivery_hour,
            lead=lead,
            cutoff=timedelta(hours=settings.DELIVERY_CUTOFF_HOURS),
        )

        for day in days:
            scan = _Scan(cohort, day.local_date, is_canary)

            if scan in self._quiet_until:
                continue

            made_for_day = 0

            for slot in _slots(cohort, day, now, lead=lead, is_canary=is_canary):
                made_for_day += await self._fill(slot)

            if made_for_day == 0:
                self._quiet_until[scan] = now + _RESCAN

            made += made_for_day

        return made

    async def _fill(self, slot: EnqueueSlot) -> int:
        made = 0
        after = _FIRST_USER

        while users := await self._ctx.deliveries.enqueue(
            slot, after_user=after, limit=CHUNK
        ):
            made += len(users)
            after = max(users)

        return made


def _slots(
    cohort: Cohort,
    day: calendar.DueDay,
    now: datetime,
    *,
    lead: timedelta,
    is_canary: bool,
) -> list[EnqueueSlot]:
    """One slot for the canary group, and one for each minute the others are spread
    over."""

    minutes = settings.DELIVERY_JITTER_MINUTES
    first_date = date_type.fromisoformat(day.local_date) - timedelta(days=2)

    return [
        EnqueueSlot(
            cohort=cohort,
            local_date=day.local_date,
            due_at=day.due_at - lead + timedelta(minutes=jitter or 0),
            expires_at=day.due_at + timedelta(hours=settings.DELIVERY_CUTOFF_HOURS),
            jitter=jitter,
            jitter_minutes=minutes,
            canary_bound=deliveries.canary_bound(settings.CANARY_PERCENT),
            gap_start=now - timedelta(hours=settings.MIN_DELIVERY_GAP_HOURS),
            gap_first_date=first_date.isoformat(),
        )
        for jitter in ([None] if is_canary else range(minutes))
    ]
