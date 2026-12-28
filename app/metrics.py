import itertools
import math
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence

import prometheus_client
from prometheus_client import CollectorRegistry

OTHER = "other"
CONTENT_TYPE = prometheus_client.CONTENT_TYPE_LATEST

# Route templates as the router names them. A new route is added here with it.
ROUTES = (
    "/",
    "/signup",
    "/signup/sent",
    "/code",
    "/confirm",
    "/login",
    "/logout",
    "/logout-all",
    "/preferences",
    "/account",
    "/oidc/start",
    "/oidc/callback",
    "/unsubscribe",
    "/feedback",
    "/quiz",
    "/webhooks/resend",
    "/api/me",
    "/api/me/sources",
    "/api/me/deliveries",
    "/api/me/export",
    "/healthz",
    "/readyz",
    "/metrics",
    "/internal/flags",
)
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
STATUSES = tuple(str(status) for status in range(100, 600))
CONTENT_STAGES = (
    "seed",
    "fetch",
    "embed",
    "cluster",
    "threads",
    "score",
    "pool",
    "review",
    "originals",
    "summarise",
    "assemble",
    "gate",
    "publish",
)
CONTENT_OUTCOMES = (
    "published",
    "gated",
    "paused",
    "lease_held",
    "lease_lost",
    "deadline",
    "dry_run",
    "failed",
    "cancelled",
    "crashed",
    "abandoned",
)
# How a login at the identity provider ended. All but the first two are refusals.
OIDC_OUTCOMES = (
    "session",
    "consent",
    "cancelled",
    "start_again",
    "unavailable",
    "busy",
    "misconfigured",
    "address_missing",
    "address_unverified",
    "domain",
    "address_taken",
    "closed",
    "suppressed",
    "paused",
)
LLM_OUTCOMES = ("ok", "failed", "budget_spent")
TOKEN_KINDS = ("prompt", "completion")
DELIVERY_STATES = (
    "queued",
    "claimed",
    "built",
    "sending",
    "sent",
    "skipped",
    "failed",
    "unknown",
    "expired",
    "cancelled",
)
OPEN_DELIVERY_STATES = ("queued", "claimed", "built", "sending")
DEFER_REASONS = (
    "stale_edition",
    "unreachable",
    "throttled",
    "quota",
    "breaker_open",
    "batch_dissolved",
    "daily_cap",
)
BATCH_OUTCOMES = (
    "sent",
    "unreachable",
    "transient",
    "throttled",
    "quota",
    "permanent_batch",
    "conflict",
    "timeout",
    "not_authorised",
    "unknown",
)
EMAIL_EVENT_TYPES = ("delivered", "bounced_hard", "bounced_soft", "complained")
FLAGS = ("delivery_paused", "publish_paused", "signup_paused")
LEASES = ("content",)
ODD_SOURCE_STATES = ("quarantined", "silent")
MAIL_STREAMS = ("digest", "account")
UNWELCOME_EVENTS = ("bounce", "complaint")
MAIL_BUDGETS = ("sign_up", "login", "known_browser", "unsubscribe")

_HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.5, 1, 2.5, 5, 10)
_STAGE_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600, 900, 1_800, 2_700)
# 2,700 s is the 45 minutes of the delivery objective, so it has to be a boundary.
_LATENESS_BUCKETS = (30, 60, 300, 600, 900, 1_800, 2_700, 3_600, 7_200, 21_600)
# 0.05 s is the limit of the load test for one digest.
_BUILD_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 1)
_SEND_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

# A scraper sees an increase between two values only, so an alert misses the first count
# of a series that was not there before. A counter therefore has all its series from the
# start, unless they are as many as those of a counter by HTTP status.
_MOST_SERIES_AT_START = 100

_REGISTRY = CollectorRegistry(auto_describe=True)


class _Labels:
    """The labels of one metric and the values each may take. Any other value counts as
    "other", so an id, an address or a scanned path can neither leave through `/metrics`
    nor grow the number of series without bound."""

    __slots__ = ("allowed",)

    def __init__(self, allowed: Mapping[str, Sequence[str]]) -> None:
        self.allowed = {name: frozenset(values) for name, values in allowed.items()}

    def checked(self, given: Mapping[str, str]) -> dict[str, str]:
        return {
            name: given[name] if given.get(name) in allowed else OTHER
            for name, allowed in self.allowed.items()
        }


