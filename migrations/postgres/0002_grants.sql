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
    'aid_api', 'aid_app', 'aid_operator', 'aid_content', 'aid_maintain', 'aid_readonly',
    'aid_departures'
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

GRANT USAGE ON SCHEMA public TO
  aid_api, aid_app, aid_operator, aid_content, aid_maintain, aid_readonly, aid_departures;
GRANT SELECT ON schema_migrations
  TO aid_api, aid_app, aid_operator, aid_content, aid_maintain, aid_readonly;

-- The API, the one process that strangers reach. It makes no digest, changes no edition
-- and no source, and cannot read the link in a mail that waits.
GRANT SELECT, INSERT, UPDATE ON users, rate_limits, system_flags TO aid_api;
GRANT SELECT, INSERT, UPDATE, DELETE
  ON login_tokens, sessions, suppressions, user_sources TO aid_api;
GRANT SELECT, INSERT, DELETE ON consents, email_events, identities, reactions TO aid_api;
GRANT SELECT, DELETE, UPDATE (state, finished_at) ON deliveries TO aid_api;
GRANT SELECT (id, kind, user_id, email, state, created_at, expires_at), INSERT, DELETE
  ON outbox TO aid_api;
-- The address of a feed can contain a key.
GRANT SELECT (id, name, category, language, enabled) ON sources TO aid_api;
GRANT SELECT ON event_summaries TO aid_api;
-- For the export of a reader, and for what ended their subscription. Not who did it.
GRANT SELECT (id, action, target, created_at), INSERT ON audit_log TO aid_api;

-- The delivery workers. They see the readers and change none, and see no session and no
-- link that lets somebody sign in, but for the mails they send.
GRANT SELECT ON
  users, user_sources, suppressions, event_summaries, editions, edition_entries,
  edition_pairs, edition_rules, runs, source_runs, email_events, rate_limits
TO aid_app;
GRANT SELECT (id, enabled) ON sources TO aid_app;
GRANT SELECT, INSERT, UPDATE ON deliveries, send_batches, system_flags TO aid_app;
GRANT SELECT, UPDATE, DELETE ON outbox TO aid_app;
-- PostgreSQL asks for these two rights to lock a row. Nothing reads the run of an edition.
GRANT UPDATE (run_id) ON editions TO aid_app;
GRANT UPDATE (updated_at) ON users TO aid_app;

-- The commands of an operator, the only ones that change a source, what was published, or
-- the rule for the hold. No process that runs by itself has this role.
GRANT SELECT ON
  source_runs, items, events, event_summaries, edition_entries, send_batches, runs
TO aid_operator;
GRANT SELECT, INSERT, UPDATE ON users, user_sources, sources, system_flags, leases
  TO aid_operator;
GRANT DELETE ON user_sources TO aid_operator;
GRANT SELECT, DELETE ON
  consents, email_events, identities, reactions, sessions, suppressions
TO aid_operator;
GRANT SELECT, INSERT, DELETE ON login_tokens, outbox, withdrawn_events TO aid_operator;
GRANT SELECT, UPDATE, DELETE ON deliveries TO aid_operator;
GRANT SELECT, UPDATE (state) ON editions TO aid_operator;
GRANT UPDATE (unpublished) ON edition_entries TO aid_operator;
GRANT SELECT, UPDATE (min_hold_seconds) ON edition_rules TO aid_operator;
GRANT SELECT, INSERT ON audit_log TO aid_operator;

-- The content run reads pages of strangers, so it reaches nothing about a user. It
-- deletes nothing: the choices of readers hang on a source, and a withdrawal on an event.
GRANT SELECT ON
  sources, source_runs, items, events, threads, event_summaries, editions,
  edition_entries, edition_pairs, edition_rules, pool_reviews, runs, leases, llm_usage,
  system_flags, pool_keywords, withdrawn_events, story_verdicts
TO aid_content;
GRANT INSERT ON
  sources, source_runs, items, events, threads, event_summaries, pool_reviews,
  story_verdicts, runs, leases, llm_usage
TO aid_content;
-- Whether a source is on, and what it weighs, is for an operator to say. A text that was
-- written stays as it is, since editions were made with it.
GRANT UPDATE (name, kind, category, language, config_json, updated_at)
  ON sources TO aid_content;
-- When most sources break their limits in one run, the fault is not theirs, and the run
-- says so. It takes nothing from anybody: at the worst a source is read once too often.
GRANT UPDATE (forgiven_at) ON sources TO aid_content;
GRANT UPDATE (embedding, event_id) ON items TO aid_content;
GRANT UPDATE (thread_id, title, updated_at, centroid_item_id, score_json)
  ON events TO aid_content;
GRANT UPDATE (title, last_seen_at, day_count) ON threads TO aid_content;
GRANT UPDATE (fingerprint, same_story_json, reviewed_at) ON pool_reviews TO aid_content;
GRANT UPDATE (is_new, judged_at, item_ids_json) ON story_verdicts TO aid_content;
GRANT UPDATE (stage, finished_at, outcome, detail, edition_id) ON runs TO aid_content;
GRANT UPDATE (holder, epoch, expires_at) ON leases TO aid_content;
GRANT UPDATE (tokens) ON llm_usage TO aid_content;

-- Editions are written by the functions below alone, which run with the rights of the
-- migrator. Even a run that somebody else controls can so not change what was published,
-- nor pass by the pause or the hold.

