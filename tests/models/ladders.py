"""M7, the preference ladders the quiz answers move along.

Each ladder saturates at both ends. Source: `quiz._stepped`, `quiz.resolve_answer` and
`recommend.adjust_topic_weights`. A topic weight starts at 1.0 and a quiz answer moves
it by 0.3 inside [0.4, 1.6], which gives five rungs."""

from tests.models.base import Model
from tests.models.base import Transition as T

LESS = "less"
SAME = "same"
MORE = "more"


def _ladder(name: str, rungs: tuple[str, ...], *, with_same: bool) -> Model:
    top = len(rungs) - 1
    transitions: list[T] = []

    for index, rung in enumerate(rungs):
        transitions.append(T(rung, LESS, rungs[max(0, index - 1)]))
        transitions.append(T(rung, MORE, rungs[min(top, index + 1)]))

        if with_same:
            transitions.append(T(rung, SAME, rung))

    return Model(
        name=name,
        states=rungs,
        events=(LESS, SAME, MORE) if with_same else (LESS, MORE),
        initial=rungs[len(rungs) // 2],
        transitions=tuple(transitions),
    )


STYLE = _ladder("style_ladder", ("brief", "balanced", "deep"), with_same=True)
DEPTH = _ladder("depth_ladder", ("high-level", "practical", "deep"), with_same=True)
TOPIC_WEIGHT_RUNGS = {"0.4": 0.4, "0.7": 0.7, "1.0": 1.0, "1.3": 1.3, "1.6": 1.6}
TOPIC_WEIGHT = _ladder(
    "topic_weight_ladder", tuple(TOPIC_WEIGHT_RUNGS), with_same=False
)
