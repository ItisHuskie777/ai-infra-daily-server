import pytest

from app import settings
from app.content import assemble
from app.content import editorial
from app.content import link_policy
from app.models import Topic
from app.pipeline import recommend
from tests.fakes.embeddings import planted
from tests.fakes.embeddings import unit
from tests.unit.pipeline.builders import event_with_items
from tests.unit.pipeline.builders import stored_item


def test_close_entries_are_paired_once_in_id_order() -> None:
    near = settings.REDUNDANCY_SIMILARITY_THRESHOLD + 0.01
    far = settings.REDUNDANCY_SIMILARITY_THRESHOLD - 0.01

    pairs = assemble.similar_pairs(
        {"c": unit(0), "a": planted(near), "b": planted(far, other=2)}
    )

    assert pairs == [("a", "c")]
    assert assemble.similar_pairs({"a": unit(0)}) == []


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
