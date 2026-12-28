import asyncio

import pytest

from app import settings
from app.adapters.database import ServerState
from app.delivery.figures import FiguresLoop
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.delivery import counted


@pytest.mark.parametrize(
    ("replication", "has_standby", "unsafe"),
    [
        ("synchronous", False, 1),
        ("synchronous", True, 0),
        ("storage", False, 0),
        ("none", False, 0),
    ],
)
async def test_a_worker_reports_a_server_whose_failover_would_lose_commits(
    world: DeliveryWorld,
    monkeypatch: pytest.MonkeyPatch,
    replication: str,
    *,
    has_standby: bool,
    unsafe: int,
) -> None:
    async def state(_: object) -> ServerState:
        return ServerState(
            is_writable=True, replicates_synchronously=has_standby, role=""
        )

    ctx = world.context()
    monkeypatch.setattr(settings, "DATABASE_REPLICATION", replication)
    monkeypatch.setattr(type(ctx.database), "server_state", state)

    await FiguresLoop(ctx, asyncio.Event()).refresh()

    assert counted("aid_database_failover_unsafe") == unsafe


async def test_a_worker_reports_hanging_commits_although_nothing_else_answers(
    world: DeliveryWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    confirmed = [False, True]

    async def confirms(_: object) -> bool:
        return confirmed.pop(0)

    async def fail(_: object) -> None:
        raise TimeoutError

    ctx = world.context()
    monkeypatch.setattr(type(ctx.database), "confirms_commits", confirms)
    loop = FiguresLoop(ctx, asyncio.Event())

    with monkeypatch.context() as patch, pytest.raises(TimeoutError):
        patch.setattr(type(ctx.database), "now", fail)
        await loop.refresh()

    assert counted("aid_database_commits_hang") == 1
    await loop.refresh()
    assert counted("aid_database_commits_hang") == 0
