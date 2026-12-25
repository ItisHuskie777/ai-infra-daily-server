"""`aid serve` as a process of its own: both ports, the stop on SIGTERM, and an image
without the packages of the content command."""

import base64
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import pytest

pytestmark = pytest.mark.postgres

_SECRET = f"whsec_{base64.b64encode(b'a key of the serve test').decode()}"
# Runs the command line in a process where the packages the image lacks cannot be
# imported.
_WITHOUT_PACKAGES = (
    "import sys; sys.modules['fastembed'] = None; sys.modules['playwright'] = None; "
    "from app import cli; cli.main()"
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))

        return int(probe.getsockname()[1])


def _command(*words: str, **settings: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", _WITHOUT_PACKAGES, *words],
        env={**os.environ, "LOG_LEVEL": "INFO", **settings},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _pause(process: subprocess.Popen[str]) -> None:
    """A tenth of a second, or less when the process ends."""

    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=0.1)


def _wait_until_closed(port: int, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 10

    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port)).close()
        except ConnectionRefusedError:
            return

        _pause(process)

    pytest.fail("the port is still open")


def _wait_for(url: str, process: subprocess.Popen[str]) -> httpx.Response:
    deadline = time.monotonic() + 30

    while time.monotonic() < deadline and process.poll() is None:
        try:
            return httpx.get(url)
        except httpx.TransportError:
            _pause(process)

    process.kill()
    pytest.fail(f"no answer: {process.communicate()[0]}")


@contextmanager
def _serving(
    postgres_url: str,
) -> Iterator[tuple[subprocess.Popen[str], str, str]]:
    ports = _free_port(), _free_port()

    process = _command(
        "serve",
        DATABASE_URL=postgres_url,
        RESEND_WEBHOOK_SECRETS=_SECRET,
        API_PORT=str(ports[0]),
        INTERNAL_PORT=str(ports[1]),
    )

    public, internal = (f"http://127.0.0.1:{port}" for port in ports)
    _wait_for(f"{public}/healthz", process)

    yield process, public, internal

    if process.poll() is None:
        process.kill()
        process.communicate()


class TestServe:
    def test_it_serves_two_ports_and_stops_cleanly_on_sigterm(
        self, postgres_url: str
    ) -> None:
        with _serving(postgres_url) as (process, public, internal):
            ready = httpx.get(f"{public}/readyz")
            metrics = httpx.get(f"{internal}/metrics")
            hidden = httpx.get(f"{public}/metrics")
            crossed = httpx.get(f"{internal}/signup/sent")
            marker = "a-token-in-a-query-string"
            httpx.get(f"{public}/confirm", params={"token": marker})
            process.send_signal(signal.SIGTERM)
            output = process.communicate(timeout=30)[0]

        assert (ready.status_code, metrics.status_code) == (200, 200)
        assert (hidden.status_code, crossed.status_code) == (404, 404)
        assert "aid_http_requests" in metrics.text
        assert "server" not in ready.headers
        assert process.returncode == 0
        assert "Server stopped." in output
        assert marker not in output

    def test_a_request_in_progress_is_answered_before_the_stop(
        self, postgres_url: str
    ) -> None:
        with _serving(postgres_url) as (process, public, _):
            port = int(public.rpartition(":")[2])
            body = b"token=x"

            with socket.create_connection(("127.0.0.1", port)) as connection:
                connection.sendall(
                    b"POST /quiz HTTP/1.1\r\nHost: localhost\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    b"Expect: 100-continue\r\n"
                    b"Content-Length: %d\r\n\r\n" % len(body)
                )

                # The service has the request and waits for its body.
                started = connection.recv(65_536)
                process.send_signal(signal.SIGTERM)
                _wait_until_closed(port, process)
                connection.sendall(body)
                answer = connection.recv(65_536)

            process.communicate(timeout=30)

        assert started.startswith(b"HTTP/1.1 100")
        assert answer.startswith(b"HTTP/1.1 400")
        assert process.returncode == 0

    def test_a_webhook_secret_of_another_form_stops_the_start(
        self, postgres_url: str
    ) -> None:
        process = _command(
            "serve",
            DATABASE_URL=postgres_url,
            RESEND_WEBHOOK_SECRETS="canary-not-a-provider-secret",
        )

        output = process.communicate(timeout=60)[0]

        assert process.returncode == 3
        assert "RESEND_WEBHOOK_SECRETS" in output
        assert "canary-not" not in output

    def test_without_a_database_it_serves_and_is_not_ready(self) -> None:
        nowhere = f"postgresql://aid@127.0.0.1:{_free_port()}/aid"

        with _serving(nowhere) as (process, public, _):
            ready = httpx.get(f"{public}/readyz", timeout=10)
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=30)

        assert ready.status_code == 503
        assert process.returncode == 0


def test_an_operator_command_runs_in_the_same_image(postgres_url: str) -> None:
    process = _command(
        "admin", "pause", "signup_paused", "--actor", "ops", DATABASE_URL=postgres_url
    )

    output = process.communicate(timeout=60)[0]

    assert (process.returncode, output) == (0, "signup_paused is set\n")
