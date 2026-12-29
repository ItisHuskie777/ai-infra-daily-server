import ipaddress
import os
import re
import ssl
import zoneinfo
from collections.abc import Mapping
from collections.abc import Sequence
from email.utils import parseaddr
from ipaddress import IPv4Network
from ipaddress import IPv6Network
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from app.version import VERSION

type Command = Literal[
    "serve",
    "deliver",
    "content",
    "maintain",
    "migrate",
    "admin",
    "import-legacy",
]
type Network = IPv4Network | IPv6Network
type Replication = Literal["synchronous", "storage", "none"]

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_WHOLE_NUMBER = re.compile(r"-?[0-9]+")
_DECIMAL = re.compile(r"[0-9]+(\.[0-9]+)?")
_DOMAIN = re.compile(
    r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]"
)
_SHARED_TENANTS = (
    "microsoftonline.com/common",
    "microsoftonline.com/organizations",
    "microsoftonline.com/consumers",
)
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

# For the check of the configuration, which looks for names that are misspelt.
ENVIRONMENT_NAMES = frozenset(os.environ)

# NOTE: No setting is read in a way that fails at import. One image runs every command
# and each process is given only the secrets it needs, so a value that is absent or
# malformed is noted here, and `require` reports it to the commands that use it.
_INVALID: dict[str, str] = {}


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _integer(name: str, default: int, *, low: int, high: int) -> int:
    text = _text(name, str(default))

    # NOTE: The length is bounded because `int` raises on a very long run of digits.
    if (
        _WHOLE_NUMBER.fullmatch(text) is None
        or len(text) > 18
        or not low <= int(text) <= high
    ):
        _INVALID[name] = f"must be a whole number from {low} to {high}"

        return default

    return int(text)


def _decimal(name: str, default: float, *, low: float, high: float) -> float:
    text = _text(name, str(default))

    if _DECIMAL.fullmatch(text) is None or not low <= float(text) <= high:
        _INVALID[name] = f"must be a number from {low} to {high}"

        return default

    return float(text)


def _replication(name: str) -> Replication:
    match _text(name, "synchronous"):
        case "synchronous":
            return "synchronous"
        case "storage":
            return "storage"
        case "none":
            return "none"
        case _:
            _INVALID[name] = "must be synchronous, storage or none"

            return "synchronous"


def _switch(name: str, *, default: bool) -> bool:
    text = _text(name, "true" if default else "false")

    if text not in {"true", "false"}:
        _INVALID[name] = "must be true or false"

        return default

    return text == "true"


def _list(name: str) -> tuple[str, ...]:
    """Comma-separated, in order, without empty entries."""

    entries = (entry.strip() for entry in _text(name).split(","))

    return tuple(entry for entry in entries if entry != "")


def _networks(name: str) -> tuple[Network, ...]:
    networks: list[Network] = []

    for entry in _list(name):
        try:
            networks.append(ipaddress.ip_network(entry))
        except ValueError:
            # NOTE: The ipaddress module has no parser that does not raise.
            _INVALID[name] = "must be a list of addresses or networks (192.0.2.0/24)"

    return tuple(networks)


API_HOST = _text("API_HOST", "127.0.0.1")
API_PORT = _integer("API_PORT", 8000, low=1, high=65_535)
# An empty cookie means nobody has connected that platform: its sources are off.
XIAOHONGSHU_COOKIE = _text("XIAOHONGSHU_COOKIE")
X_COOKIE = _text("X_COOKIE")
LOG_LEVEL = _text("LOG_LEVEL", "INFO")

if LOG_LEVEL not in _LOG_LEVELS:
    _INVALID["LOG_LEVEL"] = f"must be one of {', '.join(sorted(_LOG_LEVELS))}"
    LOG_LEVEL = "INFO"

# A secret that is set but shorter than this stops the command from starting.
MIN_SECRET_LENGTH = 20
# The largest request the API reads; its own requests are a few hundred bytes.
MAX_REQUEST_BYTES = 65_536

PUBLIC_BASE_URL = _text("PUBLIC_BASE_URL").rstrip("/")
DATABASE_URL = _text("DATABASE_URL")
DATABASE_POOL_MIN = _integer("DATABASE_POOL_MIN", 1, low=0, high=1_000)
DATABASE_POOL_MAX = _integer("DATABASE_POOL_MAX", 10, low=1, high=1_000)
# How a commit survives the loss of the database server: the standby has it before it is
# answered, or the storage keeps a second copy as some managed services do, or there is
# one server and nothing to fail over to.
DATABASE_REPLICATION = _replication("DATABASE_REPLICATION")

