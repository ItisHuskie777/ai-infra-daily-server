"""Tracing a Chinese article to its original combines an HTTP read, a model verdict
and a store. Each of the three is faked, and the tests form a decision table over what
they return: a page with or without links, a verdict that names a page, names none or
fails, and an original that is new or shared."""

from datetime import timedelta

import pytest

from app import settings
from app.adapters.llm import LlmError
from app.models import DigestEventPlacement
from app.models import ItemKind
from app.models import Language
from app.models import RssConfig
from app.models import Source
from app.models import SourceCategory
from app.models import SourceItem
from app.pipeline import _untrusted
from app.pipeline import originals
from app.result import is_error
from app.sources import identity
from app.sources import normalise
from tests.fakes.adapters import make_item
from tests.fakes.http import response
from tests.fakes.llm import VERDICT
from tests.fakes.llm import always
from tests.fakes.world import World
from tests.integration.conftest import make_event
from tests.integration.conftest import placement_for

_ORIGINAL_URL = "https://lab.example.com/blog/new-model"
_ORIGINAL_PAGE = (
    "<html><head><title>We release a new model</title></head><body><article>"
    + "<p>Today the lab releases a model that is faster than the last one.</p>" * 4
    + "</article></body></html>"
)
# The article is Chinese on purpose, punctuation included.
_ZH_TEXT = "这家实验室今天发布了一个新的模型，速度比上一代更快。" * 6  # noqa: RUF001


def _zh_page(*links: str) -> str:
    anchors = "".join(f'<p>来源：<a href="{url}">原文</a></p>' for url in links)  # noqa: RUF001

    return f"<html><body><article><p>{_ZH_TEXT}</p>{anchors}</article></body></html>"


def _zh_item(world: World, source: str, slug: str) -> SourceItem:
    return make_item(
        source,
        slug,
        title=f"实验室发布新模型 {slug}",
        text=_ZH_TEXT,
        published_at=world.clock.now(),
    )


async def _zh_placement(
    world: World, number: int, source: str = "alpha"
) -> DigestEventPlacement:
    item = _zh_item(world, source, f"zh-{number}")
    assert item.language is Language.ZH
    event_id = f"evt-{number:032x}"
    await make_event(world, event_id, [item])

    return await placement_for(world, event_id)


async def _attach(
    world: World, placements: list[DigestEventPlacement]
) -> list[DigestEventPlacement]:
    return await originals.attach(world.ctx, placements, is_wanted=lambda _: True)


def _article_url(placement: DigestEventPlacement) -> str:
    return placement.event.items[0].url


