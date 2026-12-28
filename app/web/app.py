from fastapi import FastAPI
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.responses import Response
from starlette.types import Scope

from app import settings
from app.http_guard import BodyLimit
from app.http_guard import SecurityHeaders
from app.web import account_routes
from app.web import internal_routes
from app.web import link_routes
from app.web import oidc_routes
from app.web import pages
from app.web import reader_language
from app.web import readiness
from app.web import user_api
from app.web.context import WebContext
from app.web.request_log import RequestLog
from app.web.state import Ctx
from app.web.state import RequestLimiter
from app.web.story_names import StoryNames


def _wants_page(request: Request) -> bool:
    """A page for somebody with a browser, JSON for the rest."""

    return "text/html" in request.headers.get(
        "accept", ""
    ) and not request.url.path.startswith("/api/")


async def _invalid(request: Request, error: Exception) -> Response:
    """The names of the fields at fault. The framework's own answer repeats the
    values."""

    if _wants_page(request):
        return pages.unreadable(reader_language.frame_of(request), status=422)

    details = error.errors() if isinstance(error, RequestValidationError) else ()

    return JSONResponse(
        {
            "error": "invalid_request",
            "fields": sorted({str(detail["loc"][-1]) for detail in details}),
        },
        status_code=422,
    )


async def _not_there(request: Request, error: Exception) -> Response:
    """No such path or method."""

    status = error.status_code if isinstance(error, HTTPException) else 500
    headers = error.headers if isinstance(error, HTTPException) else None

    if not _wants_page(request):
        return JSONResponse(
            {"error": "not_found" if status == 404 else "refused"},
            status_code=status,
            headers=headers,
        )

    page = pages.not_found(reader_language.frame_of(request), status=status)
    page.headers.update(headers or {})

    return page


def _refused_body(scope: Scope, status: int) -> Response | None:
    request = Request(scope)

    if not _wants_page(request):
        return None

    return pages.unreadable(reader_language.frame_of(request), status=status)


def _create(ctx: WebContext) -> FastAPI:
    app = FastAPI(
        title="AI Infra Daily", docs_url=None, redoc_url=None, openapi_url=None
    )

    app.state.context = ctx
    app.state.stories = StoryNames(ctx)
    app.state.limiter = RequestLimiter(ctx)
    app.state.login_limiter = RequestLimiter(ctx)
    app.add_exception_handler(RequestValidationError, _invalid)

    # NOTE: The middleware added last runs first, so a refusal of the body limit is
    # counted, and it and the page of an unexpected error have the headers.
    app.add_middleware(
        BodyLimit, max_bytes=settings.MAX_REQUEST_BYTES, page=_refused_body
    )

    app.add_middleware(RequestLog)

    app.add_middleware(
        SecurityHeaders, is_https=settings.PUBLIC_BASE_URL.startswith("https://")
    )

    return app


async def _healthz() -> JSONResponse:
    """Only that the process answers. A restart would not mend a database."""

    return JSONResponse({"ok": True})


async def _readyz(ctx: Ctx) -> JSONResponse:
    is_ready = await readiness.is_ready(ctx)

    return JSONResponse({"ready": is_ready}, status_code=200 if is_ready else 503)


def create_public_app(ctx: WebContext) -> FastAPI:
    app = _create(ctx)
    app.add_exception_handler(HTTPException, _not_there)
    # The router tries its routes in this order, and most requests are mail scanners.
    app.include_router(link_routes.router)
    app.include_router(account_routes.router)

    if settings.uses_oidc():
        app.include_router(oidc_routes.router)

    app.include_router(user_api.router)
    app.add_api_route("/healthz", _healthz, methods=["GET"])
    app.add_api_route("/readyz", _readyz, methods=["GET"])

    return app


def create_internal_app(ctx: WebContext) -> FastAPI:
    app = _create(ctx)
    app.include_router(internal_routes.metrics_router)

    if internal_routes.is_switched_on():
        app.include_router(internal_routes.operator_router)

    return app
