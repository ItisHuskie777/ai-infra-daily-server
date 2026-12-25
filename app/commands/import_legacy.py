import argparse
import math
from collections.abc import Collection
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import override

from app import keys
from app import logging
from app import reader_groups
from app import settings
from app.adapters.sqlite_file import SqliteFile
from app.commands import _common
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import DigestStyle
from app.models import Interests
from app.models import Model
from app.models import Source
from app.models import TechnicalDepth
from app.models import Topic
from app.repositories.users import Preferences
from app.repositories.version_3 import Version3Preferences
from app.repositories.version_3 import Version3Repository
from app.repositories.version_3 import Version3Source
from app.result import OnSuccess
from app.result import ServiceError
from app.result import is_error
from app.web import account_mail
from app.web import context
from app.web import preferences
from app.web import privacy
from app.web.context import WebContext
from app.web.preferences import SourceChange

logger = logging.get_logger(__name__)

_ACTOR = "aid import-legacy"
# The reader confirms by the link in the mail and has not seen the text of the sign-up
# page, so the consent does not name the version of that text.
_CONSENT_TEXT = "import-legacy"
_SOURCE_LISTS = ("preferred_sources", "blocked_sources")
_WORD_LISTS = ("topics", "keywords_include", "keywords_exclude", "followed_authors")


class ImportLegacyError(ServiceError):
    INVALID_ADDRESS = "invalid_address"
    UNREADABLE_FILE = "unreadable_file"
    NOT_VERSION_3 = "not_version_3"
    ADDRESS_EXISTS = "address_exists"
    ADDRESS_SUPPRESSED = "address_suppressed"

    @override
    def service(self) -> str:
        return "import_legacy"


_MESSAGES: dict[ServiceError, str] = {
    ImportLegacyError.INVALID_ADDRESS: "the address is not a valid email address",
    ImportLegacyError.UNREADABLE_FILE: "the file is not a readable SQLite database",
    ImportLegacyError.NOT_VERSION_3: "the file is not a database of version 3",
    ImportLegacyError.ADDRESS_EXISTS: "the address has an account already",
    ImportLegacyError.ADDRESS_SUPPRESSED: "the address must get no mail",
}


class Imported(Model):
    user_id: str
    # Choices that differ from the defaults and were stored.
    sources: int
    # Sources of the file that version 4 does not have.
    unknown_sources: int


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("database", type=Path, help="the version 3 SQLite file")

    parser.add_argument(
        "--email", required=True, help="address of the user who gets the preferences"
    )


def _one_of[T: StrEnum](kind: type[T], value: object, default: T) -> T:
    return next((member for member in kind if member.value == value), default)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None

    return float(value) if math.isfinite(value) else None


def _entries(value: object, *, without: Collection[str] = ()) -> tuple[str, ...]:
    """What the preferences page would accept, each once and in the same order."""

    found = (
        entry.strip()[: preferences.MAX_ENTRY_LENGTH].strip()
        for entry in (value if isinstance(value, list) else [])
        if isinstance(entry, str) and entry.isprintable()
    )

    return tuple(
        dict.fromkeys(
            entry for entry in found if entry != "" and entry.lower() not in without
        )
    )


def _topic_weights(value: object) -> dict[Topic, float]:
    given = value if isinstance(value, dict) else {}

    return {
        topic: min(settings.TOPIC_WEIGHT_MAX, max(settings.TOPIC_WEIGHT_MIN, weight))
        for topic in Topic
        if (weight := _number(given.get(topic.value))) is not None
    }


def preferences_from(found: Version3Preferences) -> Preferences:
    """A value that version 4 does not know becomes its default."""

    private = {source.id.lower() for source in found.sources if source.is_private}
    timezone = str(found.profile.get("timezone", ""))
    hour = _number(found.profile.get("delivery_hour"))

    interests = Interests(
        **{name: _entries(found.interests.get(name)) for name in _WORD_LISTS},
        **{
            name: _entries(found.interests.get(name), without=private)
            for name in _SOURCE_LISTS
        },
        technical_depth=_one_of(
            TechnicalDepth,
            found.interests.get("technical_depth"),
            TechnicalDepth.PRACTICAL,
        ),
        topic_weights=_topic_weights(found.interests.get("topic_weights")),
    )

    return Preferences(
        timezone=timezone
        if timezone in preferences.TIMEZONES
        else settings.DEFAULT_TIMEZONE,
        delivery_hour=settings.DEFAULT_DELIVERY_HOUR
        if hour is None or hour not in range(24)
        else int(hour),
        digest_style=_one_of(
            DigestStyle, found.profile.get("digest_style"), DigestStyle.BALANCED
        ),
        interests=preferences.within_bounds(interests),
    )


