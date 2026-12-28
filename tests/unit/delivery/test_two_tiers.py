"""The order, the length and the language of a digest, from a choice with both tiers."""

import dataclasses

import pytest

from app.delivery import build
from app.delivery import editions
from app.delivery.editions import PreparedEdition
from app.delivery.select import Choice
from app.delivery.select import Placement
from app.delivery.select import choose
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


def _tiers(monkeypatch: pytest.MonkeyPatch, *, top: int) -> None:
    """The best stories at the top, and the others by section and there by score."""

    def tiered(*given: object, **named: object) -> Choice:
        choice = choose(*given, **named)  # type: ignore[arg-type]  # Passed on as they came.
        ranked = sorted(choice.placements, key=lambda one: -one.entry.relevance)
        brief = sorted(ranked[top:], key=lambda one: _section(one.entry.section))

        return dataclasses.replace(
            choice,
            placements=tuple(
                Placement(
                    placement.entry,
                    index,
                    StoryTier.TOP if index < top else StoryTier.BRIEF,
                )
                for index, placement in enumerate((*ranked[:top], *brief))
            ),
        )

    monkeypatch.setattr(build, "choose", tiered)


def _section(name: str) -> int:
    return _SECTIONS.index(name)


def _build(
    edition: PreparedEdition, language: ReaderLanguage = ReaderLanguage.EN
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
        history=build.history_of((), {}),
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


def test_the_email_has_the_stories_in_the_order_they_were_placed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tiers(monkeypatch, top=3)
    edition = _edition(12)

    pins, _ = _build(edition)
    html = _html(pins, edition)
    numbers = _numbers(pins)
    places = [html.rindex(f"Story {number:02}<") for number in numbers]

    assert pins.subject == "Story 00"
    assert numbers == [0, 1, 2, 5, 10, 6, 11, 7, 3, 8, 4, 9]
    assert places == sorted(places)
    assert places[2] < html.index("In brief</h2>") < places[3]


@pytest.mark.parametrize("language", ReaderLanguage)
@pytest.mark.parametrize("top", [1, 8, 60])
def test_too_long_a_digest_leaves_out_the_stories_with_the_lowest_score(
    monkeypatch: pytest.MonkeyPatch, language: ReaderLanguage, top: int
) -> None:
    _tiers(monkeypatch, top=top)
    monkeypatch.setattr(render, "MAX_HTML_BYTES", 30_000 if top < 60 else 95_000)
    edition = _edition(60, summary="'" * 1_000)

    pins, choice = _build(edition, language)
    html = _html(pins, edition)
    numbers = _numbers(pins)

    # The last section keeps its better stories, and the lead is always there.
    assert 1 <= len(numbers) < 60
    assert sorted(numbers) == list(range(len(numbers)))
    assert numbers[0] == 0
    assert len(html.encode()) <= render.MAX_HTML_BYTES

    assert [placement.position for placement in choice.placements] == list(
        range(len(numbers))
    )

    # What is stored as received is what the email shows.
    assert {number for number in range(60) if f"Story {number:02}<" in html} == set(
        numbers
    )


def test_a_retry_keeps_the_language_that_was_stored_with_the_delivery() -> None:
    edition = _edition(2)
    pins, _ = _build(edition, ReaderLanguage.ZH)

    assert pins.language is ReaderLanguage.ZH
    assert '<html lang="zh">' in _html(pins, edition)
