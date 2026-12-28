from datetime import datetime
from enum import StrEnum
from typing import Annotated
from typing import Literal

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field


class Language(StrEnum):
    EN = "en"
    ZH = "zh"
    OTHER = "other"


class ReaderLanguage(StrEnum):
    """What the service itself can say to a reader. Stories keep the language they were
    written in."""

    EN = "en"
    ZH = "zh"


class SourceCategory(StrEnum):
    MEDIA = "media"
    VENDOR = "vendor"
    AUTHOR = "author"
    COMMUNITY = "community"
    PAPER = "paper"


class ItemKind(StrEnum):
    """How an item relates to a story; drives ordering inside an event (FR3.2)."""

    PRIMARY = "primary"
    MEDIA = "media"
    COMMENTARY = "commentary"
    DISCUSSION = "discussion"


class DigestSection(StrEnum):
    """Categories of the digest, in the order the email shows them."""

    MODELS = "models"
    RESEARCH = "research"
    INFRASTRUCTURE = "infrastructure"
    AGENTS = "agents"
    BUSINESS = "business"
    POLICY = "policy"
    OTHER = "other"


class DigestStyle(StrEnum):
    BRIEF = "brief"
    BALANCED = "balanced"
    DEEP = "deep"


class PairRelation(StrEnum):
    """Of two events that are alike; one mail shows one of them in any case."""

    SIMILAR = "similar"
    # Who has had one has had the other.
    REPEAT = "repeat"
    # The second is news to who had the first, and not the other way round.
    CONTINUED = "continued"


class StoryTier(StrEnum):
    """How much room a story gets in one reader's digest."""

    # With its summary.
    TOP = "top"
    # A headline and where it leads.
    BRIEF = "brief"


class FeedbackSignal(StrEnum):
    MORE_LIKE_THIS = "more_like_this"
    LESS_LIKE_THIS = "less_like_this"
    MUTE_SOURCE = "mute_source"


class Topic(StrEnum):
    """Fixed taxonomy every event is tagged with; a reader's taste is a weight per
    topic, learned from feedback and quiz answers."""

    MODELS = "models"
    INFERENCE = "inference"
    HARDWARE = "hardware"
    TRAINING = "training"
    AGENTS = "agents"
    TOOLING = "tooling"
    RESEARCH = "research"
    OPEN_SOURCE = "open_source"
    POLICY = "policy"
    BUSINESS = "business"
    PRODUCTS = "products"


class QuizQuestion(StrEnum):
    TOPICS = "topics"
    FEWER_TOPICS = "fewer_topics"
    LENGTH = "length"


# One range for every way a source weight can change: a link in an email, the pages and
# the API.
SOURCE_WEIGHT_MIN = 0.2
SOURCE_WEIGHT_MAX = 2.0


class Model(BaseModel):
    # NOTE: An error would otherwise quote the value, and with it an address or a link.
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class RssConfig(Model):
    kind: Literal["rss"] = "rss"
    url: str


class HackerNewsConfig(Model):
    kind: Literal["hn"] = "hn"
    mode: Literal["front", "search"]
    query: str | None = None
    min_points: int = Field(ge=0)
    comment_limit: int = Field(ge=0)


class RedditConfig(Model):
    kind: Literal["reddit"] = "reddit"
    subreddit: str
    sort: Literal["hot", "top", "new"]
    limit: int = Field(ge=1, le=100)


class BlueskyConfig(Model):
    kind: Literal["bluesky"] = "bluesky"
    mode: Literal["author", "feed"]
    handle: str | None = None
    feed_uri: str | None = None


class YoutubeConfig(Model):
    kind: Literal["youtube"] = "youtube"
    channel_id: str


class XiaohongshuConfig(Model):
    kind: Literal["xiaohongshu"] = "xiaohongshu"
    mode: Literal["following", "user"]
    user_id: str | None = None
    comment_limit: int = Field(ge=0)


class XConfig(Model):
    kind: Literal["x"] = "x"
    mode: Literal["home", "user"]
    handle: str | None = None


