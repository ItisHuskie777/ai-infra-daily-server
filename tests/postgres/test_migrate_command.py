import argparse

import pytest

from app import settings
from app.commands import migrate

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
def _server(empty_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DATABASE_URL", empty_url)


async def test_it_applies_the_baseline_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await migrate.run(argparse.Namespace()) == 0
    first = capsys.readouterr().out
    assert await migrate.run(argparse.Namespace()) == 0

    assert first == "applied: 0001_baseline.sql, 0002_grants.sql\n"
    assert capsys.readouterr().out == ("applied: nothing, the schema is current\n")