class TestOriginalFound:
    async def test_the_original_becomes_the_primary_source_of_the_entry(
        self, world: World
    ) -> None:
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(_ORIGINAL_URL))
        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        world.llm.on(VERDICT, always({"original": 0}))

        traced = await _attach(world, [placement])

        original_id = normalise.item_id_for(_ORIGINAL_URL)
        assert len(traced) == 1
        assert traced[0].item_ids == (original_id, *placement.item_ids)
        lead = traced[0].event.items[0]

        assert (lead.id, lead.kind, lead.source_id) == (
            original_id,
            ItemKind.PRIMARY,
            "alpha",
        )

        assert lead.title == "We release a new model"
        assert lead.language is Language.EN
        assert lead.published_at == placement.event.items[0].published_at
        stored = await world.ctx.items.find_by_ids([original_id])
        assert stored[0].event_id == placement.event.id
        assert stored[0].text.startswith("Today the lab releases a model")

    async def test_the_original_keeps_its_own_date_when_it_is_the_earlier_one(
        self, world: World
    ) -> None:
        placement = await _zh_placement(world, 1)
        article_date = placement.event.items[0].published_at

        dated = _ORIGINAL_PAGE.replace(
            "<head>",
            '<head><meta property="article:published_time" '
            f'content="{(article_date - timedelta(days=2)).isoformat()}">',
        )

        world.http.serve(_article_url(placement), _zh_page(_ORIGINAL_URL))
        world.http.serve(_ORIGINAL_URL, dated)
        world.llm.on(VERDICT, always({"original": 0}))

        traced = await _attach(world, [placement])

        assert traced[0].event.items[0].published_at == article_date - timedelta(days=2)

    async def test_the_model_is_shown_the_linked_pages_under_their_numbers(
        self, world: World
    ) -> None:
        """The verdict names a page by its number, so the numbers in the prompt are
        part of the exchange and not wording."""

        other_url = "https://news.example.net/story/lab-model"
        other = _ORIGINAL_PAGE.replace("We release a new model", "Lab ships a model")
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(other_url, _ORIGINAL_URL))
        world.http.serve(other_url, other)
        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        world.llm.on(VERDICT, always({"original": 1}))

        traced = await _attach(world, [placement])

        (call,) = world.llm.calls_for(VERDICT)
        assert f"[0] {_untrusted.fence(other_url)}\n" in call.user
        assert f"[1] {_untrusted.fence(_ORIGINAL_URL)}\n" in call.user
        assert traced[0].event.items[0].title == "We release a new model"

    async def test_a_translation_of_a_report_is_followed_to_the_announcement(
        self, world: World
    ) -> None:
        report_url = "https://news.example.net/story/lab-model"

        report = (
            "<html><head><title>Lab ships a model</title></head><body><article>"
            + "<p>The lab shipped a model today, the company said.</p>" * 4
            + f'<p>See the <a href="{_ORIGINAL_URL}">announcement</a>.</p>'
            + "</article></body></html>"
        )

        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(report_url))
        world.http.serve(report_url, report)
        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        verdicts = iter([{"translated_from": 0}, {"original": 0}])
        world.llm.on(VERDICT, lambda _user: next(verdicts))

        traced = await _attach(world, [placement])

        assert traced[0].item_ids[0] == normalise.item_id_for(_ORIGINAL_URL)
        assert len(world.llm.calls_for(VERDICT)) == 2

    async def test_the_report_is_the_original_when_it_names_no_announcement(
        self, world: World
    ) -> None:
        report_url = "https://news.example.net/story/lab-model"
        report = _ORIGINAL_PAGE.replace("We release", "Lab ships")
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(report_url))
        world.http.serve(report_url, report)
        world.llm.on(VERDICT, always({"translated_from": 0}))

        traced = await _attach(world, [placement])

        assert traced[0].item_ids[0] == normalise.item_id_for(report_url)
        # The report links nothing, so no second question is asked.
        assert len(world.llm.calls_for(VERDICT)) == 1


class TestRedirect:
    async def test_the_original_has_the_address_it_was_read_at(
        self, world: World
    ) -> None:
        """A link at the site of a vendor can lead to the words of anybody."""

        link = "https://vendor.example.org/redirect?to=elsewhere"
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(link))
        world.http.serve(link, response(_ORIGINAL_URL, _ORIGINAL_PAGE))
        world.llm.on(VERDICT, always({"original": 0}))

        traced = await _attach(world, [placement])

        lead = traced[0].event.items[0]
        assert (lead.url, lead.canonical_url) == (_ORIGINAL_URL, _ORIGINAL_URL)
        (call,) = world.llm.calls_for(VERDICT)
        assert "vendor.example.org" not in call.user


class TestOriginalKnownBefore:
    """Another source has named the address of the original already."""

    async def _with_known(
        self, world: World, *, category: SourceCategory, url: str
    ) -> tuple[SourceItem, DigestEventPlacement, list[DigestEventPlacement]]:
        source = Source(
            id="known",
            name="Known",
            category=category,
            language=Language.EN,
            enabled=True,
            weight=1.0,
            config=RssConfig(url=url),
        )

        await world.ctx.sources.seed([source], now=world.clock.now())

        known = normalise.build_item(
            source_id="known",
            origin="known",
            kind=identity.kind_of(source),
            url=_ORIGINAL_URL,
            title="What the known source says",
            text="Its own text.",
            published_at=world.clock.now(),
        )

        assert not is_error(known)
        await make_event(world, "evt-known", [known])
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(_ORIGINAL_URL))
        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        world.llm.on(VERDICT, always({"original": 0}))

        return known, placement, await _attach(world, [placement])

    async def test_the_item_of_its_publisher_is_the_original(
        self, world: World
    ) -> None:
        known, placement, traced = await self._with_known(
            world,
            category=SourceCategory.VENDOR,
            url="https://lab.example.com/feed",
        )

        assert traced[0].item_ids == (known.id, *placement.item_ids)
        assert traced[0].event.items[0].event_id == "evt-known"

    async def test_what_a_stranger_says_of_it_is_not_the_original(
        self, world: World
    ) -> None:
        known, placement, traced = await self._with_known(
            world,
            category=SourceCategory.MEDIA,
            url="https://stranger.example.net/feed",
        )

        original_id = normalise.item_id_for(_ORIGINAL_URL)
        assert original_id != known.id
        assert traced[0].item_ids == (original_id, *placement.item_ids)
        assert traced[0].event.items[0].title == "We release a new model"

    async def test_an_entry_is_dropped_when_another_carries_the_address(
        self, world: World
    ) -> None:
        _, placement, _ = await self._with_known(
            world,
            category=SourceCategory.MEDIA,
            url="https://stranger.example.net/feed",
        )

        carrying = await placement_for(world, "evt-known")

        assert await _attach(world, [carrying, placement]) == [carrying]


