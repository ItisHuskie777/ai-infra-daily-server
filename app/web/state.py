from typing import Annotated

from fastapi import Depends
from fastapi import Request

from app import settings
from app.web.client_address import AddressLimiter
from app.web.context import WebContext
from app.web.story_names import StoryNames


class RequestLimiter:
    """The limit of one address over every route that can send a mail, or over the
    logins that ask the identity provider."""

    __slots__ = ("_ctx", "_limiter")

    def __init__(self, ctx: WebContext) -> None:
        self._ctx = ctx
        self._limiter = AddressLimiter()

    def admits(self, address: str) -> bool:
        return self._limiter.admits(
            address,
            limit=settings.SIGNUP_REQUESTS_PER_IP_PER_HOUR,
            now=self._ctx.clock.now(),
        )


# NOTE: These wait for nothing, but FastAPI runs a plain function in a thread, and that
# took more time than the rest of a short page.
async def _context(request: Request) -> WebContext:
    ctx: WebContext = request.app.state.context

    return ctx


async def _limiter(request: Request) -> RequestLimiter:
    limiter: RequestLimiter = request.app.state.limiter

    return limiter


async def _login_limiter(request: Request) -> RequestLimiter:
    limiter: RequestLimiter = request.app.state.login_limiter

    return limiter


async def _stories(request: Request) -> StoryNames:
    stories: StoryNames = request.app.state.stories

    return stories


type Ctx = Annotated[WebContext, Depends(_context)]
type Limiter = Annotated[RequestLimiter, Depends(_limiter)]
type LoginLimiter = Annotated[RequestLimiter, Depends(_login_limiter)]
type Stories = Annotated[StoryNames, Depends(_stories)]
