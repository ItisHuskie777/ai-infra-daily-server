import pytest

from app import metrics
from app.adapters.postgres import PostgresDatabase
from app.web import readiness
from tests.instrumentation import logs
from tests.postgres.test_adapter import _make_read_only
from tests.web.site import open_site

pytestmark = pytest.mark.postgres


async def test_a_read_only_server_is_not_ready_until_another_takes_its_place(
    postgres_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    database = PostgresDatabase(postgres_url, pool_max=1)
    await database.connect()
    await _make_read_only(database)
    answers: list[tuple[bool, bool]] = []

    async with open_site(database) as site:
        for _ in range(2):
            is_ready = await readiness.is_ready(site.ctx)
            answers.append((is_ready, b"\naid_ready 1.0\n" in metrics.render()))

    assert answers == [(False, False), (True, True)]

    assert (
        logs.interface_record(caplog, "Not ready: the database server is read-only.")
        == {}
    )

    await database.close()
