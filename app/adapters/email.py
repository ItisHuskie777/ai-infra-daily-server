from abc import ABC
from abc import abstractmethod
from collections.abc import Sequence
from typing import override

import pydantic

from app import logging
from app import settings
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import ImplementsHttp
from app.models import Model
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)

RESEND_BASE_URL = "https://api.resend.com"
# The provider's limits: messages in one request, and characters in a key, which it
# remembers for 24 hours (https://resend.com/docs/api-reference/emails/send-batch-emails).
MAX_BATCH_MESSAGES = 100
MAX_IDEMPOTENCY_KEY_LENGTH = 256
_BATCH_TIMEOUT_SECONDS = 60.0
_QUOTA_ERRORS = frozenset({"daily_quota_exceeded", "monthly_quota_exceeded"})


class EmailError(ServiceError):
    NETWORK = "network"
    REJECTED = "rejected"
    NOT_CONFIGURED = "not_configured"
    # The outcomes of `send_batch`.
    TRANSIENT = "transient"
    THROTTLED = "throttled"
    QUOTA = "quota"
    PERMANENT_BATCH = "permanent_batch"
    CONFLICT = "conflict"
    TIMEOUT = "timeout"
    NOT_AUTHORISED = "not_authorised"

    @override
    def service(self) -> str:
        return "email"


class EmailMessage(Model):
    """One message with everything the provider needs, the sender included, since the
    digest and the login mail have different ones. Equal messages give equal bytes on
    the wire; `headers` is a tuple of pairs so that its order is part of the value."""

    sender: str
    to: str
    subject: str
    html: str
    text: str
    headers: tuple[tuple[str, str], ...] = ()


class SentBatch(Model):
    """The provider accepted every message. The ids stand in the order of the messages;
    None where the answer did not give one, which is no reason to send again."""

    message_ids: tuple[str | None, ...]


class BatchFailure(Model):
    """The whole batch failed. What the caller may do depends on `error`:

    - TRANSIENT, TIMEOUT: the provider may have accepted it. Repeat the same messages
      under the same key.
    - THROTTLED, QUOTA: nothing was accepted. `retry_after_seconds` is what the
      provider asked for, if it did.
    - PERMANENT_BATCH: nothing was accepted, and a message in it is at fault.
    - CONFLICT: the key was used before for other messages. Never repeat it.
    - NOT_AUTHORISED, NOT_CONFIGURED: nothing was accepted, and no message is at fault:
      the key or the sending domain is. Stop sending; do not split the batch."""

    error: EmailError
    retry_after_seconds: float | None = None
    status: int | None = None
    # The provider's own name of the error, such as `validation_error`.
    code: str | None = None


class ImplementsEmail(ABC):
    @abstractmethod
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        """Sends 1 to `MAX_BATCH_MESSAGES` messages, all or none. An error value alone
        cannot carry the time to wait, so a failure is a model and not an
        `EmailError`."""

    @abstractmethod
    async def send(
        self, *, to: str, subject: str, html: str, text: str, idempotency_key: str
    ) -> OnSuccess[str]:
        """Returns the provider's message id. A repeated key is not sent twice, so a
        retry after a timeout that the provider did accept cannot duplicate the mail.
        `text` is the plain-text part, for a reader or a client without HTML."""


class _ProviderId(pydantic.BaseModel):
    id: str


class _BatchReply(pydantic.BaseModel):
    data: tuple[_ProviderId, ...]


class _ErrorReply(pydantic.BaseModel):
    name: str


def _payload(message: EmailMessage) -> dict[str, object]:
    payload: dict[str, object] = {
        "from": message.sender,
        "to": [message.to],
        "subject": message.subject,
        "html": message.html,
        "text": message.text,
    }

    if message.headers:
        payload["headers"] = dict(message.headers)

    return payload


def _error_name(body: bytes) -> str | None:
    try:
        return _ErrorReply.model_validate_json(body).name
    except pydantic.ValidationError:
        # NOTE: A proxy in front of the provider answers with a page and not with JSON.
        return None


def _batch_error(status: int, name: str | None) -> EmailError:
    match status:
        case 401 | 403:
            return EmailError.NOT_AUTHORISED
        case 409 if name == "invalid_idempotent_request":
            return EmailError.CONFLICT
        # NOTE: The other 409 says that a request with this key is still running, so
        # its outcome is open, as after a timeout.
        case 408 | 409:
            return EmailError.TRANSIENT
        case 429:
            return EmailError.QUOTA if name in _QUOTA_ERRORS else EmailError.THROTTLED
        case _ if 400 <= status < 500:
            return EmailError.PERMANENT_BATCH
        case _:
            return EmailError.TRANSIENT


