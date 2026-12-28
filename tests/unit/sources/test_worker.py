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
from app.models import Source
from app.models import SourceItem
from app.models import SourceKind
from app.result import OnSuccess
from app.sources import registry
from app.sources import worker
from app.sources._common import FetchError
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


def test_a_browser_gets_more_room_than_a_parser() -> None:
    assert worker.limits_for("x").memory_bytes > worker.limits_for("rss").memory_bytes
