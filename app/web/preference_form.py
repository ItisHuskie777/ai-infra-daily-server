from collections.abc import Iterable
from collections.abc import Mapping

from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData

from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import DigestStyle
from app.models import Model
from app.models import Topic
from app.pipeline import recommend
from app.repositories.users import Preferences
from app.repositories.users import User
from app.result import OnSuccess
from app.result import ServiceError
from app.web import pages
from app.web import preferences
from app.web.context import WebContext
from app.web.preferences import PreferenceError
from app.web.preferences import SourceChange

_STYLES = (
    (DigestStyle.BRIEF.value, "Short"),
    (DigestStyle.BALANCED.value, "Medium"),
    (DigestStyle.DEEP.value, "Long"),
)
_TOPIC_CHOICES = (
    (0.4, "Hardly any"),
    (0.7, "Less"),
    (1.0, "Normal"),
    (1.3, "More"),
    (1.6, "Much more"),
)
_SOURCE_CHOICES = (
    (0.2, "Hardly any"),
    (0.6, "Less"),
    (1.0, "Normal"),
    (1.5, "More"),
    (2.0, "Much more"),
)
# The shared label is that of version 3, whose research section had one narrow field.
_TOPIC_LABELS = {**recommend.TOPIC_LABELS, Topic.RESEARCH: "Research"}
_ERRORS: dict[ServiceError, str] = {
    PreferenceError.UNKNOWN_TIMEZONE: "Choose a timezone from the list.",
    PreferenceError.INVALID_HOUR: "Choose an hour from the list.",
    PreferenceError.TOO_MANY_INTERESTS: (
        f"Nothing was saved: a list can have at most {preferences.MAX_ENTRIES} lines."
    ),
    PreferenceError.INVALID_INTEREST: (
        "Nothing was saved: a line can have at most "
        f"{preferences.MAX_ENTRY_LENGTH} characters."
    ),
    PreferenceError.VERSION_CONFLICT: (
        "Nothing was saved: your preferences changed since you opened this page, in "
        "another window or by a link in an email. Here is what is stored now."
    ),
}


class ParsedForm(Model):
    preferences: Preferences
    version: int
    sources: tuple[SourceChange, ...]


class _Choice(Model):
    id: str
    name: str
    weight: float
    choices: tuple[tuple[float, str], ...]
    muted: bool = False


def _choices(
    offered: tuple[tuple[float, str], ...], weight: float
) -> tuple[tuple[float, str], ...]:
    """A learned weight between two choices is offered as it is, so that saving the page
    does not change it."""

    if any(value == weight for value, _ in offered):
        return offered

    return tuple(sorted([*offered, (weight, "As learned from your answers")]))


def fields_of(form: FormData) -> dict[str, str]:
    """An uploaded file is no field of these pages."""

    return {name: value for name, value in form.items() if isinstance(value, str)}


def _lines(text: str) -> tuple[str, ...]:
    entries = (line.strip() for line in text.splitlines())

    return tuple(dict.fromkeys(entry for entry in entries if entry != ""))


def _whole(text: str) -> int:
    """-1, which no field accepts, for anything but a short run of digits."""

    return int(text) if text.isascii() and text.isdigit() and len(text) < 10 else -1


def _weight(text: str) -> float:
    """-1, which no field accepts, for anything but a plain decimal."""

    whole, _, fraction = text.partition(".")
    is_plain = text.isascii() and whole.isdigit() and (fraction or "0").isdigit()

    return float(text) if is_plain and len(text) < 10 else -1.0


def _topic_weights(user: User, form: Mapping[str, str]) -> dict[Topic, float]:
    weights = dict(user.interests.topic_weights)

    for topic in Topic:
        text = form.get(f"topic:{topic.value}")

        if text is not None and _weight(text) != weights.get(topic, 1.0):
            weights[topic] = _weight(text)

    return weights


async def _source_changes(
    ctx: WebContext, user: User, form: Mapping[str, str]
) -> Iterable[SourceChange] | None:
    changes: list[SourceChange] = []

    for source in await ctx.user_sources.list_for(user.id):
        text = form.get(f"weight:{source.source_id}")

        # The page did not show this source.
        if text is None:
            continue

        weight = _weight(text)
        muted = f"muted:{source.source_id}" in form

        if not SOURCE_WEIGHT_MIN <= weight <= SOURCE_WEIGHT_MAX:
            return None

        if (weight, muted) != (source.weight, source.muted):
            changes.append(
                SourceChange(source_id=source.source_id, weight=weight, muted=muted)
            )

    return changes


async def parse(
    ctx: WebContext, user: User, form: Mapping[str, str]
) -> OnSuccess[ParsedForm]:
    """What the page does not show, such as followed authors, stays as it is."""

    style = form.get("digest_style", "")
    sources = await _source_changes(ctx, user, form)

    if sources is None or style not in {value for value, _ in _STYLES}:
        return PreferenceError.INVALID_INTEREST

    return ParsedForm(
        preferences=Preferences(
            timezone=form.get("timezone", ""),
            delivery_hour=_whole(form.get("delivery_hour", "")),
            digest_style=DigestStyle(style),
            interests=user.interests.model_copy(
                update={
                    "keywords_include": _lines(form.get("keywords_include", "")),
                    "keywords_exclude": _lines(form.get("keywords_exclude", "")),
                    "topic_weights": _topic_weights(user, form),
                }
            ),
        ),
        version=_whole(form.get("version", "")),
        sources=tuple(sources),
    )


async def page(
    ctx: WebContext,
    user: User,
    *,
    csrf: str,
    is_saved: bool = False,
    error: ServiceError | None = None,
) -> HTMLResponse:
    weights = user.interests.topic_weights

    topics = [
        _Choice(
            id=topic.value,
            name=_TOPIC_LABELS[topic],
            weight=weights.get(topic, 1.0),
            choices=_choices(_TOPIC_CHOICES, weights.get(topic, 1.0)),
        )
        for topic in Topic
    ]

    sources = [
        _Choice(
            id=source.source_id,
            name=source.name,
            weight=source.weight,
            choices=_choices(_SOURCE_CHOICES, source.weight),
            muted=source.muted,
        )
        for source in await ctx.user_sources.list_for(user.id)
    ]

    status = 409 if error is PreferenceError.VERSION_CONFLICT else 400

    return pages.render(
        "preferences",
        title="Preferences",
        signed_in=True,
        csrf=csrf,
        version=user.interests_version,
        preferences=user,
        styles=_STYLES,
        timezones=sorted(preferences.TIMEZONES),
        topics=topics,
        sources=sources,
        max_entries=preferences.MAX_ENTRIES,
        is_saved=is_saved,
        error=""
        if error is None
        else _ERRORS.get(error, "Nothing was saved: a value is not one of the list."),
        status=200 if error is None else status,
    )