# Model provider and the content run.
LLM_API_KEY = _text("LLM_API_KEY")
LLM_BASE_URL = _text("LLM_BASE_URL").rstrip("/")
LLM_MODEL = _text("LLM_MODEL")
EMBEDDING_MODEL = _text("EMBEDDING_MODEL")
# Tokens per UTC day over all runs; the model stages stop when they are spent.
LLM_DAILY_TOKEN_BUDGET = _integer(
    "LLM_DAILY_TOKEN_BUDGET", 5_000_000, low=1, high=10**12
)
CONTENT_RUN_DEADLINE_MINUTES = _integer(
    "CONTENT_RUN_DEADLINE_MINUTES", 45, low=1, high=1_440
)
LLM_STAGE_DEADLINE_MINUTES = _integer(
    "LLM_STAGE_DEADLINE_MINUTES", 15, low=1, high=1_440
)
# What every event is scored against. It describes the publication, never a reader.
EDITORIAL_BRIEF = _text(
    "EDITORIAL_BRIEF",
    "A daily digest for engineers who build and operate AI systems: models and "
    "releases, inference, training, hardware, agents and tools, open source, research "
    "with practical consequences, and the business and policy news that affects them.",
)
# Empty: the Research section takes any paper. Set: only work in this field, which is
# described to the model in these words.
RESEARCH_FIELD = _text("RESEARCH_FIELD")
# Quoted readers' and authors' comments, word for word.
TAKES_ENABLED = _switch("TAKES_ENABLED", default=False)
# No entry means that no domain is blocked.
LINK_DOMAIN_BLOCKLIST = tuple(
    domain.lower() for domain in _list("LINK_DOMAIN_BLOCKLIST")
)
# The reference of the approval to use a person's session cookie. Empty means there is
# none, and the content command refuses to start with a cookie set.
COOKIE_SOURCES_APPROVED = _text("COOKIE_SOURCES_APPROVED")
# Without both, Reddit sources report that they are not configured.
REDDIT_CLIENT_ID = _text("REDDIT_CLIENT_ID")
REDDIT_CLIENT_SECRET = _text("REDDIT_CLIENT_SECRET")

# The pool of events an edition is made from.
POOL_PER_SECTION = _integer("POOL_PER_SECTION", 100, low=1, high=10_000)
POOL_PER_TOPIC = _integer("POOL_PER_TOPIC", 30, low=0, high=10_000)
POOL_MAX_EVENTS = _integer("POOL_MAX_EVENTS", 600, low=1, high=10_000)
# Events that one source alone reports. One that floods its feed takes no more places.
POOL_EVENTS_PER_SOURCE = 60
POOL_KEYWORDS_MAX = _integer("POOL_KEYWORDS_MAX", 200, low=0, high=10_000)
POOL_KEYWORD_MIN_USERS = _integer("POOL_KEYWORD_MIN_USERS", 5, low=1, high=1_000_000)
# Places inside POOL_MAX_EVENTS kept for keyword matches, and per topic after them.
POOL_KEYWORD_SLOTS = _integer("POOL_KEYWORD_SLOTS", 100, low=0, high=10_000)
POOL_TOPIC_FLOOR = _integer("POOL_TOPIC_FLOOR", 10, low=0, high=10_000)

# The gate an edition passes to be published, and how long one is used and kept.
EDITION_MIN_ENTRIES = _integer("EDITION_MIN_ENTRIES", 20, low=1, high=10_000)
EDITION_MIN_SECTIONS_WITH_ENTRIES = _integer(
    "EDITION_MIN_SECTIONS_WITH_ENTRIES", 3, low=1, high=7
)
# Of the median entry count of the last two days' editions. An edition below it is
# published when the news is few, and refused when the run is at fault.
EDITION_MIN_MEDIAN_RATIO = _decimal("EDITION_MIN_MEDIAN_RATIO", 0.5, low=0, high=1)
EDITION_MAX_SOURCE_FAILURE_RATIO = _decimal(
    "EDITION_MAX_SOURCE_FAILURE_RATIO", 0.3, low=0, high=1
)
EDITION_MAX_SUMMARY_FAILURE_RATIO = _decimal(
    "EDITION_MAX_SUMMARY_FAILURE_RATIO", 0.2, low=0, high=1
)
EDITION_MAX_HEURISTIC_RATIO = _decimal(
    "EDITION_MAX_HEURISTIC_RATIO", 0.5, low=0, high=1
)
EDITION_RETENTION_HOURS = _integer("EDITION_RETENTION_HOURS", 72, low=24, high=8_760)
EDITION_MAX_AGE_HOURS = _integer("EDITION_MAX_AGE_HOURS", 6, low=1, high=168)
EDITION_DEFER_MINUTES = _integer("EDITION_DEFER_MINUTES", 60, low=0, high=1_440)
# After the deferral, the oldest edition that is still sent.
EDITION_FALLBACK_MAX_AGE_HOURS = _integer(
    "EDITION_FALLBACK_MAX_AGE_HOURS", 24, low=1, high=168
)
CANARY_PERCENT = _decimal("CANARY_PERCENT", 1.0, low=0, high=100)
CANARY_HOLD_MINUTES = _integer("CANARY_HOLD_MINUTES", 30, low=0, high=1_440)
CANARY_LEAD_MINUTES = _integer("CANARY_LEAD_MINUTES", 30, low=0, high=1_440)

