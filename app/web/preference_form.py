from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence

from fastapi.responses import HTMLResponse
from starlette.datastructures import FormData

from app import settings
from app import texts
from app.models import SOURCE_WEIGHT_MAX
from app.models import SOURCE_WEIGHT_MIN
from app.models import DigestStyle
from app.models import Model
from app.models import ReaderLanguage
from app.models import Topic
from app.repositories.user_sources import UserSource
from app.repositories.users import Preferences
from app.repositories.users import User
from app.result import OnSuccess
from app.result import ServiceError
from app.texts import PageTexts
from app.web import pages
from app.web import preferences
from app.web import reader_language
from app.web import schedule_fields
from app.web.context import WebContext
from app.web.preferences import PreferenceError
from app.web.preferences import SourceChange

_STYLES = {style.value: style for style in DigestStyle}
_LANGUAGES = {language.value: language for language in ReaderLanguage}
# In the order of `PageTexts.topic_scale`.
_TOPIC_STEPS = (0.4, 0.7, 1.0, 1.3, 1.6)
_SOURCE_STEPS = (0.2, 0.6, 1.0, 1.5, 2.0)
_INCLUDE = "keywords_include"
_EXCLUDE = "keywords_exclude"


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


class _SourceGroup(Model):
    label: str
    sources: tuple[_Choice, ...]
    # The number of those that are switched off.
    off: int


class _Shown(Model):
    """What the fields of the page hold: what is stored, or what was typed into a form
    that was refused."""

    delivery_hour: int
    timezone: str
    language: ReaderLanguage
    digest_style: DigestStyle
    include: str
    exclude: str
    topic_weights: dict[Topic, float]


def _choices(
    steps: Sequence[float], names: Sequence[str], weight: float
) -> tuple[tuple[float, str], ...]:
    """The step nearest to a learned weight stands for it and has its exact value, so
    that saving the page does not change it."""

    nearest = min(steps, key=lambda step: abs(step - weight))

    return tuple(
        (weight if step == nearest else step, name)
        for step, name in zip(steps, names, strict=True)
    )


def fields_of(form: FormData) -> dict[str, str]:
    """An uploaded file is no field of these pages."""

    return {name: value for name, value in form.items() if isinstance(value, str)}


def _lines(text: str) -> tuple[str, ...]:
    # Every kind of space becomes a plain one. A tab or the wide space of a Chinese
    # keyboard is no fault of the reader, and does not print.
    entries = (" ".join(line.split()) for line in text.splitlines())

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
        muted = f"on:{source.source_id}" not in form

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
    """What the page does not show, such as blocked sources, stays as it is."""

    style = form.get("digest_style", "")
    language = form.get("language", "")
    sources = await _source_changes(ctx, user, form)

    if sources is None or style not in _STYLES or language not in {"", *_LANGUAGES}:
        return PreferenceError.INVALID_CHOICE

    return ParsedForm(
        preferences=Preferences(
            timezone=form.get("timezone", ""),
            delivery_hour=_whole(form.get("delivery_hour", "")),
            digest_style=_STYLES[style],
            language=_LANGUAGES.get(language),
            interests=user.interests.model_copy(
                update={
                    _INCLUDE: _lines(form.get(_INCLUDE, "")),
                    _EXCLUDE: _lines(form.get(_EXCLUDE, "")),
                    "topic_weights": _topic_weights(user, form),
                }
            ),
        ),
        version=_whole(form.get("version", "")),
        sources=tuple(sources),
    )


def _error_text(error: ServiceError, said: PageTexts) -> str:
    match error:
        case PreferenceError.UNKNOWN_TIMEZONE:
            return said.error_timezone
        case PreferenceError.INVALID_HOUR:
            return said.error_hour
        case PreferenceError.TOO_MANY_INTERESTS:
            return said.error_too_many.format(count=preferences.MAX_ENTRIES)
        case PreferenceError.INVALID_INTEREST:
            return said.error_too_long.format(count=preferences.MAX_ENTRY_LENGTH)
        case PreferenceError.VERSION_CONFLICT:
            return said.error_conflict
        case _:
            return said.error_other


def _shown(user: User, typed: Mapping[str, str]) -> _Shown:
    hour = _whole(typed.get("delivery_hour", ""))
    zone = typed.get("timezone", "")

    weights = {
        topic: weight
        for topic, weight in _topic_weights(user, typed).items()
        if settings.TOPIC_WEIGHT_MIN <= weight <= settings.TOPIC_WEIGHT_MAX
    }

    return _Shown(
        delivery_hour=hour if 0 <= hour <= 23 else user.delivery_hour,
        timezone=zone if zone in preferences.TIMEZONES else user.timezone,
        language=_LANGUAGES.get(typed.get("language", ""), user.language),
        digest_style=_STYLES.get(typed.get("digest_style", ""), user.digest_style),
        include=typed.get(_INCLUDE, "\n".join(user.interests.keywords_include)),
        exclude=typed.get(_EXCLUDE, "\n".join(user.interests.keywords_exclude)),
        topic_weights=weights,
    )


