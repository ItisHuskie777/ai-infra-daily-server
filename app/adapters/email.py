import asyncio
from abc import ABC
from abc import abstractmethod
from collections.abc import Mapping
from collections.abc import Sequence
from typing import override

import pydantic

from app import logging
from app import settings
from app.adapters.http import HttpError
from app.adapters.http import HttpResponse
from app.adapters.http import ImplementsHttp
from app.models import Model
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)

RESEND_BASE_URL = "https://api.resend.com"
# The provider's limits: messages in one request, and characters in a key, which it
# remembers for 24 hours (https://resend.com/docs/api-reference/emails/send-batch-emails).
MAX_BATCH_MESSAGES = 100
MAX_IDEMPOTENCY_KEY_LENGTH = 256
_BATCH_TIMEOUT_SECONDS = 60.0
# The timeout above is for each phase and never trips on a server that drips bytes, and
# the HTTP client allows three times as long for the whole. This bounds the request. It
# is below the time a worker may hold a batch, and the time it waits when it is stopped.
_TOTAL_TIMEOUT_SECONDS = 70.0


class EmailError(ServiceError):
    NOT_CONFIGURED = "not_configured"
    UNREACHABLE = "unreachable"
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


# What the provider documents (https://resend.com/docs/api-reference/errors) for the
# request that sends mail, by status and name, and whose fault it is:
#
# - PERMANENT_BATCH: a message's. Nothing was accepted, and the others can go without
#   it.
# - NOT_AUTHORISED, QUOTA: the account's or the program's. Nothing was accepted, and
#   nothing will be until somebody mends it.
# - THROTTLED: nobody's. Nothing was accepted.
# - TRANSIENT: unknown. The batch may have been accepted.
DOCUMENTED_ERRORS: Mapping[tuple[int, str], EmailError] = {
    (400, "invalid_idempotency_key"): EmailError.NOT_AUTHORISED,
    # Also the answer to a key that is not one: see `_names_the_key`.
    (400, "validation_error"): EmailError.PERMANENT_BATCH,
    (401, "missing_api_key"): EmailError.NOT_AUTHORISED,
    (401, "restricted_api_key"): EmailError.NOT_AUTHORISED,
    (401, "validation_error"): EmailError.NOT_AUTHORISED,
    (403, "invalid_permission"): EmailError.NOT_AUTHORISED,
    (403, "restricted_api_key"): EmailError.NOT_AUTHORISED,
    (403, "suspended_api_key"): EmailError.NOT_AUTHORISED,
    (403, "validation_error"): EmailError.NOT_AUTHORISED,
    (404, "not_found"): EmailError.NOT_AUTHORISED,
    (405, "method_not_allowed"): EmailError.NOT_AUTHORISED,
    # Another request with this key is still running.
    (409, "concurrent_idempotent_requests"): EmailError.TRANSIENT,
    (409, "invalid_idempotent_request"): EmailError.CONFLICT,
    (409, "resource_locked"): EmailError.TRANSIENT,
    (422, "invalid_attachment"): EmailError.PERMANENT_BATCH,
    (422, "invalid_parameter"): EmailError.PERMANENT_BATCH,
    (422, "missing_required_field"): EmailError.PERMANENT_BATCH,
    (422, "missing_required_parameter"): EmailError.PERMANENT_BATCH,
    (429, "daily_quota_exceeded"): EmailError.QUOTA,
    (429, "monthly_quota_exceeded"): EmailError.QUOTA,
    (429, "rate_limit_exceeded"): EmailError.THROTTLED,
    (500, "application_error"): EmailError.TRANSIENT,
    (503, "dns_lookup_failed"): EmailError.TRANSIENT,
    (503, "service_unavailable"): EmailError.TRANSIENT,
}
# Whoever writes these, they say that the request was not taken. Any other status
# without a name from the list above leaves the outcome open.
_UNDOCUMENTED_ERRORS: Mapping[int, EmailError] = {
    401: EmailError.NOT_AUTHORISED,
    403: EmailError.NOT_AUTHORISED,
    413: EmailError.PERMANENT_BATCH,
    429: EmailError.THROTTLED,
}
_FAULTY_REQUEST = frozenset({400, 422})


# Asks Exchange not to answer for somebody who is away
# (https://learn.microsoft.com/openspecs/exchange_server_protocols/ms-oxcmail).
NO_AUTOMATIC_ANSWER = ("X-Auto-Response-Suppress", "OOF, AutoReply")


