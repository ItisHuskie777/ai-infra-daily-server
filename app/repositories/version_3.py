import json

from app.adapters.sqlite_file import SqliteFile
from app.models import Model
from app.result import OnSuccess
from app.result import is_error

# The first migration of version 3. The files of version 4 have other names.
_FIRST_MIGRATION = "0001_init.sql"
_TABLES = frozenset({"schema_migrations", "preferences", "sources"})
# The timelines a person's own account shows; the modes have these names in the
# configuration of an X or a Xiaohongshu source.
_PRIVATE_MODES = frozenset({"home", "following"})


class Version3Source(Model):
    id: str
    enabled: bool
    weight: float
    # The timeline that a person's own account shows.
    is_private: bool


class Version3Preferences(Model):
    """`profile` and `interests` are the stored documents, or empty where the owner had
    changed nothing. The address in the profile is left out."""

    profile: dict[str, object]
    interests: dict[str, object]
    sources: tuple[Version3Source, ...]


def _document(text: object) -> dict[str, object]:
    try:
        found = json.loads(str(text))
    except ValueError:
        # NOTE: The json module has no reader that does not raise.
        return {}

    return found if isinstance(found, dict) else {}


class Version3Repository:
    """The preferences in a database of version 3. It asks for no other column, so
    digests, feedback and whatever else the file holds are not even read."""

    __slots__ = ("_file",)

    def __init__(self, file: SqliteFile) -> None:
        self._file = file

    async def read(self) -> OnSuccess[Version3Preferences | None]:
        """None for a database that is not one of version 3."""

        tables = await self._file.fetch_all(
            ["SELECT name FROM sqlite_master WHERE type = 'table'"]
        )

        if is_error(tables):
            return tables

        if not {row["name"] for row in tables[0]} >= _TABLES:
            return None

        migrations = await self._file.fetch_all(["SELECT name FROM schema_migrations"])

        if is_error(migrations):
            return migrations

        if _FIRST_MIGRATION not in {row["name"] for row in migrations[0]}:
            return None

        found = await self._file.fetch_all(
            [
                "SELECT key, value_json FROM preferences "
                "WHERE key IN ('profile', 'interests')",
                "SELECT id, enabled, weight, config_json FROM sources ORDER BY id",
            ]
        )

        if is_error(found):
            return found

        documents = {row["key"]: _document(row["value_json"]) for row in found[0]}
        profile = documents.get("profile", {})

        return Version3Preferences(
            profile={name: profile[name] for name in profile if name != "email"},
            interests=documents.get("interests", {}),
            sources=tuple(
                Version3Source(
                    id=str(row["id"]),
                    enabled=bool(row["enabled"]),
                    weight=float(str(row["weight"])),
                    is_private=_document(row["config_json"]).get("mode")
                    in _PRIVATE_MODES,
                )
                for row in found[1]
            ),
        )
