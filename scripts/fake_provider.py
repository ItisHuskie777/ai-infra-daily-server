"""A mail provider for tests: a separate HTTP process with the batch endpoint of Resend.

    uv run python -m scripts.fake_provider --port 8025 --record sent.jsonl
        [--requests-per-second 10] [--latency-ms 0] [--error-rate 0]
        [--throttle-rate 0] [--stall-rate 0] [--stall-seconds 70] [--seed 0]
        [--api-key KEY]

It listens on the loopback address and sends nothing. `POST /emails/batch` keeps the
documented limits (https://resend.com/docs/api-reference/emails/send-batch-emails):

- at most 100 messages in a batch, each with a sender, a subject, content and valid
  recipients; otherwise 400 or 422, and no message of the batch is accepted;
- a number of requests in any second; beyond it 429 with `Retry-After`;
- an idempotency key belongs to the first body accepted under it: the same body gets the
  first answer again, another body gets 409 `invalid_idempotent_request`, and a request
  whose twin is still running gets 409 `concurrent_idempotent_requests`;
- an `Authorization` header that holds no key gets 400 `validation_error`, the name a
  faulty message has too, and with `--api-key` any other key gets 401.

`DOCUMENTED` lists every error the provider documents for this endpoint. A test can ask
for any of them.

`--error-rate` is the share of the requests within the limits that end in a 500. Half
of them fail before the batch is accepted and half after, when only the answer is lost.
`--throttle-rate` is the share answered with 429 although the limit is not reached, as a
provider does that is busy itself. `--stall-rate` is the share accepted at once and
answered only after `--stall-seconds`, which should be longer than the client waits. The
seed fixes the order of the outcomes.

Every accepted recipient is one line of JSON in the `--record` file, with the fields
`at`, `key`, `index`, `id`, `to`, `from` and `subject`. The lines of a batch are handed
to the operating system in one write before the answer, so killing this process loses
none. The file is appended to. The keys live in memory: a restarted provider has
forgotten them, and would accept a repeated batch again.

`GET /healthz` answers once the process can take requests. `GET /outcomes` counts the
requests by what became of them, so that a test can tell whether its faults happened."""

import argparse
import asyncio
import hashlib
import json
import math
import random
import re
import time
import uuid
from collections import Counter
from collections import deque
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from typing import Protocol

import pydantic
import uvicorn
from fastapi import FastAPI
from fastapi import Request
from fastapi import Response

MAX_BATCH_MESSAGES = 100
MAX_KEY_LENGTH = 256
MAX_RECIPIENTS = 50
_WINDOW_SECONDS = 1.0
_ADDRESS = re.compile(r"(?:[^<>]*<)?[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+>?")


class Documented(NamedTuple):
    status: int
    name: str
    message: str


# From https://resend.com/docs/api-reference/errors, in the order there and without what
# only other endpoints answer.
DOCUMENTED = (
    Documented(400, "invalid_idempotency_key", "Keys have 1 to 256 characters."),
    Documented(400, "validation_error", "An error was found with one or more fields."),
    Documented(400, "validation_error", "API key is invalid"),
    Documented(401, "missing_api_key", "Missing API Key"),
    Documented(401, "restricted_api_key", "This API key is restricted."),
    Documented(401, "validation_error", "API key is invalid"),
    Documented(403, "invalid_permission", "Access token is missing required scopes."),
    Documented(403, "restricted_api_key", "API key is not active"),
    Documented(403, "suspended_api_key", "This API key is suspended"),
    Documented(403, "validation_error", "The `example.org` domain is not verified."),
    Documented(404, "not_found", "The requested endpoint does not exist."),
    Documented(405, "method_not_allowed", "Method is not allowed for the path."),
    Documented(409, "concurrent_idempotent_requests", "Another request in progress."),
    Documented(409, "invalid_idempotent_request", "The key was used for another body."),
    Documented(409, "resource_locked", "Another request is updating this resource."),
    Documented(422, "invalid_attachment", "Attachment needs `content` or `path`."),
    Documented(422, "invalid_parameter", "The `parameter` must be a valid UUID."),
    Documented(422, "missing_required_field", "Missing one or more required fields."),
    Documented(422, "missing_required_parameter", "Missing required parameters."),
    Documented(429, "daily_quota_exceeded", "Daily email sending quota exceeded."),
    Documented(429, "monthly_quota_exceeded", "Monthly email sending quota exceeded."),
    Documented(429, "rate_limit_exceeded", "Too many requests."),
    Documented(500, "application_error", "An unexpected error occurred."),
    Documented(503, "dns_lookup_failed", "Could not check DNS for the host."),
    Documented(503, "service_unavailable", "API is temporarily unavailable"),
)


class _Message(pydantic.BaseModel):
    sender: str = pydantic.Field(alias="from")
    to: list[str] | str
    subject: str
    html: str | None = None
    text: str | None = None

    @property
    def recipients(self) -> list[str]:
        return [self.to] if isinstance(self.to, str) else self.to


_BATCH = pydantic.TypeAdapter(list[_Message])


