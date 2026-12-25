"""Example tests for the JSON log formatter and the scoped context.

The log lines are instrumentation other tests and the operator read, so the tests
pin the shape of a line: the fixed fields, the extra fields, the run id added by
`scoped`, and the exception text.
"""

import asyncio
import gc
import json
import logging as stdlib_logging
import sys
from collections.abc import Iterator

import pytest
from pydantic import ValidationError

from app import logging
from app import settings
from app.outbox_payload import OutboxPayload


def record(
    message: str = "Something happened.", **extra: object
) -> stdlib_logging.LogRecord:
    built = stdlib_logging.LogRecord(
        "app.test", stdlib_logging.WARNING, "file.py", 1, message, (), None
    )

    built.created = 0.0
    vars(built).update(extra)

    return built


def formatted(built: stdlib_logging.LogRecord) -> dict[str, object]:
    line = logging._JsonFormatter().format(built)
    assert "\n" not in line
    parsed = json.loads(line)
    assert isinstance(parsed, dict)

    return parsed


class TestJsonFormatter:
    def test_a_line_has_the_four_fixed_fields(self) -> None:
        assert formatted(record()) == {
            "time": "1970-01-01T00:00:00+00:00",
            "level": "WARNING",
            "logger": "app.test",
            "message": "Something happened.",
        }

    def test_extra_fields_are_added_and_standard_attributes_are_not(self) -> None:
        line = formatted(record(source="alpha", count=3))

        assert line["source"] == "alpha"
        assert line["count"] == 3
        assert set(line) == {"time", "level", "logger", "message", "source", "count"}

    def test_a_value_json_cannot_hold_is_written_as_text(self) -> None:
        line = formatted(record(where=stdlib_logging.WARNING, thing={1, 2}.__class__))

        assert line["thing"] == "<class 'set'>"

    def test_text_outside_ascii_is_kept_readable(self) -> None:
        line = logging._JsonFormatter().format(record("标题 é"))

        assert "标题 é" in line

    def test_an_exception_is_written_with_its_traceback(self) -> None:
        try:
            raise ValueError("broken input")
        except ValueError:
            built = record()
            built.exc_info = sys.exc_info()

        line = formatted(built)

        assert isinstance(line["exception"], str)
        assert line["exception"].startswith("Traceback")
        assert line["exception"].endswith("ValueError: broken input")

    def test_a_stored_link_that_is_not_understood_is_not_quoted(self) -> None:
        stored = '{"url": "https://news.example.org/confirm?token=t0k3n"}'

        with pytest.raises(ValidationError) as refused:
            OutboxPayload.model_validate_json(stored)

        assert "expires_at" in str(refused.value)
        assert "t0k3n" not in str(refused.value)


class _DriverError(Exception):
    """Like one of the driver, which writes a value of the statement into it."""

    __module__ = "asyncpg.exceptions"


class TestUnretrievedException:
    def test_the_message_of_asyncio_does_not_quote_the_driver(
        self, clean_root: stdlib_logging.Logger, capsys: pytest.CaptureFixture[str]
    ) -> None:
        async def failing() -> None:
            raise _DriverError("invalid input 'ann@example.org'\nDETAIL: it's so")

        async def grouped() -> None:
            async with asyncio.TaskGroup() as group:
                group.create_task(failing())

        async def forgetting() -> None:
            for action in (failing, grouped):
                task = asyncio.create_task(action())
                await asyncio.wait([task])
                del task
                gc.collect()

        logging.configure(level="ERROR")

        asyncio.run(forgetting())

        lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
        assert [line["logger"] for line in lines] == ["asyncio"] * 2
        assert "never retrieved" in lines[0]["message"]
        assert "_DriverError([not shown])" in lines[0]["message"]
        assert "ann@" not in json.dumps(lines)
        assert "DETAIL" not in json.dumps(lines)


class TestScoped:
    def test_fields_are_on_every_line_inside_the_block_and_gone_after(self) -> None:
        with logging.scoped(run_id="run-1"):
            inside = formatted(record())

        after = formatted(record())

        assert inside["run_id"] == "run-1"
        assert "run_id" not in after

    def test_an_inner_block_adds_to_the_outer_one_and_restores_it(self) -> None:
        with logging.scoped(run_id="run-1", stage="a"):
            with logging.scoped(stage="b", source="alpha"):
                inner = formatted(record())

            outer = formatted(record())

        assert (inner["run_id"], inner["stage"], inner["source"]) == (
            "run-1",
            "b",
            "alpha",
        )

        assert outer["stage"] == "a"
        assert "source" not in outer

    def test_the_fields_are_removed_when_the_block_raises(self) -> None:
        with pytest.raises(RuntimeError), logging.scoped(run_id="run-1"):
            raise RuntimeError

        assert "run_id" not in formatted(record())

    def test_an_extra_field_of_the_record_wins_over_the_scope(self) -> None:
        with logging.scoped(source="scope"):
            line = formatted(record(source="record"))

        assert line["source"] == "record"


@pytest.fixture
def clean_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[stdlib_logging.Logger]:
    """The root logger as before `configure`, put back afterwards."""

    root = stdlib_logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    monkeypatch.setattr(logging, "_is_configured", False)

    yield root

    root.handlers[:] = handlers
    root.setLevel(level)


class TestConfigure:
    def test_configure_installs_one_json_handler_on_stderr(
        self, clean_root: stdlib_logging.Logger
    ) -> None:
        before = list(clean_root.handlers)

        logging.configure(level="ERROR")

        (added,) = [h for h in clean_root.handlers if h not in before]
        assert isinstance(added, stdlib_logging.StreamHandler)
        assert added.stream is sys.stderr
        assert isinstance(added.formatter, logging._JsonFormatter)
        assert clean_root.level == stdlib_logging.ERROR

    def test_a_second_call_changes_nothing(
        self, clean_root: stdlib_logging.Logger
    ) -> None:
        logging.configure(level="ERROR")
        handlers = list(clean_root.handlers)

        logging.configure(level="DEBUG")

        assert clean_root.handlers == handlers
        assert clean_root.level == stdlib_logging.ERROR

    def test_get_logger_returns_the_standard_logger_of_that_name(self) -> None:
        assert logging.get_logger("app.x") is stdlib_logging.getLogger("app.x")


@pytest.mark.requirement("QA6a")
class TestSecretsInALine:
    def test_a_secret_in_the_message_a_field_or_the_traceback_is_replaced(self) -> None:
        key = settings.LLM_API_KEY

        try:
            raise RuntimeError(f"Illegal header value b'Bearer {key}'")
        except RuntimeError:
            built = record(
                f"Refused {key}.", headers={"authorization": f"Bearer {key}"}
            )

            built.exc_info = sys.exc_info()

        line = logging._JsonFormatter().format(built)

        assert key not in line
        assert json.loads(line)["message"] == "Refused [LLM_API_KEY]."

        assert json.loads(line)["headers"] == {"authorization": "Bearer [LLM_API_KEY]"}

        assert "Bearer [LLM_API_KEY]'" in json.loads(line)["exception"]

    def test_a_field_of_the_scope_is_searched_too(self) -> None:
        with logging.scoped(note=settings.OPERATOR_TOKENS[0]):
            line = formatted(record())

        assert line["note"] == "[OPERATOR_TOKENS]"