# Email.
RESEND_API_KEY = _text("RESEND_API_KEY")
EMAIL_PROVIDER_BASE_URL = _text(
    "EMAIL_PROVIDER_BASE_URL", "https://api.resend.com"
).rstrip("/")
EMAIL_FROM_DIGEST = _text("EMAIL_FROM_DIGEST")
EMAIL_FROM_TRANSACTIONAL = _text("EMAIL_FROM_TRANSACTIONAL")
# Messages per second over all workers: what the provider agreed to.
EMAIL_SENDS_PER_SECOND = _decimal("EMAIL_SENDS_PER_SECOND", 50.0, low=0.1, high=10_000)
# Resend counts requests for the whole account, and one mail to log in is one too.
EMAIL_REQUESTS_PER_SECOND = _decimal(
    "EMAIL_REQUESTS_PER_SECOND", 10.0, low=0.1, high=10_000
)
# Slows the digests of a new domain and no login mail. 0 is no limit of its own.
DIGEST_SENDS_PER_SECOND = _decimal("DIGEST_SENDS_PER_SECOND", 0.0, low=0, high=10_000)
TRANSACTIONAL_SHARE = _decimal("TRANSACTIONAL_SHARE", 0.1, low=0.01, high=0.9)
EMAIL_BATCH_MAX_BYTES = _integer(
    "EMAIL_BATCH_MAX_BYTES", 8_000_000, low=100_000, high=40_000_000
)
COMPANY_ADDRESS = _text("COMPANY_ADDRESS")

# Delivery.
DELIVERY_WORKERS = _integer("DELIVERY_WORKERS", 2, low=1, high=1_000)
# 0 switches the cap off.
DELIVERY_DAILY_CAP = _integer("DELIVERY_DAILY_CAP", 0, low=0, high=10_000_000)
DELIVERY_JITTER_MINUTES = _integer("DELIVERY_JITTER_MINUTES", 15, low=1, high=60)
DELIVERY_CUTOFF_HOURS = _integer("DELIVERY_CUTOFF_HOURS", 6, low=1, high=22)
MIN_DELIVERY_GAP_HOURS = _integer("MIN_DELIVERY_GAP_HOURS", 12, low=0, high=22)
MAX_DELIVERY_ATTEMPTS = _integer("MAX_DELIVERY_ATTEMPTS", 5, low=1, high=100)
# The provider may stop an account from 4 % bounces and 0.08 % complaints, so no higher
# value is accepted. Read on 2026-12-28:
# https://resend.com/docs/knowledge-base/account-quotas-and-limits
BOUNCE_PAUSE_RATIO = _decimal("BOUNCE_PAUSE_RATIO", 0.03, low=0.001, high=0.04)
COMPLAINT_PAUSE_RATIO = _decimal(
    "COMPLAINT_PAUSE_RATIO", 0.0006, low=0.0001, high=0.0008
)
SOFT_BOUNCE_LIMIT = _integer("SOFT_BOUNCE_LIMIT", 3, low=1, high=100)
SOFT_BOUNCE_HOLD_DAYS = _integer("SOFT_BOUNCE_HOLD_DAYS", 3, low=1, high=30)

# Keys. In each list the first entry is used for new values and all are accepted.
SECRET_KEYS = _list("SECRET_KEYS")
EMAIL_HMAC_KEYS = _list("EMAIL_HMAC_KEYS")
RESEND_WEBHOOK_SECRETS = _list("RESEND_WEBHOOK_SECRETS")
# No token means that the POST routes of the internal port are off.
OPERATOR_TOKENS = _list("OPERATOR_TOKENS")

# HTTP and accounts.
INTERNAL_PORT = _integer("INTERNAL_PORT", 9090, low=1, high=65_535)
# No entry means that `X-Forwarded-For` is never believed.
TRUSTED_PROXIES = _networks("TRUSTED_PROXIES")
# `*` alone opens sign-up to every domain; it has to be written out.
SIGNUP_ALLOWED_DOMAINS = tuple(
    domain.lower() for domain in _list("SIGNUP_ALLOWED_DOMAINS")
)
# For sign-up, login, login from a browser known to the reader, and unsubscribing, each
# by itself; so are the three limits below.
SIGNUP_MAILS_PER_HOUR = _integer("SIGNUP_MAILS_PER_HOUR", 2_000, low=1, high=1_000_000)
# What one client may ask for in the name of one address.
SIGNUP_MAILS_PER_ADDRESS_PER_HOUR = _integer(
    "SIGNUP_MAILS_PER_ADDRESS_PER_HOUR", 3, low=1, high=100
)
# What all clients together may.
SIGNUP_MAILS_PER_ADDRESS_PER_DAY = _integer(
    "SIGNUP_MAILS_PER_ADDRESS_PER_DAY", 10, low=1, high=1_000
)
# Half of all mail, so that one client cannot use it up. A company that signs up from
# one address faster than this needs both raised.
SIGNUP_ADDRESSES_PER_IP_PER_HOUR = _integer(
    "SIGNUP_ADDRESSES_PER_IP_PER_HOUR", 1_000, low=1, high=1_000_000
)
# A whole company can share one address behind NAT.
SIGNUP_REQUESTS_PER_IP_PER_HOUR = _integer(
    "SIGNUP_REQUESTS_PER_IP_PER_HOUR", 10_000, low=1, high=10_000_000
)
# Login through the identity provider of the company. Empty means that readers sign up
# and log in by mail. The issuer is compared letter by letter, so nothing is cut off.
OIDC_ISSUER = _text("OIDC_ISSUER")
OIDC_CLIENT_ID = _text("OIDC_CLIENT_ID")
OIDC_CLIENT_SECRET = _text("OIDC_CLIENT_SECRET")
# The operator says that at the provider only administrators write addresses. Without it
# the provider has to vouch for each address.
OIDC_TRUST_EMAIL = _switch("OIDC_TRUST_EMAIL", default=False)
# The host of OIDC_ISSUER, and no other, may have an address inside the network.
OIDC_ALLOW_PRIVATE_ADDRESS = _switch("OIDC_ALLOW_PRIVATE_ADDRESS", default=False)
# Certificates to believe besides the public ones. Empty means the public ones alone.
OIDC_CA_FILE = _text("OIDC_CA_FILE")
SUPPORT_EMAIL = _text("SUPPORT_EMAIL")
PRIVACY_URL = _text("PRIVACY_URL")
DEFAULT_TIMEZONE = _text("DEFAULT_TIMEZONE", "UTC")
DEFAULT_DELIVERY_HOUR = _integer("DEFAULT_DELIVERY_HOUR", 8, low=0, high=23)

