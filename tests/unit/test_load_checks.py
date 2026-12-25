"""The load test passes or fails on these decisions, so a judge that never says no would
make it worthless."""

import json
import math
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

import pytest

from scripts import load_checks
from scripts.load_checks import Record

_NOW = datetime(2026, 12, 25, 8, tzinfo=UTC)


class TestReceipts:
    def test_one_digest_for_each_reader_is_right(self) -> None:
        assert load_checks.judge_receipts(["a", "b"], owed={"a", "b"}) == []

    @pytest.mark.parametrize(
        ("received", "failure"),
        [
            (["a"], "1 got no digest: b"),
            (["a", "b", "b"], "1 got more than one digest: b"),
            (["a", "b", "c"], "1 got a digest and must not: c"),
        ],
    )
    def test_a_wrong_receipt_is_named(self, received: list[str], failure: str) -> None:
        assert load_checks.judge_receipts(received, owed={"a", "b"}) == [failure]

    def test_who_may_have_one_may_not_have_two(self) -> None:
        assert load_checks.judge_receipts(["a"], owed={"a"}, allowed={"b"}) == []

        assert load_checks.judge_receipts(
            ["a", "b", "b"], owed={"a"}, allowed={"b"}
        ) == ["1 got more than one digest: b"]


class TestLateness:
    def test_a_digest_that_never_came_is_late(self) -> None:
        assert load_checks.on_time_share([1.0, 2_700.0], owed=4) == 0.5

    def test_the_limit_itself_is_in_time(self) -> None:
        assert load_checks.on_time_share([2_700.0, 2_700.1], owed=2) == 0.5

    def test_every_digest_is_in_one_group(self) -> None:
        groups = load_checks.by_minutes([0.0, 60.0, 2_699.0, 9_000.0])

        assert {name: count for name, count in groups.items() if count} == {
            "0-1 min": 1,
            "1-5 min": 1,
            "30-45 min": 1,
            "over 60 min": 1,
        }


def test_the_rate_is_that_of_the_middle() -> None:
    steady = [_NOW + timedelta(seconds=number / 10) for number in range(1_000)]
    straggler = _NOW + timedelta(hours=1)

    assert load_checks.rate_in_the_middle([*steady, straggler]) == pytest.approx(10)


def test_a_quantile_lies_between_the_bounds_of_its_bucket() -> None:
    buckets = {0.01: 0.0, 0.02: 100.0, math.inf: 100.0}

    assert load_checks.bucket_quantile(buckets, 0.5) == pytest.approx(0.015)
    assert load_checks.share_within(buckets, 0.02) == 1


def test_a_sample_of_the_statements_stands_for_all() -> None:
    log = (
        "2026-12-25 08:00:01.000 UTC [7] LOG:  duration: 2.000 ms  execute "
        "__asyncpg_stmt_1__: SELECT a FROM t WHERE id IN ($1,$2)\n"
        "2026-12-25 08:00:01.500 UTC [7] LOG:  duration: 0.100 ms  bind "
        "__asyncpg_stmt_1__: SELECT a FROM t WHERE id IN ($1,$2)\n"
        "2026-12-25 08:00:02.000 UTC [7] LOG:  duration: 4.000 ms  execute "
        "__asyncpg_stmt_2__: SELECT a FROM t WHERE id IN ($1,$2,$3)\n"
        "2026-12-25 09:00:00.000 UTC [7] LOG:  duration: 9.000 ms  statement: BEGIN;\n"
    )

    found = load_checks.statements(
        log, share=0.5, begin=_NOW, end=_NOW + timedelta(minutes=1), digests=2
    )

    assert found == {
        "sampled": 2,
        "per_digest": 2.0,
        "most_time": [
            {
                "statement": "SELECT a FROM t WHERE id IN (..)",
                "calls_per_digest": 2.0,
                "mean_ms": 3.0,
                "seconds": 0.01,
            }
        ],
    }


def test_half_a_line_of_the_record_is_read_when_it_is_whole(tmp_path: Path) -> None:
    path = tmp_path / "accepted.jsonl"

    line = json.dumps(
        {
            "at": _NOW.isoformat(),
            "key": "batch",
            "id": "1",
            "to": "reader@example.org",
            "from": "Digest <digest@news.example.org>",
        }
    )

    record = Record(path)
    path.write_text(f"{line}\n{line[:20]}", "utf-8")
    first = len(record.digests())
    path.write_text(f"{line}\n{line}\n", "utf-8")

    assert (first, len(record.digests())) == (1, 2)


class TestProviderTable:
    def test_the_slower_side_decides(self) -> None:
        rows = load_checks.provider_table(capacity=60)

        limits = {
            row["provider_messages_per_second"]: row["limited_by"] for row in rows
        }

        assert limits[50] == "provider"
        assert limits[100] == "workers"

    def test_the_objective_is_missed_when_the_last_reader_waits_too_long(self) -> None:
        rows = load_checks.provider_table(capacity=0)

        met = {
            row["provider_messages_per_second"]: row["meets_objective"]
            for row in rows
            if row["readers"] == 50_000
        }

        # 50,000 at 9 a second take 93 minutes, at 45 a second 19.
        assert not met[10]
        assert met[50]
