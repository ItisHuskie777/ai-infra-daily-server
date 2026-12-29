"""What the process of a source does around its adapter, run here in this process. That
it is a process of its own is in `tests/integration/test_isolated_sources.py`."""

from collections.abc import Collection
from collections.abc import Mapping
from datetime import timedelta
from typing import override

import pytest

from app import settings
from app.context import FetchContext
from app.context import ImplementsSourceReader
from app.models import Comment
from app.models import ItemKind
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.result import is_error
from app.sources import normalise
from app.sources import registry
from app.sources import worker
from app.sources._common import FetchError
from app.sources.page import json_size
from tests.fakes.adapters import make_item
from tests.fakes.world import START
from tests.instrumentation import logs
from tests.unit.sources.conftest import make_source


class _Reader(ImplementsSourceReader):
    def __init__(self, result: OnSuccess[list[SourceItem]] | Exception) -> None:
        self._result = result

    @property
    @override
    def kind(self) -> SourceKind:
        return "rss"

    @override
    async def fetch(
        self, ctx: FetchContext, source: Source
    ) -> OnSuccess[list[SourceItem]]:
        if isinstance(self._result, Exception):
            raise self._result

        return self._result


def _answer(
    monkeypatch: pytest.MonkeyPatch, result: OnSuccess[list[SourceItem]] | Exception
) -> worker.Answer:
    def create_adapters(
        _forms: object, *, known: Collection[str]
    ) -> Mapping[SourceKind, ImplementsSourceReader]:
        assert known == {"https://alpha.example.org/known"}

        return {"rss": _Reader(result)}

    monkeypatch.setattr(registry, "create_adapters", create_adapters)

    return worker._answer_or_reason(
        worker.Request(
            source=make_source(),
            known=frozenset({"https://alpha.example.org/known"}),
            log_scope={},
        )
    )


@pytest.mark.requirement("FR1.5")
class TestAnswer:
    def test_only_the_newest_items_go_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_ITEMS_PER_SOURCE", 2)

        items = [
            make_item("alpha", f"{age}", published_at=START - timedelta(hours=age))
            for age in (3, 1, 2)
        ]

        answer = _answer(monkeypatch, items)

        assert answer.error is None
        assert answer.items == (items[1], items[2])

    def test_an_error_value_goes_back_under_its_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        answer = _answer(monkeypatch, FetchError.RATE_LIMITED)

        assert answer == worker.Answer(error=FetchError.RATE_LIMITED)

    def test_the_text_of_an_exception_stays_in_the_log(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        answer = _answer(monkeypatch, RuntimeError("feed server on fire"))

        assert answer == worker.Answer(error=FetchError.ADAPTER_RAISED)

        assert logs.interface_record(caplog, "The process of a source raised.") == {
            "source": "alpha"
        }


def _largest_item(number: int) -> SourceItem:
    """Every field as long as it may be, of characters of four bytes."""

    url = f"https://alpha.example.org/{number}/{'x' * 1_900}"

    built = normalise.build_item(
        source_id="alpha",
        kind=ItemKind.MEDIA,
        url=url,
        title="😀" * 300,
        text="😀" * 10_000,
        published_at=START,
        author="😀" * 200,
        comments=[
            Comment(id=f"{index}", author="😀" * 200, text="😀" * 2_000, url=url)
            for index in range(normalise.MAX_COMMENTS)
        ],
        tags=[f"{index}{'😀' * 90}" for index in range(normalise.MAX_TAGS)],
    )

    assert not is_error(built)

    return built


@pytest.mark.requirement("QA2")
class TestSizeOfTheAnswer:
    def test_the_largest_items_lose_comments_and_none_is_lost(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        items = [_largest_item(at) for at in range(settings.MAX_ITEMS_PER_SOURCE)]

        answer = _answer(monkeypatch, items)

        assert json_size(worker.Answer(items=tuple(items))) > 4_000_000
        assert json_size(answer) <= settings.SOURCE_PROCESS_OUTPUT_BYTES
        assert {item.id for item in answer.items} == {item.id for item in items}

        assert {item.comments[0].id for item in answer.items} == {"0"}

    def test_a_large_item_keeps_its_comments_where_there_is_room(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        item = _largest_item(1)

        assert json_size(item) > settings.SOURCE_ITEM_BYTES
        assert _answer(monkeypatch, [item]).items == (item,)

    def test_an_item_over_its_share_is_left_out_alone(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        small = make_item("alpha", "small", published_at=START)
        monkeypatch.setattr(settings, "SOURCE_PROCESS_OUTPUT_BYTES", 20_000)
        monkeypatch.setattr(settings, "SOURCE_ITEM_BYTES", 10_000)

        answer = _answer(monkeypatch, [_largest_item(1), small])

        assert answer.items == (small,)

        record = logs.interface_record(caplog, "Left out an item that is too large.")

        assert record == {"source": "alpha"}


def test_a_browser_gets_more_room_than_a_parser() -> None:
    assert worker.limits_for("x").memory_bytes > worker.limits_for("rss").memory_bytes