class EmailMessage(Model):
    """One message with everything the provider needs, the sender included, since the
    digest and the login mail have different ones. Equal messages give equal bytes on
    the wire; `headers` is a tuple of pairs so that its order is part of the value."""

    sender: str
    to: str
    subject: str
    html: str
    text: str
    reply_to: str = ""
    headers: tuple[tuple[str, str], ...] = ()


class SentBatch(Model):
    """The provider accepted every message. The ids stand in the order of the messages;
    None where the answer did not give one, which is no reason to send again."""

    message_ids: tuple[str | None, ...]


class BatchFailure(Model):
    """The whole batch failed. What the caller may do depends on `error`:

    - TRANSIENT, TIMEOUT: the provider may have accepted it. Repeat the same messages
      under the same key.
    - UNREACHABLE: no connection was made, so the provider has not seen it.
    - THROTTLED, QUOTA: nothing was accepted. `retry_after_seconds` is what the
      provider asked for, if it did.
    - PERMANENT_BATCH: nothing was accepted, and a message in it is probably at fault.
      The provider answers a key that is not one in nearly the same way, so this alone
      is no proof against an address.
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


class _ProviderId(pydantic.BaseModel):
    id: str


class _BatchReply(pydantic.BaseModel):
    data: tuple[_ProviderId, ...]


class _ErrorReply(pydantic.BaseModel):
    name: str
    message: str = ""


def _payload(message: EmailMessage) -> dict[str, object]:
    payload: dict[str, object] = {
        "from": message.sender,
        "to": [message.to],
        "subject": message.subject,
        "html": message.html,
        "text": message.text,
    }

    if message.reply_to:
        payload["reply_to"] = message.reply_to

    if message.headers:
        payload["headers"] = dict(message.headers)

    return payload


def _error_reply(body: bytes) -> _ErrorReply | None:
    try:
        return _ErrorReply.model_validate_json(body)
    except pydantic.ValidationError:
        # NOTE: A proxy in front of the provider answers with a page and not with JSON.
        return None


def _names_the_key(reply: _ErrorReply) -> bool:
    """The provider has one name for a faulty message and for an `Authorization` header
    that holds no valid key; only its text tells them apart."""

    return reply.name == "validation_error" and reply.message.lower().startswith(
        "api key"
    )


def _batch_error(status: int, reply: _ErrorReply | None) -> EmailError:
    otherwise = _UNDOCUMENTED_ERRORS.get(status, EmailError.TRANSIENT)

    if reply is None:
        return otherwise

    if _names_the_key(reply):
        return EmailError.NOT_AUTHORISED

    # A name that is new in the provider's list. Without the provider's form the answer
    # can be the page of a proxy, which knows nothing of the outcome.
    if status in _FAULTY_REQUEST:
        otherwise = EmailError.PERMANENT_BATCH

    return DOCUMENTED_ERRORS.get((status, reply.name), otherwise)


def _transport_error(error: ServiceError) -> EmailError:
    match error:
        case HttpError.TIMEOUT:
            return EmailError.TIMEOUT
        case HttpError.UNREACHABLE | HttpError.FORBIDDEN_ADDRESS:
            return EmailError.UNREACHABLE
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
    __slots__ = ("_api_key", "_base_url", "_http")

    def __init__(
        self,
        http: ImplementsHttp,
        *,
        api_key: str,
        base_url: str = RESEND_BASE_URL,
    ) -> None:
        self._http = http
        self._api_key = api_key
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

        try:
            async with asyncio.timeout(_TOTAL_TIMEOUT_SECONDS):
                response = await self._http.post_json(
                    f"{self._base_url}/emails/batch",
                    [_payload(message) for message in messages],
                    headers={
                        "authorization": f"Bearer {self._api_key}",
                        "idempotency-key": idempotency_key,
                    },
                    timeout_seconds=_BATCH_TIMEOUT_SECONDS,
                )
        except TimeoutError:
            logger.warning("Email provider took too long to finish its answer.")

            return BatchFailure(error=EmailError.TIMEOUT)

        if is_error(response):
            return BatchFailure(error=_transport_error(response))

        if response.ok:
            return _sent_batch(response.body, len(messages))

        reply = _error_reply(response.body)

        failure = BatchFailure(
            error=_batch_error(response.status, reply),
            retry_after_seconds=_retry_after(response),
            status=response.status,
            code=None if reply is None else reply.name,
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


def default(http: ImplementsHttp) -> ImplementsEmail:
    return ResendEmail(
        http,
        api_key=settings.RESEND_API_KEY,
        base_url=settings.EMAIL_PROVIDER_BASE_URL,
    )
