"""The load test and the smoke test count what the fake provider recorded, so a fault in
it would hide a lost or a doubled digest. Its rules are tested without HTTP on a clock
the test moves, and the process once through the real mail adapter."""

import asyncio
import json
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.adapters import http
from app.adapters.email import BatchFailure
from app.adapters.email import EmailError
from app.adapters.email import EmailMessage
from app.adapters.email import ResendEmail
from app.adapters.email import SentBatch
from scripts import fake_provider
from scripts.fake_provider import Answer
from scripts.fake_provider import Provider

_ROOT = Path(__file__).resolve().parents[2]
_BEARER = "Bearer test"


class _Record:
    def __init__(self) -> None:
        self.writes: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self.writes.append(data)

        return len(data)

    @property
    def lines(self) -> list[dict[str, object]]:
        return [json.loads(line) for line in b"".join(self.writes).splitlines()]


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        # Gives the other requests of a test their turn, as a real wait does.
        await asyncio.sleep(0)


def _message(to: object = "reader@example.org") -> dict[str, object]:
    return {
        "from": "Digest <digest@news.example.org>",
        "to": [to],
        "subject": "Today",
        "html": "<p>Hello</p>",
        "text": "Hello",
    }


def _body(count: int = 1) -> bytes:
    return json.dumps([_message(f"r{n}@example.org") for n in range(count)]).encode()


def _provider(
    record: _Record,
    clock: _Clock,
    *,
    requests_per_second: int = 1_000,
    error_rate: float = 0,
    throttle_rate: float = 0,
    stall_rate: float = 0,
    seed: int = 0,
    api_key: str | None = None,
) -> Provider:
    return Provider(
        record,
        requests_per_second=requests_per_second,
        latency_seconds=0.25,
        error_rate=error_rate,
        throttle_rate=throttle_rate,
        stall_rate=stall_rate,
        stall_seconds=70,
        seed=seed,
        api_key=api_key,
        clock=clock,
        wait=clock.wait,
    )


async def _send(
    provider: Provider, key: str | None = "batch-1", body: bytes | None = None
) -> Answer:
    return await provider.send_batch(
        authorisation=_BEARER, key=key, body=_body() if body is None else body
    )


class TestAcceptance:
    async def test_a_full_batch_is_recorded_with_one_id_per_message(self) -> None:
        record = _Record()
        clock = _Clock()

        answer = await _send(_provider(record, clock), body=_body(100))

        assert answer.status == 200

        assert [entry["to"] for entry in record.lines] == [
            f"r{n}@example.org" for n in range(100)
        ]

        assert answer.body["data"] == [{"id": entry["id"]} for entry in record.lines]
        assert {entry["key"] for entry in record.lines} == {"batch-1"}
        assert len(record.writes) == 1
        assert clock.waits == [0.25]

    @pytest.mark.parametrize(
        ("body", "status", "name"),
        [
            (_body(101), 400, "validation_error"),
            (b"[]", 400, "validation_error"),
            (b"not json", 400, "validation_error"),
            (b'[{"to": "reader@example.org"}]', 422, "missing_required_field"),
            (
                json.dumps([_message(), _message() | {"to": []}]).encode(),
                400,
                "validation_error",
            ),
            (
                json.dumps([_message(), _message("nobody")]).encode(),
                400,
                "validation_error",
            ),
            (
                json.dumps([_message() | {"html": None, "text": None}]).encode(),
                422,
                "missing_required_field",
            ),
        ],
        ids=[
            "too-many",
            "none",
            "not-json",
            "missing-field",
            "no-recipient",
            "bad-address",
            "no-content",
        ],
    )
    async def test_a_faulty_batch_is_refused_whole(
        self, body: bytes, status: int, name: str
    ) -> None:
        record = _Record()

        answer = await _send(_provider(record, _Clock()), body=body)

        assert (answer.status, answer.body["name"]) == (status, name)
        assert record.writes == []

    async def test_a_request_without_a_key_of_the_account_is_refused(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock())

        answer = await provider.send_batch(
            authorisation=None, key="batch-1", body=_body()
        )

        assert (answer.status, answer.body["name"]) == (401, "missing_api_key")
        assert record.writes == []

    async def test_a_request_with_the_key_of_another_account_is_refused(self) -> None:
        record = _Record()

        answer = await _send(_provider(record, _Clock(), api_key="another"))

        assert (answer.status, answer.body["name"]) == (401, "validation_error")
        assert record.writes == []


class TestIdempotency:
    async def test_the_same_key_and_body_get_the_first_answer(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock())

        first = await _send(provider)
        second = await _send(provider)

        assert second == first
        assert len(record.lines) == 1

    async def test_the_same_key_with_another_body_is_a_conflict(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock())
        await _send(provider)

        answer = await _send(provider, body=_body(2))

        assert (answer.status, answer.body["name"]) == (
            409,
            "invalid_idempotent_request",
        )

        assert len(record.lines) == 1

    async def test_a_twin_of_a_running_request_is_told_to_come_back(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock())

        first, twin = await asyncio.gather(_send(provider), _send(provider))

        assert first.status == 200

        assert (twin.status, twin.body["name"]) == (
            409,
            "concurrent_idempotent_requests",
        )

        assert len(record.lines) == 1

    async def test_without_a_key_a_repeat_is_sent_again(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock())

        await _send(provider, None)
        await _send(provider, None)

        assert len(record.lines) == 2

    @pytest.mark.parametrize("key", ["", "k" * 257])
    async def test_a_key_of_a_wrong_length_is_refused(self, key: str) -> None:
        answer = await _send(_provider(_Record(), _Clock()), key)

        assert (answer.status, answer.body["name"]) == (400, "invalid_idempotency_key")


