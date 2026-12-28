from app import keys
from app import logging
from app.repositories.users import User
from app.repositories.users import UserStatus
from app.web.context import WebContext

logger = logging.get_logger(__name__)

# `aid admin users deleted` reads this action back from the audit log.
DELETED = "user.delete"
_SELF = "user"


async def delete(ctx: WebContext, user_id: str, *, actor: str = _SELF) -> bool:
    """False when there is no such user or the account is deleted already. The
    suppression of the address stays, as it holds no address."""

    async with ctx.database.atomic():
        user = await ctx.users.lock(user_id)

        if user is None or user.status is UserStatus.DELETED:
            return False

        await ctx.account_data.erase(user_id)

        await ctx.audit_log.add(
            ctx.ids.new(), actor=actor, action=DELETED, target=user_id
        )

    logger.info("Account deleted.", extra={"user_id": user_id})

    return True


async def export(ctx: WebContext, user: User) -> dict[str, object]:
    data = await ctx.account_data.export(
        user.id,
        email_hmacs=() if user.email is None else keys.macs(ctx.keys.email, user.email),
    )

    return {"exported_at": ctx.clock.now().isoformat(), **data.model_dump(mode="json")}


async def unsubscribe(ctx: WebContext, user_id: str) -> bool:
    """As often as it is asked. False when the account is gone: a link in an old mail
    then stops nothing, though its reader may have signed up again under a new id."""

    async with ctx.database.atomic():
        user = await ctx.users.lock(user_id)

        if user is None or user.status is UserStatus.DELETED:
            logger.info("Unsubscribed from an account that is gone.")

            return False

        changed = await ctx.users.change_status(
            user_id, UserStatus.UNSUBSCRIBED, only_from=(UserStatus.ACTIVE,)
        )

        await ctx.deliveries.cancel_open(user_id)

        if changed:
            await ctx.audit_log.add(
                ctx.ids.new(), actor=_SELF, action="user.unsubscribe", target=user_id
            )

    logger.info("Unsubscribed.", extra={"user_id": user_id, "is_change": changed})

    return True