def _is_wrong(text: str) -> bool:
    lines = _lines(text)

    return len(lines) > preferences.MAX_ENTRIES or not all(
        preferences.is_entry(line) for line in lines
    )


def _stored_words(stored: Sequence[str], typed: str) -> tuple[str, ...] | None:
    """What saving the page would replace, which can be an empty list, or None when it
    is the same."""

    return None if _lines(typed) == tuple(stored) else tuple(stored)


def _faults(
    error: ServiceError | None, shown: _Shown, said: PageTexts
) -> list[tuple[str, str]]:
    """The fields at fault, each with its id on the page and its label."""

    match error:
        case PreferenceError.UNKNOWN_TIMEZONE:
            return [("timezone", said.timezone)]
        case PreferenceError.INVALID_HOUR:
            return [("delivery_hour", said.hour)]
        case _:
            boxes = (
                (_INCLUDE, said.words_more, shown.include),
                (_EXCLUDE, said.words_less, shown.exclude),
            )

            return [(name, label) for name, label, text in boxes if _is_wrong(text)]


def _source_choice(
    source: UserSource, typed: Mapping[str, str], said: PageTexts
) -> _Choice:
    text = typed.get(f"weight:{source.source_id}")
    weight = source.weight if text is None else _weight(text)

    if not SOURCE_WEIGHT_MIN <= weight <= SOURCE_WEIGHT_MAX:
        weight = source.weight

    return _Choice(
        id=source.source_id,
        name=source.name,
        weight=weight,
        choices=_choices(_SOURCE_STEPS, said.topic_scale, weight),
        muted=source.muted if text is None else f"on:{source.source_id}" not in typed,
    )


def _source_groups(
    listed: Sequence[UserSource], typed: Mapping[str, str], said: PageTexts
) -> list[_SourceGroup]:
    groups: list[_SourceGroup] = []

    for category, label in said.source_groups.items():
        chosen = tuple(
            _source_choice(source, typed, said)
            for source in listed
            if source.category == category
        )

        if len(chosen) > 0:
            groups.append(
                _SourceGroup(
                    label=label,
                    sources=chosen,
                    off=sum(choice.muted for choice in chosen),
                )
            )

    return groups


async def page(
    ctx: WebContext,
    user: User,
    *,
    csrf: str,
    is_saved: bool = False,
    error: ServiceError | None = None,
    typed: Mapping[str, str] | None = None,
) -> HTMLResponse:
    """`typed` is a refused form, which the reader gets back. After a conflict they get
    what is stored now and the words they typed, which are the most work to type again,
    with the stored words beside them."""

    is_conflict = error is PreferenceError.VERSION_CONFLICT
    kept = typed or {}

    if is_conflict:
        kept = {name: kept[name] for name in (_INCLUDE, _EXCLUDE) if name in kept}

    shown = _shown(user, kept)
    interests = user.interests
    frame = reader_language.account_frame(user.language)
    wording = texts.texts_in(user.language)
    said = wording.pages

    topics = [
        _Choice(
            id=topic.value,
            name=wording.topics[topic],
            weight=weight,
            choices=_choices(_TOPIC_STEPS, said.topic_scale, weight),
        )
        for topic in Topic
        for weight in (shown.topic_weights.get(topic, 1.0),)
    ]

    return pages.render(
        frame,
        "preferences",
        title=said.preferences,
        current="/preferences",
        is_signed_in=True,
        is_wide=True,
        csrf=csrf,
        # A form that was refused for another reason keeps the version it was opened
        # with, so that the next try still notices what changed in the meantime.
        version=user.interests_version
        if is_conflict or typed is None
        else _whole(typed.get("version", "")),
        shown=shown,
        styles=[
            (style.value, said.styles[style], said.style_hints[style])
            for style in DigestStyle
        ],
        languages=[
            (language.value, texts.texts_in(language).name)
            for language in ReaderLanguage
        ],
        zone_groups=schedule_fields.zone_groups(
            shown.timezone, user.language, ctx.clock.now()
        ),
        topics=topics,
        source_groups=_source_groups(
            await ctx.user_sources.list_for(user.id), kept, said
        ),
        faults=_faults(error, shown, said),
        stored={
            name: _stored_words(words, text) if is_conflict else None
            for name, words, text in (
                (_INCLUDE, interests.keywords_include, shown.include),
                (_EXCLUDE, interests.keywords_exclude, shown.exclude),
            )
        },
        max_entries=preferences.MAX_ENTRIES,
        is_saved=is_saved,
        error="" if error is None else _error_text(error, said),
        status=200 if error is None else 409 if is_conflict else 400,
    )
