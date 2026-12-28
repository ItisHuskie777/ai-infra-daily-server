"""`aid deliver` as processes of the operating system, against a provider that is a
process too. The provider writes down every message it accepts, and that file is what
the tests count: not what the workers believe."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from collections.abc import AsyncGenerator
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Sequence
from pathlib import Path

import pytest

from app import metrics
from app.repositories.deliveries import MAX_LOST_CLAIMS
from tests.fakes import delivery
from tests.fakes import dying_worker
from tests.fakes.delivery import DeliveryWorld

pytestmark = [pytest.mark.postgres, pytest.mark.slow]

_ROOT = Path(__file__).resolve().parent.parent.parent
_PATIENCE_SECONDS = 90.0
_USERS = 12
_METRICS_AT_LEAST = 25
_AID_DELIVER = (str(Path(sys.executable).parent / "aid"), "deliver")


def _module(name: str) -> tuple[str, ...]:
    return (sys.executable, "-m", name)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))

        return int(probe.getsockname()[1])


def _wait_until(is_true: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + _PATIENCE_SECONDS

    while not is_true():
        assert time.monotonic() < deadline, f"waited too long until {what}"
        # smell: the other side is a process, which can only be looked at again.
        time.sleep(0.1)


def _get(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return bytes(response.read())
    except OSError:
        return None


class Site:
    """The processes of one test."""

    def __init__(self, address: str, directory: Path) -> None:
        self._address = address
        self._directory = directory
        self._record = directory / "accepted.jsonl"
        self._provider_port = _free_port()
        self._processes: list[subprocess.Popen[bytes]] = []

    def _start(
        self, *command: str, environment: dict[str, str]
    ) -> subprocess.Popen[bytes]:
        log = (self._directory / f"process-{len(self._processes)}.log").open("wb")

        with log:
            process = subprocess.Popen(
                command,
                cwd=_ROOT,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

        self._processes.append(process)

        return process

    def start_provider(self, *, latency_ms: int) -> None:
        self._start(
            *_module("scripts.fake_provider"),
            f"--port={self._provider_port}",
            f"--record={self._record}",
            f"--latency-ms={latency_ms}",
            environment=dict(os.environ),
        )

        url = f"http://127.0.0.1:{self._provider_port}/healthz"
        _wait_until(lambda: _get(url) is not None, "the provider answers")

    def start_worker(
        self, *command: str, **settings: str
    ) -> tuple[subprocess.Popen[bytes], str]:
        """Also the address of its metrics."""

        port = _free_port()

        environment = {
            **os.environ,
            "DATABASE_URL": self._address,
            "DATABASE_POOL_MAX": "4",
            "EMAIL_PROVIDER_BASE_URL": f"http://127.0.0.1:{self._provider_port}",
            "EMAIL_SENDS_PER_SECOND": "1000",
            "EMAIL_REQUESTS_PER_SECOND": "1000",
            "INTERNAL_PORT": str(port),
            "PUBLIC_BASE_URL": "https://digest.example.org",
            "CANARY_PERCENT": "0",
            "LOG_LEVEL": "INFO",
            **settings,
        }

        return (
            self._start(*(command or _AID_DELIVER), environment=environment),
            f"http://127.0.0.1:{port}/metrics",
        )

    @property
    def accepted(self) -> list[dict[str, object]]:
        if not self._record.exists():
            return []

        # The provider may be in the middle of its last line.
        written = self._record.read_text().rpartition("\n")[0]

        return [json.loads(line) for line in written.splitlines()]

    def close(self) -> None:
        for process in self._processes:
            process.kill()
            process.wait()


def _stop(started: Sequence[tuple[subprocess.Popen[bytes], str]]) -> list[int]:
    """Once each worker has begun its work: before that, SIGTERM ends it with 143."""

    for worker, url in started:
        _wait_until(lambda url=url: _get(url) is not None, "a worker has started")
        worker.send_signal(signal.SIGTERM)

    return [worker.wait(_PATIENCE_SECONDS) for worker, _ in started]


@pytest.fixture
def site(postgres_url: str, tmp_path: Path) -> Iterator[Site]:
    built = Site(postgres_url, tmp_path)

    yield built

    built.close()


@pytest.fixture
async def world(postgres_url: str) -> AsyncGenerator[DeliveryWorld]:
    built = await delivery.create_world(delivery.postgres(postgres_url))

    yield built

    await built.database.close()


async def _wait_for_the_end(world: DeliveryWorld) -> dict[str, str]:
    deadline = time.monotonic() + _PATIENCE_SECONDS

    while not set((states := await world.states()).values()) <= {
        "sent",
        "failed",
        "cancelled",
        "skipped",
        "expired",
        "unknown",
    }:
        assert time.monotonic() < deadline, f"still open: {Counter(states.values())}"
        # smell: the workers are processes, which can only be looked at again.
        await asyncio.sleep(0.2)

    return states


@pytest.mark.parametrize("step", dying_worker.STEPS)
async def test_a_worker_killed_at_any_step_costs_nobody_a_digest_and_doubles_none(
    world: DeliveryWorld, site: Site, step: str
) -> None:
    users = await world.add_users(_USERS)
    await world.add_edition()
    await world.enqueue()
    site.start_provider(latency_ms=1_000 if step == "request_sent" else 0)
    dying, _ = site.start_worker(*_module("tests.fakes.dying_worker"), step)

    killed_by = dying.wait(_PATIENCE_SECONDS)
    left = Counter((await world.states()).values())
    # The claims of the dead worker run out.
    await world.advance(minutes=4)
    started = [site.start_worker() for _ in range(2)]
    states = await _wait_for_the_end(world)

    codes = _stop(started)
    assert killed_by == -signal.SIGKILL

    expected = {
        "claimed": "claimed",
        "built": "built",
        "batch_created": "sending",
        "request_sent": "sending",
        "accepted": "sending",
    }

    assert left == {expected[step]: _USERS}
    assert set(states.values()) == {"sent"}
    recipients = [str(entry["to"]) for entry in site.accepted]
    assert sorted(recipients) == [f"{user}@example.org" for user in users]
    assert codes == [0, 0]


async def test_a_digest_that_kills_its_worker_ends_and_the_others_arrive_once(
    world: DeliveryWorld, site: Site
) -> None:
    """Twice it is one of an ordinary batch and takes the others along, which costs them
    the time of two claims. Then it is alone."""

    users = await world.add_users(_USERS)
    await world.add_edition()
    await world.enqueue()
    site.start_provider(latency_ms=0)
    fatal = users[_USERS // 2]
    command = _module("tests.fakes.dying_worker")
    ends: list[int] = []

    for _ in range(MAX_LOST_CLAIMS):
        dying, _ = site.start_worker(*command, f"digest:{fatal}")
        ends.append(dying.wait(_PATIENCE_SECONDS))
        # What it held is free again.
        await world.advance(minutes=4)

    last = site.start_worker(*command, f"digest:{fatal}")
    states = await _wait_for_the_end(world)

    assert _stop([last]) == [0]
    assert ends == [-signal.SIGKILL] * MAX_LOST_CLAIMS
    ended = await world.delivery(fatal)
    assert (ended["state"], ended["error"]) == ("failed", "lost_claims")
    assert Counter(states.values()) == {"sent": _USERS - 1, "failed": 1}
    recipients = [str(entry["to"]) for entry in site.accepted]

    assert sorted(recipients) == [
        f"{user}@example.org" for user in users if user != fatal
    ]

    rows = await world.database.fetch_all(
        "SELECT lost_claims FROM deliveries WHERE user_id <> ?", (fatal,)
    )

    assert {row["lost_claims"] for row in rows} == {2}


async def test_several_workers_send_one_digest_to_each_reader_over_two_days(
    world: DeliveryWorld, site: Site
) -> None:
    await world.add_users(250)
    await world.add_edition()
    site.start_provider(latency_ms=50)
    started = [site.start_worker(DELIVERY_JITTER_MINUTES="1") for _ in range(4)]
    _wait_until(lambda: len(site.accepted) >= 250, "the first day is sent")
    await _wait_for_the_end(world)
    await world.advance(days=1)
    await world.add_edition("next", first=100)
    _wait_until(lambda: len(site.accepted) >= 500, "the second day is sent")
    await _wait_for_the_end(world)

    assert _stop(started) == [0] * 4
    per_day = Counter((entry["to"], entry["subject"]) for entry in site.accepted)
    assert len(per_day) == 500
    assert set(per_day.values()) == {1}


async def test_sigterm_stops_a_worker_cleanly_and_its_port_shows_every_metric(
    world: DeliveryWorld, site: Site
) -> None:
    await world.add_users(3)
    await world.add_edition()
    await world.add_mail("reader")
    await world.enqueue()
    site.start_provider(latency_ms=1_500)
    worker, url = site.start_worker()
    _wait_until(lambda: _get(url) is not None, "the metrics are served")
    shown = (_get(url) or b"").decode()
    deadline = time.monotonic() + _PATIENCE_SECONDS

    while "sending" not in (await world.states()).values():
        assert time.monotonic() < deadline
        # smell: the worker is a process, which can only be looked at again.
        await asyncio.sleep(0.05)

    worker.send_signal(signal.SIGTERM)

    # The batch the provider had was waited for and stored.
    assert worker.wait(_PATIENCE_SECONDS) == 0
    assert set((await world.states()).values()) == {"sent"}
    assert len(site.accepted) >= 3

    names = [
        line.split()[2]
        for line in metrics.render().decode().splitlines()
        # The moment a counter began is shown once it has counted.
        if line.startswith("# TYPE ") and "_created " not in line
    ]

    assert len(names) >= _METRICS_AT_LEAST
    assert [name for name in names if f"# TYPE {name} " not in shown] == []
    assert _get(url.replace("/metrics", "/")) is None
