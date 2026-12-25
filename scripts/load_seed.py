"""The synthetic company of the load test: readers, a month of digests, and editions.

Everything is written as the superuser and mostly with COPY, before any process of the
service runs. The history has the size and the form the service itself would have left:

- a reader has had a digest on each of the last 30 days, with its placements;
- three quarters of the stories of an edition are new. The others were in the edition of
  the day before, half of them written again since, so the filter for stories already
  received drops some and lets others through;
- the stories have the sizes that a content run gives them, a third of them in Chinese.

The readers have no setting for a language in version 4, so only the stories differ in
it. Bystanders are accounts that must get nothing: those who left, those who never
confirmed, those who are suspended or suppressed, and those who are due at another time
of day."""

import json
import random
import uuid
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace
from datetime import datetime
from datetime import timedelta
from zoneinfo import ZoneInfo

# The checker is right that the package has no types.
import asyncpg  # type: ignore[import-untyped]

from app import keys
from app import reader_groups
from app import settings
from app.content.summaries import signature_of
from app.edition_signals import EntrySignals
from app.keys import KeyPurpose
from app.models import DigestSection
from app.models import DigestStyle
from app.models import FeedbackSignal
from app.models import ItemKind
from app.models import Language
from app.models import Topic
from app.pipeline import render
from app.pipeline.select import title_key
from app.timestamps import to_iso

type Connection = asyncpg.Connection[asyncpg.Record]
type Row = tuple[object, ...]

HISTORY_DAYS = 30
ENTRIES = 600
MAIN_ZONE = "Asia/Shanghai"
MAIN_SHARE = 0.6
# NOTE: None of these has summer time, and all are whole hours from UTC. The hour of
# delivery is chosen for each so that every reader is due in the same hour of the clock.
OTHER_ZONES = (
    "Asia/Tokyo",
    "Asia/Singapore",
    "Asia/Manila",
    "Asia/Dubai",
    "Asia/Riyadh",
    "Africa/Nairobi",
    "Africa/Johannesburg",
    "Africa/Lagos",
    "America/Sao_Paulo",
    "America/Bogota",
    "America/Phoenix",
    "UTC",
)
_SOURCES = 100
_VARIANTS = 40
_DAILY_BATCH = 100
_CARRIED_SHARE = 0.25
_CHINESE_SHARE = 1 / 3
_EDITIONS_KEPT = 3
_SECTION_WEIGHTS = {
    DigestSection.MODELS: 5,
    DigestSection.RESEARCH: 5,
    DigestSection.INFRASTRUCTURE: 4,
    DigestSection.AGENTS: 4,
    DigestSection.BUSINESS: 4,
    DigestSection.POLICY: 2,
    DigestSection.OTHER: 2,
}
_WORDS = (
    "inference",
    "serving",
    "kernel",
    "latency",
    "memory",
    "cluster",
    "scheduler",
    "training",
    "checkpoint",
    "quantisation",
    "compiler",
    "accelerator",
    "network",
    "storage",
    "agent",
    "benchmark",
    "release",
    "licence",
    "funding",
    "regulation",
    "safety",
    "robotics",
    "vision",
    "speech",
    "retrieval",
    "database",
    "observability",
    "power",
    "cooling",
    "supply",
    "roadmap",
    "export",
    "context",
    "cache",
    "evaluation",
    "reasoning",
    "browser",
    "security",
    "incident",
    "price",
    "merger",
    "standard",
)
_STYLES = (
    DigestStyle.BRIEF,
    DigestStyle.BALANCED,
    DigestStyle.BALANCED,
    DigestStyle.DEEP,
)
_ACTIVE = frozenset({"due", "suppressed", "later"})
# Their share of the due readers.
_BYSTANDERS = (
    ("unsubscribed", 0.03),
    ("suspended", 0.01),
    ("pending", 0.01),
    ("suppressed", 0.01),
    ("later", 0.05),
)
_COPY_ROWS = 5_000


