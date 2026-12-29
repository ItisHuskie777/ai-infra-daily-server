import dataclasses
import hashlib
import json
from collections import Counter
from collections.abc import Collection
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta

from app import settings
from app.adapters.email import NO_AUTOMATIC_ANSWER
from app.adapters.email import EmailMessage
from app.delivery.editions import PreparedEdition
from app.delivery.select import Choice
from app.delivery.select import History
from app.delivery.select import Taste
from app.delivery.select import choose
from app.keys import DerivedKey
from app.models import DigestSection
from app.models import DigestStyle
from app.models import ReaderLanguage
from app.models import StoryTier
from app.models import Topic
from app.pipeline import quiz
from app.pipeline import render
from app.repositories.deliveries import DeliveryPins
from app.repositories.recipients import Recipient

type Summarised = Mapping[tuple[str, str], SummarisedEntry]

# What the envelope of a message adds to it on the wire: names, quotes and commas.
_ENVELOPE_BYTES = 200
_TOPICS = {topic.value: topic for topic in Topic}


@dataclass(frozen=True, slots=True)
class RenderedDigest:
    message: EmailMessage
    # Of the message as it is, so that a batch can be compared with an earlier one.
    fingerprint: bytes
    size: int


@dataclass(frozen=True, slots=True)
class SummarisedEntry:
    item_ids: frozenset[str]
    title_key: str


def item_ids(item_ids_json: str) -> frozenset[str]:
    return frozenset(str(id) for id in json.loads(item_ids_json))


def sections_under_budget(choice: Choice, recipient: Recipient) -> int:
    budget = settings.DIGEST_PER_SECTION[recipient.digest_style]
    counts = Counter(placement.entry.section for placement in choice.placements)

    return sum(counts[section] < budget for section in DigestSection)


def placed_events(placements_json: str) -> list[tuple[str, str]]:
    """The event id and summary signature of each entry, in the order of the email."""

    return [(str(row[0]), str(row[1])) for row in json.loads(placements_json)]


def _placed_tiers(placements_json: str) -> list[tuple[str, StoryTier]]:
    return [(str(row[0]), StoryTier(row[4])) for row in json.loads(placements_json)]


def _placements_json(choice: Choice) -> str:
    """The fields of `Placement` are explained there."""

    return json.dumps(
        [
            [
                placement.entry.event_id,
                placement.entry.summary_signature,
                placement.entry.section.value,
                placement.position,
                placement.tier.value,
                placement.rank,
            ]
            for placement in choice.placements
        ],
        separators=(",", ":"),
    )


def _words(interests: Mapping[str, object], *names: str) -> tuple[str, ...]:
    found: list[str] = []

    for name in names:
        values = interests.get(name)

        if isinstance(values, list):
            found.extend(str(value).strip().lower() for value in values)

    # An empty word would be in every text.
    return tuple(dict.fromkeys(word for word in found if word != ""))


def taste_of(recipient: Recipient) -> Taste:
    """Reads the fields it knows and passes over the others, so a new preference in
    the accounts does not stop the digests."""

    parsed = json.loads(recipient.interests_json)
    interests = parsed if isinstance(parsed, dict) else {}
    weights = interests.get("topic_weights")

    return Taste(
        style=DigestStyle(recipient.digest_style),
        topic_weights={
            _TOPICS[name]: float(weight)
            for name, weight in (weights if isinstance(weights, dict) else {}).items()
            if name in _TOPICS
        },
        liked_words=_words(interests, "topics", "keywords_include"),
        avoided_words=_words(interests, "keywords_exclude"),
        muted_sources=frozenset(
            choice.source_id for choice in recipient.sources if choice.muted
        ).union(_words(interests, "blocked_sources")),
        source_weights={
            choice.source_id: choice.weight for choice in recipient.sources
        },
    )


def history_of(received: Collection[str], summarised: Summarised) -> History:
    """From the placements of the digests received."""

    summaries: set[tuple[str, str]] = set()

    for placements_json in received:
        summaries.update(placed_events(placements_json))

    known = [summarised[key] for key in summaries if key in summarised]
    title_keys: dict[str, frozenset[str]] = {}

    for event_id, signature in summaries:
        entry = summarised.get((event_id, signature))

        if entry is not None and entry.title_key:
            others = title_keys.get(entry.title_key, frozenset())
            title_keys[entry.title_key] = others | {event_id}

    return History(
        summaries=frozenset(summaries),
        item_ids=frozenset(id for entry in known for id in entry.item_ids),
        title_keys=title_keys,
        event_ids=frozenset(key[0] for key in summaries if key not in summarised),
        received=frozenset(event_id for event_id, _ in summaries),
    )