def _is_own_choice(source: Version3Source, current: Source) -> bool:
    return not source.enabled or source.weight != current.weight


def source_changes(
    found: Sequence[Version3Source], current: Sequence[Source]
) -> list[SourceChange]:
    """In version 3 the owner's weight took the place of the one of the source; here a
    reader's weight multiplies it, so what is stored is their ratio. A source the owner
    had switched off is muted."""

    known = {source.id: source for source in current}

    return [
        SourceChange(
            source_id=source.id,
            weight=min(
                SOURCE_WEIGHT_MAX,
                max(
                    SOURCE_WEIGHT_MIN,
                    round(source.weight / known[source.id].weight, 3),
                ),
            ),
            muted=not source.enabled,
        )
        for source in found
        if source.id in known
        and not source.is_private
        and _is_own_choice(source, known[source.id])
    ]


async def _store_sources(
    ctx: WebContext, user_id: str, changes: Sequence[SourceChange]
) -> None:
    for change in changes:
        if change.weight is not None:
            await ctx.user_sources.set_weight(user_id, change.source_id, change.weight)

        if change.muted:
            await ctx.user_sources.set_muted(user_id, change.source_id, muted=True)


async def _add_user(
    ctx: WebContext, email: str, found: Version3Preferences
) -> OnSuccess[Imported]:
    chosen = preferences_from(found)
    user_id = ctx.ids.new()

    async with ctx.database.atomic():
        if await ctx.suppressions.is_suppressed(keys.macs(ctx.keys.email, email)):
            return ImportLegacyError.ADDRESS_SUPPRESSED

        await ctx.users.add_pending(
            user_id,
            email=email,
            timezone=chosen.timezone,
            delivery_hour=chosen.delivery_hour,
            jitter_slot=reader_groups.jitter_slot(user_id),
        )

        # The insert changes nothing when the address has a user, whoever was first.
        user = await ctx.users.lock(user_id)

        if user is None:
            return ImportLegacyError.ADDRESS_EXISTS

        await ctx.users.save_preferences(
            user_id, chosen, version=user.interests_version
        )

        current = await ctx.sources.list_all()
        changes = source_changes(found.sources, current)
        await _store_sources(ctx, user_id, changes)

        await ctx.consents.request(
            ctx.ids.new(), user_id=user_id, text_version=_CONSENT_TEXT, ip=None
        )

        await account_mail.add_confirmation(ctx, user_id, email=email)

        await ctx.audit_log.add(
            ctx.ids.new(), actor=_ACTOR, action="user.import", target=user_id
        )

    known = {source.id for source in current}

    return Imported(
        user_id=user_id,
        sources=len(changes),
        unknown_sources=sum(
            not source.is_private and source.id not in known for source in found.sources
        ),
    )


async def import_file(
    ctx: WebContext, path: Path, *, email: str
) -> OnSuccess[Imported]:
    address = keys.normalise_email(email)

    if is_error(address):
        return ImportLegacyError.INVALID_ADDRESS

    found = await Version3Repository(SqliteFile(path)).read()

    if found is None:
        return ImportLegacyError.NOT_VERSION_3

    if is_error(found):
        return ImportLegacyError.UNREADABLE_FILE

    return await _add_user(ctx, address, found)


async def execute(ctx: WebContext, path: Path, *, email: str) -> int:
    imported = await import_file(ctx, path, email=email)

    if is_error(imported):
        print(f"aid import-legacy: {_MESSAGES[imported]}")

        return _common.FAILED

    minutes = int(account_mail.TOKEN_LIFETIME.total_seconds() // 60)
    print(f"user {imported.user_id} created, {imported.sources} source choice(s) taken")

    if imported.unknown_sources > 0:
        print(
            f"{imported.unknown_sources} source(s) of the file were passed over: this "
            "service does not have them (the first content run adds the default ones)"
        )

    print(
        f"A mail with a link is on its way. The link works for {minutes} minutes; "
        "after that, signing up with the address within 7 days keeps the preferences."
    )

    return _common.OK


async def run(args: argparse.Namespace) -> int:
    database = _common.open_database()

    try:
        return await execute(context.default(database), args.database, email=args.email)
    except Exception as error:
        # NOTE: Not left to the command line, which logs the text of the error: that of
        # a database can quote an address.
        logger.error(
            "Import failed.",
            extra={"error": type(error).__name__, "frames": privacy.frames(error)},
        )

        print("aid import-legacy: the import failed; see the log")

        return _common.FAILED
    finally:
        await database.close()
