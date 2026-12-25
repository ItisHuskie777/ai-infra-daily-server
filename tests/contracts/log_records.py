"""The log records that are part of the service's interface.

A record is listed here when someone acts on it or something reads it:

- `anomaly`: it is logged at warning level or above. Something failed, was refused or
  was replaced by a fallback, and the operator may have to do something about it.
- `outcome`: it says how a run ended or what was sent, whatever its level.
- `owner`: it records a change the owner made from outside a run, through a link in
  the email or through the owner API.
- `instrument`: a test reads it to observe something the database does not show.

For these records the level, the message and the names and values of the fields are
the contract. A test that asserts on one reads it through
`tests.instrumentation.logs.interface_record`, which compares the level, the logger
and the field names with the entry here; the test itself states the values.

Records left out are named by class in `LEFT_OUT`. Their wording may change without
a test failing, and that is the decision."""

from typing import NamedTuple


class Record(NamedTuple):
    logger: str
    # "info", "warning" or "error". `logger.exception` is "error" with a traceback.
    level: str
    message: str
    # Field name to what the value is.
    fields: dict[str, str]
    fires: str
    rule: str
    traceback: bool = False


RECORDS: tuple[Record, ...] = (
    # Adapters.
    Record(
        "app.adapters.browser",
        "warning",
        "Browser navigation timed out.",
        {"url": "the page asked for"},
        "The headless browser did not finish loading a page in time.",
        "anomaly",
    ),
    Record(
        "app.adapters.browser",
        "error",
        "Browser rendering failed.",
        {"url": "the page asked for"},
        "The headless browser raised while loading a page or running the "
        "extraction script.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.adapters.database",
        "error",
        "Database migration has an unterminated statement.",
        {"migration": "file name of the migration"},
        "A migration file ends inside a statement; nothing of it is applied.",
        "anomaly",
    ),
    Record(
        "app.adapters.database",
        "error",
        "Database migration failed.",
        {"migration": "file name of the migration"},
        "SQLite rejected a statement of a migration; the file is rolled back.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.adapters.postgres",
        "error",
        "PostgreSQL migration failed.",
        {"migration": "file name of the migration"},
        "PostgreSQL rejected a statement of a migration; the file is rolled back.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "The database cannot be reached; trying again.",
        {"delay_seconds": "the wait before the next attempt"},
        "The server refused a connection, or no server answered.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "Database connections were still in use at closing.",
        {},
        "The process ends while a statement runs; its connection is cut.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "A database connection was closed: it could not be cleaned up.",
        {"error": "name of the exception"},
        "The server did not answer when a cancelled statement was to be stopped. The "
        "pool opens another connection.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "error",
        "PostgreSQL failed during a unit of work.",
        {},
        "The connection broke or the server refused a statement, and the caller was "
        "told so by a value.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.adapters.database",
        "error",
        "SQLite failed during a unit of work.",
        {},
        "SQLite refused a statement, and the caller was told so by a value.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.adapters.email",
        "error",
        "Email provider rejected the message.",
        {
            "status": "HTTP status of the provider's answer",
            "body": "first 500 characters of the answer",
        },
        "The email provider answered a send with a status outside 2xx.",
        "anomaly",
    ),
    Record(
        "app.adapters.email",
        "error",
        "Email provider refused a batch.",
        {
            "status": "HTTP status of the provider's answer",
            "code": "the provider's name of the error, or null",
            "error": "the `EmailError` the caller gets",
            "messages": "number of messages in the batch",
        },
        "The email provider answered a batch with a status outside 2xx.",
        "anomaly",
    ),
    Record(
        "app.adapters.email",
        "warning",
        "Email provider accepted a batch without an id per message.",
        {
            "messages": "number of messages in the batch",
            "ids": "number of ids in the answer",
        },
        "The messages are sent, but their ids are not known, so a later bounce cannot "
        "be matched by id.",
        "anomaly",
    ),
    Record(
        "app.adapters.http",
        "warning",
        "Refused a request to a URL with no public address.",
        {"url": "the URL that was refused, after any redirects"},
        "A URL, or a redirect from it, is not an http or https link, has a host "
        "that does not resolve, or resolves to an address that is not public.",
        "anomaly",
    ),
    Record(
        "app.adapters.http",
        "warning",
        "HTTP request timed out.",
        {"url": "the URL asked for"},
        "A GET ran into its time limit after connecting, or a POST ran into it at "
        "any point.",
        "anomaly",
    ),
    Record(
        "app.adapters.http",
        "warning",
        "HTTP request failed.",
        {"url": "the URL asked for"},
        "A request failed below HTTP for a reason other than a timeout. For a GET "
        "that includes every address of the host refusing the connection; a "
        "single refusal is a debug line and the next address is tried.",
        "anomaly",
    ),
    Record(
        "app.adapters.http",
        "warning",
        "HTTP redirects did not end.",
        {"url": "the URL asked for, before any redirect"},
        "A GET was redirected more often than the limit allows.",
        "anomaly",
    ),
    Record(
        "app.adapters.http",
        "warning",
        "HTTP response too large.",
        {"url": "the URL asked for"},
        "The body of an answer is over the size limit and was dropped.",
        "anomaly",
    ),
    Record(
        "app.adapters.llm",
        "warning",
        "LLM reply did not match the schema.",
        {
            "attempt": "which attempt this was, counted from 1",
            "schema": "name of the schema the reply was checked against",
            "problems": "the validation problems, as sent back to the model",
        },
        "A reply of the model is not valid for the schema; the call is repeated "
        "until the attempts are used up.",
        "anomaly",
    ),
    Record(
        "app.adapters.llm",
        "warning",
        "LLM rate limited.",
        {},
        "The model provider answered with a rate limit.",
        "anomaly",
    ),
    Record(
        "app.adapters.llm",
        "error",
        "LLM rejected the API key.",
        {},
        "The model provider refused the API key.",
        "anomaly",
    ),
    Record(
        "app.adapters.llm",
        "error",
        "LLM request failed.",
        {},
        "A call of the model failed with any other provider error.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.adapters.llm",
        "warning",
        "LLM reply was cut off at the token limit.",
        {},
        "The model stopped because the reply reached the token limit.",
        "anomaly",
    ),
    Record(
        "app.adapters.llm",
        "warning",
        "No LLM API key configured; model calls will fail.",
        {},
        "The context is built while `DEEPSEEK_API_KEY` is empty.",
        "anomaly",
    ),
    # The API process.
    Record(
        "app.api.app",
        "error",
        "API stopped: database migration failed.",
        {},
        "The API could not migrate the database at start and exits with 1.",
        "anomaly",
    ),
    Record(
        "app.api.app",
        "warning",
        "Cancelling the in-flight run for shutdown.",
        {},
        "The API shuts down while a manual run is going.",
        "anomaly",
    ),
    Record(
        "app.api.app",
        "error",
        "API not started: a secret is too short.",
        {
            "names": "names of the settings that are too short, never their values",
            "minimum_length": "the length a secret must have",
        },
        "`aid serve` finds `OWNER_TOKEN` or `FEEDBACK_SECRET` set and shorter than "
        "the minimum, and exits with 1.",
        "anomaly",
    ),
    Record(
        "app.api.app",
        "warning",
        "PUBLIC_BASE_URL is plain HTTP on a network address: the link tokens and "
        "the owner token would cross the network unencrypted.",
        {},
        "`aid serve` starts with a `PUBLIC_BASE_URL` that is `http://` on a host "
        "other than loopback.",
        "anomaly",
    ),
    Record(
        "app.api.auth",
        "warning",
        "Owner API request refused.",
        {},
        "A request to the owner API has no token, a wrong token, or the owner API "
        "is switched off. `docs/deployment.md` tells the operator to look for it.",
        "anomaly",
    ),
    Record(
        "app.api.routes",
        "info",
        "Manual run started.",
        {"run_id": "id of the run that was started"},
        "`POST /api/runs` accepted a run.",
        "outcome",
    ),
    Record(
        "app.api.routes",
        "info",
        "Manual run finished.",
        {
            "digest_id": "id of the digest that was sent, or None",
            "reason": "`sent`, `dry run`, the reason the run was skipped, or the "
            "error it failed with",
        },
        "A run started through the API returned an outcome.",
        "outcome",
    ),
    Record(
        "app.api.routes",
        "warning",
        "Manual run cancelled.",
        {"task": "name of the task, `run-` and the run id"},
        "A run started through the API was cancelled, which happens at shutdown.",
        "anomaly",
    ),
    Record(
        "app.api.routes",
        "error",
        "Manual run crashed.",
        {
            "task": "name of the task, `run-` and the run id",
            "error": "`repr` of the exception",
        },
        "A run started through the API raised.",
        "anomaly",
    ),
    Record(
        "app.api.routes",
        "info",
        "Dry run preview written.",
        {"path": "the file the preview was written to"},
        "A dry run started through the API built a digest.",
        "outcome",
    ),
    Record(
        "app.api.routes",
        "warning",
        "Email link refused.",
        {
            "link": "`feedback` or `quiz`",
            "reason": "`invalid`, `expired`, `unknown_target`, `already_applied` or "
            "`failed`; never the token",
        },
        "A link from the email was posted and did nothing. `already_applied` is a "
        "second use of a link, which the owner is told changed nothing.",
        "anomaly",
    ),
    Record(
        "app.api.routes",
        "info",
        "Source patched.",
        {"source_id": "id of the source that was changed"},
        "`PATCH /api/sources/{id}` changed a source.",
        "owner",
    ),
    Record(
        "app.api.routes",
        "info",
        "Preferences updated.",
        {},
        "`PUT /api/preferences` stored a profile or interests.",
        "owner",
    ),
    # Pipeline stages.
    Record(
        "app.pipeline.cluster",
        "warning",
        "Item refers to a missing event; placing it afresh.",
        {
            "item_id": "id of the item",
            "event_id": "id of the event the item pointed at",
        },
        "A stored item names an event that no longer exists.",
        "anomaly",
    ),
    Record(
        "app.pipeline.cluster",
        "info",
        "Item is a near-duplicate of an event member (FR2.3).",
        {
            "item_id": "id of the item",
            "event_id": "id of the event it joined",
            "score": "cosine similarity to the nearest member, four decimals",
        },
        "An item joins an event with a similarity of 0.95 or more.",
        "instrument",
    ),
    Record(
        "app.pipeline.cluster",
        "info",
        "Clustered recent items.",
        {
            "items": "number of items placed",
            "events_created": "number of new events",
            "events_updated": "number of existing events that gained an item",
            "near_duplicates": "number of items that joined as near-duplicates",
        },
        "The cluster stage finished.",
        "instrument",
    ),
    # The content run of version 4.
    Record(
        "app.commands.content",
        "error",
        "A content run did not start; the next hour tries.",
        {},
        "Under `aid content` without `--once`, a run raised before or after its work, "
        "mostly because the database did not answer.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.content.metered_llm",
        "warning",
        "The rest of a stage goes without the model.",
        {
            "stage": "name of the stage",
            "reason": "budget_spent, out_of_time or network",
        },
        "The tokens of the day are spent, the stage is over its time, or ten calls in "
        "a row failed. Once for each stage.",
        "anomaly",
    ),
    Record(
        "app.content.run",
        "error",
        "The content run crashed.",
        {},
        "A stage raised; the run is recorded and the lease given back.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.content.run",
        "warning",
        "The content run was cancelled.",
        {},
        "The process was asked to stop during a run; what is stored is kept.",
        "anomaly",
    ),
    Record(
        "app.content.run",
        "error",
        "The content run published nothing.",
        {
            "outcome": "gated, deadline, lease_lost or crashed",
            "reasons": "what the gate refused, or the error of a crash",
        },
        "A run ended without an edition and nobody had asked for that.",
        "anomaly",
    ),
    Record(
        "app.content.summaries",
        "warning",
        "A summary held nothing but addresses.",
        {"event_id": "the event"},
        "Nothing was left of a headline or a text once its links were removed; the "
        "summary counts as failed.",
        "anomaly",
    ),
    Record(
        "app.pipeline.edit",
        "warning",
        "Stories were not merged; the pool stays as it is.",
        {"error": "the model error", "entries": "number of entries of the pool"},
        "The model call of the review of a content run failed.",
        "anomaly",
    ),
    Record(
        "app.pipeline.edit",
        "warning",
        "Editor review failed; keeping the selection.",
        {"error": "the model error"},
        "The model call of the review stage failed; the selection goes on unchanged.",
        "anomaly",
    ),
    Record(
        "app.pipeline.embed",
        "error",
        "Items did not leave the unembedded set after being stored; stopping.",
        {"batch": "which request for unembedded items returned the repeat, from 1"},
        "The embed stage was handed items it had already stored vectors for.",
        "anomaly",
    ),
    # The daily maintenance and the import of version 3.
    Record(
        "app.maintenance.run",
        "error",
        "Maintenance step failed.",
        {
            "step": "name of the step",
            "error": "type of the exception",
            "frames": "where it was raised, without its text",
        },
        "A step of `aid maintain` raised. The other steps still run, and the command "
        "exits with 1.",
        "anomaly",
    ),
    Record(
        "app.maintenance.run",
        "warning",
        "The maintenance run was cancelled.",
        {},
        "The process was told to stop; the next run goes on from there.",
        "anomaly",
    ),
    Record(
        "app.commands.import_legacy",
        "error",
        "Import failed.",
        {
            "error": "type of the exception",
            "frames": "where it was raised, without its text",
        },
        "`aid import-legacy` raised and stored nothing. The text of the error is left "
        "out, since it can quote an address.",
        "anomaly",
    ),
    Record(
        "app.cli",
        "error",
        "Command crashed.",
        {},
        "A command of `aid` raised. The traceback goes through the log, which takes "
        "secrets out of it, and the command exits with 1.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.pipeline.run",
        "error",
        "Invariant check failed.",
        {},
        "The check of the stored state at the end of a run raised. The run's outcome "
        "stands.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.pipeline.run",
        "error",
        "Invariant violated.",
        {
            "invariant": "id of the invariant, I2 to I6",
            "detail": "the rows that break it",
        },
        "The stored state breaks an invariant once a run is over; one record per "
        "violation. `aid verify` prints the same.",
        "anomaly",
    ),
    Record(
        "app.pipeline.links",
        "error",
        "Applying feedback failed.",
        {"error": "the feedback error"},
        "A valid feedback link could not be applied.",
        "anomaly",
    ),
    Record(
        "app.pipeline.links",
        "info",
        "Feedback recorded.",
        {
            "signal": "`more_like_this`, `less_like_this`, `mute_source` or "
            "`pin_thread`",
            "event_id": "id of the event the link was about, or None",
        },
        "A feedback link was applied.",
        "owner",
    ),
    Record(
        "app.pipeline.originals",
        "warning",
        "Tracing an original failed.",
        {"error": "the model error"},
        "The model call that picks the original of an article failed; the article "
        "is kept as it is.",
        "anomaly",
    ),
    Record(
        "app.pipeline.quiz",
        "info",
        "Quiz answer recorded.",
        {
            "digest_id": "id of the digest the question was in",
            "question": "which question",
            "answer": "the answer chosen",
        },
        "A quiz link was applied.",
        "owner",
    ),
    Record(
        "app.pipeline.rank",
        "warning",
        "Relevance scoring failed; falling back to heuristic scores.",
        {
            "error": "the model error",
            "events": "number of events in the batch that was not scored",
        },
        "The model call of a ranking batch failed.",
        "anomaly",
    ),
    Record(
        "app.pipeline.rank",
        "warning",
        "Model returned no score for event; using the heuristic score.",
        {"event_id": "id of the event the reply left out"},
        "A ranking reply has no score for an event of its batch.",
        "anomaly",
    ),
    Record(
        "app.pipeline.rank",
        "warning",
        "The model scored nearly a whole batch as worthless; using heuristic scores.",
        {"events": "number of events in the batch"},
        "At least 80 % of a batch of five or more got a score near zero. A page may "
        "have told the model to do so. The scores are not stored.",
        "anomaly",
    ),
    Record(
        "app.pipeline.same_story",
        "warning",
        "The model grouped stories that are not alike; they stay apart.",
        {
            "entries": "number of places in the groups that were refused",
            "groups": "number of groups in the reply",
        },
        "The vectors do not confirm a group of the review, or it is too large. A page "
        "may have told the model to make it.",
        "anomaly",
    ),
    Record(
        "app.pipeline.rank",
        "warning",
        "Event refers to a missing thread.",
        {"thread_id": "id of the thread that was not found"},
        "An event to rank names a thread that no longer exists.",
        "anomaly",
    ),
    # The run.
    Record(
        "app.pipeline.run",
        "info",
        "Stage finished.",
        {
            "stage": "name of the stage",
            "seconds": "how long it took, four decimals",
        },
        "A stage of a run ended without raising.",
        "instrument",
    ),
    Record(
        "app.pipeline.run",
        "error",
        "Digest delivery failed.",
        {"error": "the email error"},
        "The email adapter returned an error for a digest; the digest stays stored "
        "as failed and the next hourly run sends it again.",
        "anomaly",
    ),
    Record(
        "app.pipeline.run",
        "info",
        "Digest sent.",
        {
            "digest_id": "id of the digest",
            "message_id": "id the email provider gave the message",
        },
        "The email adapter accepted a digest.",
        "outcome",
    ),
    Record(
        "app.pipeline.run",
        "info",
        "Dry run: digest built, not sent.",
        {"digest_id": "id the digest would have had; it is not stored"},
        "A dry run reached the end of the compose stage.",
        "outcome",
    ),
    Record(
        "app.pipeline.run",
        "info",
        "Resending today's undelivered digest.",
        {"digest_id": "id of the stored digest"},
        "A run finds a digest of the same local day that was stored and not sent.",
        "outcome",
    ),
    Record(
        "app.pipeline.run",
        "info",
        "Run skipped by schedule.",
        {"reason": "`before_delivery_hour` or `already_sent_today`"},
        "A run that was not forced starts when no digest is due.",
        "outcome",
    ),
    Record(
        "app.pipeline.run",
        "warning",
        "Run refused: no delivery email configured.",
        {},
        "A digest is due, or the run is forced, and the profile has no address.",
        "anomaly",
    ),
    Record(
        "app.pipeline.run",
        "warning",
        "Run skipped: today's delivery attempts are used up.",
        {"failures": "number of failed runs since the start of the local day"},
        "A run that was not forced starts after the day's limit of failed runs.",
        "anomaly",
    ),
    Record(
        "app.pipeline.run",
        "warning",
        "Pipeline run cancelled.",
        {},
        "A run was cancelled after it had started, for example by SIGTERM.",
        "anomaly",
    ),
    Record(
        "app.pipeline.run",
        "error",
        "Pipeline run crashed.",
        {},
        "A run raised after it had started.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.pipeline.run",
        "info",
        "Pipeline run finished.",
        {
            "outcome": "`sent`, `skipped` or `dry_run`",
            "reason": "`sent`, `dry run`, or why the run was skipped",
        },
        "A run that had started ended without failing.",
        "outcome",
    ),
    Record(
        "app.pipeline.run",
        "error",
        "Pipeline run failed.",
        {"reason": "the error the run failed with"},
        "A run that had started ended as failed: every summary failed, or the "
        "digest could not be delivered. A dry run that failed is logged here too, "
        "though the `runs` table records it as a dry run.",
        "anomaly",
    ),
    Record(
        "app.pipeline.run",
        "warning",
        "Run skipped: another run holds the lease.",
        {},
        "A run starts while another run holds the pipeline lease.",
        "anomaly",
    ),
    Record(
        "app.pipeline.schedule",
        "warning",
        "Unknown timezone; using UTC.",
        {"timezone": "the name that was not found"},
        "The profile names a timezone the system does not know.",
        "anomaly",
    ),
    Record(
        "app.pipeline.summarise",
        "error",
        "Event summary failed.",
        {"event_id": "id of the event", "error": "the model error"},
        "The model call that summarises an event failed.",
        "anomaly",
    ),
    Record(
        "app.pipeline.summarise",
        "warning",
        "Dropped takes not found in input.",
        {
            "event_id": "id of the event",
            "dropped": "number of takes the model wrote that quote nothing in the "
            "items",
        },
        "A summary contains at least one take whose quote is in none of the items.",
        "anomaly",
    ),
    Record(
        "app.pipeline.summarise",
        "warning",
        "Event summary failed; event skipped.",
        {"event_id": "id of the event", "error": "the summarise error"},
        "An event is left out of the digest because it has no summary.",
        "anomaly",
    ),
    Record(
        "app.pipeline.threads",
        "warning",
        "Event to link was not found.",
        {"event_id": "id of the event"},
        "The threads stage was handed the id of an event that is not stored.",
        "anomaly",
    ),
    Record(
        "app.pipeline.threads",
        "warning",
        "Event refers to a missing thread; relinking it.",
        {
            "event_id": "id of the event",
            "thread_id": "id of the thread that was not found",
        },
        "An event names a thread that no longer exists.",
        "anomaly",
    ),
    Record(
        "app.pipeline.threads",
        "info",
        "Thread pin changed.",
        {"thread_id": "id of the thread", "pinned": "the new state"},
        "The owner pinned or unpinned a thread.",
        "owner",
    ),
    # Sources.
    Record(
        "app.sources._common",
        "warning",
        "Source answered with an error status.",
        {"url": "the URL the adapter asked for", "status": "the HTTP status"},
        "The feed or API of an RSS, YouTube, Hacker News, Bluesky or Reddit source "
        "answered outside 2xx. The source is then recorded as `fetch_failed`.",
        "anomaly",
    ),
    Record(
        "app.sources.fetch_all",
        "warning",
        "Source fetch hit its deadline.",
        {"source": "id of the source"},
        "An adapter did not return within the deadline for one source.",
        "anomaly",
    ),
    Record(
        "app.sources.fetch_all",
        "error",
        "Source adapter raised.",
        {"source": "id of the source"},
        "An adapter raised while fetching a source.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.sources.fetch_all",
        "error",
        "Source fetch failed.",
        {
            "source": "id of the source",
            "error": "the fetch error",
            "detail": "the kind of an unsupported source, `deadline`, the text of "
            "an exception, or None",
        },
        "A source is recorded as unhealthy for this run.",
        "anomaly",
    ),
    Record(
        "app.sources.hn",
        "warning",
        "Failed to fetch HN comments.",
        {"story": "id of the story"},
        "The request for the comments of a story failed; the story is kept "
        "without them.",
        "anomaly",
    ),
    Record(
        "app.sources.hn",
        "warning",
        "Unexpected HN item payload.",
        {"story": "id of the story"},
        "The comments of a story came back in a shape the adapter does not know.",
        "anomaly",
    ),
    Record(
        "app.sources.x",
        "warning",
        "Skipped a tweet that did not normalise.",
        {"tweet_id": "id of the tweet", "error": "the normalise error"},
        "A tweet of the timeline could not be made into an item.",
        "anomaly",
    ),
    Record(
        "app.sources.xiaohongshu",
        "warning",
        "Note page failed to render; using feed card only.",
        {"note_id": "id of the note", "error": "the browser error"},
        "The browser could not load the page of a note.",
        "anomaly",
    ),
    Record(
        "app.sources.xiaohongshu",
        "warning",
        "Note page extraction did not match the expected shape.",
        {"note_id": "id of the note", "issues": "number of validation problems"},
        "The script run in a note page returned something the adapter cannot read.",
        "anomaly",
    ),
    Record(
        "app.sources.xiaohongshu",
        "warning",
        "Note page looks like a login wall; using feed card only.",
        {"note_id": "id of the note"},
        "A note page has no text and no title, which is what an expired cookie gives.",
        "anomaly",
    ),
    Record(
        "app.sources.xiaohongshu",
        "warning",
        "Skipped a note that did not normalise.",
        {"note_id": "id of the note", "error": "the normalise error"},
        "A note of the feed could not be made into an item.",
        "anomaly",
    ),
    # The heartbeat of a lease.
    Record(
        "app.lease_heartbeat",
        "error",
        "The lease could not be renewed.",
        {"lease": "name of the lease"},
        "The database failed during a renewal; the next one is tried as usual.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.lease_heartbeat",
        "error",
        "Another holder took the lease.",
        {"lease": "name of the lease"},
        "The lease expired unrenewed and another process has it, so this run can "
        "publish nothing.",
        "anomaly",
    ),
    # The web process and the operator commands. No record of theirs has the text of
    # an exception, which can quote an address.
    Record(
        "app.web.request_log",
        "error",
        "Request failed.",
        {"error": "class of the exception", "frames": "where it was raised"},
        "A handler raised; the client got the page of an unexpected error.",
        "anomaly",
    ),
    Record(
        "app.web.readiness",
        "warning",
        "Not ready: the database cannot be read.",
        {"error": "class of the exception", "frames": "where it was raised"},
        "The database did not answer within three seconds, or refused.",
        "anomaly",
    ),
    Record(
        "app.web.readiness",
        "warning",
        "Not ready: the schema is not one this code knows.",
        {
            "version": "number of the newest migration",
            "minimum": "the lowest this code can use",
            "maximum": "the highest",
        },
        "The migrations have not run, or a later release has removed something.",
        "anomaly",
    ),
    Record(
        "app.web.webhook",
        "warning",
        "Webhook refused.",
        {"reason": "`bad_signature`, `stale` or `malformed`"},
        "A request to the webhook was not signed by the provider, was too old, or is "
        "no event.",
        "anomaly",
    ),
    Record(
        "app.web.account_mail",
        "warning",
        "Hourly limit of account mail reached.",
        {
            "budget": "`sign_up`, `login`, `known_browser` or `unsubscribe`",
            "limit": "SIGNUP_MAILS_PER_HOUR",
        },
        "No more account mail of this kind goes out this hour; the pages say what they "
        "always say.",
        "anomaly",
    ),
    Record(
        "app.commands.admin",
        "error",
        "Operator command failed.",
        {"error": "class of the exception", "frames": "where it was raised"},
        "An operator command raised; its transaction is rolled back.",
        "anomaly",
    ),
    # The delivery worker.
    Record(
        "app.delivery.batches",
        "warning",
        "A batch is not rendered as it was the first time.",
        {"batch_id": "id of the batch", "attempts": "attempts so far, with this one"},
        "The batch of a worker that died is repeated after a setting, a key or the "
        "program changed. It keeps its key, so nobody gets two digests.",
        "anomaly",
    ),
    Record(
        "app.delivery.digests",
        "error",
        "The delivery loop failed; trying again.",
        {},
        "A round of the delivery loop raised, most likely because the database was "
        "away.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.delivery.digests",
        "error",
        "A digest could not be built.",
        {"delivery_id": "id of the delivery"},
        "The digest of one reader raised while it was made. It is tried again until "
        "its attempts are used up.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.delivery.digests",
        "error",
        "Sending a batch failed; it will be repeated.",
        {},
        "Something nobody expected happened while a batch was sent or its outcome was "
        "stored. The batch is claimed again and repeated under its key.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.delivery.editions",
        "error",
        "Edition refused: an entry is not what an entry may be.",
        {
            "edition_id": "id of the edition",
            "event_id": "event of the first such entry",
            "problem": "what is wrong with it, in one word",
        },
        "A fragment holds markup that the template does not write, or the signals "
        "cannot be read. The edition before it is used.",
        "anomaly",
    ),
    Record(
        "app.delivery.figures",
        "error",
        "The figures could not be read; trying again.",
        {},
        "The queries behind the gauges raised; the gauges keep their values.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.delivery.outbox",
        "error",
        "The outbox loop failed; trying again.",
        {},
        "A round of the loop that sends account mails raised.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.delivery.outbox",
        "error",
        "A mail could not be written.",
        {"mail_id": "id of the row in the outbox"},
        "A row of the outbox is not what the accounts write.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.delivery.outbox",
        "error",
        "The provider refuses the account mails; they wait.",
        {"error": "the EmailError", "wait_seconds": "time until the next attempt"},
        "The key or the transactional domain was refused.",
        "anomaly",
    ),
    Record(
        "app.delivery.sending",
        "error",
        "The provider refuses this service; sending stops for a while.",
        {"error": "the EmailError", "wait_seconds": "time until the next attempt"},
        "The key or the domain of the digests was refused. No reader is to blame.",
        "anomaly",
    ),
    Record(
        "app.delivery.sending",
        "error",
        "The provider refuses every batch; sending stops for a while.",
        {"code": "the provider's name of the error"},
        "Many batches in a row were refused for their content and none was accepted.",
        "anomaly",
    ),
    Record(
        "app.delivery.sending",
        "error",
        "Batch ended without a known outcome.",
        {"batch_id": "id of the batch", "error": "conflict, too_late or gone"},
        "The digests in it may have arrived. They count as sent.",
        "anomaly",
    ),
    Record(
        "app.delivery.sending",
        "error",
        "The outcome of a request could not be stored; trying again.",
        {"attempt": "number of the attempt that failed"},
        "The database failed after the provider had answered.",
        "anomaly",
    ),
    Record(
        "app.delivery.sending",
        "error",
        "The outcome of a request is not stored; it will be asked for again.",
        {},
        "The database failed at every attempt to store what the provider answered. The "
        "batch or the mail is claimed again and repeated under its key.",
        "anomaly",
    ),
    Record(
        "app.delivery.sending",
        "info",
        "Batch sent.",
        {
            "batch_id": "id of the batch, which `deliveries.batch_id` names",
            "deliveries": "number of digests in it",
            "unknown": "number of members without a message in this attempt",
            "attempts": "how often the provider was asked",
        },
        "The provider accepted a batch and that is stored.",
        "outcome",
    ),
    Record(
        "app.delivery.watch",
        "error",
        "Digests paused: too many bounces or complaints.",
        {
            "sends": "digests looked at",
            "bounces": "hard bounces among them",
            "complaints": "complaints among them",
        },
        "The ratio passed BOUNCE_PAUSE_RATIO or COMPLAINT_PAUSE_RATIO. An operator "
        "resumes with `aid admin resume delivery_paused`.",
        "anomaly",
    ),
    Record(
        "app.delivery.worker",
        "error",
        "Queueing the digests failed; trying again.",
        {},
        "A tick raised; the next one queues whoever is missing.",
        "anomaly",
        traceback=True,
    ),
)

BY_MESSAGE: dict[str, Record] = {record.message: record for record in RECORDS}

# Classes of records that are not interface, with the reason.
LEFT_OUT: tuple[tuple[str, str], ...] = (
    (
        "Every record at debug level",
        "They trace single connections, model replies and entries an adapter "
        "skipped. They are off at the default level and are read while debugging "
        "one module with its source open.",
    ),
    (
        "Counts at the end of a stage or of a source adapter, at info level",
        "`Sources fetched.`, `Events grouped.`, `Scored events.` and the like "
        "narrate progress. What they count is stored: `source_runs` has the items "
        "per source, and the digest has what was selected. `Clustered recent "
        "items.` is the exception, because a test reads its count of "
        "near-duplicates.",
    ),
    (
        "Steps of a stage, at info level",
        "`Traced an article to its original.`, `Matched event to pinned thread.`, "
        "`Reddit rate limit reached; retrying once.` and the like say that a "
        "normal step happened. The result of the step is in the digest.",
    ),
    (
        "Start-up and housekeeping, at info level",
        "`API started.`, `Loading the embedding model.`, `Applied database "
        "migrations.` and `Database backed up.`. The command line prints the "
        "migrations, and the backup is a file the operator can list.",
    ),
)
