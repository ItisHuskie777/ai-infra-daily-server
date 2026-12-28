-- What each role of the service may do. The role that runs the migrations
-- (`aid_migrator`) owns the tables and is made by the operator, as are the passwords.
-- The roles below are made here where they are missing, without a login; an
-- operator whose migrator may not create roles makes them first.
--
-- A later migration that adds a table grants the rights on it in the same file. Nothing
-- is granted by default, so a forgotten grant fails instead of opening a table.

DO $$
DECLARE
  wanted TEXT;
BEGIN
  FOREACH wanted IN ARRAY ARRAY[
    'aid_api', 'aid_app', 'aid_content', 'aid_maintain', 'aid_readonly'
  ] LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = wanted) THEN
      BEGIN
        EXECUTE format('CREATE ROLE %I NOLOGIN', wanted);
      EXCEPTION
        -- Roles belong to the whole server; another database may make them now.
        WHEN duplicate_object OR unique_violation THEN NULL;
      END;
    END IF;
  END LOOP;
END
$$;

GRANT USAGE ON SCHEMA public
  TO aid_api, aid_app, aid_content, aid_maintain, aid_readonly;
GRANT SELECT ON schema_migrations
  TO aid_api, aid_app, aid_content, aid_maintain, aid_readonly;

-- The API, the one process that strangers reach. It makes no digest, changes no edition
-- and no source, and cannot read the link in a mail that waits.
GRANT SELECT, INSERT, UPDATE
  ON users, rate_limits, suppressions, system_flags TO aid_api;
GRANT SELECT, INSERT, UPDATE, DELETE ON login_tokens, sessions, user_sources TO aid_api;
GRANT SELECT, INSERT, DELETE ON consents, email_events, reactions TO aid_api;
GRANT SELECT, DELETE, UPDATE (state, finished_at) ON deliveries TO aid_api;
GRANT SELECT (id, kind, user_id, email, state, created_at, expires_at), INSERT, DELETE
  ON outbox TO aid_api;
-- The address of a feed can contain a key.
GRANT SELECT (id, name, category, language, enabled, weight) ON sources TO aid_api;
GRANT SELECT ON event_summaries TO aid_api;
GRANT INSERT ON audit_log TO aid_api;

-- The delivery workers and the operator commands.
GRANT SELECT, INSERT, UPDATE, DELETE ON
  sources, source_runs, items, events, threads, event_summaries, editions,
  edition_entries, edition_pairs, runs, leases, llm_usage, pool_keywords,
  system_flags, users, consents, login_tokens, sessions, rate_limits, suppressions,
  user_sources, deliveries, send_batches, outbox, reactions, email_events,
  withdrawn_events
TO aid_app;
GRANT SELECT, INSERT ON audit_log TO aid_app;

-- The content run reads pages of strangers, so it reaches nothing about a user.
GRANT SELECT, INSERT, UPDATE, DELETE ON
  sources, source_runs, items, events, threads, event_summaries, editions,
  edition_entries, edition_pairs, pool_reviews, runs, leases, llm_usage
TO aid_content;
GRANT SELECT ON system_flags, pool_keywords, withdrawn_events TO aid_content;

-- The daily maintenance: the purge, and the count of the keywords of the readers. What
-- goes with a user or an edition by a foreign key needs no right here, since the owner
-- of the tables does that.
GRANT SELECT, DELETE ON
  source_runs, items, events, threads, event_summaries, editions, llm_usage,
  login_tokens, sessions, rate_limits, deliveries, send_batches, email_events, audit_log
TO aid_maintain;
GRANT SELECT ON edition_entries TO aid_maintain;
-- Of these it sees no address, and no link in a mail.
GRANT SELECT (id, status, interests_json, created_at, updated_at, deleted_at), DELETE
  ON users TO aid_maintain;
GRANT SELECT (expires_at, created_at), DELETE ON outbox TO aid_maintain;
-- It changes no column of a user; PostgreSQL asks for this right to lock a row.
GRANT UPDATE (updated_at) ON users TO aid_maintain;
GRANT UPDATE (placements_json) ON deliveries TO aid_maintain;
GRANT UPDATE (text, comments_json, embedding) ON items TO aid_maintain;
GRANT SELECT, INSERT, DELETE ON pool_keywords TO aid_maintain;
GRANT SELECT, INSERT, UPDATE ON leases TO aid_maintain;
GRANT SELECT, INSERT, UPDATE, DELETE ON runs TO aid_maintain;
GRANT INSERT ON audit_log TO aid_maintain;

-- For a person who looks for the cause of an incident. It sees no address, no token, no
-- text of a mail and nothing a reader chose.
GRANT SELECT ON
  source_runs, items, events, threads, event_summaries, withdrawn_events, pool_reviews,
  editions, edition_entries, edition_pairs, runs, llm_usage, leases, system_flags,
  email_events
TO aid_readonly;
GRANT SELECT (id, name, kind, category, language, enabled, weight, updated_at)
  ON sources TO aid_readonly;
GRANT SELECT (id, status, timezone, delivery_hour, digest_style, canary, jitter_slot,
  created_at, updated_at, deleted_at) ON users TO aid_readonly;
GRANT SELECT (id, user_id, local_date, state, attempts, lost_claims, claim_epoch,
  claimed_by, available_at, due_at, expires_at, edition_id, render_version, batch_id,
  provider_message_id, error, created_at, finished_at) ON deliveries TO aid_readonly;
GRANT SELECT (id, state, attempts, claim_epoch, claimed_by, available_at,
  payload_sha256, created_at, finished_at, error) ON send_batches TO aid_readonly;
GRANT SELECT (id, kind, state, attempts, available_at, expires_at, created_at, sent_at)
  ON outbox TO aid_readonly;
GRANT SELECT (reason, created_at) ON suppressions TO aid_readonly;
GRANT SELECT (actor, action, target, created_at) ON audit_log TO aid_readonly;
