-- The schema of version 4.0 for SQLite, which only the tests use. The same tables,
-- columns and keys exist for PostgreSQL in `migrations/postgres`, where the comments on
-- them are, and a test compares the two. `app_now()` and `app_now_plus(seconds)` are
-- registered by the adapter.

CREATE TABLE sources (
  id TEXT NOT NULL PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL
    CHECK (kind IN ('rss', 'hn', 'reddit', 'bluesky', 'youtube', 'xiaohongshu', 'x',
      'sitemap')),
  category TEXT NOT NULL
    CHECK (category IN ('media', 'vendor', 'author', 'community', 'paper')),
  language TEXT NOT NULL CHECK (language IN ('en', 'zh', 'other')),
  enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
  weight REAL NOT NULL DEFAULT 1.0,
  config_json TEXT NOT NULL,
  terms_reference TEXT,
  -- What the source broke until then does not count against it any more.
  forgiven_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE source_runs (
  id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL REFERENCES sources (id),
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL,
  ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
  error TEXT,
  detail TEXT,
  item_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX source_runs_source_started ON source_runs (source_id, started_at);

CREATE TABLE threads (
  id TEXT NOT NULL PRIMARY KEY,
  title TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  day_count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX threads_last_seen ON threads (last_seen_at);

CREATE TABLE events (
  id TEXT NOT NULL PRIMARY KEY,
  thread_id TEXT REFERENCES threads (id),
  title TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  centroid_item_id TEXT,
  score_json TEXT
);
CREATE INDEX events_updated ON events (updated_at);
CREATE INDEX events_thread ON events (thread_id);

CREATE TABLE items (
  id TEXT NOT NULL PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources (id),
  kind TEXT NOT NULL
    CHECK (kind IN ('primary', 'media', 'commentary', 'discussion')),
  url TEXT NOT NULL,
  canonical_url TEXT NOT NULL,
  title TEXT NOT NULL,
  author TEXT,
  language TEXT NOT NULL CHECK (language IN ('en', 'zh', 'other')),
  published_at TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  text TEXT NOT NULL,
  engagement_json TEXT,
  comments_json TEXT NOT NULL DEFAULT '[]',
  tags_json TEXT NOT NULL DEFAULT '[]',
  embedding BLOB,
  event_id TEXT REFERENCES events (id)
);
CREATE INDEX items_published ON items (published_at);
CREATE INDEX items_address ON items (canonical_url);
CREATE INDEX items_event ON items (event_id);
CREATE INDEX items_source ON items (source_id, published_at);

CREATE TABLE event_summaries (
  event_id TEXT NOT NULL REFERENCES events (id) ON DELETE CASCADE,
  signature TEXT NOT NULL,
  headline TEXT NOT NULL,
  summary TEXT NOT NULL,
  language TEXT NOT NULL CHECK (language IN ('en', 'zh', 'other')),
  payload_json TEXT NOT NULL,
  item_ids_json TEXT NOT NULL,
  item_kinds_json TEXT NOT NULL,
  topics_json TEXT NOT NULL,
  title_key TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (event_id, signature)
);

-- What an operator took out of every digest. The mark lives as long as the event, so it
-- outlives the editions, and the event cannot come back without it.
CREATE TABLE withdrawn_events (
  event_id TEXT NOT NULL REFERENCES events (id) ON DELETE CASCADE,
  -- The event the operator named; its own id for that one. An event that shared entries
  -- with two named events has a row for each, and is out until both are undone.
  withdrawn_with TEXT NOT NULL,
  withdrawn_at TEXT NOT NULL,
  PRIMARY KEY (event_id, withdrawn_with)
);

-- What the model said of two events that are alike: whether the later one is news to who
-- had the earlier one. A row with one event twice is about what that event had gained.
CREATE TABLE story_verdicts (
  later_id TEXT NOT NULL REFERENCES events (id) ON DELETE CASCADE,
  earlier_id TEXT NOT NULL REFERENCES events (id) ON DELETE CASCADE,
  is_new INTEGER NOT NULL CHECK (is_new IN (0, 1)),
  judged_at TEXT NOT NULL,
  -- The reports whose titles the model was shown.
  item_ids_json TEXT NOT NULL,
  PRIMARY KEY (later_id, earlier_id)
);
CREATE INDEX story_verdicts_earlier ON story_verdicts (earlier_id);

-- One row: which entries of the pool the last review found to be one story.
CREATE TABLE pool_reviews (
  id TEXT NOT NULL PRIMARY KEY CHECK (id = 'latest'),
  fingerprint TEXT NOT NULL,
  same_story_json TEXT NOT NULL,
  reviewed_at TEXT NOT NULL
);

CREATE TABLE editions (
  id TEXT NOT NULL PRIMARY KEY,
  run_id TEXT NOT NULL,
  state TEXT NOT NULL
    CHECK (state IN ('draft', 'published', 'held', 'revoked', 'gated')),
  created_at TEXT NOT NULL,
  published_at TEXT,
  released_at TEXT,
  entry_count INTEGER NOT NULL DEFAULT 0,
  stats_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX editions_state_released ON editions (state, released_at);

CREATE TABLE edition_entries (
  edition_id TEXT NOT NULL REFERENCES editions (id) ON DELETE CASCADE,
  event_id TEXT NOT NULL,
  signature TEXT NOT NULL,
  summary_signature TEXT NOT NULL,
  section TEXT NOT NULL
    CHECK (section IN ('models', 'research', 'infrastructure', 'agents', 'business',
      'policy', 'other')),
  rank INTEGER NOT NULL,
  score REAL NOT NULL,
  topics_json TEXT NOT NULL,
  item_ids_json TEXT NOT NULL,
  signals_json TEXT NOT NULL,
  -- What the reader sees, as plain fields: `EntryView` in `app/models.py`.
  view_json TEXT NOT NULL,
  title_key TEXT NOT NULL,
  unpublished INTEGER NOT NULL DEFAULT 0 CHECK (unpublished IN (0, 1)),
  PRIMARY KEY (edition_id, event_id)
);

-- Events that are alike: one mail shows one of them. Who has had one of a repeat has had
-- the other. In a story that has continued, b is news to who had a, and a is none to who
-- had b. One of the two can be of an earlier edition.
CREATE TABLE edition_pairs (
  edition_id TEXT NOT NULL REFERENCES editions (id) ON DELETE CASCADE,
  event_a TEXT NOT NULL,
  event_b TEXT NOT NULL,
  relation TEXT NOT NULL DEFAULT 'repeat'
    CHECK (relation IN ('similar', 'repeat', 'continued')),
  PRIMARY KEY (edition_id, event_a, event_b)
);

-- One row: what the content run cannot change about its own editions. Readers other than
-- the canaries wait at least this long for one, however the run is configured.
CREATE TABLE edition_rules (
  id TEXT NOT NULL PRIMARY KEY CHECK (id = 'current'),
  min_hold_seconds INTEGER NOT NULL CHECK (min_hold_seconds BETWEEN 0 AND 86400)
);
INSERT INTO edition_rules (id, min_hold_seconds) VALUES ('current', 600);

CREATE TABLE runs (
  id TEXT NOT NULL PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('content', 'maintain')),
  started_at TEXT NOT NULL,
  finished_at TEXT,
  stage TEXT NOT NULL,
  outcome TEXT
    CHECK (outcome IN ('succeeded', 'published', 'gated', 'paused', 'dry_run',
      'skipped', 'failed', 'cancelled', 'crashed', 'abandoned')),
  detail TEXT,
  edition_id TEXT
);
CREATE INDEX runs_kind_started ON runs (kind, started_at);

CREATE TABLE llm_usage (
  day TEXT NOT NULL PRIMARY KEY,
  tokens INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE pool_keywords (
  keyword TEXT NOT NULL PRIMARY KEY,
  users INTEGER NOT NULL
);

CREATE TABLE leases (
  name TEXT NOT NULL PRIMARY KEY,
  holder TEXT,
  epoch INTEGER NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE system_flags (
  name TEXT NOT NULL PRIMARY KEY
    CHECK (name IN ('delivery_paused', 'publish_paused', 'signup_paused')),
  value INTEGER NOT NULL CHECK (value IN (0, 1)),
  updated_at TEXT NOT NULL,
  updated_by TEXT NOT NULL
);

CREATE TABLE users (
  id TEXT NOT NULL PRIMARY KEY,
  email TEXT UNIQUE,
  status TEXT NOT NULL
    CHECK (status IN ('pending', 'active', 'unsubscribed', 'suspended', 'deleted')),
  timezone TEXT NOT NULL,
  delivery_hour INTEGER NOT NULL CHECK (delivery_hour BETWEEN 0 AND 23),
  digest_style TEXT NOT NULL
    CHECK (digest_style IN ('brief', 'balanced', 'deep')),
  -- Of the pages and the emails; the stories keep their own.
  language TEXT NOT NULL DEFAULT 'en' CHECK (language IN ('en', 'zh')),
  interests_json TEXT NOT NULL DEFAULT '{}',
  interests_version INTEGER NOT NULL DEFAULT 0,
  canary INTEGER NOT NULL DEFAULT 0 CHECK (canary IN (0, 1)),
  jitter_slot INTEGER NOT NULL CHECK (jitter_slot BETWEEN 0 AND 59),
  soft_bounces INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  verified_at TEXT,
  updated_at TEXT NOT NULL,
  deleted_at TEXT
);
CREATE INDEX users_cohort ON users (timezone, delivery_hour, id)
  WHERE status = 'active';

CREATE TABLE consents (
  id TEXT NOT NULL PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  text_version TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  confirmed_at TEXT,
  ip TEXT
);
CREATE INDEX consents_user ON consents (user_id);

-- Accounts at the identity provider. A login finds its user here and not by the address,
-- which can change hands. Each user has one, so a second needs an operator.
CREATE TABLE identities (
  issuer TEXT NOT NULL,
  subject TEXT NOT NULL,
  user_id TEXT NOT NULL UNIQUE REFERENCES users (id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (issuer, subject)
);

CREATE TABLE login_tokens (
  token_hash TEXT NOT NULL PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  email_hmac TEXT NOT NULL,
  purpose TEXT NOT NULL CHECK (purpose IN ('confirm', 'login')),
  nonce_hash TEXT NOT NULL,
  -- Of the code to type; NULL without a waiting browser, and once it was used.
  code_mac TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT
);
CREATE INDEX login_tokens_address ON login_tokens (email_hmac, purpose);
CREATE INDEX login_tokens_user ON login_tokens (user_id);
CREATE INDEX login_tokens_nonce ON login_tokens (nonce_hash);
CREATE INDEX login_tokens_expiry ON login_tokens (expires_at);

CREATE TABLE sessions (
  token_hash TEXT NOT NULL PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  -- When the person proved who they are, which can be long before the session. NULL when
  -- the identity provider did not say.
  authenticated_at TEXT
);
CREATE INDEX sessions_user ON sessions (user_id);
CREATE INDEX sessions_expiry ON sessions (expires_at);

CREATE TABLE rate_limits (
  bucket_hmac TEXT NOT NULL,
  window_start TEXT NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (bucket_hmac, window_start)
);

CREATE TABLE suppressions (
  email_hmac TEXT NOT NULL PRIMARY KEY,
  reason TEXT NOT NULL
    CHECK (reason IN ('hard_bounce', 'soft_bounce', 'complaint', 'invalid_address')),
  created_at TEXT NOT NULL,
  expires_at TEXT
);

CREATE TABLE user_sources (
  user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  source_id TEXT NOT NULL REFERENCES sources (id) ON DELETE CASCADE,
  weight REAL NOT NULL DEFAULT 1.0,
  muted INTEGER NOT NULL DEFAULT 0 CHECK (muted IN (0, 1)),
  PRIMARY KEY (user_id, source_id)
);

CREATE TABLE deliveries (
  id TEXT NOT NULL PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  local_date TEXT NOT NULL,
  state TEXT NOT NULL
    CHECK (state IN ('queued', 'claimed', 'built', 'sending', 'sent', 'skipped',
      'failed', 'unknown', 'expired', 'cancelled')),
  attempts INTEGER NOT NULL DEFAULT 0,
  -- Claims that ran out in the hands of a worker. They are no attempts.
  lost_claims INTEGER NOT NULL DEFAULT 0,
  claim_epoch INTEGER NOT NULL DEFAULT 0,
  claimed_by TEXT,
  available_at TEXT NOT NULL,
  due_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  edition_id TEXT,
  placements_json TEXT,
  subject TEXT,
  link_kid TEXT,
  link_expires_at TEXT,
  render_version INTEGER,
  language TEXT CHECK (language IN ('en', 'zh')),
  batch_id TEXT,
  provider_message_id TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  finished_at TEXT,
  UNIQUE (user_id, local_date)
);
CREATE INDEX deliveries_open ON deliveries (due_at, id)
  WHERE state IN ('queued', 'claimed', 'built');
-- Digests that may be what killed their workers. There are none on most days, and each
-- claim looks for them first.
CREATE INDEX deliveries_suspect ON deliveries (due_at, id)
  WHERE state IN ('queued', 'claimed', 'built') AND lost_claims >= 1;
CREATE INDEX deliveries_batch ON deliveries (batch_id);
CREATE INDEX deliveries_message ON deliveries (provider_message_id)
  WHERE provider_message_id IS NOT NULL;

CREATE TABLE send_batches (
  id TEXT NOT NULL PRIMARY KEY,
  state TEXT NOT NULL
    CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'unknown', 'dissolved')),
  attempts INTEGER NOT NULL DEFAULT 0,
  claim_epoch INTEGER NOT NULL DEFAULT 0,
  claimed_by TEXT,
  available_at TEXT NOT NULL,
  payload_sha256 TEXT,
  payload BLOB,
  created_at TEXT NOT NULL,
  finished_at TEXT,
  error TEXT
);
CREATE INDEX send_batches_open ON send_batches (available_at)
  WHERE state IN ('pending', 'sending');
CREATE INDEX send_batches_sent ON send_batches (finished_at) WHERE state = 'sent';

-- One mail to one address. It is claimed and fenced like a delivery, and is worthless
-- once the token in it has expired. No user stands behind a mail to an unknown address.
CREATE TABLE outbox (
  id TEXT NOT NULL PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('confirm', 'login', 'unsubscribe')),
  user_id TEXT REFERENCES users (id) ON DELETE CASCADE,
  email TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  state TEXT NOT NULL
    CHECK (state IN ('queued', 'sending', 'sent', 'failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  refusals INTEGER NOT NULL DEFAULT 0,
  claim_epoch INTEGER NOT NULL DEFAULT 0,
  claimed_by TEXT,
  available_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  provider_message_id TEXT,
  created_at TEXT NOT NULL,
  sent_at TEXT
);
CREATE INDEX outbox_open ON outbox (refusals, available_at)
  WHERE state IN ('queued', 'sending');
CREATE INDEX outbox_user ON outbox (user_id);

CREATE TABLE reactions (
  id TEXT NOT NULL PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users (id) ON DELETE CASCADE,
  delivery_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('feedback', 'quiz')),
  event_id TEXT,
  source_id TEXT,
  question TEXT
    CHECK (question IN ('topics', 'fewer_topics', 'length')),
  answer TEXT,
  signal TEXT
    CHECK (signal IN ('more_like_this', 'less_like_this', 'mute_source')),
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX reactions_once ON reactions (
  user_id,
  delivery_id,
  kind,
  COALESCE(event_id, ''),
  COALESCE(source_id, ''),
  COALESCE(question, ''),
  COALESCE(signal, '')
);

CREATE TABLE email_events (
  id TEXT NOT NULL PRIMARY KEY,
  provider_event_id TEXT NOT NULL UNIQUE,
  user_id TEXT REFERENCES users (id) ON DELETE CASCADE,
  delivery_id TEXT,
  -- An event can come before the answer to the request, when no delivery has the id yet.
  provider_message_id TEXT,
  type TEXT NOT NULL
    CHECK (type IN ('sent', 'delivered', 'delayed', 'hard_bounce', 'soft_bounce',
      'complaint', 'failed')),
  created_at TEXT NOT NULL,
  mail_sent_at TEXT,
  sender_domain TEXT
);
CREATE INDEX email_events_user ON email_events (user_id);
-- For the daily purge: three months hold some millions of events.
CREATE INDEX email_events_created ON email_events (created_at);
CREATE INDEX email_events_message ON email_events (provider_message_id);
CREATE INDEX email_events_unwelcome ON email_events (mail_sent_at)
  WHERE type IN ('hard_bounce', 'soft_bounce', 'complaint');

CREATE TABLE audit_log (
  id TEXT NOT NULL PRIMARY KEY,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT,
  detail_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX audit_log_target ON audit_log (target, created_at);