@dataclass(frozen=True, slots=True)
class Story:
    event_id: str
    headline: str
    language: Language
    section: DigestSection
    topics: tuple[Topic, ...]
    kinds: Mapping[str, ItemKind]
    sources: tuple[str, ...]
    relevance: float
    age_hours: int
    has_voice: bool

    @property
    def signature(self) -> str:
        return signature_of(list(self.kinds))


@dataclass(frozen=True, slots=True)
class Edition:
    id: str
    stories: tuple[Story, ...]


def _source_id(number: int) -> str:
    return f"load-source-{number:03d}"


def _words(chance: random.Random, language: Language, count: int) -> str:
    if language is Language.ZH:
        # Any characters of the usual block: what counts is three bytes for each.
        return "".join(chr(chance.randint(0x4E00, 0x8FFF)) for _ in range(count * 2))

    return " ".join(chance.choices(_WORDS, k=count))


def _new_items(chance: random.Random, count: int) -> dict[str, ItemKind]:
    return {
        f"{chance.getrandbits(128):032x}": chance.choice(tuple(ItemKind))
        for _ in range(count)
    }


def _new_story(chance: random.Random) -> Story:
    language = Language.ZH if chance.random() < _CHINESE_SHARE else Language.EN
    kinds = _new_items(chance, min(8, 1 + int(chance.expovariate(0.6))))

    return Story(
        event_id=str(uuid.UUID(int=chance.getrandbits(128), version=4)),
        headline=_words(chance, language, 9).capitalize(),
        language=language,
        section=chance.choices(
            tuple(_SECTION_WEIGHTS), weights=tuple(_SECTION_WEIGHTS.values())
        )[0],
        topics=tuple(chance.sample(tuple(Topic), k=chance.randint(1, 3))),
        kinds=kinds,
        sources=tuple(
            _source_id(number)
            for number in chance.sample(range(_SOURCES), k=min(4, len(kinds)))
        ),
        relevance=round(chance.uniform(0.3, 1), 3),
        age_hours=chance.randint(1, 30),
        has_voice=chance.random() < 0.3,
    )


def _carried(chance: random.Random, story: Story) -> Story:
    if chance.random() < 0.5:
        return replace(story, age_hours=story.age_hours + 24)

    return replace(
        story,
        headline=_words(chance, story.language, 9).capitalize(),
        kinds={**story.kinds, **_new_items(chance, 3)},
    )


def next_edition(chance: random.Random, before: Edition | None) -> Edition:
    """The edition of the day after `before`."""

    old = () if before is None else before.stories
    carried = chance.sample(old, k=int(len(old) * _CARRIED_SHARE))

    return Edition(
        id=str(uuid.uuid7()),
        stories=(
            *(_carried(chance, story) for story in carried),
            *(_new_story(chance) for _ in range(ENTRIES - len(carried))),
        ),
    )


def _summary_row(story: Story, created_at: str) -> Row:
    return (
        story.event_id,
        story.signature,
        story.headline,
        "",
        story.language.value,
        "{}",
        json.dumps(list(story.kinds)),
        json.dumps({id: kind.value for id, kind in story.kinds.items()}),
        json.dumps([topic.value for topic in story.topics]),
        title_key(story.headline),
        created_at,
    )


