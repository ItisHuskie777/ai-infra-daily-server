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
        return ServerState(is_writable=True, replicates_synchronously=has_standby)

    ctx = world.context()
    monkeypatch.setattr(settings, "DATABASE_REPLICATION", replication)
    monkeypatch.setattr(type(ctx.database), "server_state", state)

    await FiguresLoop(ctx, asyncio.Event()).refresh()

    assert counted("aid_database_failover_unsafe") == unsafe