MIGRATIONS_DIRECTORY = Path(__file__).resolve().parent.parent / "migrations"

MAX_ITEMS_PER_SOURCE = 40
SOURCE_FETCH_CONCURRENCY = 8
SOURCE_FETCH_TIMEOUT_SECONDS = 15.0
# Whole-source deadline: an adapter making several requests stops after this.
SOURCE_DEADLINE_SECONDS = 120.0
MAX_RESPONSE_BYTES = 10_000_000
# Each source is read by a process of its own with these limits. Eight of them at their
# limit fit into the 6 GB of the container beside the content run, which has not loaded
# its model yet. A usual source takes 60 MB and about a second of processor time.
SOURCE_PROCESS_MEMORY_BYTES = 512 * 1024 * 1024
SOURCE_PROCESS_CPU_SECONDS = 40
SOURCE_PROCESS_OUTPUT_BYTES = 4_000_000
# The share of one item in that, for an answer that would be larger. What is taken off
# is for the frame around the items.
SOURCE_ITEM_BYTES = SOURCE_PROCESS_OUTPUT_BYTES // MAX_ITEMS_PER_SOURCE - 1_000
# Chromium is several processes, each with these limits, so few run at a time.
BROWSER_PROCESS_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
BROWSER_PROCESS_CPU_SECONDS = 90
BROWSER_CONCURRENCY = 2
# How long a source is left alone that broke one of the limits.
SOURCE_QUARANTINE_HOURS = 6
# How far back its last two reads are looked for; more than a rest and two runs.
SOURCE_READS_HOURS = 24
# A source whose newest item is older is reported, though it answers as it should.
SOURCE_STALE_DAYS = 60
# Pages read for the articles of an official source that its feed only names.
SOURCE_PAGES_PER_RUN = 10
SOURCE_PAGES_SECONDS = 60.0
SOURCE_PAGE_TIMEOUT_SECONDS = 5.0
# The addresses a source is told it has had already.
SOURCE_KNOWN_ADDRESSES = 1_000
# All that the environment of such a process holds, but for the credentials of its own
# site where that has any.
SOURCE_PROCESS_ENVIRONMENT = {
    name: os.environ[name]
    for name in (
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "TZ",
        "LOG_LEVEL",
        "PLAYWRIGHT_BROWSERS_PATH",
    )
    if name in os.environ
}
EVENT_WINDOW_HOURS = 72
# An event takes new items for this long after it was created; later reports start a
# new event that the thread stage links to the story, instead of one event growing for
# days under its first headline.
EVENT_OPEN_HOURS = 36
# How far back a headline counts as already sent, and the window the editor checks.
REPEAT_LOOKBACK_DAYS = 7
THREAD_INACTIVE_DAYS = 7
# Calibrated on 374 real items embedded with BAAI/bge-m3: reports of one event from
# different sources score 0.72 to 0.87, while two posts of one source or two papers
# below 0.80 are nearly always separate events. Re-calibrate when the model changes.
EVENT_SIMILARITY_THRESHOLD = 0.72
SAME_ORIGIN_SIMILARITY_THRESHOLD = 0.80
# Provisional: one day of data cannot show how coverage drifts across days.
THREAD_SIMILARITY_THRESHOLD = 0.72
DUPLICATE_SIMILARITY_THRESHOLD = 0.95
INDIVIDUAL_VOICE_MIN_SHARE = 0.3
# The part of a digest that one section, one leading source, and forums alone may take.
# What is beyond it fills only places that nothing else takes. A section that the reader
# asks for more of may take more.
DIGEST_SECTION_SHARE = 0.3
DIGEST_SOURCE_SHARE = 0.12
DIGEST_COMMUNITY_SHARE = 0.2
# What an entry has to matter to the reader: the judgement of the model, moved by the
# reader's words and weights. The scale given to the model puts news above it.
MIN_READER_RELEVANCE = 0.3
# Tracing a Chinese article back to what it was translated from: the linked pages read
# per article, the articles tried per event, and the steps followed along a chain (a
# translation of a report of an announcement is two steps).
ORIGINAL_MAX_LINKS = 8
ORIGINAL_ARTICLES_PER_EVENT = 2
ORIGINAL_MAX_STEPS = 2
ORIGINAL_LOOKUP_CONCURRENCY = 2
ORIGINAL_FETCH_TIMEOUT_SECONDS = 10.0
# For the process that reads the pages one article links to, its start included.
ORIGINAL_PAGES_SECONDS = 45.0
# What one linked page may take of the answer of its process, so that a page that is
# built to be large costs the others nothing. The rest is for the addresses asked for.
ORIGINAL_PAGE_BYTES = SOURCE_PROCESS_OUTPUT_BYTES // ORIGINAL_MAX_LINKS - 20_000
# Recommendation score: relevance x source weight x the factors below.
TOPIC_WEIGHT_STEP = 0.15
SOURCE_WEIGHT_STEP_UP = 0.1
SOURCE_WEIGHT_STEP_DOWN = 0.15
TOPIC_WEIGHT_QUIZ_STEP = 0.3
TOPIC_WEIGHT_MIN = 0.4
TOPIC_WEIGHT_MAX = 1.6
COVERAGE_BOOST_PER_SOURCE = 0.15
COVERAGE_BOOST_MAX_SOURCES = 4
FRESHNESS_HALF_LIFE_HOURS = 48.0
THIN_CONTENT_CHARACTERS = 200
THIN_CONTENT_FACTOR = 0.4
# Events this close to one already chosen repeat a story; they are held back.
REDUNDANCY_SIMILARITY_THRESHOLD = 0.66
# Stories with their summary, and all stories. In the long digest the rest is what
# brings each section to its number, not what scores best.
DIGEST_TOP_STORIES = {"brief": 5, "balanced": 8, "deep": 12}
DIGEST_MAX_STORIES = {"brief": 15, "balanced": 28, "deep": 70}
DIGEST_LONG_PER_SECTION = 10
# What a section should at least hold in a digest of this length; the count of thin
# sections compares with it.
DIGEST_PER_SECTION = {"brief": 1, "balanced": 1, "deep": DIGEST_LONG_PER_SECTION}
# The model is asked whether later reports continue a story when this many sources have
# them. Without its answer they do when more have them, so many hours later.
TURN_MIN_SOURCES = 2
FOLLOW_UP_MIN_SOURCES = 3
FOLLOW_UP_AFTER_HOURS = 12
# A turn comes as a burst, and echoes trickle: so many sources within these hours.
FOLLOW_UP_BURST_HOURS = 6
# Each question is a call of some 500 tokens, and is asked once.
TURN_QUESTIONS_PER_STAGE = 40
TURN_CONCURRENCY = 5
SUMMARY_CONCURRENCY = 5
RANK_CONCURRENCY = 4
# Events whose low scores are doubted in one run. At a first start two thirds of some
# 2,400 can be; the rest are asked about again in the runs after it.
RANK_DOUBTED_PER_STAGE = 300
# A story already sent comes back only with this many new items, or a new report from a
# primary source or the media.
FOLLOW_UP_MIN_NEW_ITEMS = 2
# Events scoring below this are off-topic (for example unrelated front-page stories).
MIN_RECOMMENDATION_SCORE = 0.05
FEEDBACK_TOKEN_DAYS = 14
# Says what the service is; a site that wants it to stop can tell it by this name.
USER_AGENT = f"ai-infra-daily/{VERSION} (news digest; contact via repository)"

