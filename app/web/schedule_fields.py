import functools
import zoneinfo
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime

from app import texts
from app.models import ReaderLanguage
from app.web import preferences

type ZoneGroups = tuple[tuple[str, tuple[tuple[str, str], ...]], ...]

_OFTEN = (
    "Asia/Shanghai",
    "Europe/London",
    "Europe/Berlin",
    "America/New_York",
    "America/Los_Angeles",
    "Asia/Singapore",
    "Asia/Tokyo",
    "UTC",
)
_KEPT_DAYS = 4


def _place(name: str, names: Mapping[str, str]) -> str:
    place = name.partition("/")[2].replace("_", " ").replace("/", ", ")

    return names.get(name, place) or name


def place_of(name: str, language: ReaderLanguage) -> str:
    """A timezone as a sentence names it: "New York" for `America/New_York`."""

    return _place(name, texts.texts_in(language).pages.zone_names)


def _label(name: str, at: datetime, names: Mapping[str, str]) -> str:
    offset = at.astimezone(zoneinfo.ZoneInfo(name)).strftime("%z")
    place = _place(name, names)

    return place if place == name else f"{place} (UTC{offset[:3]}:{offset[3:5]})"


@functools.lru_cache(maxsize=_KEPT_DAYS)
def _groups(day: str, language: ReaderLanguage) -> ZoneGroups:
    said = texts.texts_in(language).pages
    at = datetime.fromisoformat(day).replace(tzinfo=UTC)

    regions = tuple(
        (
            label,
            tuple(
                (name, _label(name, at, said.zone_names))
                for name in sorted(preferences.TIMEZONES)
                if name.startswith(f"{region}/")
            ),
        )
        for region, label in said.regions.items()
    )

    often = tuple((name, _label(name, at, said.zone_names)) for name in _OFTEN)

    return ((said.zones_often, often), *regions)


def zone_groups(chosen: str, language: ReaderLanguage, now: datetime) -> ZoneGroups:
    """The zones by region, with their offsets of today. A chosen one that has no
    region, such as `EST`, is added, since a list without it would change it."""

    groups = _groups(now.astimezone(UTC).date().isoformat(), language)
    offered = {name for _, zones in groups for name, _ in zones}

    if chosen == "" or chosen in offered:
        return groups

    return (*groups, (texts.texts_in(language).pages.zones_other, ((chosen, chosen),)))


def hour_of(text: str) -> int:
    """-1, which no hour is, for anything but one or two digits."""

    return int(text) if text.isascii() and text.isdigit() and len(text) <= 2 else -1
