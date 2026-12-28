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
  system_flags, users, consents, identities, login_tokens, sessions, rate_limits,
  suppressions,
  user_sources, deliveries, send_batches, outbox, reactions, email_events,
  withdrawn_events
TO aid_app;
GRANT SELECT, INSERT ON audit_log TO aid_app;

GRANT SELECT, UPDATE ON edition_rules TO aid_app;

-- The content run reads pages of strangers, so it reaches nothing about a user. It
-- deletes nothing: the choices of readers hang on a source, and a withdrawal on an event.
GRANT SELECT ON
  sources, source_runs, items, events, threads, event_summaries, editions,
  edition_entries, edition_pairs, edition_rules, pool_reviews, runs, leases, llm_usage,
  system_flags, pool_keywords, withdrawn_events
TO aid_content;
GRANT INSERT ON
  sources, source_runs, items, events, threads, event_summaries, pool_reviews, runs,
  leases, llm_usage
TO aid_content;
-- Whether a source is on, and what it weighs, is for an operator to say. A text that was
-- written stays as it is, since editions were made with it.
GRANT UPDATE (name, kind, category, language, config_json, updated_at)
  ON sources TO aid_content;
GRANT UPDATE (embedding, event_id) ON items TO aid_content;
GRANT UPDATE (thread_id, title, updated_at, centroid_item_id, score_json)
  ON events TO aid_content;
GRANT UPDATE (title, last_seen_at, day_count) ON threads TO aid_content;
GRANT UPDATE (fingerprint, same_story_json, reviewed_at) ON pool_reviews TO aid_content;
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
  INSERT INTO public.edition_pairs (edition_id, event_a, event_b, is_repeat)
  SELECT draft::json ->> 'id', p.event_a, p.event_b, p.is_repeat
  FROM json_to_recordset(draft::json -> 'pairs') AS p (
    event_a TEXT, event_b TEXT, is_repeat INTEGER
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
-- hold is the one asked for or that of `edition_rules`, whichever is longer.
CREATE FUNCTION publish_edition(wanted TEXT, hold_seconds DOUBLE PRECISION)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
  least DOUBLE PRECISION;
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

  SELECT min_hold_seconds INTO STRICT least FROM public.edition_rules;

  UPDATE public.editions SET state = 'published', published_at = public.app_now(),
    released_at = public.app_now_plus(greatest(hold_seconds, least))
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
-- It changes no column of a user; PostgreSQL asks for this right to lock a row.
GRANT UPDATE (updated_at) ON users TO aid_maintain;
GRANT UPDATE (placements_json) ON deliveries TO aid_maintain;
GRANT UPDATE (text, comments_json, embedding) ON items TO aid_maintain;
GRANT SELECT, INSERT, DELETE ON pool_keywords TO aid_maintain;
GRANT SELECT, INSERT, UPDATE ON leases TO aid_maintain;
GRANT SELECT, INSERT, UPDATE, DELETE ON runs TO aid_maintain;
GRANT INSERT ON audit_log TO aid_maintain;