# What a command cannot start without.
REQUIRED: dict[Command, tuple[str, ...]] = {
    "migrate": ("DATABASE_URL",),
    "serve": (
        "DATABASE_URL",
        "SECRET_KEYS",
        "EMAIL_HMAC_KEYS",
        "RESEND_WEBHOOK_SECRETS",
        "PUBLIC_BASE_URL",
        "SIGNUP_ALLOWED_DOMAINS",
        "SUPPORT_EMAIL",
        "PRIVACY_URL",
    ),
    "deliver": (
        "DATABASE_URL",
        "SECRET_KEYS",
        "EMAIL_HMAC_KEYS",
        "RESEND_API_KEY",
        "EMAIL_FROM_DIGEST",
        "EMAIL_FROM_TRANSACTIONAL",
        "SUPPORT_EMAIL",
        "PUBLIC_BASE_URL",
        "COMPANY_ADDRESS",
    ),
    "content": (
        "DATABASE_URL",
        "LLM_API_KEY",
        "LLM_BASE_URL",
        "LLM_MODEL",
        "EMBEDDING_MODEL",
    ),
    "maintain": ("DATABASE_URL",),
    "admin": ("DATABASE_URL",),
    "import-legacy": ("DATABASE_URL", "EMAIL_HMAC_KEYS", "PUBLIC_BASE_URL"),
}
_DATABASE_POOL = ("DATABASE_POOL_MIN", "DATABASE_POOL_MAX")
# What a command reads when it is set and has a default for when it is not.
OPTIONAL: dict[Command, tuple[str, ...]] = {
    "migrate": ("LOG_LEVEL",),
    "serve": (
        "LOG_LEVEL",
        *_DATABASE_POOL,
        "API_HOST",
        "API_PORT",
        "INTERNAL_PORT",
        "OPERATOR_TOKENS",
        "TRUSTED_PROXIES",
        "SIGNUP_MAILS_PER_HOUR",
        "SIGNUP_MAILS_PER_ADDRESS_PER_HOUR",
        "SIGNUP_MAILS_PER_ADDRESS_PER_DAY",
        "SIGNUP_ADDRESSES_PER_IP_PER_HOUR",
        "SIGNUP_REQUESTS_PER_IP_PER_HOUR",
        "SOFT_BOUNCE_LIMIT",
        "SOFT_BOUNCE_HOLD_DAYS",
        "DEFAULT_TIMEZONE",
        "DEFAULT_DELIVERY_HOUR",
        "OIDC_ISSUER",
        "OIDC_CLIENT_ID",
        "OIDC_CLIENT_SECRET",
        "OIDC_TRUST_EMAIL",
        "OIDC_ALLOW_PRIVATE_ADDRESS",
        "OIDC_CA_FILE",
    ),
    "deliver": (
        "LOG_LEVEL",
        *_DATABASE_POOL,
        "DATABASE_REPLICATION",
        "INTERNAL_PORT",
        "EMAIL_PROVIDER_BASE_URL",
        "EMAIL_SENDS_PER_SECOND",
        "EMAIL_REQUESTS_PER_SECOND",
        "DIGEST_SENDS_PER_SECOND",
        "TRANSACTIONAL_SHARE",
        "EMAIL_BATCH_MAX_BYTES",
        "DELIVERY_WORKERS",
        "DELIVERY_DAILY_CAP",
        "DELIVERY_JITTER_MINUTES",
        "DELIVERY_CUTOFF_HOURS",
        "MIN_DELIVERY_GAP_HOURS",
        "MAX_DELIVERY_ATTEMPTS",
        "BOUNCE_PAUSE_RATIO",
        "COMPLAINT_PAUSE_RATIO",
        "CANARY_PERCENT",
        "CANARY_LEAD_MINUTES",
        "EDITION_MAX_AGE_HOURS",
        "EDITION_DEFER_MINUTES",
        "EDITION_FALLBACK_MAX_AGE_HOURS",
        "LINK_DOMAIN_BLOCKLIST",
    ),
    "content": (
        "LOG_LEVEL",
        *_DATABASE_POOL,
        "LLM_DAILY_TOKEN_BUDGET",
        "CONTENT_RUN_DEADLINE_MINUTES",
        "LLM_STAGE_DEADLINE_MINUTES",
        "EDITORIAL_BRIEF",
        "RESEARCH_FIELD",
        "TAKES_ENABLED",
        "LINK_DOMAIN_BLOCKLIST",
        "COOKIE_SOURCES_APPROVED",
        "XIAOHONGSHU_COOKIE",
        "X_COOKIE",
        "REDDIT_CLIENT_ID",
        "REDDIT_CLIENT_SECRET",
        "POOL_PER_SECTION",
        "POOL_PER_TOPIC",
        "POOL_MAX_EVENTS",
        "POOL_KEYWORDS_MAX",
        "POOL_KEYWORD_SLOTS",
        "POOL_TOPIC_FLOOR",
        "EDITION_MIN_ENTRIES",
        "EDITION_MIN_SECTIONS_WITH_ENTRIES",
        "EDITION_MIN_MEDIAN_RATIO",
        "EDITION_MAX_SOURCE_FAILURE_RATIO",
        "EDITION_MAX_SUMMARY_FAILURE_RATIO",
        "EDITION_MAX_HEURISTIC_RATIO",
        "CANARY_HOLD_MINUTES",
    ),
    "maintain": (
        "LOG_LEVEL",
        *_DATABASE_POOL,
        "EDITION_RETENTION_HOURS",
        "POOL_KEYWORDS_MAX",
        "POOL_KEYWORD_MIN_USERS",
    ),
    # The keys: to find the suppression of an address.
    "admin": (
        "LOG_LEVEL",
        *_DATABASE_POOL,
        "DATABASE_REPLICATION",
        "EMAIL_HMAC_KEYS",
    ),
    "import-legacy": (
        "LOG_LEVEL",
        *_DATABASE_POOL,
        "DATABASE_REPLICATION",
        "DEFAULT_TIMEZONE",
        "DEFAULT_DELIVERY_HOUR",
        "OIDC_ISSUER",
    ),
}


