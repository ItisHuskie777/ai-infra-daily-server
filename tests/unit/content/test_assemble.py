from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from app import settings
from app.content import assemble
from app.content import editorial
from app.content.turns import NOTHING_JUDGED
from app.content.turns import Turns
from app.models import DigestEventPlacement
from app.models import Language
from app.models import PairRelation
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import Topic
from app.pipeline import link_policy
from app.pipeline import recommend
from app.repositories.editions import EditionPair
from app.repositories.event_summaries import StoredSummary
from app.repositories.event_summaries import SummaryPayload
from app.repositories.events import Report
from app.repositories.events import ToldEvent
from app.vectors import Vector
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.unit.pipeline.builders import event_with_items
from tests.unit.pipeline.builders import placement
from tests.unit.pipeline.builders import ranked_event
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
    named = sources or (f"source-{event_id}",)

    return ToldEvent(
        event_id=event_id,
        vector=vector,
        created_at=at,
        source_ids=frozenset(named),
        reports=tuple(
            Report(source_id=name, published_at=at, first_seen_at=at, is_by_owner=False)
            for name in named
        ),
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
            turns=NOTHING_JUDGED,
            paper_sources=_NO_PAPERS,
        )

        assert pairs == [("a", "c", PairRelation.REPEAT)]

        assert (
            assemble.pairs_of([], [], turns=NOTHING_JUDGED, paper_sources=_NO_PAPERS)
            == []
        )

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
            turns=NOTHING_JUDGED,
            paper_sources=_NO_PAPERS,
        )

        assert pairs == [
            ("new", "old", PairRelation.REPEAT),
            ("new", "older", PairRelation.REPEAT),
        ]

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
                turns=NOTHING_JUDGED,
                paper_sources={"arxiv-ai", "arxiv-ml"},
            )

        # One mail still shows one of them.
        assert pairs(_NEAR, is_earlier=False) == [("a", "b", PairRelation.SIMILAR)]
        assert pairs(_NEAR, is_earlier=True) == []

        assert pairs(_SAME_ORIGIN + 0.01, is_earlier=True) == [
            ("a", "b", PairRelation.REPEAT)
        ]

    def test_a_new_turn_is_paired_in_the_order_of_the_story(self) -> None:
        """Also when the times say otherwise, since a merged entry has older reports."""

        old = _told("old", unit(0), hours=1)
        new = _told("new", planted(_NEAR))

        for current, earlier in (([new, old], []), ([new], [old]), ([old], [new])):
            assert assemble.pairs_of(
                current,
                earlier,
                turns=Turns((("old", "new"),)),
                paper_sources=_NO_PAPERS,
            ) == [("old", "new", PairRelation.CONTINUED)]


class TestMergedEntries:
    """The review merges events, and the entry goes on under the id of one of them."""

    def _merged(self) -> DigestEventPlacement:
        items = [
            stored_item("kept").model_copy(update={"event_id": "evt-kept"}),
            stored_item("other").model_copy(update={"event_id": "other"}),
        ]

        return placement(ranked_event("kept", items))

    @pytest.mark.parametrize(
        ("news", "expected"),
        [
            ((("old", "other"),), (("old", "evt-kept"), ("old", "other"))),
            ((("other", "next"),), (("evt-kept", "next"), ("other", "next"))),
            # One member is from before the event and one from after it.
            (
                (("other", "x"), ("x", "evt-kept")),
                (("x", "evt-kept"), ("other", "x")),
            ),
            ((("other", "evt-kept"),), (("other", "evt-kept"),)),
            ((("old", "new"),), (("old", "new"),)),
        ],
    )
    def test_the_entry_has_what_was_said_of_its_members_and_they_keep_it(
        self, news: tuple[tuple[str, str], ...], expected: tuple[tuple[str, str], ...]
    ) -> None:
        assert Turns(news).after_merging([self._merged()]).news == expected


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


def _source(source_id: str, *, enabled: bool = True) -> Source:
    return Source(
        id=source_id,
        name=source_id,
        category=SourceCategory.MEDIA,
        language=Language.EN,
        enabled=enabled,
        weight=1.0,
        config=RssConfig(url=f"https://{source_id}.example.org/feed?key=secret"),
    )


@pytest.mark.parametrize(
    ("url", "is_enabled", "shown"),
    [
        ("https://vendor.example.org/a", True, "https://feed.example.org/"),
        ("https://vendor.example.org/a", False, "https://vendor.example.org/a"),
        ("https://elsewhere.example.net/a", True, "https://elsewhere.example.net/a"),
        ("https://feed.example.org/a", True, "https://feed.example.org/a"),
    ],
)
def test_a_feed_does_not_speak_under_the_domain_of_another_source(
    url: str, shown: str, *, is_enabled: bool
) -> None:
    item = stored_item("one", source_id="feed").model_copy(
        update={"url": url, "canonical_url": url}
    )

    sources = {
        "feed": _source("feed"),
        "vendor": _source("vendor", enabled=is_enabled),
    }

    text = StoredSummary(
        event_id="evt",
        signature="s",
        headline="H",
        summary="S",
        language=Language.EN,
        payload=SummaryPayload(url=url),
        item_ids=(item.id,),
        item_kinds={item.id: item.kind},
        topics=(),
        title_key="h",
        created_at=_MONDAY,
    )

    link = assemble._link_of(placement(ranked_event("evt", [item])), text, sources)

    assert link is not None
    assert link.url == shown
