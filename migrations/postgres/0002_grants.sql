-- What each role of the service may do. The role that runs the migrations
-- (`aid_migrator`) owns the tables and is made by the operator, as are the passwords.
-- The three roles below are made here where they are missing, without a login; an
-- operator whose migrator may not create roles makes them first.
--
-- A later migration that adds a table grants the rights on it in the same file. Nothing
-- is granted by default, so a forgotten grant fails instead of opening a table.

DO $$
DECLARE
  wanted TEXT;
BEGIN
  FOREACH wanted IN ARRAY ARRAY['aid_app', 'aid_content', 'aid_maintain'] LOOP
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

GRANT USAGE ON SCHEMA public TO aid_app, aid_content, aid_maintain;
GRANT SELECT ON schema_migrations TO aid_app, aid_content, aid_maintain;

-- The API, the delivery workers and the operator commands.
GRANT SELECT, INSERT, UPDATE, DELETE ON
  sources, source_runs, items, events, threads, event_summaries, editions,
  edition_entries, edition_pairs, runs, leases, llm_usage, pool_keywords,
  system_flags, users, consents, login_tokens, sessions, rate_limits, suppressions,
  user_sources, deliveries, send_batches, outbox, reactions, email_events
TO aid_app;
GRANT SELECT, INSERT ON audit_log TO aid_app;

-- The content run reads pages of strangers, so it reaches nothing about a user.
GRANT SELECT, INSERT, UPDATE, DELETE ON
  sources, source_runs, items, events, threads, event_summaries, editions,
  edition_entries, edition_pairs, pool_reviews, runs, leases, llm_usage
TO aid_content;
GRANT SELECT ON system_flags, pool_keywords TO aid_content;

-- The daily purge, which also counts the keywords of the users.
GRANT SELECT, DELETE ON
  source_runs, event_summaries, editions, edition_entries, edition_pairs, llm_usage,
  users, consents, login_tokens, sessions, rate_limits, user_sources, deliveries,
  send_batches, outbox, reactions, email_events, audit_log
TO aid_maintain;
GRANT UPDATE ON users, deliveries TO aid_maintain;
GRANT SELECT, UPDATE ON items TO aid_maintain;
GRANT SELECT, INSERT, UPDATE, DELETE ON pool_keywords, runs, leases TO aid_maintain;
GRANT INSERT ON audit_log TO aid_maintain;
GRANT SELECT ON system_flags TO aid_maintain;
