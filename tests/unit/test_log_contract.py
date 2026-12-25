"""The contract of the log records (`tests/contracts/log_records.py`) against the
service and against the tests.

A record at warning level or above says that something went wrong, so each one is
part of the interface. The first test reads every log call out of the source of the
service and fails when such a call is not in the contract: a new warning needs an
entry, and with it a test, before it can be merged. The other tests keep the
contract itself honest: an entry describes a call that exists, and a test reads it."""

from pathlib import Path

import pytest

import app
from tests.contracts import log_scan
from tests.contracts.log_records import BY_MESSAGE
from tests.contracts.log_records import RECORDS
from tests.contracts.log_records import Record

_APP = Path(app.__file__).resolve().parent
_TESTS = Path(__file__).resolve().parent.parent
_CALLS = log_scan.calls(_APP)
_ASSERTED = log_scan.asserted(_TESTS)


def _matches(call: log_scan.Call, record: Record) -> bool:
    return (
        call.logger == record.logger
        and call.level == record.level
        and call.message == record.message
        and call.fields == frozenset(record.fields)
        and call.traceback == record.traceback
    )


def test_every_call_at_warning_or_above_is_in_the_contract() -> None:
    missing = [
        f"{call.where}: {call.message!r}"
        for call in _CALLS
        if call.is_anomaly and not any(_matches(call, record) for record in RECORDS)
    ]

    assert missing == []


def test_every_call_that_logs_an_interface_message_has_the_shape_of_its_entry() -> None:
    """Covers the info records too, and a message logged from two places."""

    different = [
        call.where
        for call in _CALLS
        if call.message in BY_MESSAGE and not _matches(call, BY_MESSAGE[call.message])
    ]

    assert different == []


@pytest.mark.parametrize("record", RECORDS, ids=lambda record: record.message)
def test_an_entry_describes_a_call_of_the_service(record: Record) -> None:
    """An entry whose call was removed or reworded would promise the operator a
    record that never comes."""

    assert any(_matches(call, record) for call in _CALLS)


def test_no_message_is_listed_twice() -> None:
    assert len(BY_MESSAGE) == len(RECORDS)


def test_a_rule_and_a_level_are_ones_the_contract_knows() -> None:
    assert {record.rule for record in RECORDS} <= {
        "anomaly",
        "outcome",
        "owner",
        "instrument",
    }

    assert {record.level for record in RECORDS} <= {"info", "warning", "error"}

    assert all(
        record.rule == "anomaly"
        for record in RECORDS
        if record.level in {"warning", "error"}
    )


@pytest.mark.parametrize("record", RECORDS, ids=lambda record: record.message)
def test_a_test_reads_the_record(record: Record) -> None:
    assert record.message in _ASSERTED


class TestScan:
    """The scan is the oracle of the tests above, so it has tests of its own."""

    def test_a_call_gives_its_level_message_and_field_names(self) -> None:
        source = 'logger.warning("Went wrong.", extra={"source": 1, "error": e})\n'

        assert log_scan.calls_in(source, logger="app.x", file="app/x.py") == [
            log_scan.Call(
                logger="app.x",
                level="warning",
                message="Went wrong.",
                fields=frozenset({"source", "error"}),
                traceback=False,
                where="app/x.py:1",
            )
        ]

    def test_an_exception_call_is_an_error_with_a_traceback(self) -> None:
        (call,) = log_scan.calls_in(
            'logger.exception("Crashed.")\n', logger="app.x", file="app/x.py"
        )

        assert (call.level, call.traceback, call.fields) == ("error", True, frozenset())
        assert call.is_anomaly

    def test_an_info_call_is_no_anomaly(self) -> None:
        (call,) = log_scan.calls_in(
            'logger.info("Done.")\n', logger="app.x", file="app/x.py"
        )

        assert not call.is_anomaly

    def test_a_message_that_is_not_a_constant_matches_no_entry(self) -> None:
        (call,) = log_scan.calls_in(
            "logger.error(text, extra=values)\n", logger="app.x", file="app/x.py"
        )

        assert (call.message, call.fields) == (None, None)

    def test_a_call_on_another_object_is_not_a_log_call(self) -> None:
        source = 'parser.error("bad")\nself.logger.error("bad")\n'

        assert log_scan.calls_in(source, logger="app.x", file="app/x.py") == []

    def test_the_variants_the_mutation_tool_adds_are_not_read(self) -> None:
        source = (
            'def send():\n    logger.error("Failed.")\n'
            'def x_send__mutmut_1():\n    logger.error("XXFailed.XX")\n'
        )

        calls = log_scan.calls_in(source, logger="app.x", file="app/x.py")

        assert [call.message for call in calls] == ["Failed."]

    def test_a_test_is_found_by_the_message_it_reads(self) -> None:
        source = (
            '_MESSAGE = "By name."\n'
            "class TestA:\n"
            "    def test_one(self, caplog):\n"
            '        logs.interface_record(caplog, "Literal.")\n'
            "def test_two(caplog):\n"
            "    logs.interface_records(caplog, _MESSAGE)\n"
            "def helper(caplog):\n"
            '    logs.interface_record(caplog, "In a helper.")\n'
        )

        assert log_scan.asserted_in(source, file="tests/test_x.py") == {
            "Literal.": ["tests/test_x.py::TestA::test_one"],
            "By name.": ["tests/test_x.py::test_two"],
        }
