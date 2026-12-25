"""QR4 on what a run sends: the email as the provider gets it, composed from stored
items by the whole pipeline. The unit tests render every branch of the template from
built values; these make sure that what a run produces is among what was checked,
for each digest style and both layouts, with a Chinese story and a failed source."""

from datetime import timedelta

import pytest

from app import settings
from app.models import DigestStyle
from app.models import RunStatus
from tests.fakes.adapters import make_item
from tests.fakes.email import SentEmail
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import Reply
from tests.fakes.world import World
from tests.instrumentation import accessibility
from tests.instrumentation.accessibility import Page

pytestmark = pytest.mark.requirement("QR4")

# Chinese on purpose, punctuation included.
_ZH_TEXT = "这家实验室今天发布了一个新的模型，速度比上一代更快。" * 6  # noqa: RUF001


def _summary(user: str) -> Reply:
    """A summary in the language of the story, with claims for the full layout."""

    if "实验室" in user:
        return {
            "title": "实验室发布新模型",
            "summary": "这家实验室今天发布了一个新的模型。",
            "key_claims": ["速度提高了两倍"],
        }

    return {
        "title": "A lab releases a model",
        "summary": "The lab says it is faster than the last one.",
        "key_claims": ["Twice as fast."],
    }


async def send(world: World, style: DigestStyle, *, compact: bool) -> SentEmail:
    profile = await world.ctx.preferences.profile()

    await world.ctx.preferences.save_profile(
        profile.model_copy(update={"digest_style": style}), now=world.clock.now()
    )

    world.llm.on(SUMMARY, _summary)
    world.new_items("alpha", 12)

    world.adapter.add(
        "beta",
        [
            make_item(
                "beta",
                "zh-1",
                title="实验室发布新模型",
                text=_ZH_TEXT,
                published_at=world.clock.now(),
            )
        ],
    )

    world.adapter.explode("gamma")

    outcome = await world.run()

    assert outcome.status is RunStatus.SENT
    (email,) = world.email.delivered
    assert ("<li>Twice as fast.</li>" in email.html) is not compact
    assert ("Feedback:" in email.html) is not compact

    return email


@pytest.mark.parametrize("style", list(DigestStyle))
class TestWhatARunSends:
    @pytest.mark.parametrize("compact", [True, False], ids=["compact", "full"])
    async def test_the_html_part_passes_every_check(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        style: DigestStyle,
        compact: bool,
    ) -> None:
        monkeypatch.setattr(settings, "DIGEST_COMPACT", compact)

        email = await send(world, style, compact=compact)

        page = Page(email.html)
        assert 'lang="zh"' in email.html
        assert "These failed and were skipped:" in email.html
        assert "Shape tomorrow" in email.html
        assert accessibility.problems(email.html) == []
        assert min(accessibility.contrast_pairs(page).values()) >= 4.5

    @pytest.mark.parametrize("compact", [True, False], ids=["compact", "full"])
    async def test_the_text_part_has_the_headlines_and_links_of_the_html_part(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        style: DigestStyle,
        compact: bool,
    ) -> None:
        monkeypatch.setattr(settings, "DIGEST_COMPACT", compact)

        email = await send(world, style, compact=compact)

        assert accessibility.text_part_problems(Page(email.html), email.text) == []
        assert "实验室发布新模型" in email.text
        assert "Source gamma" in email.text


async def test_a_digest_sent_again_after_a_failure_has_the_same_two_parts(
    world: World,
) -> None:
    """The stored digest holds the HTML alone. The text part is written from it at
    each send, so the second attempt cannot differ from the first."""

    world.new_items("alpha", 3)
    world.email.fail_next(1)
    await world.run()
    world.clock.advance(timedelta(hours=1))

    outcome = await world.run()

    first, second = world.email.attempts
    assert outcome.status is RunStatus.SENT
    assert (first.html, first.text) == (second.html, second.text)
    assert accessibility.text_part_problems(Page(second.html), second.text) == []
