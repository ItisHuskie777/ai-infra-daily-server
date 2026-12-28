from app import settings
from app.adapters.database import ServerState


def loses_commits(state: ServerState) -> bool:
    """Whether the server that takes over can lack what this one has confirmed. The
    names of the synchronous standbys are enough to tell: while one is named and none is
    there, no commit is confirmed. Every role may read them."""

    return (
        settings.DATABASE_REPLICATION == "synchronous"
        and not state.replicates_synchronously
    )