class Answer(pydantic.BaseModel):
    status: int
    body: dict[str, object]
    headers: dict[str, str] = {}
    # How long the answer is held back after everything else is done.
    stall_seconds: float = 0


class RecordFile(Protocol):
    def write(self, data: bytes, /) -> int | None: ...


def _refusal(
    status: int, name: str, message: str, *, headers: Mapping[str, str] | None = None
) -> Answer:
    return Answer(
        status=status,
        body={"statusCode": status, "name": name, "message": message},
        headers=dict(headers or {}),
    )


def _parsed(body: bytes) -> list[_Message] | Answer:
    try:
        messages = _BATCH.validate_json(body)
    except pydantic.ValidationError as error:
        # NOTE: Pydantic has no parser that does not raise.
        is_missing = any(entry["type"] == "missing" for entry in error.errors())

        if is_missing:
            return _refusal(422, "missing_required_field", "A field is missing.")

        return _refusal(400, "validation_error", "The body is not a list of messages.")

    if not 1 <= len(messages) <= MAX_BATCH_MESSAGES:
        return _refusal(
            400, "validation_error", f"A batch has 1 to {MAX_BATCH_MESSAGES} messages."
        )

    for index, message in enumerate(messages):
        if message.html is None and message.text is None:
            return _refusal(
                422, "missing_required_field", f"Message {index} has no content."
            )

        addresses = [message.sender, *message.recipients]

        if not 1 <= len(message.recipients) <= MAX_RECIPIENTS or not all(
            _ADDRESS.fullmatch(address) for address in addresses
        ):
            return _refusal(
                400, "validation_error", f"Message {index} has an invalid address."
            )

    return messages


