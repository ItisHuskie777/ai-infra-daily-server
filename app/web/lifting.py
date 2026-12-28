from datetime import datetime
from typing import NamedTuple
from typing import override

from app import keys
from app import logging
from app.repositories.suppressions import SuppressionReason
from app.repositories.users import UserStatus
from app.result import OnSuccess
from app.result import ServiceError
from app.web import account
from app.web.context import WebContext

logger = logging.get_logger(__name__)


class LiftError(ServiceError):
    COMPLAINT = "complaint"

    @override
    def service(self) -> str:
        return "suppressions"


class Lifted(NamedTuple):
    addresses: int
    # Readers who get digests again.
    readers: int


async def lift_suppressions(
    ctx: WebContext,
    reason: SuppressionReason,
    *,
    since: datetime,
    until: datetime,
    actor: str,
) -> OnSuccess[Lifted]:
    """For a fault, here or at the provider, that suppressed many addresses at once. A
    subscription comes back if the suppression ended it and the reader has not asked for
    the end since. A complaint is such a wish, so none is lifted here."""

    if reason is SuppressionReason.COMPLAINT:
        return LiftError.COMPLAINT

    restored = 0

    async with ctx.database.atomic():
        endings = await ctx.audit_log.last_actions(account.ENDINGS, since=since)

        # The readers before the suppressions, in the order the webhook has too.
        users = [
            await ctx.users.lock(user_id)
            for user_id, action in sorted(endings.items())
            if action == account.SUPPRESSED
        ]

        lifted = await ctx.suppressions.lift(reason, since=since, until=until)

        for user in users:
            if user is None or user.email is None:
                continue

            if lifted.isdisjoint(keys.macs(ctx.keys.email, user.email)):
                continue

            # Asked again under the lock: the reader may have left a moment ago.
            last = await ctx.audit_log.last_action_on(user.id, account.ENDINGS)

            if last != account.SUPPRESSED:
                continue

            is_restored = await ctx.users.change_status(
                user.id, UserStatus.ACTIVE, only_from=(UserStatus.UNSUBSCRIBED,)
            )

            if not is_restored:
                continue

            restored += 1

            await ctx.audit_log.add(
                ctx.ids.new(), actor=actor, action="user.restore", target=user.id
            )

        await ctx.audit_log.add(
            ctx.ids.new(),
            actor=actor,
            action="suppressions.lift",
            detail={
                "reason": reason.value,
                "since": since.isoformat(),
                "until": until.isoformat(),
                "addresses": len(lifted),
                "readers": restored,
            },
        )

    logger.info(
        "Suppressions lifted.", extra={"addresses": len(lifted), "readers": restored}
    )

    return Lifted(addresses=len(lifted), readers=restored)