def _is_loopback(url: str) -> bool:
    return urlsplit(url).hostname in LOOPBACK_HOSTS


def _is_url(url: str) -> bool:
    try:
        parts = urlsplit(url)

        return parts.hostname is not None and parts.port != 0
    except ValueError:
        # NOTE: urlsplit raises on a malformed host or port and has no other form.
        return False


def _url_problems(name: str, url: str, *, loopback_allowed: bool) -> list[str]:
    if url == "":
        return []

    if not _is_url(url):
        return [f"{name} must be an https address"]

    if url.startswith("https://"):
        return []

    # NOTE: Plain HTTP to this machine carries nothing over a network. The smoke test
    # and the load test reach the fake provider that way.
    if loopback_allowed and url.startswith("http://") and _is_loopback(url):
        return []

    return [f"{name} must be an https address"]


def _secret_problems(name: str, secrets: Sequence[str]) -> list[str]:
    problems: list[str] = []

    if any(len(s) < MIN_SECRET_LENGTH or len(set(s)) < 8 for s in secrets):
        problems.append(
            f"{name} has a weak entry: each needs at least {MIN_SECRET_LENGTH} "
            "characters and 8 different ones (`openssl rand -hex 32`)"
        )

    if len(set(secrets)) != len(secrets):
        problems.append(f"{name} has the same entry twice")

    return problems


