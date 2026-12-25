import hashlib
import re
from datetime import datetime

import pydantic

from app.content_figures import ContentFigures
from app.maintenance.batches import Batches
from app.maintenance.context import MaintenanceContext

_ACTOR = "aid maintain"
_ACTION = "content.cookie_sources"
_ADDRESS = re.compile(r"[^\s<>]+@[^\s<>]+")


def _approval_in(detail: str) -> str | None:
    try:
        return ContentFigures.model_validate_json(detail).cookie_approval
    except pydantic.ValidationError:
        # NOTE: Pydantic reports an invalid document by raising.
        return None


async def record(ctx: MaintenanceContext, now: datetime, batches: Batches) -> None:
    """The content run may not write the audit log, so the approval it worked under is
    copied from its record. The id of an entry is made of the day and the text, so a
    second copy adds nothing."""

    found = {
        (run.day, approval): None
        for run in await ctx.runs.list_approved_content_runs()
        if (approval := _approval_in(run.detail)) is not None
    }

    for day, approval in found:
        digest = hashlib.sha256(approval.encode()).hexdigest()[:32]

        batches.rows += await ctx.audit_log.add_once(
            f"{_ACTION}:{day}:{digest}",
            actor=_ACTOR,
            action=_ACTION,
            # The log holds no address, and the text is whatever an operator wrote.
            detail={"day": day, "approval": _ADDRESS.sub("[address]", approval)},
        )
