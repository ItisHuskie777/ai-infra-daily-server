"""The log records that are part of the service's interface.

A record is listed here when someone acts on it or something reads it:

- `anomaly`: it is logged at warning level or above. Something failed, was refused or
  was replaced by a fallback, and the operator may have to do something about it.
- `outcome`: it says how a run ended or what was sent, whatever its level.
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
        "app.adapters.identity_provider",
        "warning",
        "The identity provider cannot be used.",
        {"reason": "what was missing or wrong, from a fixed list"},
        "The provider did not answer, or not with what OpenID Connect says. Nobody "
        "can log in meanwhile; what was read last is used for a day.",
        "anomaly",
    ),
    Record(
        "app.adapters.identity_provider",
        "warning",
        "The identity provider refuses this service.",
        {
            "status": "of the answer",
            "error": "the code of RFC 6749, or `other`",
        },
        "The token endpoint refuses the client: a wrong or expired secret, or a "
        "registration that does not fit.",
        "anomaly",
    ),
    Record(
        "app.adapters.identity_provider",
        "warning",
        "ID token refused.",
        {"reason": "the check that failed, from a fixed list"},
        "A token of the provider did not pass a check. Nobody was logged in.",
        "anomaly",
    ),
    Record(
        "app.web.oidc",
        "warning",
        "The identity provider does not say when somebody logged in.",
        {},
        "It names the claim auth_time in its discovery document and leaves it out of "
        "the token. A login for the account page was refused.",
        "anomaly",
    ),
    Record(
        "app.web.oidc",
        "warning",
        "The identity provider refused a login request.",
        {},
        "The provider sent a browser back with an error that no reader causes, such "
        "as a scope or an address that is not registered.",
        "anomaly",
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
        {
            "delay_seconds": "the wait before the next attempt",
            "error": "name of the exception",
        },
        "The server refused a connection, no server answered, or the one that did is "
        "a standby.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "The database server is read-only; connecting again.",
        {},
        "A write was refused, or readiness asked. The server became a standby, or its "
        "disk is full.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "No database connection was free in time.",
        {"connections": "the size of the pool"},
        "Every connection of the process was in use for longer than a task may wait.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "A migration waits for a table that is in use; trying again.",
        {
            "migration": "file name of the migration",
            "delay_seconds": "the wait before the next attempt",
        },
        "A long transaction holds a table that the migration changes. The service goes "
        "on in between.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "error",
        "A migration gave up: a table it needs stayed in use.",
        {"migration": "file name of the migration"},
        "Every attempt met the lock. Nothing of the file is applied.",
        "anomaly",
    ),
    Record(
        "app.adapters.postgres",
        "warning",
        "A database statement failed; trying again.",
        {
            "error": "name of the exception",
            "attempt": "how many times it has been tried",
        },
        "The server undid a statement because of a deadlock, a conflict or a lock it "
        "waited for too long, or the connection broke under a read.",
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
        "Email provider took too long to finish its answer.",
        {},
        "The answer did not end in time. The batch may have been accepted, so it is "
        "asked for again under its key.",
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
        "app.adapters.http",
        "warning",
        "HTTP response in an unreadable coding.",
        {"url": "the URL asked for"},
        "The body of an answer is compressed in a way that was not asked for, more "
        "than once, or is damaged. It was dropped.",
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
    # The API process.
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
    # The content run.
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
        "warning",
        "The edition is small because there was little news.",
        {
            "entries": "how many the edition has",
            "items": "how many items the scored events had",
        },
        "An edition far below the usual size was published, since the sources "
        "answered and the usual part of the items became entries.",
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
        "app.content.turns",
        "warning",
        "New turns of stories were told by a rule and not by the model.",
        {"error": "the model error", "pairs": "number of pairs of the call"},
        "The model did not say whether later reports continue a story. The rule tells "
        "more of them, so a reader can get a story twice.",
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
        "app.pipeline.originals",
        "warning",
        "Tracing an original failed.",
        {"error": "the model error"},
        "The model call that picks the original of an article failed; the article "
        "is kept as it is.",
        "anomaly",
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
        "app.delivery.calendar",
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
        "app.sources.fetch_all",
        "warning",
        "A source has published nothing for long.",
        {"source": "id of the source", "detail": "the day of its newest item"},
        "The source answers, and its newest item is months old: it has moved or ended.",
        "anomaly",
    ),
    Record(
        "app.sources.isolated_pages",
        "warning",
        "Reading linked pages failed.",
        {"error": "what ended the process that read them"},
        "The pages that an article links to were not read, so the entry stays without "
        "its original.",
        "anomaly",
    ),
    Record(
        "app.sources.page_worker",
        "warning",
        "Left out a linked page that is too large.",
        {"url": "the address asked for", "bytes": "size of what was read of it"},
        "One page would take the room of the others in the answer of the process.",
        "anomaly",
    ),
    Record(
        "app.sources.worker",
        "warning",
        "Left out an item that is too large.",
        {"source": "id of the source"},
        "The items of a source do not fit into the answer of its process, and this one "
        "is over its share without a single comment.",
        "anomaly",
    ),
    Record(
        "app.sources.page_worker",
        "error",
        "The process that reads pages raised.",
        {},
        "The process that reads the pages an article links to raised. None of them is "
        "used.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.sources.fetch_all",
        "error",
        "Most sources broke their limits in one run; none of them rests for it.",
        {"read": "number of sources that were read"},
        "More than half of the sources that were read, and at least three, broke a "
        "limit of their process. The cause is the machine or the service.",
        "anomaly",
    ),
    Record(
        "app.sources.worker",
        "error",
        "The process of a source raised.",
        {"source": "id of the source"},
        "An adapter raised in the process that reads its source. The source is then "
        "recorded as `adapter_raised`.",
        "anomaly",
        traceback=True,
    ),
    Record(
        "app.sources.pages",
        "warning",
        "Reading the pages of a source took too long.",
        {"read": "number of pages that were read in time"},
        "The time for the pages of new articles was over. The rest keep the text of "
        "the feed.",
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
        "Not ready: the database server is read-only.",
        {},
        "The address leads to a standby, or the server refuses writes.",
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
        "The last account mail of this kind has gone out for this hour. Whoever asks "
        "now is told to try again later, whatever the address.",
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
        "warning",
        "Digests ended because their workers were lost every time.",
        {
            "count": "how many the sweep ended for this reason",
            "deliveries": "ids of the first twenty",
        },
        "Every claim on a digest ran out: it probably kills the worker that has it.",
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
        "app.delivery.outbox",
        "error",
        "The provider refuses every account mail; they wait.",
        {},
        "Twenty in a row were refused as messages, so the fault is not in one of them.",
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
        "Mail paused: too many bounces or complaints.",
        {
            "flag": "`delivery_paused` or `signup_paused`",
            "sends": "digests or account mails sent in the last 20 hours or since "
            "the flag was last changed",
            "bounces": "those of them that bounced, softly too",
            "complaints": "those of them that drew a complaint",
            "dropped": "confirmation mails that waited and are not sent",
        },
        "The ratio passed BOUNCE_PAUSE_RATIO or COMPLAINT_PAUSE_RATIO. An operator "
        "resumes with `aid admin resume <flag>`.",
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
        "per source, and the edition has what was selected. `Clustered recent "
        "items.` is the exception, because a test reads its count of "
        "near-duplicates.",
    ),
    (
        "Steps of a stage, at info level",
        "`Traced an article to its original.`, "
        "`Content stage finished.` and the like say that a "
        "normal step happened. The result of the step is in the edition.",
    ),
    (
        "Start-up and housekeeping, at info level",
        "`API started.`, `Loading the embedding model.` and `Applied database "
        "migrations.`. The command line prints the migrations.",
    ),
)