def domain_of(sender: str) -> str:
    return parseaddr(sender)[1].rpartition("@")[2].lower()


def _pool_problems() -> list[str]:
    if DATABASE_POOL_MIN > DATABASE_POOL_MAX:
        return ["DATABASE_POOL_MIN must not be above DATABASE_POOL_MAX"]

    return []


def _database_problems() -> list[str]:
    if DATABASE_URL == "":
        return []

    if not DATABASE_URL.startswith(("postgresql://", "postgres://")):
        return ["DATABASE_URL must start with postgresql://"]

    try:
        options = parse_qs(urlsplit(DATABASE_URL).query)
    except ValueError:
        # NOTE: As in `_is_url`; an address without a host is a socket of this machine.
        return ["DATABASE_URL is not an address"]

    return _certificate_problems(options)


def _certificate_problems(options: Mapping[str, list[str]]) -> list[str]:
    """The client would find out at its first connection, after the check has passed."""

    if options.get("sslmode", [""])[-1] not in {"verify-ca", "verify-full"}:
        return []

    path = options.get("sslrootcert", [""])[-1]

    if path == "":
        return ["DATABASE_URL has sslmode=verify-full and needs sslrootcert=<file>"]

    try:
        ssl.create_default_context(cafile=path)
    except OSError:
        # NOTE: Of a file that is missing, and by its kind of one without a certificate.
        return ["DATABASE_URL names a file in sslrootcert that has no certificate"]

    return []


def _key_problems() -> list[str]:
    problems = [
        *_secret_problems("SECRET_KEYS", SECRET_KEYS),
        *_secret_problems("EMAIL_HMAC_KEYS", EMAIL_HMAC_KEYS),
    ]

    if set(SECRET_KEYS) & set(EMAIL_HMAC_KEYS):
        problems.append("SECRET_KEYS and EMAIL_HMAC_KEYS must not share an entry")

    return problems


def _default_problems() -> list[str]:
    if DEFAULT_TIMEZONE in zoneinfo.available_timezones():
        return []

    return ["DEFAULT_TIMEZONE is not a known timezone"]


def _signup_problems() -> list[str]:
    if SIGNUP_ALLOWED_DOMAINS in {(), ("*",)}:
        return []

    if all(_DOMAIN.fullmatch(domain) for domain in SIGNUP_ALLOWED_DOMAINS):
        return []

    return ["SIGNUP_ALLOWED_DOMAINS must be a list of domains, or * alone"]


def _is_certificate_file(path: str) -> bool:
    try:
        ssl.create_default_context(cafile=path)
    except OSError:
        # NOTE: The ssl module has no way to look at a file that does not raise.
        return False

    return True


def uses_oidc() -> bool:
    """Whether readers log in at the identity provider and not by mail."""

    return OIDC_ISSUER != ""


def _oidc_problems() -> list[str]:
    if OIDC_ISSUER == "":
        # NOTE: A secret alone is no sign of a mistake: it stays in its store while the
        # login is switched off. A misspelt issuer must not open the login by mail.
        return (
            []
            if OIDC_CLIENT_ID == ""
            else ["OIDC_ISSUER must be set when OIDC_CLIENT_ID is"]
        )

    problems = [
        *(
            f"{name} must be set when OIDC_ISSUER is"
            for name, value in (
                ("OIDC_CLIENT_ID", OIDC_CLIENT_ID),
                ("OIDC_CLIENT_SECRET", OIDC_CLIENT_SECRET),
            )
            if value == ""
        ),
        *_url_problems("OIDC_ISSUER", OIDC_ISSUER, loopback_allowed=True),
    ]

    if OIDC_CLIENT_SECRET != "":  # nosec B105
        problems.extend(_secret_problems("OIDC_CLIENT_SECRET", (OIDC_CLIENT_SECRET,)))

    if any(mark in OIDC_ISSUER for mark in "?#@"):
        problems.append("OIDC_ISSUER must have no query, fragment or user name")

    # NOTE: These addresses of Microsoft stand for every company that uses Entra ID.
    if any(name in OIDC_ISSUER.lower() for name in _SHARED_TENANTS):
        problems.append("OIDC_ISSUER must name one tenant by its id")

    if OIDC_CA_FILE != "" and not _is_certificate_file(OIDC_CA_FILE):
        problems.append("OIDC_CA_FILE is not a file with certificates")

    return problems


def _serve_problems() -> list[str]:
    problems = [
        *_key_problems(),
        *_secret_problems("OPERATOR_TOKENS", OPERATOR_TOKENS),
        *_secret_problems("RESEND_WEBHOOK_SECRETS", RESEND_WEBHOOK_SECRETS),
        *_url_problems("PUBLIC_BASE_URL", PUBLIC_BASE_URL, loopback_allowed=True),
        *_url_problems("PRIVACY_URL", PRIVACY_URL, loopback_allowed=True),
        *_signup_problems(),
        *_default_problems(),
        *_oidc_problems(),
    ]

    if len(OPERATOR_TOKENS) > 2:
        problems.append("OPERATOR_TOKENS must have at most two entries")

    if API_PORT == INTERNAL_PORT:
        problems.append("INTERNAL_PORT must differ from API_PORT")

    return problems


