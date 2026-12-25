"""Reading the service's log records in a test. The service logs a fixed message and
puts the values in `extra`, so a test selects records by message and reads fields.

`interface_record` is for the records named in `tests/contracts/log_records.py`. It
checks what the contract fixes for every record of that message (level, logger,
traceback, names of the fields) and returns the fields, so the test states the
values. `json_lines` gives the lines as the operator gets them, which is where the
fields added by `app.logging.scoped`, such as `run_id`, appear."""

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import override

import pytest

from app import logging as service_logging
from tests.contracts.log_records import BY_MESSAGE

_STANDARD_ATTRIBUTES = frozenset(
    vars(logging.LogRecord("", 0, "", 0, "", (), None))
) | {"message", "asctime"}


def records(caplog: pytest.LogCaptureFixture, message: str) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage() == message]


def field(record: logging.LogRecord, name: str) -> object:
    return vars(record)[name]


def fields(record: logging.LogRecord) -> dict[str, object]:
    """What the call passed in `extra`."""

    return {
        name: value
        for name, value in vars(record).items()
        if name not in _STANDARD_ATTRIBUTES
    }


def interface_records(
    caplog: pytest.LogCaptureFixture, message: str
) -> list[dict[str, object]]:
    """The fields of every captured record with this message, oldest first, after
    each was compared with its entry in the contract."""

    assert message in BY_MESSAGE, f"{message!r} is not in the contract"
    contract = BY_MESSAGE[message]
    found: list[dict[str, object]] = []

    for record in records(caplog, message):
        assert record.levelname == contract.level.upper()
        assert record.name == contract.logger
        assert (record.exc_info is not None) == contract.traceback
        values = fields(record)
        assert set(values) == set(contract.fields)
        found.append(values)

    return found


def interface_record(
    caplog: pytest.LogCaptureFixture, message: str
) -> dict[str, object]:
    """The fields of the one captured record with this message."""

    found = interface_records(caplog, message)
    assert len(found) == 1, f"{len(found)} records say {message!r}"

    return found[0]


class _Lines(logging.Handler):
    """Formats a record when it is emitted, as the handler on stderr does, so the
    scoped fields are the ones in force at the call."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(service_logging._JsonFormatter())
        self.lines: list[dict[str, object]] = []

    @override
    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(self.format(record)))


@contextmanager
def json_lines() -> Iterator[list[dict[str, object]]]:
    """Every line the service would write at debug level and above while the block
    runs, parsed. The list fills as the service logs."""

    logger = logging.getLogger("app")
    handler = _Lines()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    try:
        yield handler.lines
    finally:
        logger.setLevel(level)
        logger.removeHandler(handler)
