"""QA4a: what one run asks of the model, counted at the fakes, against a bound that
is a function of what goes into the run.

The service has no budget of calls. What keeps the bill of a month under the limit
of QA4 is the shape of the pipeline: ranking in batches, one review, a cut to the
style's budget before anything is summarised, stored scores, and a schedule that
lets one run a day through. Each of those is a line of the bound in
`tests/instrumentation/cost.py`, and a change that removes one (a summary before the
cut, a score that is not stored) breaks a test here before it reaches an invoice.

The second half of the requirement is about the runs after the first: what a run
costs when the day's digest is out or nothing is new.
"""

import math
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from app import settings
from app.adapters.llm import LlmError
from app.models import DigestStyle
from app.models import Language
from app.models import RunStatus
from tests.fakes.adapters import make_item
from tests.fakes.llm import PLAN
from tests.fakes.llm import SCORE_SHEET
from tests.fakes.llm import SUMMARY
from tests.fakes.llm import VERDICT
from tests.fakes.llm import always
from tests.fakes.world import World
from tests.fakes.world import build_world
from tests.instrumentation import cost
from tests.instrumentation.cost import Calls
from tests.instrumentation.cost import Meter

pytestmark = pytest.mark.requirement("QA4a")

_HOUR = timedelta(hours=1)
_BUDGET = settings.DIGEST_EVENTS_PER_CATEGORY
# Chinese on purpose, punctuation included: an entry with only such coverage is traced.
_ZH_TEXT = "这家实验室今天发布了一个新的模型，速度比上一代更快。" * 6  # noqa: RUF001
_REPORT = "https://news.example.net/story/{}"
_ANNOUNCEMENT = "https://lab.example.com/blog/{}"


async def set_style(world: World, style: DigestStyle) -> None:
    profile = await world.ctx.preferences.profile()

    await world.ctx.preferences.save_profile(
        profile.model_copy(update={"digest_style": style}), now=world.clock.now()
    )


def add_stories(world: World, count: int, *, sources: tuple[str, ...]) -> None:
    """`count` stories, each reported once, spread over the sources in turn."""

    for index in range(count):
        world.new_items(sources[index % len(sources)], 1)


def add_translation(world: World, source: str, number: int) -> None:
    """A story covered by one Chinese article that translates an English report of an
    announcement, with the three pages on the web: two steps to the original."""

    item = make_item(
        source,
        f"zh-{number}",
        title=f"实验室发布新模型 {number}",
        text=f"[story:zh-{number}] {_ZH_TEXT}",
        published_at=world.clock.now() - _HOUR,
    )

    assert item.language is Language.ZH
    world.adapter.add(source, [item])
    report = _REPORT.format(number)
    announcement = _ANNOUNCEMENT.format(number)

    world.http.serve(
        item.url,
        f"<html><body><article><p>{_ZH_TEXT}</p>"
        f'<p><a href="{report}">原文</a></p></article></body></html>',
    )

    world.http.serve(
        report,
        f"<html><head><title>Lab ships model {number}</title></head><body><article>"
        + "<p>The lab shipped a model today, the company said.</p>" * 4
        + f'<p>See the <a href="{announcement}">announcement</a>.</p>'
        "</article></body></html>",
    )

    world.http.serve(
        announcement,
        f"<html><head><title>We release model {number}</title></head><body><article>"
        + "<p>Today the lab releases a model that is faster than the last.</p>" * 4
        + "</article></body></html>",
    )


