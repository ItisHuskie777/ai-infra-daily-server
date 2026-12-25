"""QA6a over one whole day of the service with every logger at debug.

The fixture of this directory watches each test, with the libraries at the level of
the test run. Here the database driver, the HTTP client and the event loop log too:
at debug the driver writes every statement with its values. The test also counts
what was searched, so that a watch that was handed nothing cannot pass for one that
found nothing.
"""

import logging
from pathlib import Path

import pytest

from app import cli
from app.models import RunStatus
from app.pipeline import preview
from tests.api.test_link_routes import quiz_links
from tests.api.test_owner_api import OWNER_ROUTES
from tests.api.test_owner_api import REFUSED_HEADERS
from tests.api.test_owner_api import send
from tests.fakes.api import OWNER_HEADERS
from tests.fakes.api import api_client
from tests.fakes.world import World
from tests.instrumentation.secrets import Watch

pytestmark = pytest.mark.requirement("QA6a")


def _written(directory: Path) -> str:
    (page,) = directory.glob("digest-*.html")

    return page.read_text(encoding="utf-8")


async def test_a_day_of_the_service_puts_no_secret_anywhere(
    world: World,
    no_secret_leaves: Watch,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    watch = no_secret_leaves
    monkeypatch.setattr(preview, "_DIRECTORY", tmp_path)
    logging.getLogger().setLevel(logging.DEBUG)

    try:
        world.new_items("alpha", 3)
        world.new_items("beta", 2)
        world.adapter.explode("gamma")
        parser = cli._build_parser()
        capsys.readouterr()

        tried = await world.run(dry_run=True)
        assert tried.preview_html is not None
        await preview.write(tried.preview_html, "2026-11-02")
        sent = await world.run()
        again = await world.run()

        for command in (
            ["runs", "list"],
            ["sources", "list"],
            ["prefs", "show"],
            ["verify"],
        ):
            await cli._COMMANDS[command[0]](world.ctx, parser.parse_args(command))

        async with api_client(world) as client:
            for method, path in OWNER_ROUTES:
                await send(client, method, path, OWNER_HEADERS)

                for headers in REFUSED_HEADERS.values():
                    await send(client, method, path, headers)

            await client.get("/api/health")
            await client.get("/feedback", params={"token": "not-a-token"})

            for query in quiz_links(world):
                await client.get("/quiz", params=query)
                await client.post("/quiz", data=query)
    finally:
        logging.getLogger().setLevel(logging.WARNING)

    watch.text("preview", "the file", _written(tmp_path))
    watch.printed("command line", [capsys.readouterr().out])
    await watch.database(world.database)

    assert sent.status is RunStatus.SENT
    assert again.status is RunStatus.SKIPPED
    assert watch.findings == []
    assert watch.searched["email"] == 4
    assert watch.searched["preview"] == 2
    assert watch.searched["output"] == 1
    assert watch.searched["response"] >= len(OWNER_ROUTES) * 9 + 3
    assert watch.searched["database"] > 20
    assert watch.searched["log"] > 500
