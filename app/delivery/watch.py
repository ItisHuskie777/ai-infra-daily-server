from datetime import datetime
from datetime import timedelta

from app import logging
from app import mail_budgets
from app import metrics
from app import settings
from app.delivery._common import DeliveryContext
from app.models import Model
from app.repositories.mail_reputation import MailReputationRepository
from app.repositories.system_flags import SystemFlag
from app.repositories.system_flags import SystemFlagState

logger = logging.get_logger(__name__)

# One mailing of every reader, and longer than the provider tries to deliver a mail. In
# a whole day, the healthy digests of yesterday at this hour would hide the bad ones of
# today.
WINDOW = timedelta(hours=20)
# With fewer mails than this nothing pauses. Two complaints among a hundred readers are
# far above the limit of the provider, and one may be a slip.
LEAST_BOUNCES = 5
LEAST_COMPLAINTS = 2
# The least also grows with all mail of the window. Otherwise a stranger who signs up
# five invented addresses would close sign-up for a service of any size. Together with
# the ratios it stays below the limits of the provider for the whole account: 3 % and
# 0.1 % of bounces, 0.06 % and 0.01 % of complaints.
LEAST_BOUNCE_SHARE = 0.001
LEAST_COMPLAINT_SHARE = 0.0001
_ACTOR = "aid deliver"


class _Stream(Model):
    """Mail from one of the two sending domains, and what stops it."""

    name: str
    flag: SystemFlag


class _Sent(Model):
    digests: int
    account_mails: int


class _Evidence(Model):
    sends: int
    bounces: int
    complaints: int
    bounce_level: float
    complaint_level: float


_DIGESTS = _Stream(name="digest", flag=SystemFlag.DELIVERY_PAUSED)
_ACCOUNT_MAIL = _Stream(name="account", flag=SystemFlag.SIGNUP_PAUSED)


def level(count: int, *, sends: int, ratio: float, least: float) -> float:
    """1 is the pause, and half of it half the way in both conditions: enough mails, and
    a large enough part of all."""

    enough = count / least

    return enough if sends == 0 else min(enough, count / sends / ratio)


async def _count_sent(
    ctx: DeliveryContext, mail: MailReputationRepository, *, since: datetime
) -> _Sent:
    return _Sent(
        digests=await mail.digests_sent(since=since),
        account_mails=await mail.account_mails_sent(
            mail_budgets.buckets_of_all_mail(ctx.keyrings.rate_limit), since=since
        ),
    )


async def _weigh(
    ctx: DeliveryContext, stream: _Stream, *, since: datetime
) -> _Evidence:
    mail = MailReputationRepository(ctx.database)
    account_domain = settings.domain_of(settings.EMAIL_FROM_TRANSACTIONAL)
    read = mail.reported_of if stream is _ACCOUNT_MAIL else mail.reported_of_others
    reported = await read(account_domain, since=since)

    # NOTE: The sends are many rows, and on most ticks there is nothing to hold against
    # them.
    sent = (
        _Sent(digests=0, account_mails=0)
        if reported.bounces == reported.complaints == 0
        else await _count_sent(ctx, mail, since=since)
    )

    sends = sent.account_mails if stream is _ACCOUNT_MAIL else sent.digests
    everything = sent.digests + sent.account_mails

    return _Evidence(
        sends=sends,
        bounces=reported.bounces,
        complaints=reported.complaints,
        bounce_level=level(
            reported.bounces,
            sends=sends,
            ratio=settings.BOUNCE_PAUSE_RATIO,
            least=max(LEAST_BOUNCES, LEAST_BOUNCE_SHARE * everything),
        ),
        complaint_level=level(
            reported.complaints,
            sends=sends,
            ratio=settings.COMPLAINT_PAUSE_RATIO,
            least=max(LEAST_COMPLAINTS, LEAST_COMPLAINT_SHARE * everything),
        ),
    )


async def _pause(
    ctx: DeliveryContext, stream: _Stream, seen: SystemFlagState, evidence: _Evidence
) -> bool:
    dropped = 0

    async with ctx.database.atomic():
        if not await ctx.flags.set_unless_changed(seen, actor=_ACTOR):
            return False

        if stream is _ACCOUNT_MAIL:
            # A flood is queued much faster than it is sent.
            mail = MailReputationRepository(ctx.database)
            dropped = await mail.drop_waiting_confirmations()

    logger.error(
        "Mail paused: too many bounces or complaints.",
        extra={
            "flag": stream.flag,
            "sends": evidence.sends,
            "bounces": evidence.bounces,
            "complaints": evidence.complaints,
            "dropped": dropped,
        },
    )

    return True


async def _watch(
    ctx: DeliveryContext, stream: _Stream, seen: SystemFlagState, *, now: datetime
) -> bool:
    if seen.is_set:
        return False

    # NOTE: An operator who resumed has seen what came of the mails before, so only
    # mails sent after that count, also when their events are still to come.
    since = max(now - WINDOW, seen.updated_at or now - WINDOW)
    evidence = await _weigh(ctx, stream, since=since)
    levels = {"bounce": evidence.bounce_level, "complaint": evidence.complaint_level}

    for event, value in levels.items():
        metrics.UNWELCOME_LEVEL.set(value, mail=stream.name, event=event)

    if max(levels.values()) < 1:
        return False

    return await _pause(ctx, stream, seen, evidence)


async def pause_if_unwelcome(ctx: DeliveryContext) -> bool:
    """Pauses the digests, or sign-up, when too many of its mails of the last hours
    bounced or drew a complaint. True when it has just paused one of them."""

    now = await ctx.database.now()
    states = {state.flag: state for state in await ctx.flags.list_all()}

    paused = [
        await _watch(ctx, stream, states[stream.flag], now=now)
        for stream in (_DIGESTS, _ACCOUNT_MAIL)
    ]

    return any(paused)