class TestOneRun:
    @pytest.mark.parametrize("style", list(DigestStyle))
    @pytest.mark.parametrize("stories", [0, 1, 2, 14, 15, 16, 30, 31, 45])
    async def test_a_run_makes_exactly_the_calls_its_stages_need(
        self, world: World, style: DigestStyle, stories: int
    ) -> None:
        """One category, no Chinese coverage: every line of the bound but the
        originals is met with equality, so a call more or a call less shows. The
        story counts sit on both sides of a ranking batch (15) and of each budget."""

        await set_style(world, style)
        add_stories(world, stories, sources=("alpha", "beta", "gamma"))
        meter = Meter(world)

        outcome = await world.run()

        expected = Calls(
            rank=math.ceil(stories / 15),
            review=1 if stories >= 2 else 0,
            verdict=0,
            summary=min(stories, _BUDGET[style]),
            embeddings=math.ceil(stories / 50),
            pages=0,
            emails=1 if stories > 0 else 0,
            fetches=3,
        )

        assert outcome.status is (RunStatus.SENT if stories else RunStatus.SKIPPED)
        assert meter.since_mark() == expected

        assert expected.within(
            cost.bound(
                fresh_events=stories,
                new_items=stories,
                traced_entries=0,
                sources=3,
                style=style,
            )
        )

    async def test_an_entry_with_only_chinese_coverage_adds_a_verdict_per_step(
        self, world: World
    ) -> None:
        """Two translations, each two steps from its original: two verdicts and
        three pages each. The bound allows four verdicts for an entry, which takes
        two articles that both go two steps; one article is what a story has here."""

        add_translation(world, "alpha", 1)
        add_translation(world, "beta", 2)
        world.new_items("gamma", 3)
        world.llm.on(VERDICT, always({"translated_from": 0}))
        meter = Meter(world)

        outcome = await world.run()

        made = meter.since_mark()
        assert outcome.status is RunStatus.SENT
        assert (made.rank, made.review, made.verdict, made.summary) == (1, 1, 4, 5)
        assert made.pages == 6

        assert made.within(
            cost.bound(
                fresh_events=5,
                new_items=5,
                traced_entries=2,
                sources=3,
                style=DigestStyle.BALANCED,
            )
        )

        assert cost.VERDICTS_PER_ENTRY == 4

    # NOTE: Each example is a whole run on a database of its own.
    @hypothesis_settings(max_examples=40)
    @given(
        style=st.sampled_from(list(DigestStyle)),
        per_source=st.lists(st.integers(0, 25), min_size=1, max_size=4),
        translations=st.integers(0, 3),
        failing=st.sets(st.sampled_from([SCORE_SHEET, PLAN, SUMMARY, VERDICT])),
        verdict=st.sampled_from(
            [{}, {"original": 0}, {"translated_from": 0}, {"original": 7}]
        ),
        shared=st.integers(1, 3),
    )
    async def test_no_generated_workload_exceeds_the_bound(
        self,
        *,
        style: DigestStyle,
        per_source: list[int],
        translations: int,
        failing: set[str],
        verdict: dict[str, object],
        shared: int,
    ) -> None:
        """Sources, stories, how many sources carry a story, translations, the style
        and which kinds of model call fail are all drawn. A failing call must not be
        made again inside the run, so the bound is the same with the model down."""

        names = [f"source-{index}" for index in range(len(per_source))]
        world = await build_world(sources=names)
        await set_style(world, style)
        world.llm.on(VERDICT, always(verdict))

        for schema in failing:
            world.llm.fail(schema, LlmError.RATE_LIMITED)

        stories = 0
        items = 0

        for index, count in enumerate(per_source):
            for story in range(count):
                # A story of a later source is also carried by `shared - 1` others.
                carriers = names[index : index + shared]
                stories += 1
                items += len(carriers)

                for name in carriers:
                    world.new_items(name, 1, story=f"story-{index}-{story}")

        for number in range(translations):
            add_translation(world, names[0], number)

        meter = Meter(world)
        await world.run()
        made = meter.since_mark()
        await world.close()

        allowed = cost.bound(
            fresh_events=stories + translations,
            # An original that was traced is stored as an item and embedded too.
            new_items=items + 2 * translations,
            traced_entries=translations,
            sources=len(names),
            style=style,
        )

        assert made.within(allowed), (made, allowed)


