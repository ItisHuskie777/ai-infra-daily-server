from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx

from app import settings
from app.api.app import create_app
from tests.fakes.world import World
from tests.instrumentation.secrets import Watch

OWNER_HEADERS = {"authorization": f"Bearer {settings.OWNER_TOKEN}"}
# Every response of every client built here is shown to these (QA6a).
WATCHES: list[Watch] = []


def _body(request: httpx.Request) -> str:
    try:
        return request.content.decode("utf-8", errors="replace")
    except httpx.RequestNotRead:
        # A body sent in chunks is gone once it is sent.
        return ""


async def _show_to_watches(response: httpx.Response) -> None:
    await response.aread()
    request = response.request

    sent = "\n".join(
        [
            str(request.url),
            *(f"{name}: {value}" for name, value in request.headers.items()),
            _body(request),
        ]
    )

    for watch in WATCHES:
        watch.response(
            request=f"{request.method} {request.url.path}",
            status=response.status_code,
            headers=dict(response.headers),
            body=response.text,
            sent=sent,
        )


@asynccontextmanager
async def api_client(
    world: World, *, raise_server_errors: bool = True
) -> AsyncGenerator[httpx.AsyncClient]:
    """The FastAPI app over the world's context, reached in-process. The lifespan is
    entered by hand because `ASGITransport` does not send lifespan events; leaving it
    closes the context, as a server shutdown does. An exception in a handler is
    raised in the test, unless the test asks for the 500 a real client would get."""

    app = create_app(context_factory=lambda: world.ctx)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=app, raise_app_exceptions=raise_server_errors
            ),
            base_url="http://testserver",
            event_hooks={"response": [_show_to_watches]},
        ) as client,
    ):
        yield client
