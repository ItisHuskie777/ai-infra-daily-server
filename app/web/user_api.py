from typing import Annotated

from fastapi import APIRouter
from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.responses import Response

from app.models import DigestStyle
from app.models import Interests
from app.models import Model
from app.repositories.delivery_history import PastDelivery
from app.repositories.user_sources import UserSource
from app.repositories.users import Preferences
from app.repositories.users import User
from app.result import ServiceError
from app.result import is_error
from app.web import access
from app.web import account
from app.web import preferences
from app.web.access import Access
from app.web.access import AccessError
from app.web.preferences import PreferenceError
from app.web.preferences import SourceChange
from app.web.state import Ctx

router = APIRouter(prefix="/api/me")

_MAX_SOURCE_CHANGES = 500
_DELIVERIES_SHOWN = 30


class Me(Model):
    email: str | None
    status: str
    timezone: str
    delivery_hour: int
    digest_style: DigestStyle
    interests: Interests
    version: int
    # For the header `X-CSRF-Token`, which a change needs unless it uses a bearer token.
    csrf_token: str | None


class MeUpdate(Model):
    timezone: str = Field(max_length=100)
    delivery_hour: int
    digest_style: DigestStyle
    interests: Interests
    version: int = Field(ge=0)


class SourcesUpdate(Model):
    sources: tuple[SourceChange, ...] = Field(max_length=_MAX_SOURCE_CHANGES)


class Sources(Model):
    sources: tuple[UserSource, ...]


class Deliveries(Model):
    deliveries: tuple[PastDelivery, ...]


def _error(error: ServiceError | str, status: int) -> JSONResponse:
    return JSONResponse({"error": str(error)}, status_code=status)


def _refused(error: ServiceError) -> JSONResponse:
    return _error(error, 401 if error is AccessError.NOT_SIGNED_IN else 403)


def _not_saved(error: ServiceError) -> JSONResponse:
    return _error(error, 409 if error is PreferenceError.VERSION_CONFLICT else 400)


def _json(model: Model) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"))


def _me(user: User, csrf_token: str | None) -> JSONResponse:
    return _json(
        Me(
            email=user.email,
            status=user.status.value,
            timezone=user.timezone,
            delivery_hour=user.delivery_hour,
            digest_style=user.digest_style,
            interests=user.interests,
            version=user.interests_version,
            csrf_token=csrf_token,
        )
    )


@router.get("")
async def show(request: Request, ctx: Ctx) -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    return _me(allowed.session.user, allowed.csrf_token)


@router.put("")
async def save(request: Request, ctx: Ctx, update: MeUpdate) -> Response:
    allowed = await access.may_change(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    user_id = allowed.session.user.id

    saved = await preferences.save(
        ctx,
        user_id,
        Preferences(
            timezone=update.timezone,
            delivery_hour=update.delivery_hour,
            digest_style=update.digest_style,
            interests=update.interests,
        ),
        version=update.version,
    )

    if is_error(saved):
        return _not_saved(saved)

    stored = await ctx.users.find_by_id(user_id)

    return _me(stored or allowed.session.user, allowed.csrf_token)


@router.get("/sources")
async def show_sources(request: Request, ctx: Ctx) -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    return _json(
        Sources(sources=tuple(await ctx.user_sources.list_for(allowed.session.user.id)))
    )


@router.patch("/sources")
async def change_sources(
    request: Request, ctx: Ctx, update: Annotated[SourcesUpdate, Field()]
) -> Response:
    allowed = await access.may_change(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    user_id = allowed.session.user.id
    saved = await preferences.save_sources(ctx, user_id, update.sources)

    if is_error(saved):
        return _not_saved(saved)

    return _json(Sources(sources=tuple(await ctx.user_sources.list_for(user_id))))


@router.get("/deliveries")
async def show_deliveries(request: Request, ctx: Ctx) -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    return _json(
        Deliveries(
            deliveries=tuple(
                await ctx.delivery_history.list_recent(
                    allowed.session.user.id, limit=_DELIVERIES_SHOWN
                )
            )
        )
    )


@router.get("/export")
async def export(request: Request, ctx: Ctx) -> Response:
    allowed = await access.signed_in(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    if not allowed.session.is_recent:
        return _error("recent_login_required", 403)

    return JSONResponse(
        await account.export(ctx, allowed.session.user),
        headers={"content-disposition": 'attachment; filename="ai-infra-daily.json"'},
    )


@router.delete("")
async def delete(request: Request, ctx: Ctx) -> Response:
    allowed = await access.may_change(ctx, request)

    if not isinstance(allowed, Access):
        return _refused(allowed)

    if not allowed.session.is_recent:
        return _error("recent_login_required", 403)

    await account.delete(ctx, allowed.session.user.id)
    response = JSONResponse({"deleted": True})
    access.forget_browser(response)

    return response
