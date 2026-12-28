# An edition has something in it that must not go out

A wrong summary, a harmful link, a story that has to be removed. Canary readers get an
edition up to 30 minutes before the others, and most reports come from them.

Speed matters more than precision here. Stop first and look afterwards. What is already at
the provider cannot be called back.

```bash
aid() { kubectl -n ai-infra-daily exec deploy/aid-operator -- aid "$@"; }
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

SELECT edition_id, event_id, section, rank, view_json::json->>'title' AS title FROM edition_entries
WHERE edition_id = '<edition>' ORDER BY rank;
```

A reader's own delivery names its edition too: `deliveries.edition_id`.

## Take it back

One story, by the event id from the query above:

```bash
aid admin event unpublish <event> --actor <name>
```

Use this for a story, even if you also withdraw the edition. It works for every edition at
once, the older ones and those still to be made, so no edition has to be named. When the
command has returned, no new batch has the event. It prints the events it took out: an entry
can join several events that tell one story, and those go together. If that was a mistake:

```bash
aid admin event republish <event> --actor <name>
```

That undoes all of them, except an event that another unpublished one keeps out. The command
then names the events to republish as well. Digests already sent today are not sent again.

The whole edition:

```bash
aid admin edition hold <edition> --actor <name>      # can be released again
aid admin edition revoke <edition> --actor <name>    # for good
```

**Without that edition the workers use the one before it, if it is young enough, and that one
often has the same story.** The next run, in at most an hour, makes a new edition from the
same news too. So unpublish the event first if the story is the problem. Holding or revoking
alone is right when the edition as a whole is wrong.

Digests that were built and not sent yet go back to the queue and are built again. A batch whose
request got no answer is not repeated: its digests end as `unknown`, since a changed one could
reach a reader twice. While its edition is only held, it waits, and is repeated after the release.

What `event unpublish` does not cover: later reports join the withdrawn event and stay out,
but reports that the clustering takes for a new event make an entry of their own. Look at the
next edition, and unpublish that event too if it is the same story. Until you have looked, you
can pause publishing:

```bash
aid admin pause publish_paused --actor <name>
```

If a source is the problem, switch it off:

```bash
aid admin source disable <source> --actor <name>
```

From the next content run on, none of its stored items is used, and a story that other sources
report too is written again without it. A run that is under way can still use them, and
editions that are already published keep them: unpublish those events, or hold the edition.

For a harmful domain, add it to `LINK_DOMAIN_BLOCKLIST` of the content job and of the workers,
and apply. The content run leaves it out of the next edition, and the workers out of every digest
that they build from then on.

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
