from datetime import UTC
from datetime import datetime

from app import logging
from app import settings
from app.delivery._common import DeliveryContext
from app.repositories.system_flags import SystemFlag

logger = logging.get_logger(__name__)

SENDS = 1_000
_ACTOR = "aid deliver"
_BEGINNING = datetime(1970, 1, 1, tzinfo=UTC)


async def pause_if_unwelcome(ctx: DeliveryContext) -> bool:
    """Pauses the digests when too many of the last ones bounced or drew a complaint.
    The ratios are of `SENDS` digests also while there were fewer, so one bounce among
    the first ten stops nothing. Digests sent before the flag was last changed do not
    count: an operator who resumed has seen them."""

    states = {state.flag: state for state in await ctx.flags.list_all()}
    flag = states[SystemFlag.DELIVERY_PAUSED]

    if flag.is_set:
        return False

    record = await ctx.figures.sending_record(
        since=flag.updated_at or _BEGINNING, sends=SENDS
    )

    if (
        record.bounces <= settings.BOUNCE_PAUSE_RATIO * SENDS
        and record.complaints <= settings.COMPLAINT_PAUSE_RATIO * SENDS
    ):
        return False

    await ctx.flags.change(SystemFlag.DELIVERY_PAUSED, is_set=True, actor=_ACTOR)

    logger.error(
        "Digests paused: too many bounces or complaints.",
        extra={
            "sends": record.sends,
            "bounces": record.bounces,
            "complaints": record.complaints,
        },
    )

    return True
