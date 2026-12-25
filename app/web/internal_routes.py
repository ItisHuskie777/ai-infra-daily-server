from typing import Annotated

import pydantic
from fastapi import APIRouter
from fastapi import Depends
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app import metrics
from app import settings
from app.models import Model
from app.repositories.system_flags import SystemFlag
from app.web import access
from app.web.state import Ctx

metrics_router = APIRouter()
operator_router = APIRouter(prefix="/internal")


class FlagChange(Model):
    flag: SystemFlag
    value: bool


@metrics_router.get("/metrics")
async def show_metrics() -> Response:
    return Response(metrics.render(), media_type=metrics.CONTENT_TYPE)


def _parsed(body: bytes) -> FlagChange | None:
    try:
        return FlagChange.model_validate_json(body)
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None


async def _record(
    ctx: Ctx, request: Request, action: str, token_index: int | None, **detail: object
) -> None:
    """Refused calls too. The address is the direct peer: this port has no proxy whose
    word on it could be taken."""

    await ctx.audit_log.add(
        ctx.ids.new(),
        actor="refused" if token_index is None else f"operator-token-{token_index}",
        action=action,
        detail={
            "token_index": token_index,
            "address": "" if request.client is None else request.client.host,
            **detail,
        },
    )


def _refused() -> JSONResponse:
    return JSONResponse({"error": "not_authorised"}, status_code=401)


type Index = Annotated[int | None, Depends(access.operator_index)]


@operator_router.post("/flags")
async def change_flag(request: Request, ctx: Ctx, index: Index) -> JSONResponse:
    """Reads the body itself: the framework would answer a malformed one before this
    could check the token and write the audit log."""

    if index is None:
        await _record(ctx, request, "internal.flags", None)

        return _refused()

    change = _parsed(await request.body())

    if change is None:
        await _record(ctx, request, "internal.flags", index, malformed=True)

        return JSONResponse({"error": "invalid_request"}, status_code=422)

    async with ctx.database.atomic():
        await ctx.system_flags.change(
            change.flag, is_set=change.value, actor=f"operator-token-{index}"
        )

        await _record(
            ctx,
            request,
            "internal.flags",
            index,
            flag=change.flag.value,
            value=change.value,
        )

    return JSONResponse({"flag": change.flag.value, "value": change.value})


@operator_router.post("/content-run")
async def start_content_run(request: Request, ctx: Ctx, index: Index) -> JSONResponse:
    """The schema has no place for a request that the content command would pick up, and
    this process has no right to start a job."""

    await _record(ctx, request, "internal.content-run", index)

    if index is None:
        return _refused()

    return JSONResponse(
        {
            "error": "not_implemented",
            "detail": "Start the content CronJob by hand; see the runbooks.",
        },
        status_code=501,
    )


def is_switched_on() -> bool:
    return len(settings.OPERATOR_TOKENS) > 0
