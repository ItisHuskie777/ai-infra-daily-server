# Personal data

For the people who decide about data protection, and for those who operate the service. It
describes the design and the database schema. It is not legal advice, and it is not the privacy
notice for readers. Every decision marked **open** belongs to the company and has not been taken.

## What is stored

| Data | Table | Why | Kept |
| --- | --- | --- | --- |
| Email address, status, timezone, delivery hour, language, length of the digest | `users` | To send the digest | Until deletion or unsubscription; then the address goes at once on deletion, and the row after 30 days. A sign-up that nobody confirmed: 7 days |
| Topics and keywords of interest | `users.interests_json` | To choose the stories | As above |
| Version of the consent text, time of the request for the mail, time of the consent, IP address the consent came from | `consents` | To show that the reader agreed | With the account |
| Muted sources and weights | `user_sources` | To choose the stories | With the account |
| Which stories were sent, when, with what result | `deliveries` | To send nothing twice | 30 days; the list of stories 14 days |
| Answers to feedback and quiz links | `reactions` | To choose the stories | With the account |
| Bounces, complaints and delivery reports, with the time and the sending domain of the mail | `email_events` | To stop mail that is not wanted | 90 days, or with the account |
| Sessions, with the time of the last login, and login tokens (only as hashes) | `sessions`, `login_tokens` | To sign in | Until they expire: 30 days and 15 minutes at most; 10 hours with a login through the company |
| With a login through the company: the name of the provider and its own identifier for the person | `identities` | To find the account at the next login | With the account |
| Of an attempt to log in there: three random numbers | Cookie `__Host-oidc`, in the browser only | To accept only an answer that this browser asked for | 10 minutes, or until the answer |
| A random number for the browser, the user id, and a keyed hash of both with the address, as proof that this browser was logged in to the account | Cookie `__Host-known`, in the browser only | So that strangers cannot use up the login mails of a reader | One year, also after logout, or until the account is deleted there. Without the account it proves nothing |
| Keyed hash of the code in a login mail, which covers the random number of the browser that waits | `login_tokens.code_mac` | To sign in with a mail that is read on another device | Until it is used; the row as above |
| The language of the pages: `en` or `zh` | Cookie `__Host-language`, in the browser only | To show the pages in it, also without a login | One year |
| That the login was asked for on the account page: the word `account` | Cookie `__Host-return`, in the browser only | To lead back there after the login | 15 minutes, or until the login ends |
| Address and purpose of a login mail | `outbox` | To send it | Deleted when sent, after one hour at the latest |
| Keyed hash of an address, reason | `suppressions` | To never write again to somebody who complained, or to an address that does not exist | Not limited; survives the account |
| The same after several temporary bounces | `suppressions`, with `expires_at` | To give a full mailbox some days of rest | `SOFT_BOUNCE_HOLD_DAYS`; the row goes with the next `aid maintain` |
| Keyed hash of an address or client, count | `rate_limits` | Against abuse | 1 day |
| Messages of a batch whose outcome is open, with the addresses in them | `send_batches.payload` | To repeat it with the same bytes | Until the outcome is known. The workers remove them within a minute when a reader in the batch deletes the account. When no worker runs, `aid maintain` does it, and removes all that are older than a day |
| Actions of operators, with user ids and no addresses | `audit_log` | To see who did what | 400 days |
| Outside the database, in the exports of [Restoring a backup](#restoring-a-backup): the random id and status of every account, and the keyed hash of each address suppressed for good | Files of the company | To write to nobody who left, after a restore | As long as the oldest backup |
| How a subscription ended: by its reader, or by a dead address | `audit_log` | To bring back only the second kind after a fault | 400 days |

The periods are those of the design, carried out by the daily job `aid maintain`. Topics and
keywords can say something about a person even where that is not intended.

The content run needs none of this. Its database role cannot read the tables above. It gets a
count of keywords that at least five readers share, without who they are.

Logs hold no email address, token or secret. Addresses appear as a keyed hash. The logs of an
ingress, load balancer or firewall in front of the service do hold client addresses, and their
query strings would hold tokens; see the check in
[operations/go-live.md](operations/go-live.md).

## Lawful basis

**Open.** The software asks for consent on the page that the link in the mail opens, shows the
text there above the button "Subscribe", and stores the record together with the activation of
the account. Without the button there is no subscription: signing up an address, or opening the
link, stores no consent. It can be withdrawn in one step. Whether consent is the right basis for the staff of a company, or whether
another one applies, is for the company to decide, and for its works council where there is one.
The text of the consent and the privacy notice have to match that decision.

`consents.text_version` names the text that a reader agreed to. A changed text gets a new version
and a new row; a row stays for as long as an account can have its version.

| Version | Text |
| --- | --- |
| `2026-12-29` | By subscribing you agree to receive one email a day with a digest of AI news. You need not answer the questions in it. If you do, we store your answers and use them to choose later stories. You can stop at any time with the link in every email. |
| `2026-12-28-zh` | 订阅即表示你同意每天接收一封 AI 新闻摘要邮件。邮件中的问题由你自愿回答，我们会保存你的回答，用来挑选以后的内容。每封邮件里都有退订链接，你可以随时停止接收。 |
| `2026-12-25`, before the release of 4.0 | By subscribing you agree to receive one email a day with a digest of AI news. The email shows what you see in it: your answers to its questions are stored to choose later stories. You can stop at any time with the link in every email. |

## Who else gets data

| Recipient | What | Data processing agreement | Place of processing |
| --- | --- | --- | --- |
| Mail provider (Resend) | Address, content of each mail, results | **Open** | **Open** |
| The identity provider of the company, if one is set | That somebody logs in to this service, and when. The service asks it for an address and an identifier, and stores no token of it | The company's own | The company's own |
| Hosting: cluster, database, backups | Everything above | **Open** | **Open** |
| Log and metrics systems | Logs without addresses; metrics have no personal data | **Open** | **Open** |
| Model provider | Public articles and posts. No data of a reader is put into a request | Not needed for readers; **open** for the people named in articles | **Open** |

The provider keeps the content and the recipients of the mails it sent for a time of its own.
How long is part of the agreement, and that time is **open**.

Tracking of opens and clicks has to be switched off at the provider for both sending domains.
The service does not use it, and nothing in this repository can switch it off or check it.

## The rights of a reader

| Right | How |
| --- | --- |
| To know and to take along | "Export" in the account, with every table above that names the reader, the block on their address and what operators did to the account included, or `aid admin user export <email> --actor <name>` |
| To correct | The settings page. A changed address needs a new account; with a login through the company it follows the provider at the next login |
| To erase | "Delete" in the account, or `aid admin user delete <email> --actor <name>` |
| To object | The unsubscribe link in every digest, the button of the mail client, or the form |

A reader whose address bounced for good, or who reported a mail as spam, gets no mail at all, the
login link included, and so cannot reach the account unless still logged in. The page after a login
request says so to everybody and names the support address. An operator then exports or deletes
the account with the commands above.

When the company has changed the address since the mail was sent, a report as spam also stops the
mail to the new address, since it is about the mail. A bounce is about the old address only.

What stays after deletion is the keyed hash of the address if it had bounced or complained, and
the entry in the audit log, which has the id only. Copies in backups, and the id in the exports
that go with them, stay until the backup is deleted.

## Log retention

**Open.** The service writes logs to standard output and keeps none. The proposal is 30 days for
its logs and at most 7 for those of the ingress.

## Restoring a backup

A backup holds readers who have since deleted their account or unsubscribed, and it does not know
which digests were sent after it was made. Without the steps below, a restore writes to people
who have left.

This needs exports kept **outside** the database and its backups. The role `aid_departures`, which
`deploy/postgres/roles.sh` makes, can read what they hold and nothing else: every account as a
random id with its status, and the keyed hash of every address that is suppressed for good. Save
this statement as `export.sql`:

```sql
WITH kept (kind, key, state, since) AS (
  SELECT 'user', id, status, '' FROM users
  UNION ALL
  SELECT 'suppression', email_hmac, reason, created_at FROM suppressions
  WHERE expires_at IS NULL
)
SELECT app_now() AS exported_at, kind, key, state, since FROM kept
UNION ALL
SELECT app_now(), 'end', '', count(*)::text, '' FROM kept;
```

Run it at least once a day, each time into a new file, in a place with its own access rules where
files are added and never changed:

```bash
file="departures-$(date -u +%Y%m%dT%H%M%SZ).csv"
psql "$DEPARTURES_URL" --no-psqlrc --quiet --csv --tuples-only --file export.sql > "$file.part" &&
  tail -n 1 "$file.part" | grep -Eq ',end,,[0-9]+,$' && mv "$file.part" "$file"
```

Every file is a full export, and its last row holds the number of the others. A file gets its name
only when that row is there; otherwise the command fails, and **somebody has to be told**, because
nothing in this service notices that an export is missing. Keep each file for as long as the oldest
backup lives.

What happened between the last export and the failure is lost. The gap is the interval of the
export, and whether a day is acceptable is **open**.

1. Stop `aid-api`, `aid-deliver`, and both CronJobs.
2. Restore into a new database, and run `aid migrate` if it is older than the release.
3. Before any worker starts, pause delivery:

   ```sql
   INSERT INTO system_flags (name, value, updated_at, updated_by)
   VALUES ('delivery_paused', 1, app_now(), 'restore')
   ON CONFLICT (name) DO UPDATE SET value = 1, updated_at = app_now(), updated_by = 'restore';
   ```

4. Replay the exports, all of these steps in one session of `psql` as the role that owns the tables.
   Make the table for them:

   ```sql
   CREATE TEMPORARY TABLE departures
     (exported_at TEXT, kind TEXT, key TEXT, state TEXT, since TEXT);
   ```

   In another shell, join **all** files, without choosing among them. Of a file that was cut off
   later, the last line is left out, because half a line would spoil the file after it:

   ```bash
   for file in departures-*.csv; do
     if tail -n 1 "$file" | grep -Eq ',end,,[0-9]+,$'; then awk 1 "$file"; else sed '$d' "$file"; fi
   done > all-departures.csv
   ```

   Load the result. Each row says from which export it is, and the statements below take what they
   need:

   ```text
   \copy departures FROM 'all-departures.csv' WITH (FORMAT csv)
   ```

   Find the newest export that is complete:

   ```sql
   CREATE TEMPORARY TABLE newest AS
   SELECT DISTINCT kind, key, state, since, exported_at FROM departures
   WHERE exported_at = (
     SELECT max(exported_at) FROM (
       SELECT exported_at FROM departures GROUP BY exported_at
       HAVING max(state) FILTER (WHERE kind = 'end')
         = (count(DISTINCT (kind, key)) FILTER (WHERE kind <> 'end'))::text
     ) AS complete
   );
   SELECT exported_at, count(*) FROM newest GROUP BY exported_at;
   ```

   This MUST print one row, with the time of the last export before the failure. If it prints
   none, or an older time, the last files are damaged or missing: find them before you go on.

   ```sql
   BEGIN;
   DELETE FROM users WHERE id IN
     (SELECT key FROM departures WHERE kind = 'user' AND state = 'deleted');
   DELETE FROM users WHERE id IN (SELECT key FROM departures WHERE kind = 'user')
     AND id NOT IN (SELECT key FROM newest WHERE kind = 'user')
     AND EXISTS (SELECT 1 FROM newest);
   UPDATE users u SET status = n.state, updated_at = app_now()
     FROM newest n WHERE n.kind = 'user' AND u.id = n.key
     AND n.state IN ('unsubscribed', 'suspended');
   INSERT INTO suppressions (email_hmac, reason, created_at)
     SELECT key, state, since FROM newest WHERE kind = 'suppression'
     ON CONFLICT (email_hmac) DO UPDATE SET reason = excluded.reason,
       created_at = excluded.created_at, expires_at = NULL;
   UPDATE deliveries SET state = 'cancelled', finished_at = app_now()
     WHERE state IN ('queued', 'claimed', 'built', 'sending');
   UPDATE send_batches SET state = 'dissolved', finished_at = app_now()
     WHERE state IN ('pending', 'sending');
   DELETE FROM outbox;
   COMMIT;
   ```

   A deletion is final, so it is taken from every export. So is the removal of an account 30 days
   after its reader unsubscribed: the account is in an older export and no longer in the newest. The
   other states can be undone, so only the newest export counts: who subscribed again later, or had a
   suppression lifted, is not stopped by an older file. What the backup itself holds stays: if a
   reader came back after the backup was made, they are still unsubscribed or suppressed, which is
   the better mistake. They can sign up again, and `aid admin user unsuppress` lifts the other. An
   address that the company login changed since the backup is the old one until the next login.
5. Rows of `users` that are due for removal are removed by the next `aid maintain`.
6. Start the API. Leave delivery paused until the next day's first delivery hour if digests of
   today may have been sent already; the restored database would send them again.
7. Resume delivery, and write down what was lost.

A test runs the commands of the export and of step 4 on small tables. The procedure as a whole has not been tried.

## Decisions the company has to take

- [ ] The lawful basis, and the text of the consent and of the privacy notice.
- [ ] Whether a data protection impact assessment is needed.
- [ ] Agreements with the processors above, the places of processing, and transfers to other
      countries.
- [ ] Whether the retention periods above are right, 400 days for the audit log and the unlimited
      list of suppressed addresses in particular.
- [ ] Retention of logs and backups, and the interval of the export of departures.
- [ ] Whether the IP address in the consent record is needed.
- [ ] Who answers requests of readers, and within what time.
- [ ] Who decides, and who is told, when data has leaked.
- [ ] How accounts of people who leave the company are found and deleted
      (`aid admin users deprovision` takes a list). A login through the company keeps them out of the
      account but does not end the digest:
      [operations/single-sign-on.md](operations/single-sign-on.md#when-somebody-leaves).
