"""Makes every test of a directory a QA6a test.

`tests/system/conftest.py` and `tests/api/conftest.py` import the fixture below.
While a test of theirs runs, everything the service puts out is handed to a `Watch`:
each log record at every level, each email offered to the provider, each response
of the API, the preview file of a dry run, and every row of each database when it
is closed. A canary found anywhere fails the test that produced it.

What it cannot see: a world built by a fixture of wider scope than the test (the
simulated week), which has a test of its own, and the secrets the fakes never hold.
In a system test the model and the email provider are fakes, so the two API keys
are not in play; the tests in `tests/integration/test_secret_paths.py` put the real
adapters on a scripted transport for that."""

import logging
from collections.abc import AsyncGenerator
from typing import override

import pytest

from app.adapters.database import SqliteDatabase
from app.pipeline import preview
from tests import conftest
from tests.fakes import api
from tests.fakes.email import RecordingEmail
from tests.instrumentation.secrets import Watch


class _Handler(logging.Handler):
    def __init__(self, watch: Watch) -> None:
        super().__init__(level=logging.NOTSET)
        self._watch = watch

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self._watch.log_record(record)


@pytest.fixture(autouse=True)
async def no_secret_leaves(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Watch]:
    watch = Watch()
    handler = _Handler(watch)
    root = logging.getLogger()
    service = logging.getLogger("app")
    level = service.level
    root.addHandler(handler)
    # NOTE: Every record of the service, debug included, since the server can be run
    # at that level. The libraries stay at the level of the test run: at debug the
    # database driver writes two records for every statement, with its values, and
    # the fault sweeps make some hundred thousand statements.
    service.setLevel(logging.DEBUG)
    send = RecordingEmail.send
    close = SqliteDatabase.close
    write = preview.write

    async def watched_send(
        email: RecordingEmail,
        *,
        to: str,
        subject: str,
        html: str,
        text: str,
        idempotency_key: str,
    ) -> object:
        watch.email(
            subject=subject,
            html=html,
            text=text,
            headers=f"to: {to}\nidempotency-key: {idempotency_key}",
        )

        return await send(
            email,
            to=to,
            subject=subject,
            html=html,
            text=text,
            idempotency_key=idempotency_key,
        )

    async def watched_close(database: SqliteDatabase) -> None:
        if database._connection is not None:
            await watch.database(database)

        await close(database)

    async def watched_write(html: str, date: str) -> object:
        watch.text("preview", f"digest of {date}", html)

        return await write(html, date)

    monkeypatch.setattr(RecordingEmail, "send", watched_send)
    monkeypatch.setattr(SqliteDatabase, "close", watched_close)
    monkeypatch.setattr(preview, "write", watched_write)
    api.WATCHES.append(watch)

    yield watch

    # A database the test left open is closed by a fixture that ends after this one.
    for database in conftest._OPENED:
        if database._connection is not None:
            await watch.database(database)

    api.WATCHES.remove(watch)
    root.removeHandler(handler)
    service.setLevel(level)

    assert watch.findings == []