def _entry_row(
    chance: random.Random, edition: Edition, rank: int, *, published_at: datetime
) -> Row:
    story = edition.stories[rank]

    fragment = render.render_entry_fragment(
        render.EntryContent(
            headline=story.headline,
            summary=_words(chance, story.language, 80).capitalize() + ".",
            language=story.language,
            url=f"https://news.example.org/{story.event_id}",
            feedback=(FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.LESS_LIKE_THIS),
        )
    )

    signals = EntrySignals(
        relevance=story.relevance,
        source_weights=dict.fromkeys(story.sources, 1.0),
        coverage_factor=1 + 0.15 * (len(story.sources) - 1),
        substance_factor=1.0,
        published_at=published_at - timedelta(hours=story.age_hours),
        item_kinds=dict(story.kinds),
        keywords_text=f"{story.headline} {_words(chance, story.language, 60)}".lower()[
            :600
        ],
        individual_voice=story.has_voice,
        lead_source_id=story.sources[0],
    )

    return (
        edition.id,
        story.event_id,
        story.signature,
        story.signature,
        story.section.value,
        rank,
        story.relevance,
        json.dumps([topic.value for topic in story.topics]),
        json.dumps(list(story.kinds)),
        signals.model_dump_json(),
        fragment.html,
        fragment.text,
        title_key(story.headline),
    )


async def _copy(
    connection: Connection, table: str, columns: str, rows: Sequence[Row]
) -> None:
    for start in range(0, len(rows), _COPY_ROWS):
        await connection.copy_records_to_table(
            table,
            records=rows[start : start + _COPY_ROWS],
            columns=columns.split(),
        )


async def _write_events(
    connection: Connection, edition: Edition, *, created_at: datetime
) -> None:
    """Of the stories that are not stored yet."""

    now = to_iso(created_at)

    await connection.executemany(
        "INSERT INTO events (id, title, created_at, updated_at) "
        "VALUES ($1, $2, $3, $3) ON CONFLICT DO NOTHING",
        [(story.event_id, story.headline, now) for story in edition.stories],
    )

    await connection.executemany(
        "INSERT INTO event_summaries (event_id, signature, headline, summary, "
        "language, payload_json, item_ids_json, item_kinds_json, topics_json, "
        "title_key, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) "
        "ON CONFLICT DO NOTHING",
        [_summary_row(story, now) for story in edition.stories],
    )