class TestLaterRunsOfTheDay:
    async def test_a_scheduled_run_after_the_digest_went_out_asks_for_nothing(
        self, world: World
    ) -> None:
        """Twenty-three runs of a day are this one. It stops at the schedule, before
        the sources are fetched."""

        add_stories(world, 20, sources=("alpha", "beta"))
        await world.run()
        meter = Meter(world)
        meter.mark()

        for _ in range(3):
            world.clock.advance(_HOUR)
            outcome = await world.run()

            assert outcome.reason == "already_sent_today"

        assert meter.since_mark() == Calls()

    async def test_a_run_that_finds_nothing_new_fetches_and_asks_the_model_nothing(
        self, world: World
    ) -> None:
        """The next morning the sources return what they returned yesterday. The run
        has to fetch to learn that; everything it would rank was sent."""

        add_stories(world, 8, sources=("alpha", "beta"))
        await world.run()
        world.clock.advance(timedelta(days=1))
        meter = Meter(world)
        meter.mark()

        outcome = await world.run()

        assert (outcome.status, outcome.reason) == (
            RunStatus.SKIPPED,
            "nothing new to send",
        )

        assert meter.since_mark() == Calls(fetches=3)

    async def test_a_delivery_that_failed_is_repeated_without_the_model(
        self, world: World
    ) -> None:
        add_stories(world, 20, sources=("alpha", "beta"))
        world.email.fail_next(1)
        failed = await world.run()
        world.clock.advance(_HOUR)
        meter = Meter(world)
        meter.mark()

        outcome = await world.run()

        assert (failed.status, outcome.status) == (RunStatus.FAILED, RunStatus.SENT)
        assert meter.since_mark() == Calls(emails=1)

    async def test_stories_left_over_are_ranked_once_and_summarised_when_sent(
        self, world: World
    ) -> None:
        """Twenty stories and a budget of fifteen: five wait for tomorrow. Their
        scores are stored, so tomorrow ranks only what is new, and no story is
        summarised twice."""

        add_stories(world, 20, sources=("alpha", "beta"))
        meter = Meter(world)
        await world.run()
        first = meter.since_mark()
        world.clock.advance(timedelta(days=1))
        world.new_items("gamma", 2)
        meter.mark()

        outcome = await world.run()

        second = meter.since_mark()
        assert outcome.status is RunStatus.SENT
        assert (first.rank, first.summary) == (2, 15)
        assert (second.rank, second.review, second.summary) == (1, 1, 7)
        assert first.summary + second.summary == 22

    async def test_a_forced_second_run_summarises_only_what_was_not_sent(
        self, world: World
    ) -> None:
        """`--force` on a day that has its digest sends a second one from what the
        first left over. It ranks nothing again. When nothing is left it sends
        nothing and the model is not asked."""

        add_stories(world, 20, sources=("alpha", "beta"))
        await world.run()
        meter = Meter(world)
        meter.mark()

        again = await world.run(force=True)
        leftovers = meter.since_mark()
        meter.mark()
        empty = await world.run(force=True)

        assert again.status is RunStatus.SENT
        assert leftovers == Calls(review=1, summary=5, emails=1, fetches=3)

        assert (empty.status, empty.reason) == (
            RunStatus.SKIPPED,
            "nothing new to send",
        )

        assert meter.since_mark() == Calls(fetches=3)


class TestADayWithTheModelDown:
    async def test_the_failed_calls_of_a_day_are_three_runs_worth(
        self, world: World
    ) -> None:
        """A score that did not come from the model is not stored, so each attempt
        asks again for all of it. The limit of three failed runs a day (FR7.1) is
        what bounds a day of that: three times the bound of one run, then nothing."""

        add_stories(world, 31, sources=("alpha", "beta"))
        world.llm.fail_everything(LlmError.NETWORK)
        meter = Meter(world)
        per_run: list[Calls] = []

        for _ in range(6):
            meter.mark()
            await world.run()
            per_run.append(meter.since_mark())
            world.clock.advance(_HOUR)

        one = Calls(rank=3, review=1, summary=15, embeddings=1, fetches=3)
        assert per_run[0] == one
        assert per_run[1:3] == [Calls(rank=3, review=1, summary=15, fetches=3)] * 2
        assert per_run[3:] == [Calls()] * 3
        assert sum(calls.model for calls in per_run) == 3 * one.model
