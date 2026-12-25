"""M5, one stored item on its way through the pipeline (requirements FR2.1, FR3.1).

Source: `ItemRepository` in `app/repositories/items.py`, `embed.embed_pending_items`
and `cluster.cluster_recent_items`. The lives of an event (open for 36 hours, then
closed) and of a thread (active, inactive after 7 days, pinned) have no table here
and are tested in `tests/integration`."""

from tests.models.base import Model
from tests.models.base import Transition as T

ABSENT = "absent"
NEW = "new"
EMBEDDED = "embedded"
CLUSTERED = "clustered"
PRUNED = "pruned"

INSERT = "insert"
EMBED = "embed"
CLUSTER = "cluster"
PRUNE = "prune"

MODEL = Model(
    name="item",
    states=(ABSENT, NEW, EMBEDDED, CLUSTERED, PRUNED),
    events=(INSERT, EMBED, CLUSTER, PRUNE),
    initial=ABSENT,
    transitions=(
        T(ABSENT, INSERT, NEW),
        T(ABSENT, EMBED, ABSENT),
        T(ABSENT, CLUSTER, ABSENT),
        T(ABSENT, PRUNE, ABSENT),
        # The id is the identity: the same URL fetched again changes nothing.
        T(NEW, INSERT, NEW),
        T(NEW, EMBED, EMBEDDED),
        # Clustering only looks at items that have a vector.
        T(NEW, CLUSTER, NEW),
        T(NEW, PRUNE, PRUNED),
        T(EMBEDDED, INSERT, EMBEDDED),
        T(EMBEDDED, EMBED, EMBEDDED),
        T(EMBEDDED, CLUSTER, CLUSTERED),
        T(EMBEDDED, PRUNE, PRUNED),
        T(CLUSTERED, INSERT, CLUSTERED),
        T(CLUSTERED, EMBED, CLUSTERED),
        T(CLUSTERED, CLUSTER, CLUSTERED),
        T(CLUSTERED, PRUNE, PRUNED),
        # A pruned item keeps its row and never returns to the embedding queue.
        T(PRUNED, INSERT, PRUNED),
        T(PRUNED, EMBED, PRUNED),
        T(PRUNED, CLUSTER, PRUNED),
        T(PRUNED, PRUNE, PRUNED),
    ),
)