-- `draft` is JSON: id, run_id, stats_json, entries and pairs.
CREATE FUNCTION write_draft(draft TEXT) RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
BEGIN ATOMIC
  INSERT INTO public.editions (id, run_id, state, created_at, entry_count, stats_json)
  VALUES (
    draft::json ->> 'id', draft::json ->> 'run_id', 'draft', public.app_now(),
    json_array_length(draft::json -> 'entries'), draft::json ->> 'stats_json'
  );
  INSERT INTO public.edition_entries (edition_id, event_id, signature, summary_signature,
    section, rank, score, topics_json, item_ids_json, signals_json, view_json, title_key)
  SELECT draft::json ->> 'id', e.event_id, e.signature, e.summary_signature, e.section,
    e.rank, e.score, e.topics_json, e.item_ids_json, e.signals_json, e.view_json,
    e.title_key
  FROM json_to_recordset(draft::json -> 'entries') AS e (
    event_id TEXT, signature TEXT, summary_signature TEXT, section TEXT, rank INTEGER,
    score DOUBLE PRECISION, topics_json TEXT, item_ids_json TEXT, signals_json TEXT,
    view_json TEXT, title_key TEXT
  );
  INSERT INTO public.edition_pairs (edition_id, event_a, event_b, relation)
  SELECT draft::json ->> 'id', p.event_a, p.event_b, p.relation
  FROM json_to_recordset(draft::json -> 'pairs') AS p (
    event_a TEXT, event_b TEXT, relation TEXT
  );
END;

CREATE FUNCTION delete_drafts() RETURNS BIGINT
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
BEGIN ATOMIC
  WITH gone AS (DELETE FROM public.editions WHERE state = 'draft' RETURNING 1)
  SELECT count(*) FROM gone;
END;

CREATE FUNCTION refuse_edition(wanted TEXT) RETURNS VOID
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
BEGIN ATOMIC
  UPDATE public.editions SET state = 'gated' WHERE id = wanted AND state = 'draft';
END;

-- False, and no change, for anything but a draft and while publishing is paused. The
-- hold is the one asked for or that of `edition_rules`, whichever is longer, and a day at
-- most: a run must not be able to keep an edition from everybody either.
CREATE FUNCTION publish_edition(wanted TEXT, hold_seconds DOUBLE PRECISION)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  minimum DOUBLE PRECISION;
BEGIN
  -- An operator who withdraws an event takes this lock first too, so a withdrawal comes
  -- before the publication and is seen below, or after it and finds the entries.
  PERFORM 1 FROM public.leases WHERE name = 'content' FOR UPDATE;
  PERFORM 1 FROM public.editions WHERE id = wanted AND state = 'draft' FOR UPDATE;

  IF NOT FOUND OR EXISTS (
    SELECT 1 FROM public.system_flags WHERE name = 'publish_paused' AND value = 1
  ) THEN
    RETURN FALSE;
  END IF;

  WITH parts AS (
    SELECT e.event_id, e.item_ids_json AS ids FROM public.edition_entries e
    WHERE e.edition_id = wanted
    UNION ALL
    SELECT e.event_id, s.item_ids_json FROM public.edition_entries e
    JOIN public.event_summaries s
      ON s.event_id = e.event_id AND s.signature = e.summary_signature
    WHERE e.edition_id = wanted
  ), withdrawn AS (
    SELECT event_id FROM public.withdrawn_events
    UNION
    SELECT parts.event_id FROM parts
    CROSS JOIN LATERAL json_array_elements_text(parts.ids::json) AS shown (item_id)
    JOIN public.items i ON i.id = shown.item_id
    JOIN public.withdrawn_events w ON w.event_id = i.event_id
  )
  UPDATE public.edition_entries e SET unpublished = 1 FROM withdrawn
  WHERE e.edition_id = wanted AND e.event_id = withdrawn.event_id;

  SELECT min_hold_seconds INTO STRICT minimum FROM public.edition_rules;

  UPDATE public.editions SET state = 'published', published_at = public.app_now(),
    released_at = public.app_now_plus(least(greatest(hold_seconds, minimum), 86400))
  WHERE id = wanted;

  RETURN TRUE;
END
$$;

REVOKE ALL ON FUNCTION
  write_draft(TEXT), delete_drafts(), refuse_edition(TEXT),
  publish_edition(TEXT, DOUBLE PRECISION)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
  write_draft(TEXT), delete_drafts(), refuse_edition(TEXT),
  publish_edition(TEXT, DOUBLE PRECISION)
TO aid_content;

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
GRANT SELECT (expires_at), DELETE ON suppressions TO aid_maintain;
GRANT UPDATE (payload) ON send_batches TO aid_maintain;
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
  story_verdicts, editions, edition_entries, edition_pairs, edition_rules, runs, llm_usage, leases,
  system_flags, email_events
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
GRANT SELECT (reason, created_at, expires_at) ON suppressions TO aid_readonly;
GRANT SELECT (actor, action, target, created_at) ON audit_log TO aid_readonly;

-- For the daily export that a restored backup needs. A reader is a random number in it,
-- and an address a keyed hash.
GRANT SELECT (id, status) ON users TO aid_departures;
GRANT SELECT (email_hmac, reason, created_at, expires_at) ON suppressions
  TO aid_departures;
