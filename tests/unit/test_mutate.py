from pathlib import Path

from scripts import mutate

_TEXT = '''"""A < B."""
def f(a: int) -> bool:
    """Not a < b."""

    return a >= 2 and g("SELECT 1 FROM t WHERE x IS NULL AND y > ?")
'''


def test_a_fault_changes_one_thing_in_the_code_or_its_sql_and_no_docstring() -> None:
    last = _TEXT.splitlines()[-1]

    planted = [
        fault.plant(_TEXT).splitlines()[-1] for fault in mutate.faults_in("a.py", _TEXT)
    ]

    assert planted == [
        last.replace("a >= 2", "a > 2"),
        last.replace("2 and", "3 and"),
        last.replace("2 and", "2 or"),
        last.replace("IS NULL", "IS NOT NULL"),
        last.replace(" AND ", " OR "),
        last.replace(" > ?", " >= ?"),
    ]


def test_every_fault_leaves_python_that_can_be_read() -> None:
    path = "app/repositories/deliveries.py"
    text = (Path(__file__).resolve().parents[2] / path).read_text(encoding="utf-8")
    faults = list(mutate.faults_in(path, text))

    for fault in faults:
        compile(fault.plant(text), path, "exec")

    assert len(faults) > 50


def test_the_report_names_the_place_of_what_survived() -> None:
    fault = next(mutate.faults_in("a.py", _TEXT))

    text = mutate.report([fault], tried=3, of=9, seed=1)

    assert "1 of 3 tried, out of 9" in text
    assert "| `a.py:5` | `>=` | `>` |" in text
