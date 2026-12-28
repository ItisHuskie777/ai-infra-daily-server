"""Lifting many suppressions after a fault, and whose subscription returns with it."""

from datetime import datetime
from datetime import timedelta

import pytest

from app.repositories.suppressions import SuppressionReason
from app.repositories.users import UserStatus
from app.web import account
from app.web import lifting
from app.web import webhook
from app.web.lifting import Lifted
from app.web.lifting import LiftError
from tests.web.site import Site

_HOUR = timedelta(hours=1)


async def _reader(site: Site, name: str) -> str:
    email = f"{name}@example.org"
    await site.member(email)
    user = await site.ctx.users.find_by_email(email)
    assert user is not None

    return user.id


async def _bounce(
    site: Site,
    user_id: str,
    reason: SuppressionReason = SuppressionReason.HARD_BOUNCE,
) -> None:
    async with site.ctx.database.atomic():
        user = await site.ctx.users.lock(user_id)
        assert user is not None
        assert user.email is not None
        await webhook._suppress(site.ctx, user.email, user, reason)


async def _status(site: Site, user_id: str) -> object:
    return await site.value("SELECT status FROM users WHERE id = ?", user_id)


async def _lift(site: Site, *, since: datetime | None = None) -> object:
    now = await site.ctx.database.now()

    return await lifting.lift_suppressions(
        site.ctx,
        SuppressionReason.HARD_BOUNCE,
        since=since or now - _HOUR,
        until=now + _HOUR,
        actor="operator",
    )


async def test_a_subscription_that_the_suppression_ended_comes_back(site: Site) -> None:
    ann = await _reader(site, "ann")
    await _bounce(site, ann)
    ended = await _status(site, ann)

    result = await _lift(site)

    assert ended == "unsubscribed"
    assert result == Lifted(addresses=1, readers=1)
    assert await _status(site, ann) == "active"
    assert await site.value("SELECT count(*) FROM suppressions") == 0


@pytest.mark.parametrize("is_first", [True, False], ids=["before", "after"])
async def test_a_reader_who_left_by_themselves_stays_away(
    site: Site, *, is_first: bool
) -> None:
    """Also one who asked for it after the bounce, when it changed nothing any more."""

    ann = await _reader(site, "ann")

    if is_first:
        await account.unsubscribe(site.ctx, ann)
        await _bounce(site, ann)
    else:
        await _bounce(site, ann)
        await account.unsubscribe(site.ctx, ann)
        await account.unsubscribe(site.ctx, ann)

    result = await _lift(site)

    assert result == Lifted(addresses=1, readers=0)
    assert await _status(site, ann) == "unsubscribed"

    # Pressing the button again and again fills no table.
    assert (
        await site.value(
            "SELECT count(*) FROM audit_log WHERE action = 'user.unsubscribe'"
        )
        == 1
    )


async def test_a_complaint_is_never_undone(site: Site) -> None:
    """Neither one that came alone nor one after a bounce."""

    ann = await _reader(site, "ann")
    ben = await _reader(site, "ben")
    await _bounce(site, ann, SuppressionReason.COMPLAINT)
    await _bounce(site, ben)
    await _bounce(site, ben, SuppressionReason.COMPLAINT)
    now = await site.ctx.database.now()

    asked = await lifting.lift_suppressions(
        site.ctx,
        SuppressionReason.COMPLAINT,
        since=now - _HOUR,
        until=now + _HOUR,
        actor="operator",
    )

    result = await _lift(site)

    assert asked is LiftError.COMPLAINT
    assert result == Lifted(addresses=0, readers=0)
    assert await _status(site, ann) == await _status(site, ben) == "unsubscribed"


async def test_only_the_time_that_was_named_is_lifted(site: Site) -> None:
    ann = await _reader(site, "ann")
    await _bounce(site, ann)
    ben = await _reader(site, "ben")
    since = await site.ctx.database.now()
    await _bounce(site, ben)

    result = await _lift(site, since=since)

    assert result == Lifted(addresses=1, readers=1)
    assert await _status(site, ann) == "unsubscribed"
    assert await _status(site, ben) == "active"


async def test_readers_an_operator_took_out_stay_out(site: Site) -> None:
    ann = await _reader(site, "ann")
    ben = await _reader(site, "ben")

    for user_id in (ann, ben):
        await _bounce(site, user_id)

    await account.delete(site.ctx, ann)

    await site.ctx.users.change_status(
        ben, UserStatus.SUSPENDED, only_from=(UserStatus.UNSUBSCRIBED,)
    )

    result = await _lift(site)

    assert result == Lifted(addresses=2, readers=0)
    assert await _status(site, ann) == "deleted"
    assert await _status(site, ben) == "suspended"


async def test_what_was_done_is_in_the_audit_log(site: Site) -> None:
    ann = await _reader(site, "ann")
    await _bounce(site, ann)
    await _lift(site)

    rows = await site.store.fetch_all(
        "SELECT actor, action, target FROM audit_log ORDER BY created_at, id"
    )

    assert [tuple(row.values()) for row in rows][-3:] == [
        ("provider", "user.suppress", ann),
        ("operator", "user.restore", ann),
        ("operator", "suppressions.lift", None),
    ]
