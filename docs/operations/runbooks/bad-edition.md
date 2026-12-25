# An edition has something in it that must not go out

A wrong summary, a harmful link, a story that has to be removed. Canary readers get an
edition up to 30 minutes before the others, and most reports come from them.

Speed matters more than precision here. Stop first and look afterwards. What is already at
the provider cannot be called back.

```bash
aid() { kubectl -n ai-infra-daily exec deploy/aid-api -- aid "$@"; }
```

## Stop it

If it is not clear at once which edition or story it is, stop all digests. This takes effect
within one loop of the workers, and login mail goes on:

```bash
aid admin pause delivery_paused --actor <name>
```

## Find the edition

```sql
SELECT id, state, published_at, released_at, entry_count FROM editions
ORDER BY created_at DESC LIMIT 5;

SELECT edition_id, event_id, section, rank, left(text_fragment, 80) FROM edition_entries
WHERE edition_id = '<edition>' ORDER BY rank;
```

A reader's own delivery names its edition too: `deliveries.edition_id`.

## Take it back

One story:

```bash
aid admin event unpublish <edition> <event> --actor <name>
```

The whole edition:

```bash
aid admin edition hold <edition> --actor <name>      # can be released again
aid admin edition revoke <edition> --actor <name>    # for good
```

Digests that were built from it and not sent yet go back to the queue and are built again.
Batches already on their way are sent as they are. Without that edition the workers use the
one before it, if it is young enough.

The next run in at most an hour makes a new edition from the same news. If the same story
would come back, pause publishing, or switch its source off:

```bash
aid admin pause publish_paused --actor <name>
aid admin source disable <source> --actor <name>
```

For a harmful domain, add it to `LINK_DOMAIN_BLOCKLIST` of the content job. It works from the
next edition on.

Then let digests go again:

```bash
aid admin resume delivery_paused --actor <name>
```

If delivery was paused for longer than the cutoff, today's digests expire. That is right: they
would arrive in the afternoon.

## Publishing is paused

Alert `AidPublishPaused`. Somebody set the flag and it has been on for an hour. The row in
`system_flags` says who and when, and `audit_log` has the entry. While it is on the edition
ages, and after six hours digests are held back.

```bash
aid admin resume publish_paused --actor <name>
```

## Tell the readers

Count who got it:

```sql
SELECT count(*) FROM deliveries
WHERE edition_id = '<edition>' AND state IN ('sending', 'sent', 'unknown');
```

Whether to write to them is a decision for the owner of the service, and for whoever is
responsible for data protection if the story was about a person. There is no command that
mails all readers.