def _retry_after(response: HttpResponse) -> float | None:
    text = response.headers.get("retry-after", "")

    # NOTE: The provider documents seconds; the date form is treated as absent.
    return float(text) if text.isascii() and text.isdigit() else None


def _sent_batch(body: bytes, count: int) -> SentBatch:
    try:
        ids = [entry.id for entry in _BatchReply.model_validate_json(body).data]
    except pydantic.ValidationError:
        # NOTE: The status said that the messages were accepted, so a body that cannot
        # be read costs the ids and nothing else.
        ids = []

    if len(ids) != count:
        logger.warning(
            "Email provider accepted a batch without an id per message.",
            extra={"messages": count, "ids": len(ids)},
        )

        return SentBatch(message_ids=(None,) * count)

    return SentBatch(message_ids=tuple(ids))


class ResendEmail(ImplementsEmail):
    __slots__ = ("_api_key", "_base_url", "_http", "_sender")

    def __init__(
        self,
        http: ImplementsHttp,
        *,
        api_key: str,
        sender: str,
        base_url: str = RESEND_BASE_URL,
    ) -> None:
        self._http = http
        self._api_key = api_key
        self._sender = sender
        self._base_url = base_url

    @override
    async def send_batch(
        self, messages: Sequence[EmailMessage], *, idempotency_key: str
    ) -> SentBatch | BatchFailure:
        if self._api_key == "":
            return BatchFailure(error=EmailError.NOT_CONFIGURED)

        if (
            not 1 <= len(messages) <= MAX_BATCH_MESSAGES
            or not 1 <= len(idempotency_key) <= MAX_IDEMPOTENCY_KEY_LENGTH
        ):
            return BatchFailure(error=EmailError.PERMANENT_BATCH)

        response = await self._http.post_json(
            f"{self._base_url}/emails/batch",
            [_payload(message) for message in messages],
            headers={
                "authorization": f"Bearer {self._api_key}",
                "idempotency-key": idempotency_key,
            },
            timeout_seconds=_BATCH_TIMEOUT_SECONDS,
        )

        if is_error(response):
            return BatchFailure(
                error=EmailError.TIMEOUT
                if response is HttpError.TIMEOUT
                else EmailError.TRANSIENT
            )

        if response.ok:
            return _sent_batch(response.body, len(messages))

        name = _error_name(response.body)

        failure = BatchFailure(
            error=_batch_error(response.status, name),
            retry_after_seconds=_retry_after(response),
            status=response.status,
            code=name,
        )

        # NOTE: The body is left out: a refusal can quote the address it refuses.
        logger.error(
            "Email provider refused a batch.",
            extra={
                "status": failure.status,
                "code": failure.code,
                "error": failure.error,
                "messages": len(messages),
            },
        )

        return failure

    @override
    async def send(
        self, *, to: str, subject: str, html: str, text: str, idempotency_key: str
    ) -> OnSuccess[str]:
        if self._api_key == "":
            return EmailError.NOT_CONFIGURED

        response = await self._http.post_json(
            f"{self._base_url}/emails",
            {
                "from": self._sender,
                "to": [to],
                "subject": subject,
                "html": html,
                "text": text,
            },
            headers={
                "authorization": f"Bearer {self._api_key}",
                "idempotency-key": idempotency_key,
            },
            timeout_seconds=30.0,
        )

        if is_error(response):
            return EmailError.NETWORK

        if not response.ok:
            logger.error(
                "Email provider rejected the message.",
                extra={"status": response.status, "body": response.text[:500]},
            )

            return EmailError.REJECTED

        return _message_id(response.text)


def _message_id(body: str) -> str:
    marker = '"id":"'
    start = body.find(marker)

    if start == -1:
        return ""

    start += len(marker)

    return body[start : body.find('"', start)]


def default(http: ImplementsHttp) -> ImplementsEmail:
    return ResendEmail(
        http,
        api_key=settings.RESEND_API_KEY,
        sender=settings.EMAIL_FROM,
        base_url=settings.EMAIL_PROVIDER_BASE_URL,
    )