async def write_edition(
    connection: Connection,
    chance: random.Random,
    edition: Edition,
    *,
    published_at: datetime,
    is_draft: bool = False,
) -> None:
    """Published and released as a content run does it. A draft waits for `publish` of
    the service."""

    await _write_events(connection, edition, created_at=published_at)
    released_at = published_at + timedelta(minutes=settings.CANARY_HOLD_MINUTES)

    await connection.execute(
        "INSERT INTO editions (id, run_id, state, created_at, published_at, "
        "released_at, entry_count) VALUES ($1, $2, $3, $4, $5, $6, $7)",
        edition.id,
        str(uuid.uuid7()),
        "draft" if is_draft else "published",
        to_iso(published_at - timedelta(minutes=20)),
        None if is_draft else to_iso(published_at),
        None if is_draft else to_iso(released_at),
        len(edition.stories),
    )

    await _copy(
        connection,
        "edition_entries",
        "edition_id event_id signature summary_signature section rank score "
        "topics_json item_ids_json signals_json html_fragment text_fragment title_key",
        [
            _entry_row(chance, edition, rank, published_at=published_at)
            for rank in range(len(edition.stories))
        ],
    )

    ids = [story.event_id for story in edition.stories]
    pairs = {tuple(sorted(chance.sample(ids, k=2))) for _ in range(len(ids) // 4)}

    await _copy(
        connection,
        "edition_pairs",
        "edition_id event_a event_b",
        [(edition.id, *pair) for pair in pairs],
    )


def _interests(chance: random.Random) -> str:
    return json.dumps(
        {
            "keywords_include": chance.sample(_WORDS, k=chance.randint(0, 5)),
            "keywords_exclude": chance.sample(_WORDS, k=chance.randint(0, 2)),
            "blocked_sources": [
                _source_id(number)
                for number in chance.sample(range(_SOURCES), k=chance.randint(0, 3))
            ],
            "topic_weights": {
                topic.value: chance.choice((0.4, 0.7, 1.3, 1.6))
                for topic in chance.sample(tuple(Topic), k=chance.randint(0, 6))
            },
        }
    )


def _reader_rows(
    chance: random.Random, accounts: Sequence[str], *, top: datetime, created_at: str
) -> Iterator[Row]:
    for number, kind in enumerate(accounts):
        id = str(uuid.uuid7())
        zone = MAIN_ZONE if chance.random() < MAIN_SHARE else chance.choice(OTHER_ZONES)
        # Eight hours on is past the end of one day's window and before the next.
        due = top + timedelta(hours=8 if kind == "later" else 0)

        yield (
            id,
            f"{kind}-{number:06d}@example.org",
            "active" if kind in _ACTIVE else kind,
            zone,
            due.astimezone(ZoneInfo(zone)).hour,
            chance.choice(_STYLES).value,
            _interests(chance),
            reader_groups.jitter_slot(id),
            created_at,
            None if kind == "pending" else created_at,
            created_at,
        )


async def _write_readers(
    connection: Connection,
    chance: random.Random,
    *,
    readers: int,
    top: datetime,
    email_key: str,
) -> None:
    created_at = to_iso(top - timedelta(days=HISTORY_DAYS + 1))
    accounts = ["due"] * readers

    for kind, share in _BYSTANDERS:
        accounts.extend([kind] * max(2, round(readers * share)))

    chance.shuffle(accounts)
    rows = list(_reader_rows(chance, accounts, top=top, created_at=created_at))

    await _copy(
        connection,
        "users",
        "id email status timezone delivery_hour digest_style interests_json "
        "jitter_slot created_at verified_at updated_at",
        rows,
    )

    await _copy(
        connection,
        "user_sources",
        "user_id source_id weight muted",
        [
            (
                row[0],
                _source_id(number),
                chance.choice((0.6, 1.5, 2.0)),
                int(chance.random() < 0.2),
            )
            for row in rows
            for number in chance.sample(range(_SOURCES), k=chance.randint(0, 8))
        ],
    )

    key = keys.derive(email_key, KeyPurpose.EMAIL_HMAC)

    await _copy(
        connection,
        "suppressions",
        "email_hmac reason created_at",
        [
            (keys.mac(key, str(row[1])), "hard_bounce", created_at)
            for row in rows
            if str(row[1]).startswith("suppressed")
        ],
    )


def _placements(chance: random.Random, edition: Edition, style: DigestStyle) -> str:
    """What a reader of that style was sent, chosen by lot."""

    budget = settings.DIGEST_EVENTS_PER_CATEGORY[style]
    placed: list[tuple[str, str, str, int]] = []

    for section in DigestSection:
        offered = [story for story in edition.stories if story.section is section]
        chosen = chance.sample(offered, k=min(budget, len(offered)))

        placed.extend(
            (story.event_id, story.signature, section.value, position)
            for position, story in enumerate(chosen)
        )

    return json.dumps(placed, separators=(",", ":"))


_TEXT_TIME = """'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'"""
_WRITE_DAY = (
    """
WITH due AS (
  SELECT u.id, u.digest_style, u.jitter_slot,
    to_char($1::timestamptz AT TIME ZONE u.timezone, 'YYYY-MM-DD') AS local_date,
    ($1::timestamptz + make_interval(mins => u.jitter_slot % $2::int))
      AT TIME ZONE 'UTC' AS due_at,
    (row_number() OVER (ORDER BY u.jitter_slot % $2::int, u.id) - 1) / """
    f"{_DAILY_BATCH} AS batch"
    """
  FROM users u WHERE u.email LIKE 'due-%'
), batches AS (
  INSERT INTO send_batches (id, state, attempts, claim_epoch, available_at,
    created_at, finished_at, payload_sha256)
  SELECT $3::text || '-' || batch, 'sent', 1, 1, """
    f"to_char(min(due_at), {_TEXT_TIME}), to_char(min(due_at), {_TEXT_TIME}), "
    f"to_char(max(due_at) + interval '20 s', {_TEXT_TIME}), "
    """md5($3 || batch) || md5(batch || $3)
  FROM due GROUP BY batch
), made AS (
  INSERT INTO deliveries (id, user_id, local_date, state, attempts, claim_epoch,
    available_at, due_at, expires_at, edition_id, placements_json, subject, link_kid,
    link_expires_at, render_version, batch_id, provider_message_id, created_at,
    finished_at)
  SELECT d.id || ':' || d.local_date, d.id, d.local_date, 'sent', 1, 1, """
    f"to_char(d.due_at, {_TEXT_TIME}), to_char(d.due_at, {_TEXT_TIME}), "
    f"to_char(d.due_at + interval '6 h', {_TEXT_TIME}), $3, v.placements_json, "
    """'AI Infra Daily ' || d.local_date, '00000000', """
    f"to_char(d.due_at + interval '14 d', {_TEXT_TIME}), 1, $3 || '-' || d.batch, "
    f"gen_random_uuid()::text, to_char(d.due_at, {_TEXT_TIME}), "
    f"to_char(d.due_at + interval '20 s', {_TEXT_TIME})"
    """
  FROM due d JOIN load.variants v ON v.style = d.digest_style
    AND v.variant = abs(hashtext(d.id || $3)) % $4::int
  ORDER BY d.batch, d.id
  RETURNING id, user_id, finished_at
)
INSERT INTO email_events (id, provider_event_id, user_id, delivery_id, type, created_at)
SELECT gen_random_uuid()::text, gen_random_uuid()::text, user_id, id, 'delivered',
  finished_at FROM made
"""
)


async def write_day(
    connection: Connection, chance: random.Random, edition: Edition, *, top: datetime
) -> None:
    """The digests of one past morning, and that each was delivered."""

    await connection.execute("TRUNCATE load.variants")

    await _copy_variants(
        connection,
        [
            (style.value, variant, _placements(chance, edition, style))
            for style in DigestStyle
            for variant in range(_VARIANTS)
        ],
    )

    await connection.execute(
        _WRITE_DAY, top, settings.DELIVERY_JITTER_MINUTES, edition.id, _VARIANTS
    )


async def _copy_variants(connection: Connection, rows: Sequence[Row]) -> None:
    await connection.copy_records_to_table(
        "variants",
        schema_name="load",
        records=rows,
        columns=("style", "variant", "placements_json"),
    )


async def write_company(
    connection: Connection,
    chance: random.Random,
    *,
    readers: int,
    top: datetime,
    email_key: str,
) -> None:
    """The readers and the sources. `top` is the hour at which all are due."""

    await connection.execute("CREATE SCHEMA load")

    await connection.execute(
        "CREATE TABLE load.variants (style TEXT, variant INTEGER, placements_json TEXT)"
    )

    now = to_iso(top - timedelta(days=HISTORY_DAYS + 1))

    await _copy(
        connection,
        "sources",
        "id name kind category language config_json created_at updated_at",
        [
            (
                _source_id(number),
                f"Source {number}",
                "rss",
                chance.choice(("media", "vendor", "author", "community", "paper")),
                "zh" if chance.random() < _CHINESE_SHARE else "en",
                json.dumps({"kind": "rss", "url": f"https://{number}.example.org/"}),
                now,
                now,
            )
            for number in range(_SOURCES)
        ],
    )

    await _write_readers(
        connection, chance, readers=readers, top=top, email_key=email_key
    )


async def write_past(
    connection: Connection,
    chance: random.Random,
    edition: Edition,
    *,
    days_ago: int,
    top: datetime,
) -> None:
    """One day of the history: its edition, as far as it is still kept, and digests."""

    morning = top - timedelta(days=days_ago)
    published_at = morning - timedelta(hours=2)

    if days_ago <= _EDITIONS_KEPT:
        await write_edition(connection, chance, edition, published_at=published_at)
    else:
        await _write_events(connection, edition, created_at=published_at)

    await write_day(connection, chance, edition, top=morning)
