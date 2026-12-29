"""What the process that reads linked pages does around the reading, run here in this
process. That it is one of its own is in `tests/integration/test_isolated_pages.py`."""

from collections.abc import Sequence

import pytest

from app import settings
from app.sources import page
from app.sources import page_worker
from app.sources import pages
from tests.instrumentation import logs


@pytest.mark.requirement("FR1.5")
def test_an_exception_is_logged_and_no_page_goes_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def raising(_http: object, _urls: object) -> None:
        raise RuntimeError("page on fire")

    monkeypatch.setattr(pages, "read_linked", raising)

    answer = page_worker._answer_or_nothing(
        page_worker.PagesRequest(urls=("https://a.example.org/x",), log_scope={})
    )

    assert answer == page_worker.PagesAnswer()
    assert logs.interface_record(caplog, "The process that reads pages raised.") == {}


def _answer(
    monkeypatch: pytest.MonkeyPatch, read: dict[str, page.Page]
) -> page_worker.PagesAnswer:
    async def read_linked(_http: object, _urls: Sequence[str]) -> dict[str, page.Page]:
        return read

    monkeypatch.setattr(pages, "read_linked", read_linked)

    return page_worker._answer_or_nothing(
        page_worker.PagesRequest(urls=tuple(read), log_scope={})
    )


@pytest.mark.requirement("QA2")
def test_a_page_over_its_share_is_left_out_alone(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Each of these characters is six bytes in the answer.
    large = page.read_page(
        f"<meta name=description content='{'\x01' * 50_000}'><p>{'\x01' * 50_000}",
        base_url="https://a.example.org/x",
    )

    small = page.read_page("<p>Text.", base_url="https://b.example.org/x")
    answer = _answer(monkeypatch, {large.url: large, small.url: small})

    assert answer.pages == {small.url: small}

    record = logs.interface_record(caplog, "Left out a linked page that is too large.")

    assert record == {"url": large.url, "bytes": page.json_size(large)}


@pytest.mark.requirement("QA2")
def test_the_largest_batch_fits_into_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Four bytes to a character, and more links than there is room for.
    links = "".join(
        f"<a href='https://e{number}.example.org/{'x' * 1_900}'>{'😀' * 500}</a>"
        for number in range(500)
    )

    markup = f"<title>{'😀' * 500}</title><article><p>{'😀' * 50_000}{links}</article>"

    urls = [
        f"https://{number}.example.org/{'😀' * 1_900}"
        for number in range(settings.ORIGINAL_MAX_LINKS)
    ]

    read = {url: page.read_page(markup, base_url=url) for url in urls}
    answer = _answer(monkeypatch, read)

    assert answer.pages == read
    assert all(len(one.links) > 50 for one in read.values())
    assert page.json_size(answer) <= settings.SOURCE_PROCESS_OUTPUT_BYTES
