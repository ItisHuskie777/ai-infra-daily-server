"""Every error the provider documents, from the fake provider through the real mail
adapter to what becomes of the digests."""

import json
from collections.abc import Mapping
from typing import override

import pytest

from app.adapters import email
from app.adapters.email import ResendEmail
from app.adapters.http import HttpResponse
from app.result import OnSuccess
from scripts import fake_provider
from scripts.fake_provider import Documented
from scripts.fake_provider import Provider
from tests.fakes.delivery import DeliveryWorld
from tests.fakes.http import TableHttp


class _Record:
    def __init__(self) -> None:
        self.lines: list[bytes] = []

    def write(self, data: bytes, /) -> int:
        self.lines.extend(data.splitlines())

        return len(data)

    @property
    def recipients(self) -> list[str]:
        return sorted(json.loads(line)["to"] for line in self.lines)


class _ProviderHttp(TableHttp):
    """Hands the requests to the provider without a network."""

    def __init__(self, provider: Provider) -> None:
        super().__init__()
        self._provider = provider

    @override
    async def post_json(
        self,
        url: str,
        payload: object,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float = 0,
    ) -> OnSuccess[HttpResponse]:
        given = headers or {}

        answer = await self._provider.send_batch(
            authorisation=given.get("authorization"),
            key=given.get("idempotency-key"),
            body=json.dumps(payload).encode(),
        )

        return HttpResponse(
            status=answer.status,
            url=url,
            headers=answer.headers,
            body=json.dumps(answer.body).encode(),
        )


def _provider(record: _Record, *, api_key: str | None = None) -> Provider:
    return Provider(
        record,
        requests_per_second=1_000,
        latency_seconds=0,
        error_rate=0,
        throttle_rate=0,
        stall_rate=0,
        stall_seconds=0,
        seed=0,
        api_key=api_key,
    )


def test_the_adapter_and_the_fake_provider_know_the_same_errors() -> None:
    documented = {(one.status, one.name) for one in fake_provider.DOCUMENTED}

    assert documented == set(email.DOCUMENTED_ERRORS)


@pytest.mark.parametrize(
    "error", fake_provider.DOCUMENTED, ids=lambda one: f"{one.status}-{one.message}"
)
async def test_no_documented_error_loses_repeats_or_blames_a_reader(
    world: DeliveryWorld, error: Documented
) -> None:
    record = _Record()
    provider = _provider(record)
    provider.refuse_next(error)
    ctx = world.context(email=ResendEmail(_ProviderHttp(provider), api_key="re_key"))
    await world.add_users(3)
    await world.add_edition()
    await world.enqueue()

    for _ in range(3):
        await world.deliver(ctx)
        await world.advance(minutes=6)

    is_conflict = error.name == "invalid_idempotent_request"
    expected = [] if is_conflict else [f"user-000{n}@example.org" for n in range(3)]

    assert record.recipients == expected
    assert await world.database.fetch_all("SELECT reason FROM suppressions") == []

    # A conflict says that the key was accepted with other bytes.
    assert set((await world.states()).values()) == {
        "unknown" if is_conflict else "sent"
    }


@pytest.mark.parametrize("api_key", [" ", "re_of_another_account"])
async def test_a_wrong_key_holds_the_digests_until_it_is_mended(
    world: DeliveryWorld, api_key: str
) -> None:
    record = _Record()
    http = _ProviderHttp(_provider(record, api_key="re_key"))
    wrong = ResendEmail(http, api_key=api_key)
    await world.add_users(3)
    await world.add_edition()
    await world.enqueue()

    for _ in range(3):
        await world.deliver(world.context(email=wrong))
        await world.advance(minutes=6)

    waiting = set((await world.states()).values())
    await world.deliver(world.context(email=ResendEmail(http, api_key="re_key")))

    assert waiting == {"built"}
    assert len(record.recipients) == 3
    assert await world.database.fetch_all("SELECT reason FROM suppressions") == []
