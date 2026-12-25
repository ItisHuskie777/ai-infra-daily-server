"""The time to make one digest, choice and rendering together, from an edition of 600
entries. The design allows 50 ms at the 95th percentile."""

import random
import statistics
import time
from datetime import timedelta

import pytest

from app import settings
from app.delivery import build
from app.delivery import editions
from app.edition_signals import EntrySignals
from app.models import DigestSection
from app.models import FeedbackSignal
from app.models import ItemKind
from app.models import Language
from app.models import Topic
from app.pipeline import render
from app.repositories.edition_reader import EditionHead
from app.repositories.edition_reader import StoredEdition
from app.repositories.edition_reader import StoredEntry
from app.repositories.recipients import Recipient
from app.repositories.recipients import SourceChoice
from tests.fakes.delivery import DATE
from tests.fakes.delivery import MORNING
from tests.fakes.delivery import keyrings

_ENTRIES = 600
_READERS = 200
_SENTENCE = "The team reports a serving stack that answers twice as many requests. "
_WORDS = ("inference", "gpu", "agents", "licence", "robotics", "vllm", "funding")


def _edition(chance: random.Random) -> StoredEdition:
    topics = list(Topic)
    entries: list[StoredEntry] = []

    for index in range(_ENTRIES):
        kinds = {
            f"item-{index}-{number}": chance.choice(list(ItemKind))
            for number in range(chance.randint(1, 8))
        }

        fragment = render.render_entry_fragment(
            render.EntryContent(
                headline=f"Headline {index} about a release that people talk about",
                summary=_SENTENCE * 4,
                language=Language.EN,
                url=f"https://news.example.org/articles/2026/12/{index}",
                key_claims=(_SENTENCE, _SENTENCE),
                feedback=(FeedbackSignal.MORE_LIKE_THIS, FeedbackSignal.LESS_LIKE_THIS),
            )
        )

        signals = EntrySignals(
            relevance=chance.random(),
            source_weights={f"source-{chance.randint(0, 80)}": 1.0 for _ in kinds},
            coverage_factor=1.15,
            substance_factor=1.0,
            published_at=MORNING - timedelta(hours=chance.randint(1, 48)),
            item_kinds=kinds,
            keywords_text=(_SENTENCE.lower() * 8)[:560] + chance.choice(_WORDS),
            individual_voice=chance.random() < 0.3,
            lead_source_id=f"source-{chance.randint(0, 80)}",
        )

        entries.append(
            StoredEntry(
                event_id=f"event-{index}",
                summary_signature="s",
                section=chance.choice(list(DigestSection)).value,
                topics_json=f'["{chance.choice(topics)}","{chance.choice(topics)}"]',
                item_ids_json=str(sorted(kinds)).replace("'", '"'),
                signals_json=signals.model_dump_json(),
                html_fragment=fragment.html,
                text_fragment=fragment.text,
                title_key=f"headline{index}",
                headline=f"Headline {index}",
            )
        )

    return StoredEdition(
        head=EditionHead(id="edition", published_at=MORNING, released_at=MORNING),
        entries=tuple(entries),
        pairs=tuple(
            (f"event-{chance.randrange(600)}", f"event-{chance.randrange(600)}")
            for _ in range(300)
        ),
    )


def _reader(index: int, chance: random.Random) -> Recipient:
    liked = ",".join(f'"{word}"' for word in chance.sample(_WORDS, 4))

    return Recipient(
        id=f"user-{index}",
        email=f"user-{index}@example.org",
        digest_style=chance.choice(("brief", "balanced", "deep")),
        interests_json=f'{{"topic_weights":{{"agents":1.4,"policy":0.6}},'
        f'"keywords_include":[{liked}],"keywords_exclude":["crypto","robotics"]}}',
        is_canary=False,
        sources=tuple(
            SourceChoice(source_id=f"source-{n}", weight=1.2, muted=n % 5 == 0)
            for n in range(20)
        ),
    )


@pytest.mark.slow
def test_a_digest_is_made_within_the_limit(
    monkeypatch: pytest.MonkeyPatch, record_property: pytest.RecordProperty
) -> None:
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://digest.example.org")
    chance = random.Random(7)
    prepared = editions.prepare(_edition(chance))
    assert isinstance(prepared, editions.PreparedEdition)
    key = keyrings().link[0]

    # A week of digests of 70 stories, of which a few are in the edition again.
    received = [
        "["
        + ",".join(f'["event-{day * 70 + n}","s0","models",{n}]' for n in range(70))
        + "]"
        for day in range(5, 12)
    ]

    summarised = {
        (f"event-{day * 70 + n}", "s0"): build.SummarisedEntry(
            item_ids=frozenset({f"item-{day * 70 + n}-0"}), title_key=f"old{day}{n}"
        )
        for day in range(5, 12)
        for n in range(70)
    }

    seconds: list[float] = []
    choosing: list[float] = []
    sizes: list[int] = []

    for index in range(_READERS):
        reader = _reader(index, chance)
        started = time.perf_counter()

        built = build.build(
            reader,
            prepared,
            unpublished=frozenset({"event-3"}),
            history=build.history_of(received, summarised),
            local_date=DATE,
            due_at=MORNING,
            key=key,
        )

        assert built is not None
        choosing.append(time.perf_counter() - started)

        digest = build.render_digest(
            built[0],
            prepared,
            delivery_id=f"{reader.id}:{DATE}",
            user_id=reader.id,
            local_date=DATE,
            email="reader@example.org",
            key=key,
        )

        seconds.append(time.perf_counter() - started)
        sizes.append(digest.size)

    limits = statistics.quantiles(seconds, n=20)
    record_property("p95_ms", limits[18] * 1000)

    print(  # noqa: T201
        f"\nbuild p50 {statistics.median(seconds) * 1000:.1f} ms, "
        f"p95 {limits[18] * 1000:.1f} ms; "
        f"choice p50 {statistics.median(choosing) * 1000:.1f} ms; "
        f"size p50 {statistics.median(sizes) / 1000:.0f} kB"
    )

    assert limits[18] < 0.05
