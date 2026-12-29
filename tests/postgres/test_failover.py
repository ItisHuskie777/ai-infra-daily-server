"""What a failover of the database costs, with a real standby. Each test starts two
servers of its own, whatever `TEST_DATABASE_URL` says, so all of them are slow."""

import argparse
import asyncio
import subprocess
from collections import Counter
from collections.abc import AsyncGenerator
from collections.abc import Callable
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest

from app import settings
from app.adapters.postgres import PostgresDatabase
from app.commands import config
from app.repositories.system_flags import SystemFlag
from app.repositories.system_flags import SystemFlagRepository
from app.repositories.users import UserRepository
from tests.fakes import delivery
from tests.fakes import standby
from tests.fakes import stores
from tests.fakes.silent_proxy import SilentProxy
from tests.fakes.standby import Pair
from tests.instrumentation import logs
from tests.postgres.test_worker_processes import Site

pytestmark = [pytest.mark.postgres, pytest.mark.slow]

_READERS = 1_200
_PATIENCE_SECONDS = 120.0
_FINAL = {"sent", "failed", "unknown", "cancelled", "expired", "skipped"}


@pytest.fixture
def pair() -> Iterator[Pair]:
    with standby.pair() as running:
        yield running


async def _make_database(pair: Pair) -> tuple[str, str]:
    """The addresses of the database of the service on the primary and the standby."""

    await stores.create(pair.primary_url, "aid", options="TEMPLATE template0")
    primary = stores.address_of(pair.primary_url, "aid")
    await stores.migrate(PostgresDatabase(primary))
    await pair.catch_up()

    return primary, stores.address_of(pair.standby_url, "aid")


@pytest.fixture
async def moving(pair: Pair) -> AsyncGenerator[tuple[SilentProxy, str, str]]:
    """An address that leads to the primary first, and the two real ones."""

    primary, other = await _make_database(pair)

    async with SilentProxy(primary).running() as proxy:
        yield proxy, primary, other


async def _lock_a_user(database: PostgresDatabase) -> None:
    async with database.atomic():
        await UserRepository(database).lock("nobody")


class TestReadOnlyServer:
    async def test_a_stale_address_costs_time_and_no_connection_for_good(
        self, moving: tuple[SilentProxy, str, str], caplog: pytest.LogCaptureFixture
    ) -> None:
        proxy, primary, other = moving
        proxy.lead_to(other)
        database = PostgresDatabase(proxy.url, pool_max=2)

        first = asyncio.create_task(_lock_a_user(database))
        # smell: the address has to be wrong for some attempts.
        await asyncio.sleep(1)

        waits = logs.interface_records(
            caplog, "The database cannot be reached; trying again."
        )

        proxy.lead_to(primary)
        await first

        assert {wait["error"] for wait in waits} == {"TargetServerAttributeNotMatched"}
        await _lock_a_user(database)
        await database.close()

    async def test_the_address_cannot_ask_for_a_standby(
        self, moving: tuple[SilentProxy, str, str]
    ) -> None:
        _, _, other = moving

        database = PostgresDatabase(
            f"{other}?target_session_attrs=any", reconnect_patience_seconds=0.2
        )

        with pytest.raises(asyncpg.TargetServerAttributeNotMatched):
            await database.connect()

        await database.close()


async def test_a_standby_that_is_away_holds_every_commit_and_is_noticed(
    pair: Pair, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, _ = await _make_database(pair)
    await pair.make_synchronous()
    operator = await stores.login_as(pair.primary_url, "aid", "aid_operator")
    monkeypatch.setattr(settings, "DATABASE_URL", operator)

    check = argparse.Namespace(
        checked=["admin"], database=True, allow_examples=True, connections=None
    )

    database = PostgresDatabase(primary, command_timeout_seconds=1)

    assert await database.confirms_commits()
    assert await config.run(check) == 0

    await pair.stop_replicating()

    assert not await database.confirms_commits()
    assert await config.run(check) == 3
    assert "it confirms no commit" in capsys.readouterr().out

    # What docs/operations/runbooks/service-unavailable.md says about a pause.
    flags = SystemFlagRepository(database)

    with pytest.raises(TimeoutError):
        await flags.change(SystemFlag.DELIVERY_PAUSED, is_set=True, actor="somebody")

    assert await flags.is_set(SystemFlag.DELIVERY_PAUSED)
    await stores.run(primary, "ALTER SYSTEM SET synchronous_standby_names = ''")
    await stores.run(primary, "SELECT pg_reload_conf()")
    assert await database.confirms_commits()
    await database.close()


@pytest.mark.parametrize("is_synchronous", [True, False])
async def test_a_failover_repeats_a_digest_only_without_a_synchronous_standby(
    pair: Pair, tmp_path: Path, *, is_synchronous: bool
) -> None:
    """The case without one shows that the test can tell, and is why the service asks
    for one."""

    primary, other = await _make_database(pair)
    world = await delivery.create_world(delivery.postgres(primary))
    await world.add_users(_READERS)
    await world.add_edition()

    if is_synchronous:
        await pair.make_synchronous()

    site = Site(primary, tmp_path)
    site.start_provider(latency_ms=100)
    after = delivery.DeliveryWorld(PostgresDatabase(other, pool_max=3))

    try:
        await world.enqueue()
        workers = _start_two(site, EMAIL_SENDS_PER_SECOND="150")
        await _until(lambda: len(site.accepted) >= 300)
        await pair.stop_replicating()
        # smell: what is accepted in this time is what a failover can lose.
        await asyncio.sleep(3)
        await pair.lose_the_primary()

        for worker in workers:
            worker.kill()
            worker.wait()

        pair.promote()
        # The claims of the dead workers run out.
        await after.advance(minutes=4)
        site._address = other
        _start_two(site)

        async with asyncio.timeout(_PATIENCE_SECONDS):
            while set((await after.states()).values()) - _FINAL:  # noqa: ASYNC110
                # smell: the workers are processes, which can only be looked at again.
                await asyncio.sleep(0.5)

        mails = Counter(str(message["to"]) for message in site.accepted)
    finally:
        site.close()
        await after.database.close()
        await world.database.close()

    twice = sum(count > 1 for count in mails.values())
    assert len(mails) == _READERS
    assert (twice == 0) is is_synchronous


def _start_two(site: Site, **settings: str) -> list[subprocess.Popen[bytes]]:
    # Small batches, so that many are finished during the lag.
    limits = {"EMAIL_BATCH_MAX_BYTES": "300000", "DELIVERY_WORKERS": "2", **settings}

    return [site.start_worker(**limits)[0] for _ in range(2)]


async def _until(is_true: Callable[[], bool]) -> None:
    async with asyncio.timeout(_PATIENCE_SECONDS):
        while not is_true():  # noqa: ASYNC110  # As above.
            # smell: as above.
            await asyncio.sleep(0.05)
