"""M6, what the owner can do to one source (requirements FR1.4 and FR7.2).

A source is fetched when it is enabled, and its items are shown when it is not in the
owner's blocked list; the two are stored apart (`sources.enabled` and
`Interests.blocked_sources`), which gives four states. The weight is a number, so it is
checked as a value in `tests/stateful/test_source_machine.py` and not as a state.
Source: `feedback.apply_feedback`, `SourceRepository`, the owner API and
`app/cli.py`."""

from tests.models.base import Model
from tests.models.base import Transition as T

ACTIVE = "active"
DISABLED = "disabled"
MUTED = "muted"
# Enabled and blocked: the source is fetched and its items are thrown away.
BLOCKED_ENABLED = "blocked_enabled"

MORE = "more"
LESS = "less"
MUTE = "mute"
ENABLE = "enable"
DISABLE = "disable"
BLOCK = "block"
UNBLOCK = "unblock"
SEED = "seed"

_ALL = (ACTIVE, DISABLED, MUTED, BLOCKED_ENABLED)

MODEL = Model(
    name="source",
    states=_ALL,
    events=(MORE, LESS, MUTE, ENABLE, DISABLE, BLOCK, UNBLOCK, SEED),
    initial=ACTIVE,
    transitions=(
        # "More" and "less" move the weight and nothing else.
        *(T(state, MORE, state) for state in _ALL),
        *(T(state, LESS, state) for state in _ALL),
        # Seeding again never touches what the owner set (FR1.4).
        *(T(state, SEED, state) for state in _ALL),
        *(T(state, MUTE, MUTED) for state in _ALL),
        T(ACTIVE, ENABLE, ACTIVE),
        T(ACTIVE, DISABLE, DISABLED),
        T(ACTIVE, BLOCK, BLOCKED_ENABLED),
        T(ACTIVE, UNBLOCK, ACTIVE),
        T(DISABLED, ENABLE, ACTIVE),
        T(DISABLED, DISABLE, DISABLED),
        T(DISABLED, BLOCK, MUTED),
        T(DISABLED, UNBLOCK, DISABLED),
        # Undoing a mute takes two steps, and either one alone leaves the source unused.
        T(MUTED, ENABLE, BLOCKED_ENABLED),
        T(MUTED, DISABLE, MUTED),
        T(MUTED, BLOCK, MUTED),
        T(MUTED, UNBLOCK, DISABLED),
        T(BLOCKED_ENABLED, ENABLE, BLOCKED_ENABLED),
        T(BLOCKED_ENABLED, DISABLE, MUTED),
        T(BLOCKED_ENABLED, BLOCK, BLOCKED_ENABLED),
        T(BLOCKED_ENABLED, UNBLOCK, ACTIVE),
    ),
)