class TestRate:
    async def test_the_excess_is_told_to_wait_and_then_let_in(self) -> None:
        record = _Record()
        clock = _Clock()
        provider = _provider(record, clock, requests_per_second=2)
        admitted = [await _send(provider, f"batch-{n}") for n in range(2)]

        refused = await _send(provider, "batch-3")
        clock.now += float(refused.headers["retry-after"])
        later = await _send(provider, "batch-3")

        assert [answer.status for answer in admitted] == [200, 200]
        assert (refused.status, refused.headers["retry-after"]) == (429, "1")
        assert later.status == 200
        assert len(record.lines) == 3


class TestErrors:
    async def test_half_fail_before_and_half_after_accepting(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock(), error_rate=0.4, seed=7)

        answers = [await _send(provider, f"batch-{n}") for n in range(1_000)]

        failed = [n for n, answer in enumerate(answers) if answer.status == 500]
        accepted = {entry["key"] for entry in record.lines}
        lost = [n for n in failed if f"batch-{n}" in accepted]
        assert len(failed) == pytest.approx(400, abs=60)
        assert len(lost) == pytest.approx(200, abs=50)

    async def test_retrying_until_accepted_records_every_batch_once(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock(), error_rate=0.5, seed=7)

        for n in range(200):
            while (await _send(provider, f"batch-{n}")).status != 200:
                pass

        assert [entry["key"] for entry in record.lines] == [
            f"batch-{n}" for n in range(200)
        ]

    async def test_a_seed_repeats_the_outcomes(self) -> None:
        runs = [
            [(await _send(provider, f"batch-{n}")).status for n in range(50)]
            for provider in (
                _provider(_Record(), _Clock(), error_rate=0.5, seed=3),
                _provider(_Record(), _Clock(), error_rate=0.5, seed=3),
            )
        ]

        assert runs[0] == runs[1]
        assert set(runs[0]) == {200, 500}

    async def test_a_busy_provider_accepts_nothing_and_asks_to_wait(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock(), throttle_rate=1)

        answer = await _send(provider)

        assert (answer.status, answer.headers) == (429, {"retry-after": "1"})
        assert record.lines == []
        assert provider.outcomes["throttled_at_random"] == 1

    async def test_a_stalled_answer_is_of_an_accepted_batch(self) -> None:
        record = _Record()
        provider = _provider(record, _Clock(), stall_rate=1)

        stalled = await _send(provider)
        repeated = await _send(provider)

        assert (stalled.status, stalled.stall_seconds) == (200, 70)
        assert repeated.body == stalled.body
        assert len(record.lines) == 1
        assert provider.outcomes["stalled_after_accepting"] == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["--port", "0"],
        ["--error-rate", "1.5"],
        ["--requests-per-second", "0"],
        ["--latency-ms", "-1"],
    ],
)
def test_an_argument_out_of_range_is_a_usage_error(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        fake_provider.build_parser().parse_args(
            ["--port", "8025", "--record", "sent.jsonl", *arguments]
        )

    assert stopped.value.code == 2


def _is_up(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/healthz", timeout=1):
            return True
    except urllib.error.URLError:
        return False


@pytest.fixture
def process(tmp_path: Path) -> Iterator[tuple[subprocess.Popen[bytes], str]]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    command = [sys.executable, "-m", "scripts.fake_provider", "--port", str(port)]
    url = f"http://127.0.0.1:{port}"

    with subprocess.Popen(
        [*command, "--record", str(tmp_path / "sent.jsonl")], cwd=_ROOT
    ) as running:
        while running.poll() is None and not _is_up(url):
            pass

        yield running, url
        running.kill()


async def test_the_process_serves_the_mail_adapter_and_its_record_survives_a_kill(
    process: tuple[subprocess.Popen[bytes], str], tmp_path: Path
) -> None:
    running, url = process
    client = http.create(user_agent="test", post_origins=(url,))
    adapter = ResendEmail(client, api_key="test", base_url=url)

    messages = [
        EmailMessage(
            sender="Digest <digest@news.example.org>",
            to=f"r{n}@example.org",
            subject="Today",
            html="<p>Hello</p>",
            text="Hello",
        )
        for n in range(2)
    ]

    sent = await adapter.send_batch(messages, idempotency_key="batch-1")
    repeated = await adapter.send_batch(messages, idempotency_key="batch-1")
    conflict = await adapter.send_batch(messages[:1], idempotency_key="batch-1")
    await client.close()
    running.kill()
    running.wait()

    lines = [
        json.loads(line) for line in (tmp_path / "sent.jsonl").read_text().splitlines()
    ]

    assert isinstance(sent, SentBatch)
    assert [line["id"] for line in lines] == list(sent.message_ids)
    assert [line["to"] for line in lines] == ["r0@example.org", "r1@example.org"]
    assert repeated == sent
    assert isinstance(conflict, BatchFailure)
    assert conflict.error is EmailError.CONFLICT
