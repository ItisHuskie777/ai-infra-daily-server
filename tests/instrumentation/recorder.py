"""Records which model transitions the tests really executed.

Every test that drives a model reports each step here after it has checked that the
service moved as the model says. At the end of the session the counts are written to
the file named by `MODEL_COVERAGE_FILE`, if that variable is set, to be compared with
the tables in `tests/models`. Coverage of a model is therefore measured from what ran,
and a walk that was generated but skipped does not count."""

import json
import os
from collections import Counter
from pathlib import Path

from tests.models.base import Transition

_ENVIRONMENT_VARIABLE = "MODEL_COVERAGE_FILE"


class TransitionRecorder:
    __slots__ = ("_last", "machine_runs", "machine_steps", "pairs", "transitions")

    def __init__(self) -> None:
        self.transitions: Counter[tuple[str, str]] = Counter()
        self.pairs: Counter[tuple[str, str, str]] = Counter()
        self.machine_runs: Counter[str] = Counter()
        self.machine_steps: Counter[str] = Counter()
        self._last: dict[tuple[str, object], Transition] = {}

    def count_machine_run(self, machine: str, steps: int) -> None:
        """One finished run of a state machine with no invariant broken. Runs are
        independent of each other, which the steps inside one run are not, so a bound
        on the failure probability is computed from the number of runs."""

        self.machine_runs[machine] += 1
        self.machine_steps[machine] += steps

    def start(self, model: str, subject: object = None) -> None:
        """A new walk begins: the next step has no predecessor."""

        self._last.pop((model, subject), None)

    def record(self, model: str, step: Transition, subject: object = None) -> None:
        self.transitions[(model, step.label)] += 1
        previous = self._last.get((model, subject))

        if previous is not None:
            self.pairs[(model, previous.label, step.label)] += 1

        self._last[(model, subject)] = step

    def uncovered_pairs(self, model: str, wanted: set[tuple[str, str]]) -> int:
        done = {(first, second) for name, first, second in self.pairs if name == model}

        return len(wanted - done)

    def write(self, path: Path) -> None:
        """Adds this session's counts to the file, so several pytest runs build one
        report."""

        stored: dict[str, dict[str, int]] = {}

        if path.exists():
            stored = json.loads(path.read_text(encoding="utf-8"))

        for section in ("transitions", "pairs", "machine_runs", "machine_steps"):
            stored.setdefault(section, {})

        for machine, count in self.machine_runs.items():
            stored["machine_runs"][machine] = (
                stored["machine_runs"].get(machine, 0) + count
            )

        for machine, count in self.machine_steps.items():
            stored["machine_steps"][machine] = (
                stored["machine_steps"].get(machine, 0) + count
            )

        for (model, label), count in self.transitions.items():
            key = f"{model} :: {label}"
            stored["transitions"][key] = stored["transitions"].get(key, 0) + count

        for (model, first, second), count in self.pairs.items():
            key = f"{model} :: {first} :: {second}"
            stored["pairs"][key] = stored["pairs"].get(key, 0) + count

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stored, indent=1, sort_keys=True), encoding="utf-8")


RECORDER = TransitionRecorder()


def write_if_requested() -> None:
    target = os.environ.get(_ENVIRONMENT_VARIABLE, "")

    if target != "":
        RECORDER.write(Path(target))
