"""The order, the length and the language of a digest, from a choice with both tiers."""

import pytest

from app.delivery import build
from app.delivery import editions
from app.delivery.editions import PreparedEdition
from app.delivery.select import Choice
from app.edition_signals import EntrySignals
from app.models import EntryView
from app.models import ItemKind
from app.models import Language
from app.models import ReaderLanguage
from app.models import StoryTier
from app.pipeline import render
from app.repositories.deliveries import DeliveryPins
from app.repositories.edition_reader import EditionHead
from app.repositories.edition_reader import StoredEdition
from app.repositories.edition_reader import StoredEntry
from app.repositories.recipients import Recipient
from tests.fakes.delivery import DATE
from tests.fakes.delivery import MORNING
from tests.fakes.delivery import keyrings

_SECTIONS = ("models", "research", "agents", "business", "policy")


def _edition(count: int, *, summary: str = "What happened.") -> PreparedEdition:
    signals = EntrySignals(
        relevance=0.5,
        source_weights={"alpha": 1.0},
        coverage_factor=1.0,
        substance_factor=1.0,
        published_at=MORNING,
        item_kinds={"item": ItemKind.PRIMARY},
        keywords_text="text",
        individual_voice=False,
        lead_source_id="alpha",
    )

    entries = tuple(
        StoredEntry(
            event_id=f"event-{index}",
            summary_signature="s",
            section=_SECTIONS[index % len(_SECTIONS)],
            topics_json='["agents"]',
            item_ids_json=f'["item-{index}"]',
            signals_json=signals.model_copy(
                update={"relevance": 1 - index / 100}
            ).model_dump_json(),
            view_json=EntryView(
                title=f"Story {index:02}",
                summary=summary,
                language=Language.EN,
                url=f"https://news.example.org/{index}",
                domain="news.example.org",
            ).model_dump_json(),
            title_key=f"story{index}",
        )
        for index in range(count)
    )

    prepared = editions.prepare(
        StoredEdition(
            head=EditionHead(id="e", published_at=MORNING, released_at=MORNING),
            entries=entries,
            pairs=(),
        )
    )

    assert isinstance(prepared, PreparedEdition)

    return prepared


def _build(
    edition: PreparedEdition,
    language: ReaderLanguage = ReaderLanguage.EN,
    *,
    received: tuple[str, ...] = (),
) -> tuple[DeliveryPins, Choice]:
    built = build.build(
        Recipient(
            id="ann",
            email="ann@example.org",
            digest_style="deep",
            interests_json="{}",
            is_canary=False,
            language=language,
            sources=(),
        ),
        edition,
        unpublished=frozenset(),
        history=build.history_of(received, {}),
        local_date=DATE,
        due_at=MORNING,
        key=keyrings().link[0],
    )

    assert built is not None

    return built


def _html(pins: DeliveryPins, edition: PreparedEdition) -> str:
    digest = build.render_digest(
        pins,
        edition,
        delivery_id=f"ann:{DATE}",
        user_id="ann",
        local_date=DATE,
        email="ann@example.org",
        key=keyrings().link[0],
    )

    return digest.message.html


def _numbers(pins: DeliveryPins) -> list[int]:
    """Of the stories of the delivery, in the order of the email. The lowest number
    has the highest score."""

    return [
        int(event_id.removeprefix("event-"))
        for event_id, _ in build.placed_events(pins.placements_json)
    ]


def test_the_email_has_the_stories_in_the_order_they_were_placed() -> None:
    edition = _edition(20)

    pins, choice = _build(edition)
    html = _html(pins, edition)
    numbers = _numbers(pins)
    places = [html.rindex(f"Story {number:02}<") for number in numbers]
    top = sum(placement.tier is StoryTier.TOP for placement in choice.placements)

    assert pins.subject == "AI Infra Daily: Story 00"
    assert numbers == [*range(12), 15, 16, 12, 17, 13, 18, 14, 19]
    assert places == sorted(places)
    assert places[top - 1] < html.index("In brief</h2>") < places[top]


@pytest.mark.parametrize("language", ReaderLanguage)
# Too long by some of the brief stories, or by all of these and some of the top ones.
@pytest.mark.parametrize(
    ("limit", "length"), [(35_000, 100), (95_000, 1_250), (40_000, 1_250)]
)
def test_too_long_a_digest_leaves_out_the_stories_that_matter_least(
    monkeypatch: pytest.MonkeyPatch, language: ReaderLanguage, limit: int, length: int
) -> None:
    monkeypatch.setattr(render, "MAX_HTML_BYTES", limit)
    edition = _edition(50, summary="'" * length)

    pins, choice = _build(edition, language)
    html = _html(pins, edition)
    numbers = _numbers(pins)

    # The last section keeps its better stories, and the lead is always there.
    assert 1 <= len(numbers) < 50
    assert sorted(numbers) == list(range(len(numbers)))
    assert numbers[0] == 0
    assert len(html.encode()) <= limit

    assert [placement.position for placement in choice.placements] == list(
        range(len(numbers))
    )

    # What is stored as received is what the email shows.
    assert {number for number in range(50) if f"Story {number:02}<" in html} == set(
        numbers
    )


def test_what_was_left_out_can_come_the_next_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edition = _edition(50, summary="'" * 1_250)
    pins, _ = _build(edition)
    received = set(_numbers(pins))
    monkeypatch.setattr(render, "MAX_HTML_BYTES", 10**6)

    again, _ = _build(edition, received=(pins.placements_json,))

    assert set(_numbers(again)) == set(range(50)) - received


def test_a_retry_keeps_the_language_that_was_stored_with_the_delivery() -> None:
    edition = _edition(2)
    pins, _ = _build(edition, ReaderLanguage.ZH)

    assert pins.language is ReaderLanguage.ZH
    assert '<html lang="zh">' in _html(pins, edition)
