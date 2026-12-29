"""What the image and the cluster expect of `aid deliver`."""

import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from app import metrics
from app.delivery import metrics_port

_IMPORT_WITHOUT = """
import sys
for name in ("fastembed", "playwright", "playwright.async_api"):
    sys.modules[name] = None
import app.cli
import app.commands.deliver
"""


def test_the_command_needs_neither_the_browser_nor_the_embedding_model() -> None:
    finished = subprocess.run(
        [sys.executable, "-c", _IMPORT_WITHOUT],
        check=False,
        capture_output=True,
        text=True,
    )

    assert (finished.returncode, finished.stderr) == (0, "")


def test_the_port_serves_the_metrics_and_no_pages() -> None:
    with TestClient(metrics_port.create_app()) as client:
        shown = client.get("/metrics")

        others = [
            client.get(path).status_code
            for path in ("/", "/docs", "/openapi.json", "/healthz")
        ]

    assert shown.status_code == 200
    assert shown.headers["content-type"] == metrics.CONTENT_TYPE
    assert shown.headers["x-content-type-options"] == "nosniff"
    assert "aid_delivery_queue_depth" in shown.text
    assert others == [404] * 4


def test_the_worker_is_ready_after_a_first_round_of_both_loops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses: list[int] = []

    with TestClient(metrics_port.create_app()) as client:
        for enqueued_at, ticked_at in ((0, 0), (5, 0), (0, 5), (5, 5)):
            monkeypatch.setattr(metrics.LAST_ENQUEUE_TIMESTAMP, "_last", enqueued_at)
            monkeypatch.setattr(metrics.LAST_TICK_TIMESTAMP, "_last", ticked_at)
            statuses.append(client.get("/readyz").status_code)

    assert statuses == [503, 503, 503, 200]


async def test_a_port_that_is_taken_is_reported() -> None:
    async with metrics_port.MetricsPort(port=0) as first:
        assert await first.is_serving()
        port = first._server.servers[0].sockets[0].getsockname()[1]

        async with metrics_port.MetricsPort(port=port) as second:
            assert not await second.is_serving()