class Counter:
    __slots__ = ("_labels", "_metric", "name")

    def __init__(self, name: str, text: str, /, **labels: Sequence[str]) -> None:
        self.name = name
        self._labels = _Labels(labels)

        self._metric = prometheus_client.Counter(
            name, text, tuple(labels), registry=_REGISTRY
        )

        series = math.prod(len(values) for values in labels.values())

        if labels and series <= _MOST_SERIES_AT_START:
            for values in itertools.product(*labels.values()):
                self._metric.labels(*values)

    @property
    def labels(self) -> Mapping[str, frozenset[str]]:
        return self._labels.allowed

    def increment(self, amount: float = 1, /, **labels: str) -> None:
        checked = self._labels.checked(labels)
        metric = self._metric.labels(**checked) if checked else self._metric
        metric.inc(amount)


class Gauge:
    __slots__ = ("_labels", "_last", "_metric", "name")

    def __init__(self, name: str, text: str, /, **labels: Sequence[str]) -> None:
        self.name = name
        self._labels = _Labels(labels)
        self._last = 0.0

        self._metric = prometheus_client.Gauge(
            name, text, tuple(labels), registry=_REGISTRY
        )

    @property
    def labels(self) -> Mapping[str, frozenset[str]]:
        return self._labels.allowed

    def set(self, value: float, /, **labels: str) -> None:
        checked = self._labels.checked(labels)
        metric = self._metric.labels(**checked) if checked else self._metric
        metric.set(value)
        self._last = value

    def read_from(self, source: Callable[[], float]) -> None:
        """Asks for the value at each scrape, for what changes too often to be set. It
        may be asked on another thread."""

        self._metric.set_function(source)

    @property
    def last_set(self) -> float:
        return self._last


class Histogram:
    __slots__ = ("_labels", "_metric", "name")

    def __init__(
        self, name: str, text: str, buckets: Sequence[float], /, **labels: Sequence[str]
    ) -> None:
        self.name = name
        self._labels = _Labels(labels)

        self._metric = prometheus_client.Histogram(
            name, text, tuple(labels), buckets=buckets, registry=_REGISTRY
        )

    @property
    def labels(self) -> Mapping[str, frozenset[str]]:
        return self._labels.allowed

    def observe(self, value: float, /, **labels: str) -> None:
        checked = self._labels.checked(labels)
        metric = self._metric.labels(**checked) if checked else self._metric
        metric.observe(value)


HTTP_REQUESTS = Counter(
    "aid_http_requests_total",
    "HTTP requests answered.",
    route=ROUTES,
    method=METHODS,
    status=STATUSES,
)
HTTP_REQUEST_SECONDS = Histogram(
    "aid_http_request_seconds",
    "Time to answer an HTTP request.",
    _HTTP_BUCKETS,
    route=ROUTES,
)
# NOTE: A content run is a job that ends before anything reads its metrics. It stores
# its figures with the run record, and the delivery workers export those of each newly
# finished run here. Every worker exports the same runs, so a query takes the maximum
# over the workers and not the sum.
OIDC_LOGINS = Counter(
    "aid_oidc_logins_total",
    "Logins at the identity provider that ended.",
    outcome=OIDC_OUTCOMES,
)
CONTENT_RUNS = Counter(
    "aid_content_runs_total", "Finished content runs.", outcome=CONTENT_OUTCOMES
)
CONTENT_STAGE_SECONDS = Histogram(
    "aid_content_stage_seconds",
    "Duration of a stage of a content run.",
    _STAGE_BUCKETS,
    stage=CONTENT_STAGES,
)
LLM_CALLS = Counter(
    "aid_llm_calls_total", "Model calls.", stage=CONTENT_STAGES, outcome=LLM_OUTCOMES
)
LLM_TOKENS = Counter("aid_llm_tokens_total", "Model tokens.", kind=TOKEN_KINDS)
LLM_FALLBACK_RATIO = Gauge(
    "aid_llm_fallback_ratio",
    "Share of the entries of the last run scored without the model.",
)
KEYWORDS_NOT_ADMITTED = Gauge(
    "aid_keywords_not_admitted",
    "Eligible reader keywords that found no place in the last pool.",
)
SECTIONS_UNDER_BUDGET = Counter(
    "aid_sections_under_budget_total",
    "Digest sections that had fewer entries than their budget.",
)
EDITION_AGE_SECONDS = Gauge(
    "aid_edition_age_seconds", "Age of the newest published edition."
)
EDITION_ENTRIES = Gauge(
    "aid_edition_entries", "Entries of the newest published edition."
)
LAST_CONTENT_SUCCESS_TIMESTAMP = Gauge(
    "aid_last_content_success_timestamp_seconds",
    "When a content run last published an edition.",
)
MAINTENANCE_AGE_SECONDS = Gauge(
    "aid_maintenance_age_seconds",
    "Time since a maintenance run last succeeded, or since the installation.",
)

