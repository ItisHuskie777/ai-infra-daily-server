import hmac
from typing import Annotated

from fastapi import Header
from fastapi import HTTPException

from app import logging
from app import settings

logger = logging.get_logger(__name__)

_SCHEME = "Bearer "


def _is_owner(authorization: str) -> bool:
    # NOTE: An empty OWNER_TOKEN switches the owner API off rather than opening it.
    # The scanner reads a comparison with "" as a password in the code (B105).
    if settings.OWNER_TOKEN == "" or not authorization.startswith(_SCHEME):  # nosec B105
        return False

    return hmac.compare_digest(
        authorization[len(_SCHEME) :].encode(), settings.OWNER_TOKEN.encode()
    )


async def require_owner(authorization: Annotated[str, Header()] = "") -> None:
    if _is_owner(authorization):
        return

    logger.warning("Owner API request refused.")

    # NOTE: FastAPI's dependency contract rejects a request by raising HTTPException.
    raise HTTPException(status_code=401, detail="unauthorised")
