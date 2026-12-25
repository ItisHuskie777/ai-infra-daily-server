"""M4, one signed link from the email (requirements FR7.2 and FR7.2b).

Source: `feedback_token.verify`, `links.apply_feedback_link`, `links.apply_quiz_link`
and the `/feedback` and `/quiz` routes in `app/api/routes.py`. `expire` moves the clock
past the expiry time in the token."""

from tests.models.base import Model
from tests.models.base import Transition as T

FRESH = "fresh"
APPLIED = "applied"
EXPIRED = "expired"
APPLIED_EXPIRED = "applied_expired"

GET = "get"
POST_VALID = "post_valid"
POST_ALTERED = "post_altered"
POST_WRONG_SCOPE = "post_wrong_scope"
EXPIRE = "expire"

# The page the owner sees.
PAGE_CONFIRM = "confirm"
PAGE_DONE = "done"
PAGE_ALREADY = "already_done"
PAGE_INVALID = "invalid"
PAGE_EXPIRED = "expired"

MODEL = Model(
    name="link",
    states=(FRESH, APPLIED, EXPIRED, APPLIED_EXPIRED),
    events=(GET, POST_VALID, POST_ALTERED, POST_WRONG_SCOPE, EXPIRE),
    initial=FRESH,
    transitions=(
        # Opening a link shows a page with a button and changes nothing, so a mail
        # scanner that follows every link cannot act for the owner.
        T(FRESH, GET, FRESH, PAGE_CONFIRM),
        T(FRESH, POST_VALID, APPLIED, PAGE_DONE),
        T(FRESH, POST_ALTERED, FRESH, PAGE_INVALID),
        T(FRESH, POST_WRONG_SCOPE, FRESH, PAGE_INVALID),
        T(FRESH, EXPIRE, EXPIRED),
        T(APPLIED, GET, APPLIED, PAGE_CONFIRM),
        T(APPLIED, POST_VALID, APPLIED, PAGE_ALREADY),
        T(APPLIED, POST_ALTERED, APPLIED, PAGE_INVALID),
        T(APPLIED, POST_WRONG_SCOPE, APPLIED, PAGE_INVALID),
        T(APPLIED, EXPIRE, APPLIED_EXPIRED),
        T(EXPIRED, GET, EXPIRED, PAGE_CONFIRM),
        T(EXPIRED, POST_VALID, EXPIRED, PAGE_EXPIRED),
        T(EXPIRED, POST_ALTERED, EXPIRED, PAGE_INVALID),
        # The expiry is checked before the scope.
        T(EXPIRED, POST_WRONG_SCOPE, EXPIRED, PAGE_EXPIRED),
        T(EXPIRED, EXPIRE, EXPIRED),
        T(APPLIED_EXPIRED, GET, APPLIED_EXPIRED, PAGE_CONFIRM),
        T(APPLIED_EXPIRED, POST_VALID, APPLIED_EXPIRED, PAGE_EXPIRED),
        T(APPLIED_EXPIRED, POST_ALTERED, APPLIED_EXPIRED, PAGE_INVALID),
        T(APPLIED_EXPIRED, POST_WRONG_SCOPE, APPLIED_EXPIRED, PAGE_EXPIRED),
        T(APPLIED_EXPIRED, EXPIRE, APPLIED_EXPIRED),
    ),
)