class Provider:
    """The rules of the endpoint without HTTP. The clock and the wait are handed in, so
    that a test decides what time it is."""

    def __init__(
        self,
        record: RecordFile,
        *,
        requests_per_second: int,
        latency_seconds: float,
        error_rate: float,
        throttle_rate: float = 0,
        stall_rate: float = 0,
        stall_seconds: float = 0,
        seed: int,
        api_key: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._record = record
        self._requests_per_second = requests_per_second
        self._latency_seconds = latency_seconds
        self._error_rate = error_rate
        self._throttle_rate = throttle_rate
        self._stall_rate = stall_rate
        self._stall_seconds = stall_seconds
        # The outcomes of a test must be repeatable, not hard to guess.
        self._random = random.Random(seed)
        self._api_key = api_key
        self._clock = clock
        self._wait = wait
        self._asked_for: deque[Documented] = deque()
        self._admitted: deque[float] = deque()
        self._answers: dict[str, tuple[bytes, Answer]] = {}
        self._running: set[str] = set()
        self.outcomes: Counter[str] = Counter()

    def refuse_next(self, *errors: Documented) -> None:
        """The next requests get these answers, and nothing of them is accepted."""

        self._asked_for.extend(errors)

    async def send_batch(
        self, *, authorisation: str | None, key: str | None, body: bytes
    ) -> Answer:
        answer = await self._send_batch(authorisation, key, body)
        self.outcomes[str(answer.status)] += 1

        return answer

    async def _send_batch(
        self, authorisation: str | None, key: str | None, body: bytes
    ) -> Answer:
        refused = self._refused(authorisation, key)

        if refused is not None:
            return refused

        digest = hashlib.sha256(body).digest()

        if key is None:
            return await self._handled(key, digest, body)

        if key in self._running:
            return _refusal(
                409,
                "concurrent_idempotent_requests",
                "Another request with this key is in progress.",
            )

        self._running.add(key)

        try:
            return await self._handled(key, digest, body)
        finally:
            self._running.discard(key)

    def _refused(  # noqa: PLR0911  # One for each rule.
        self, authorisation: str | None, key: str | None
    ) -> Answer | None:
        retry_after = self._seconds_until_admitted()

        if retry_after is not None:
            return _refusal(
                429,
                "rate_limit_exceeded",
                f"At most {self._requests_per_second} requests per second.",
                headers={"retry-after": str(retry_after)},
            )

        if self._asked_for:
            return _refusal(*self._asked_for.popleft())

        if authorisation is None:
            return _refusal(401, "missing_api_key", "Missing API key.")

        scheme, _, given = authorisation.partition(" ")

        if scheme != "Bearer" or given.strip() == "":
            return _refusal(400, "validation_error", "API key is invalid")

        if self._api_key is not None and given != self._api_key:
            return _refusal(401, "validation_error", "API key is invalid")

        if key is not None and not 1 <= len(key) <= MAX_KEY_LENGTH:
            return _refusal(
                400,
                "invalid_idempotency_key",
                f"A key has 1 to {MAX_KEY_LENGTH} characters.",
            )

        return None

    def _seconds_until_admitted(self) -> int | None:
        """None admits the request and counts it. A refused one does not count, so a
        client that waits as told is let in."""

        now = self._clock()

        while self._admitted and now - self._admitted[0] >= _WINDOW_SECONDS:
            self._admitted.popleft()

        if len(self._admitted) < self._requests_per_second:
            self._admitted.append(now)

            return None

        return max(1, math.ceil(self._admitted[0] + _WINDOW_SECONDS - now))

    async def _handled(self, key: str | None, digest: bytes, body: bytes) -> Answer:
        # Drawn before the wait, so that the order of arrival alone decides.
        draw = self._random.random()
        await self._wait(self._latency_seconds)

        if draw < self._error_rate / 2:
            self.outcomes["failed_before_accepting"] += 1

            return _refusal(500, "internal_server_error", "Failed before accepting.")

        throttled_from = 1 - self._throttle_rate

        if draw >= throttled_from:
            self.outcomes["throttled_at_random"] += 1

            return _refusal(
                429,
                "rate_limit_exceeded",
                "The provider is busy.",
                headers={"retry-after": "1"},
            )

        answer = self._answered(key, digest, body)

        if draw < self._error_rate:
            self.outcomes["failed_after_accepting"] += 1

            return _refusal(500, "internal_server_error", "Failed after accepting.")

        if draw >= throttled_from - self._stall_rate:
            self.outcomes["stalled_after_accepting"] += 1

            return answer.model_copy(update={"stall_seconds": self._stall_seconds})

        return answer

    def _answered(self, key: str | None, digest: bytes, body: bytes) -> Answer:
        earlier = self._answers.get(key) if key is not None else None

        if earlier is not None:
            first_digest, answer = earlier

            if first_digest == digest:
                return answer

            return _refusal(
                409,
                "invalid_idempotent_request",
                "This key was used with another body.",
            )

        messages = _parsed(body)

        if isinstance(messages, Answer):
            return messages

        ids = [str(uuid.uuid7()) for _ in messages]
        self._write(key, messages, ids)
        answer = Answer(status=200, body={"data": [{"id": id} for id in ids]})

        if key is not None:
            self._answers[key] = (digest, answer)

        return answer

    def _write(self, key: str | None, messages: list[_Message], ids: list[str]) -> None:
        at = datetime.now(UTC).isoformat()

        lines = [
            json.dumps(
                {
                    "at": at,
                    "key": key,
                    "index": index,
                    "id": id,
                    "to": recipient,
                    "from": message.sender,
                    "subject": message.subject,
                }
            )
            for index, (message, id) in enumerate(zip(messages, ids, strict=True))
            for recipient in message.recipients
        ]

        self._record.write(("\n".join(lines) + "\n").encode())


def create_app(provider: Provider) -> FastAPI:
    app = FastAPI(openapi_url=None)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/outcomes")
    async def outcomes() -> dict[str, int]:
        return dict(provider.outcomes)

    @app.post("/emails/batch")
    async def send_batch(request: Request) -> Response:
        answer = await provider.send_batch(
            authorisation=request.headers.get("authorization"),
            key=request.headers.get("idempotency-key"),
            body=await request.body(),
        )

        # Here and not in the provider: the key is free again, as it is at a provider
        # whose answer got lost.
        await asyncio.sleep(answer.stall_seconds)

        return Response(
            json.dumps(answer.body),
            status_code=answer.status,
            headers=answer.headers,
            media_type="application/json",
        )

    return app


def _share(text: str) -> float:
    value = float(text)

    if not 0 <= value <= 1:
        # NOTE: argparse asks a type function to reject a value by this exception.
        raise argparse.ArgumentTypeError("must be from 0 to 1")

    return value


def _at_least(low: int) -> Callable[[str], int]:
    def whole_number(text: str) -> int:
        value = int(text)

        if value < low:
            # NOTE: argparse asks a type function to reject a value by this exception.
            raise argparse.ArgumentTypeError(f"must be {low} or more")

        return value

    return whole_number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fake_provider")
    parser.add_argument("--port", type=_at_least(1), required=True)
    parser.add_argument("--record", type=Path, required=True, metavar="FILE")
    parser.add_argument("--requests-per-second", type=_at_least(1), default=10)
    parser.add_argument("--latency-ms", type=_at_least(0), default=0)
    parser.add_argument("--error-rate", type=_share, default=0.0)
    parser.add_argument("--throttle-rate", type=_share, default=0.0)
    parser.add_argument("--stall-rate", type=_share, default=0.0)
    parser.add_argument("--stall-seconds", type=_at_least(0), default=70)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--api-key")

    return parser


def main() -> None:
    args = build_parser().parse_args()

    # Without a buffer of its own, each write is with the kernel when it returns.
    with args.record.open("ab", buffering=0) as record:
        provider = Provider(
            record,
            requests_per_second=args.requests_per_second,
            latency_seconds=args.latency_ms / 1000,
            error_rate=args.error_rate,
            throttle_rate=args.throttle_rate,
            stall_rate=args.stall_rate,
            stall_seconds=args.stall_seconds,
            seed=args.seed,
            api_key=args.api_key,
        )

        uvicorn.run(
            create_app(provider), host="127.0.0.1", port=args.port, log_level="warning"
        )


if __name__ == "__main__":
    main()
