"""M1, the run lease (requirement S1).

Two holders, A and B, stand for any two runs. A lease is live until its expiry time
has passed; `expire` moves the clock one minute past it. Source:
`RunRepository.acquire_lease` and `release_lease` in `app/repositories/runs.py`."""

from tests.models.base import Model
from tests.models.base import Transition as T

FREE = "free"
LIVE_A = "live_a"
LIVE_B = "live_b"
EXPIRED_A = "expired_a"
EXPIRED_B = "expired_b"

ACQUIRE_A = "acquire_a"
ACQUIRE_B = "acquire_b"
RELEASE_A = "release_a"
RELEASE_B = "release_b"
EXPIRE = "expire"

GRANTED = "granted"
REFUSED = "refused"

MODEL = Model(
    name="lease",
    states=(FREE, LIVE_A, LIVE_B, EXPIRED_A, EXPIRED_B),
    events=(ACQUIRE_A, ACQUIRE_B, RELEASE_A, RELEASE_B, EXPIRE),
    initial=FREE,
    transitions=(
        T(FREE, ACQUIRE_A, LIVE_A, GRANTED),
        T(FREE, ACQUIRE_B, LIVE_B, GRANTED),
        T(FREE, RELEASE_A, FREE),
        T(FREE, RELEASE_B, FREE),
        T(FREE, EXPIRE, FREE),
        # A holder asking again is told it holds the lease; the expiry is not moved.
        T(LIVE_A, ACQUIRE_A, LIVE_A, GRANTED),
        T(LIVE_A, ACQUIRE_B, LIVE_A, REFUSED),
        T(LIVE_A, RELEASE_A, FREE),
        T(LIVE_A, RELEASE_B, LIVE_A),
        T(LIVE_A, EXPIRE, EXPIRED_A),
        T(LIVE_B, ACQUIRE_A, LIVE_B, REFUSED),
        T(LIVE_B, ACQUIRE_B, LIVE_B, GRANTED),
        T(LIVE_B, RELEASE_A, LIVE_B),
        T(LIVE_B, RELEASE_B, FREE),
        T(LIVE_B, EXPIRE, EXPIRED_B),
        # The liveness half of S1: a lease left by a dead run can be taken again.
        T(EXPIRED_A, ACQUIRE_A, LIVE_A, GRANTED),
        T(EXPIRED_A, ACQUIRE_B, LIVE_B, GRANTED),
        T(EXPIRED_A, RELEASE_A, FREE),
        T(EXPIRED_A, RELEASE_B, EXPIRED_A),
        T(EXPIRED_A, EXPIRE, EXPIRED_A),
        T(EXPIRED_B, ACQUIRE_A, LIVE_A, GRANTED),
        T(EXPIRED_B, ACQUIRE_B, LIVE_B, GRANTED),
        T(EXPIRED_B, RELEASE_A, EXPIRED_B),
        T(EXPIRED_B, RELEASE_B, FREE),
        T(EXPIRED_B, EXPIRE, EXPIRED_B),
    ),
)