def _reply_problems() -> list[str]:
    if SUPPORT_EMAIL == "" or _DOMAIN.fullmatch(domain_of(SUPPORT_EMAIL)) is not None:
        return []

    # NOTE: The provider would refuse every mail for it, and no address of a reader.
    return ["SUPPORT_EMAIL must be an address, since the mails name it for answers"]


def _sender_problems() -> list[str]:
    senders = {
        "EMAIL_FROM_DIGEST": EMAIL_FROM_DIGEST,
        "EMAIL_FROM_TRANSACTIONAL": EMAIL_FROM_TRANSACTIONAL,
    }

    problems = [
        f"{name} must be an address, or a name with an address in angle brackets"
        for name, sender in senders.items()
        if sender != "" and _DOMAIN.fullmatch(domain_of(sender)) is None
    ]

    if problems or "" in senders.values():
        return problems

    # NOTE: Mail providers judge a sending domain as a whole, so complaints about the
    # digest must not stop the login mails.
    if domain_of(EMAIL_FROM_DIGEST) == domain_of(EMAIL_FROM_TRANSACTIONAL):
        return [
            "EMAIL_FROM_TRANSACTIONAL must use another subdomain than EMAIL_FROM_DIGEST"
        ]

    return []


def _deliver_problems() -> list[str]:
    problems = [
        *_key_problems(),
        *_sender_problems(),
        *_reply_problems(),
        *_url_problems("PUBLIC_BASE_URL", PUBLIC_BASE_URL, loopback_allowed=True),
        *_url_problems(
            "EMAIL_PROVIDER_BASE_URL", EMAIL_PROVIDER_BASE_URL, loopback_allowed=True
        ),
    ]

    largest_gap = 24 - DELIVERY_CUTOFF_HOURS - 1

    # NOTE: A digest sent at the end of one day's window must not cost the reader the
    # next day's.
    if largest_gap < MIN_DELIVERY_GAP_HOURS:
        problems.append(
            f"MIN_DELIVERY_GAP_HOURS must be at most {largest_gap} "
            "(24 - DELIVERY_CUTOFF_HOURS - 1)"
        )

    if DELIVERY_CUTOFF_HOURS * 60 <= EDITION_DEFER_MINUTES:
        problems.append("EDITION_DEFER_MINUTES must be below DELIVERY_CUTOFF_HOURS")

    if EDITION_FALLBACK_MAX_AGE_HOURS < EDITION_MAX_AGE_HOURS:
        problems.append(
            "EDITION_FALLBACK_MAX_AGE_HOURS must not be below EDITION_MAX_AGE_HOURS"
        )

    return problems


def _content_problems() -> list[str]:
    problems = _url_problems("LLM_BASE_URL", LLM_BASE_URL, loopback_allowed=True)

    if (XIAOHONGSHU_COOKIE or X_COOKIE) and COOKIE_SOURCES_APPROVED == "":
        problems.append(
            "COOKIE_SOURCES_APPROVED must name the approval when a cookie is set"
        )

    if bool(REDDIT_CLIENT_ID) != bool(REDDIT_CLIENT_SECRET):
        problems.append("REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET go together")

    if CONTENT_RUN_DEADLINE_MINUTES < LLM_STAGE_DEADLINE_MINUTES:
        problems.append(
            "LLM_STAGE_DEADLINE_MINUTES must not be above CONTENT_RUN_DEADLINE_MINUTES"
        )

    if POOL_MAX_EVENTS < POOL_KEYWORD_SLOTS:
        problems.append("POOL_KEYWORD_SLOTS must not be above POOL_MAX_EVENTS")

    if POOL_MAX_EVENTS < EDITION_MIN_ENTRIES:
        problems.append("EDITION_MIN_ENTRIES must not be above POOL_MAX_EVENTS")

    return problems


def _combination_problems(command: Command) -> list[str]:
    match command:
        case "serve":
            return [*_database_problems(), *_pool_problems(), *_serve_problems()]
        case "deliver":
            return [*_database_problems(), *_pool_problems(), *_deliver_problems()]
        case "content":
            return [*_database_problems(), *_pool_problems(), *_content_problems()]
        case "import-legacy":
            return [
                *_database_problems(),
                *_pool_problems(),
                *_secret_problems("EMAIL_HMAC_KEYS", EMAIL_HMAC_KEYS),
                *_url_problems(
                    "PUBLIC_BASE_URL", PUBLIC_BASE_URL, loopback_allowed=True
                ),
                *_default_problems(),
            ]
        case "migrate":
            return _database_problems()
        case _:
            return [*_database_problems(), *_pool_problems()]


def require(command: Command) -> tuple[str, ...]:
    """What keeps `command` from starting, one line each; none means it can start. A
    line names settings and never quotes a value, since many of them are secrets."""

    used = (*REQUIRED[command], *OPTIONAL[command])
    missing = [name for name in REQUIRED[command] if globals()[name] in ("", ())]
    # The word that `deploy/k8s/secrets.example.yaml` has for every secret.
    unfilled = [name for name in used if "placeholder" in str(globals()[name]).lower()]

    return (
        *(f"{name} is not set" for name in missing),
        *(f"{name} still holds a placeholder" for name in unfilled),
        *(f"{name} {_INVALID[name]}" for name in used if name in _INVALID),
        *_combination_problems(command),
    )