class TestEntryLeftAlone:
    async def _traced_unchanged(
        self, world: World, placement: DigestEventPlacement
    ) -> bool:
        traced = await _attach(world, [placement])
        rows = await world.database.fetch_all("SELECT id FROM items")

        return traced == [placement] and len(rows) == 1

    async def test_an_english_entry_is_not_traced(self, world: World) -> None:
        item = make_item("alpha", "en", published_at=world.clock.now())
        await make_event(world, "evt-0a", [item])
        placement = await placement_for(world, "evt-0a")

        assert await self._traced_unchanged(world, placement)
        assert world.http.gets == []
        assert world.llm.calls == []

    async def test_an_article_that_cannot_be_read_is_left_alone(
        self, world: World
    ) -> None:
        placement = await _zh_placement(world, 1)

        assert await self._traced_unchanged(world, placement)
        assert world.http.gets == [_article_url(placement)]
        assert world.llm.calls == []

    async def test_an_article_without_links_is_left_alone(self, world: World) -> None:
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page())

        assert await self._traced_unchanged(world, placement)
        assert world.llm.calls == []

    async def test_a_link_to_another_chinese_page_is_not_a_candidate(
        self, world: World
    ) -> None:
        other = "https://other.example.cn/news/1"
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(other))

        world.http.serve(
            other, f"<html><head><title>另一篇报道</title></head>{_zh_page()}</html>"
        )

        assert await self._traced_unchanged(world, placement)
        assert world.llm.calls == []

    @pytest.mark.parametrize(
        "verdict",
        [{}, {"original": None}, {"original": 5}, {"original": -1}],
    )
    async def test_a_verdict_that_names_no_listed_page_leaves_the_entry_alone(
        self, world: World, verdict: dict[str, object]
    ) -> None:
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(_ORIGINAL_URL))
        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        world.llm.on(VERDICT, always(verdict))

        assert await self._traced_unchanged(world, placement)
        assert len(world.llm.calls_for(VERDICT)) == 1

    @pytest.mark.requirement("QA5")
    async def test_a_model_error_leaves_the_entry_alone(self, world: World) -> None:
        placement = await _zh_placement(world, 1)
        world.http.serve(_article_url(placement), _zh_page(_ORIGINAL_URL))
        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        world.llm.fail(VERDICT, LlmError.INVALID_RESPONSE)

        assert await self._traced_unchanged(world, placement)


class TestEntryDropped:
    async def _two_translations(self, world: World) -> None:
        first = await _zh_placement(world, 1, "alpha")
        second = await _zh_placement(world, 2, "beta")
        other = make_item("gamma", "en", published_at=world.clock.now())
        await make_event(world, "evt-0c", [other])
        english = await placement_for(world, "evt-0c")

        for placement in (first, second):
            world.http.serve(_article_url(placement), _zh_page(_ORIGINAL_URL))

        world.http.serve(_ORIGINAL_URL, _ORIGINAL_PAGE)
        world.llm.on(VERDICT, always({"original": 0}))

        traced = await _attach(world, [first, english, second])

        assert [placement.event.id for placement in traced] == [
            first.event.id,
            english.event.id,
        ]

        assert traced[1] == english

        rows = await world.database.fetch_all(
            "SELECT id FROM items WHERE kind = 'primary'"
        )

        assert rows == [{"id": normalise.item_id_for(_ORIGINAL_URL)}]

    async def test_two_translations_of_one_original_give_one_entry(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ORIGINAL_LOOKUP_CONCURRENCY", 1)

        await self._two_translations(world)

    @pytest.mark.requirement("FR1.5")
    async def test_two_translations_traced_side_by_side_give_one_entry(
        self, world: World
    ) -> None:
        assert settings.ORIGINAL_LOOKUP_CONCURRENCY == 2

        await self._two_translations(world)


async def test_an_entry_that_is_not_wanted_is_not_looked_up(world: World) -> None:
    placement = await _zh_placement(world, 1)

    traced = await originals.attach(world.ctx, [placement], is_wanted=lambda _: False)

    assert traced == [placement]
    assert world.http.gets == []