class SitemapConfig(Model):
    """The list of its pages that a site keeps for search engines, for a publisher that
    has no feed. Only pages whose address starts with `prefix` are read."""

    kind: Literal["sitemap"] = "sitemap"
    url: str
    prefix: str = Field(min_length=1)


type SourceConfig = Annotated[
    RssConfig
    | HackerNewsConfig
    | RedditConfig
    | BlueskyConfig
    | YoutubeConfig
    | XiaohongshuConfig
    | XConfig
    | SitemapConfig,
    Field(discriminator="kind"),
]

type SourceKind = Literal[
    "rss", "hn", "reddit", "bluesky", "youtube", "xiaohongshu", "x", "sitemap"
]


class Source(Model):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: SourceCategory
    language: Language
    enabled: bool
    weight: float = Field(ge=SOURCE_WEIGHT_MIN, le=SOURCE_WEIGHT_MAX)
    config: SourceConfig
    # Where an operator noted that the terms of use allow this.
    terms_reference: str | None = None

    @property
    def kind(self) -> SourceKind:
        return self.config.kind


class Engagement(Model):
    likes: int | None = None
    comments: int | None = None
    score: int | None = None
    shares: int | None = None


class Comment(Model):
    id: str = Field(min_length=1)
    author: str | None = None
    text: str = Field(min_length=1)
    score: int | None = None
    url: str | None = None


class SourceItem(Model):
    """A normalised piece of content. `canonical_url` is the address of what it is
    about and `url` where a reader is sent; they differ for a discussion. `id` stands
    for the two of who said it and `canonical_url`, so several items can share one
    address (`app/sources/normalise.py`)."""

    id: str = Field(min_length=64, max_length=64)
    source_id: str = Field(min_length=1)
    kind: ItemKind
    url: str
    canonical_url: str
    title: str = Field(min_length=1)
    author: str | None = None
    language: Language
    published_at: datetime
    text: str
    engagement: Engagement | None = None
    comments: tuple[Comment, ...] = ()
    tags: tuple[str, ...] = ()


class StoredItem(SourceItem):
    first_seen_at: datetime
    event_id: str | None


class Event(Model):
    id: str
    thread_id: str | None
    title: str
    created_at: datetime
    updated_at: datetime
    centroid_item_id: str | None


class Thread(Model):
    id: str
    title: str
    first_seen_at: datetime
    last_seen_at: datetime
    day_count: int


class EventWithItems(Event):
    items: tuple[StoredItem, ...]


class EventScore(Model):
    """The model's judgement of one event, kept until the event or the interest profile
    changes (`signature`)."""

    relevance: float
    rationale: str
    topics: tuple[Topic, ...]
    signature: str


class RankedEvent(EventWithItems):
    relevance_score: float
    rationale: str
    topics: tuple[Topic, ...] = ()


class DigestEventPlacement(Model):
    event: RankedEvent
    section: DigestSection
    item_ids: tuple[str, ...]


class TakeView(Model):
    """A comment quoted word for word, in its own language."""

    quote: str = Field(min_length=1)
    language: Language
    author: str
    url: str
    stance: str = ""


class EntryView(Model):
    """One story as every reader sees it. The content run writes it to
    `edition_entries.view_json`; delivery cleans every field again and makes the mail.
    There is no markup in it."""

    title: str = Field(min_length=1)
    summary: str
    language: Language
    url: str | None
    # The host of `url`, in ASCII.
    domain: str | None
    # From 1: the day of the story that this is.
    day_number: int = Field(default=1, ge=1)
    takes: tuple[TakeView, ...] = ()


class SourceHealth(Model):
    source_id: str
    name: str
    ok: bool
    error: str | None
    item_count: int


class Interests(Model):
    topics: tuple[str, ...] = ()
    keywords_include: tuple[str, ...] = ()
    keywords_exclude: tuple[str, ...] = ()
    blocked_sources: tuple[str, ...] = ()
    # A missing topic counts as 1.0; above favours it, below holds it back.
    topic_weights: dict[Topic, float] = Field(default_factory=dict)
