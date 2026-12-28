import zoneinfo
from collections.abc import Sequence
from typing import override

from pydantic import Field

from app import logging
from app import settings
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import Interests
from app.models import Model
from app.repositories.users import Preferences
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web.context import WebContext

logger = logging.get_logger(__name__)

TIMEZONES = frozenset(zoneinfo.available_timezones())
MAX_ENTRIES = 50
MAX_ENTRY_LENGTH = 100
_LISTS = (
    "topics",
    "keywords_include",
    "keywords_exclude",
    "blocked_sources",
)


class PreferenceError(ServiceError):
    UNKNOWN_TIMEZONE = "unknown_timezone"
    INVALID_HOUR = "invalid_hour"
    TOO_MANY_INTERESTS = "too_many_interests"
    INVALID_INTEREST = "invalid_interest"
    INVALID_TOPIC_WEIGHT = "invalid_topic_weight"
    # A value of the form that its page does not offer.
    INVALID_CHOICE = "invalid_choice"
    # Somebody else saved in the meantime, another tab or a link in an email.
    VERSION_CONFLICT = "version_conflict"
    UNKNOWN_SOURCE = "unknown_source"

    @override
    def service(self) -> str:
        return "preferences"


class SourceChange(Model):
    source_id: str = Field(min_length=1, max_length=200)
    weight: float | None = Field(
        default=None, ge=SOURCE_WEIGHT_MIN, le=SOURCE_WEIGHT_MAX
    )
    muted: bool | None = None


def _is_entry(text: str) -> bool:
    return (
        0 < len(text) <= MAX_ENTRY_LENGTH and text.isprintable() and text.strip() != ""
    )


def check(preferences: Preferences) -> PreferenceError | None:
    interests = preferences.interests
    lists: list[Sequence[str]] = [getattr(interests, name) for name in _LISTS]

    if preferences.timezone not in TIMEZONES:
        return PreferenceError.UNKNOWN_TIMEZONE

    if not 0 <= preferences.delivery_hour <= 23:
        return PreferenceError.INVALID_HOUR

    if any(len(entries) > MAX_ENTRIES for entries in lists):
        return PreferenceError.TOO_MANY_INTERESTS

    if not all(_is_entry(entry) for entries in lists for entry in entries):
        return PreferenceError.INVALID_INTEREST

    if not all(
        settings.TOPIC_WEIGHT_MIN <= weight <= settings.TOPIC_WEIGHT_MAX
        for weight in interests.topic_weights.values()
    ):
        return PreferenceError.INVALID_TOPIC_WEIGHT

    return None


def within_bounds(interests: Interests) -> Interests:
    """What was learned from an answer can go over the limit; the oldest words go."""

    return interests.model_copy(
        update={
            name: tuple(entry[:MAX_ENTRY_LENGTH] for entry in getattr(interests, name))[
                -MAX_ENTRIES:
            ]
            for name in _LISTS
        }
    )


async def save(
    ctx: WebContext,
    user_id: str,
    preferences: Preferences,
    *,
    version: int,
    sources: Sequence[SourceChange] = (),
) -> OnSuccess[None]:
    """All of it or nothing. `version` is the one the reader was shown."""

    refused = check(preferences)

    if refused is not None:
        return refused

    async with ctx.database.atomic():
        user = await ctx.users.lock(user_id)

        if user is None or user.interests_version != version:
            return PreferenceError.VERSION_CONFLICT

        if not await _are_known(ctx, user_id, sources):
            return PreferenceError.UNKNOWN_SOURCE

        saved = await ctx.users.save_preferences(user_id, preferences, version=version)

        if is_error(saved):
            return PreferenceError.VERSION_CONFLICT

        await _save_sources(ctx, user_id, sources)

    logger.info(
        "Preferences saved.", extra={"user_id": user_id, "sources": len(sources)}
    )

    return None


async def save_sources(
    ctx: WebContext, user_id: str, sources: Sequence[SourceChange]
) -> OnSuccess[None]:
    async with ctx.database.atomic():
        await ctx.users.lock(user_id)

        if not await _are_known(ctx, user_id, sources):
            return PreferenceError.UNKNOWN_SOURCE

        await _save_sources(ctx, user_id, sources)

    logger.info(
        "Preferences saved.", extra={"user_id": user_id, "sources": len(sources)}
    )

    return None


async def _are_known(
    ctx: WebContext, user_id: str, sources: Sequence[SourceChange]
) -> bool:
    if len(sources) == 0:
        return True

    known = {source.source_id for source in await ctx.user_sources.list_for(user_id)}

    return all(change.source_id in known for change in sources)


async def _save_sources(
    ctx: WebContext, user_id: str, sources: Sequence[SourceChange]
) -> None:
    for change in sources:
        if change.weight is not None:
            await ctx.user_sources.set_weight(user_id, change.source_id, change.weight)

        if change.muted is not None:
            await ctx.user_sources.set_muted(
                user_id, change.source_id, muted=change.muted
            )