DELIVERIES = Counter(
    "aid_deliveries_total",
    "Deliveries that entered a state.",
    state=DELIVERY_STATES,
)
DELIVERY_QUEUE_DEPTH = Gauge(
    "aid_delivery_queue_depth", "Open deliveries.", state=OPEN_DELIVERY_STATES
)
DELIVERY_OLDEST_QUEUED_SECONDS = Gauge(
    "aid_delivery_oldest_queued_seconds",
    "How long the oldest delivery that may be claimed has waited.",
)
DELIVERY_HELD_BY_CAP = Gauge(
    "aid_delivery_held_by_cap",
    "1 while DELIVERY_DAILY_CAP holds back digests that could be sent.",
)
DELIVERY_LATENESS_SECONDS = Histogram(
    "aid_delivery_lateness_seconds",
    "Time from when a digest was due until the provider had it.",
    _LATENESS_BUCKETS,
)
DELIVERY_BUILD_SECONDS = Histogram(
    "aid_delivery_build_seconds", "Time to build one digest.", _BUILD_BUCKETS
)
DELIVERY_DEFERRED = Counter(
    "aid_delivery_deferred_total",
    "Deliveries put back for a reason that is not their own.",
    reason=DEFER_REASONS,
)
LAST_ENQUEUE_TIMESTAMP = Gauge(
    "aid_last_enqueue_timestamp_seconds",
    "When this worker last looked for due digests without a failure; 0 before that.",
)
LAST_TICK_TIMESTAMP = Gauge(
    "aid_last_tick_timestamp_seconds",
    "When this worker last finished a loop or waited for its rate.",
)

EMAIL_BATCHES = Counter(
    "aid_email_batches_total", "Batches by what came of them.", outcome=BATCH_OUTCOMES
)
EMAIL_SEND_SECONDS = Histogram(
    "aid_email_send_seconds",
    "Time the provider took to answer a batch.",
    _SEND_BUCKETS,
)
EMAIL_PROVIDER_RESPONSES = Counter(
    "aid_email_provider_responses_total",
    "Answers of the provider by HTTP status.",
    status=STATUSES,
)
EMAIL_CONFLICTS = Counter(
    "aid_email_conflicts_total",
    "Batches refused because their key was used for another payload.",
)
EMAIL_EVENTS = Counter(
    "aid_email_events_total", "Events the provider reported.", type=EMAIL_EVENT_TYPES
)
UNWELCOME_LEVEL = Gauge(
    "aid_mail_unwelcome_level",
    "How near bounces or complaints are to the automatic pause, which comes at 1.",
    mail=MAIL_STREAMS,
    event=UNWELCOME_EVENTS,
)
ACCOUNT_MAIL_LIMITED = Counter(
    "aid_account_mail_limited_total",
    "Requests for account mail that found an hourly budget spent.",
    budget=MAIL_BUDGETS,
)
ODD_SOURCES = Gauge(
    "aid_odd_sources",
    "Sources that rest after they broke a limit, or have had nothing new for long.",
    state=ODD_SOURCE_STATES,
)
BREAKER_OPEN = Gauge("aid_breaker_open", "1 while this worker has stopped claiming.")
OUTBOX_DEPTH = Gauge("aid_outbox_depth", "Transactional messages waiting.")
OUTBOX_OLDEST_SECONDS = Gauge(
    "aid_outbox_oldest_seconds", "Age of the oldest waiting transactional message."
)

READY = Gauge(
    "aid_ready", "1 when the API last told a readiness probe that it can serve."
)
DB_FAILOVER_UNSAFE = Gauge(
    "aid_database_failover_unsafe",
    "1 while a failover of the database would lose commits: no standby is synchronous.",
)
DB_COMMITS_HANG = Gauge(
    "aid_database_commits_hang",
    "1 while the database confirms no commit within seconds.",
)
DB_POOL_IN_USE = Gauge("aid_db_pool_in_use", "Database connections in use.")
DB_POOL_SIZE = Gauge("aid_db_pool_size", "Open database connections.")
FLAG = Gauge("aid_flag", "1 while the system flag is set.", name=FLAGS)
LEASE_LOST = Counter(
    "aid_lease_lost_total", "Leases taken over while held.", name=LEASES
)

ALL = tuple(
    value
    for value in list(globals().values())
    if isinstance(value, Counter | Gauge | Histogram)
)


def render() -> bytes:
    """The text a scraper reads."""

    return prometheus_client.generate_latest(_REGISTRY)
