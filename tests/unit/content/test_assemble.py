from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.content import assemble
from app.content import editorial
from app.models import Topic
from app.pipeline import link_policy
from app.pipeline import recommend
from app.repositories.editions import EditionPair
from app.repositories.events import ToldEvent
from app.vectors import Vector
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.unit.pipeline.builders import event_with_items
from tests.unit.pipeline.builders import stored_item

_NEAR = settings.REDUNDANCY_SIMILARITY_THRESHOLD + 0.01
_FAR = settings.REDUNDANCY_SIMILARITY_THRESHOLD - 0.01
_SAME_ORIGIN = settings.SAME_ORIGIN_SIMILARITY_THRESHOLD
_MONDAY = datetime(2026, 12, 14, 6, tzinfo=UTC)
_NO_PAPERS: frozenset[str] = frozenset()


def _told(
    event_id: str,
    vector: Vector,
    *,
    sources: tuple[str, ...] | None = None,
    hours: int = 0,
) -> ToldEvent:
    """Reported once, that many hours after Monday morning, by a source of its own."""

    at = _MONDAY + timedelta(hours=hours)

    return ToldEvent(
        event_id=event_id,
        vector=vector,
        source_ids=frozenset(sources or (f"source-{event_id}",)),
        first_report_at=at,
        last_report_at=at,
    )


class TestPairs:
    def test_close_entries_are_paired_once_in_id_order(self) -> None:
        pairs = assemble.pairs_of(
            [
                _told("c", unit(0)),
                _told("a", planted(_NEAR)),
                _told("b", planted(_FAR, other=2)),
            ],
            [],
            paper_sources=_NO_PAPERS,
        )

        assert pairs == [("a", "c", True)]
        assert assemble.pairs_of([], [], paper_sources=_NO_PAPERS) == []

    def test_an_event_of_an_earlier_edition_is_paired_with_its_twin(self) -> None:
        """Of two earlier events that are alike nothing is said."""

        pairs = assemble.pairs_of(
            [_told("new", unit(0))],
            [
                _told("old", planted(_NEAR)),
                _told("older", planted(_NEAR)),
                _told("other", planted(_FAR)),
                _told("new", unit(0)),
            ],
            paper_sources=_NO_PAPERS,
        )

        assert pairs == [("new", "old", True), ("new", "older", True)]

    @pytest.mark.parametrize(
        ("first", "second"),
        [(("lab",), ("lab",)), (("arxiv-ai",), ("arxiv-ml",))],
    )
    def test_two_posts_of_one_source_or_two_papers_have_to_be_closer(
        self, first: tuple[str, ...], second: tuple[str, ...]
    ) -> None:
        def pairs(closeness: float, *, is_earlier: bool) -> list[EditionPair]:
            other = _told("b", planted(closeness), sources=second)
            current = [_told("a", unit(0), sources=first)]

            return assemble.pairs_of(
                current if is_earlier else [*current, other],
                [other] if is_earlier else [],
                paper_sources={"arxiv-ai", "arxiv-ml"},
            )

        # One mail still shows one of them.
        assert pairs(_NEAR, is_earlier=False) == [("a", "b", False)]
        assert pairs(_NEAR, is_earlier=True) == []
        assert pairs(_SAME_ORIGIN + 0.01, is_earlier=True) == [("a", "b", True)]

    @pytest.mark.parametrize(
        ("sources", "hours", "is_news"),
        [
            (("a", "b", "c"), settings.FOLLOW_UP_AFTER_HOURS, True),
            (("a", "b", "c"), settings.FOLLOW_UP_AFTER_HOURS - 1, False),
            (("a", "b"), settings.FOLLOW_UP_AFTER_HOURS, False),
        ],
    )
    def test_a_new_turn_that_many_report_a_day_later_is_no_repeat(
        self, sources: tuple[str, ...], hours: int, *, is_news: bool
    ) -> None:
        pairs = assemble.pairs_of(
            [_told("new", unit(0), sources=sources, hours=hours)],
            [_told("old", planted(_NEAR), sources=("x", "y"))],
            paper_sources=_NO_PAPERS,
        )

        assert (pairs == []) is is_news


def test_the_rubric_is_the_brief_and_no_reader() -> None:
    rubric = editorial.rubric()

    assert settings.EDITORIAL_BRIEF in rubric.preface
    assert "reader's interest" not in rubric.system_prompt

    assert (
        dict(rubric.topics)[Topic.RESEARCH]
        == (recommend.TOPIC_DESCRIPTIONS[Topic.RESEARCH])
    )


def test_the_research_field_is_named_only_when_there_is_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    without = editorial.rubric()
    monkeypatch.setattr(settings, "RESEARCH_FIELD", "software testing")
    with_field = editorial.rubric()

    assert dict(with_field.topics)[Topic.RESEARCH].endswith(": software testing")
    assert with_field.identity != without.identity


@pytest.mark.parametrize(
    ("url", "is_blocked"),
    [
        ("https://bad.example/x", True),
        ("https://www.BAD.example/x", True),
        ("https://notbad.example/x", False),
        ("https://bad.example.org/x", False),
    ],
)
def test_a_blocked_domain_includes_its_subdomains(
    monkeypatch: pytest.MonkeyPatch, url: str, is_blocked: bool
) -> None:
    monkeypatch.setattr(settings, "LINK_DOMAIN_BLOCKLIST", ("bad.example",))

    assert link_policy.is_blocked(url) is is_blocked


def test_an_event_keeps_its_items_from_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = stored_item("good")
    bad = stored_item("bad", source_id="beta")
    monkeypatch.setattr(settings, "LINK_DOMAIN_BLOCKLIST", ("beta.example.org",))

    kept = link_policy.allowed_items(event_with_items("a", [bad, good]))

    assert kept is not None
    assert kept.items == (good,)
    assert link_policy.allowed_items(event_with_items("b", [bad])) is None