def pins_for(
    choice: Choice,
    edition: PreparedEdition,
    *,
    local_date: str,
    due_at: datetime,
    key: DerivedKey,
    language: ReaderLanguage = ReaderLanguage.EN,
) -> DeliveryPins:
    first = choice.placements[0].entry if len(choice.placements) > 0 else None
    headline = None if first is None else edition.headlines.get(first.event_id)

    return DeliveryPins(
        edition_id=edition.head.id,
        placements_json=_placements_json(choice),
        subject=render.subject_for(local_date, headline, language),
        link_kid=key.id,
        link_expires_at=due_at + timedelta(days=settings.FEEDBACK_TOKEN_DAYS),
        render_version=render.RENDER_VERSION,
        language=language,
    )


def _in_one_email(
    choice: Choice, edition: PreparedEdition, language: ReaderLanguage
) -> Choice:
    """Without the stories that would make the email too long, the highest rank first.
    What is left out here is not stored as received, so it can come tomorrow."""

    # The lead has the rank 0 and is never left out.
    candidates = sorted(choice.placements[1:], key=lambda one: one.rank, reverse=True)

    sizes = {
        placement.entry.event_id: render.story_bytes(
            edition.emails[placement.entry.event_id],
            placement.tier,
            is_lead=index == 0,
            language=language,
            public_base_url=settings.PUBLIC_BASE_URL,
        )
        for index, placement in enumerate(choice.placements)
    }

    room = render.MAX_HTML_BYTES - render.envelope_bytes(
        public_base_url=settings.PUBLIC_BASE_URL,
        company_address=settings.COMPANY_ADDRESS,
    )

    for placement in candidates:
        if sum(sizes.values()) <= room:
            break

        del sizes[placement.entry.event_id]

    kept = [one for one in choice.placements if one.entry.event_id in sizes]

    return dataclasses.replace(
        choice,
        placements=tuple(
            placement._replace(position=position)
            for position, placement in enumerate(kept)
        ),
    )


def build(
    recipient: Recipient,
    edition: PreparedEdition,
    *,
    unpublished: frozenset[str],
    history: History,
    local_date: str,
    due_at: datetime,
    key: DerivedKey,
) -> tuple[DeliveryPins, Choice] | None:
    """None when the edition has nothing new for the reader. It uses no clock."""

    choice = choose(
        edition.entries,
        similar=edition.similar,
        unpublished=unpublished,
        taste=taste_of(recipient),
        history=history,
    )

    if len(choice.placements) == 0:
        return None

    choice = _in_one_email(choice, edition, recipient.language)

    pins = pins_for(
        choice,
        edition,
        local_date=local_date,
        due_at=due_at,
        key=key,
        language=recipient.language,
    )

    return pins, choice


def can_render(pins: DeliveryPins, edition: PreparedEdition) -> bool:
    return pins.render_version == render.RENDER_VERSION and all(
        event_id in edition.emails
        for event_id, _ in placed_events(pins.placements_json)
    )


def render_digest(
    pins: DeliveryPins,
    edition: PreparedEdition,
    *,
    delivery_id: str,
    user_id: str,
    local_date: str,
    email: str,
    key: DerivedKey,
) -> RenderedDigest:
    """The arguments and the settings of the process decide every byte."""

    placed = _placed_tiers(pins.placements_json)

    rendered = render.render_email(
        render.EmailContent(
            user_id=user_id,
            local_date=local_date,
            subject=pins.subject,
            language=pins.language,
            entries=tuple(
                (edition.emails[id], tier)
                for id, tier in placed
                if id in edition.emails
            ),
            quizzes=quiz.quizzes_for_stories(
                [edition.topics[id] for id, _ in placed if id in edition.topics],
                date=local_date,
            ),
        ),
        key=key,
        links_expire_at=pins.link_expires_at,
        public_base_url=settings.PUBLIC_BASE_URL,
        company_address=settings.COMPANY_ADDRESS,
    )

    return as_digest(
        EmailMessage(
            sender=settings.EMAIL_FROM_DIGEST,
            to=email,
            subject=rendered.subject,
            html=rendered.html,
            text=rendered.text,
            reply_to=settings.SUPPORT_EMAIL,
            headers=(*rendered.headers, NO_AUTOMATIC_ANSWER),
        )
    )


def as_digest(message: EmailMessage) -> RenderedDigest:
    raw = message.model_dump_json().encode()

    return RenderedDigest(
        message=message,
        fingerprint=hashlib.sha256(raw).digest(),
        size=len(raw) + _ENVELOPE_BYTES,
    )


def batch_sha256(digests: Sequence[RenderedDigest]) -> str:
    """Over the messages in their order."""

    return hashlib.sha256(
        b"".join(digest.fingerprint for digest in digests)
    ).hexdigest()
