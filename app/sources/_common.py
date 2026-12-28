from typing import TypeIs
from typing import override

from app import logging
from app.adapters.http import HttpResponse
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error

logger = logging.get_logger(__name__)


class FetchError(ServiceError):
    FETCH_FAILED = "fetch_failed"
    PARSE_FAILED = "parse_failed"
    NOT_CONFIGURED = "not_configured"
    UNSUPPORTED = "unsupported"
    NOT_ALLOWED = "not_allowed"
    BLOCKED = "blocked"
    RATE_LIMITED = "rate_limited"
    ADAPTER_RAISED = "adapter_raised"
    # What a source did to the process that read it.
    OUT_OF_MEMORY = "out_of_memory"
    OUT_OF_PROCESSOR_TIME = "out_of_processor_time"
    TOO_MUCH_OUTPUT = "too_much_output"
    CRASHED = "crashed"
    # It is not read for some hours after one of those.
    QUARANTINED = "quarantined"

    @override
    def service(self) -> str:
        return "sources"


# A source that did one of these to its process is left alone for a while.
BREACHES = frozenset(
    {
        FetchError.OUT_OF_MEMORY,
        FetchError.OUT_OF_PROCESSOR_TIME,
        FetchError.TOO_MUCH_OUTPUT,
        FetchError.CRASHED,
    }
)


def answered(response: OnSuccess[HttpResponse]) -> TypeIs[HttpResponse]:
    """Whether a source's request got an answer the adapter can read. A status
    outside 2xx is logged here: the fetch error an adapter returns for it does not
    carry the status, and the status is what tells the operator what to do."""

    if is_error(response):
        return False

    if response.ok:
        return True

    logger.warning(
        "Source answered with an error status.",
        extra={"url": response.url, "status": response.status},
    )

    return False
