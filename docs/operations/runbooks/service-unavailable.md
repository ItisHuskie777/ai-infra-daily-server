# The API or the database is away

While the API is away nobody can sign in, change settings or unsubscribe. Digests go on. While
the database is away, everything stops.

## No pod of the API answers

Alert `AidApiDown`.

```bash
kubectl -n ai-infra-daily get pods -l app.kubernetes.io/name=aid-api
kubectl -n ai-infra-daily logs -l app.kubernetes.io/name=aid-api --since=10m --tail=-1
kubectl -n ai-infra-daily get events --sort-by=.lastTimestamp | tail -20
```

- Pods run and are not ready: `/readyz` needs the database, and a schema that this version
  knows. See the database below. After a release, see whether the migration ended.
- Pods restart with exit code 3: the log names the setting.
- It began with a release: roll back ([kubernetes.md](../kubernetes.md#rolling-back)).
- Pods are ready: Prometheus cannot reach them. Compare its labels and namespace with the
  network policy `allow-prometheus`, and check the site from outside.

## No pod of the API is ready

Alert `AidApiNotReady`. The pods run, and `/readyz` refuses. The log says which it is:

- `Not ready: the database cannot be read.` or `the database server is read-only`: see
  [the database](#the-database-is-slow-or-away) and [failover](#the-database-failed-over).
- `Not ready: the schema is not one this code knows.`: the migration of the release did not run, or a
  newer one did. See [rolling back](../kubernetes.md#rolling-back).

## The site is not reached from outside

Alerts `AidSiteUnreachable`, `AidCertificateExpiring` and `AidOutsideProbeMissing`.

- `AidSiteUnreachable` alone: the pods are well, so look at DNS, the certificate and the ingress.

  ```bash
  curl -sv https://digest.example.org/healthz
  kubectl -n ai-infra-daily get ingress,endpointslices
  ```

- `AidCertificateExpiring`: whatever renews the secret `aid-tls` has not done so. Readers and mail
  programs refuse the site once it ends, and with it the links to unsubscribe.
- `AidOutsideProbeMissing`: the exporter outside the cluster is gone, or the job `aid-outside` was
  never set up. Until then nobody notices when only the way to the site is broken.

## The API answers with errors

Alerts `AidApiErrorsFast` and `AidApiErrorsSlow`.

```promql
topk(5, sum by (route, status) (rate(aid_http_requests_total{status=~"5.."}[5m])))
```

- All routes: the database, or the last release.
- One route: search the log for it. Each line has a request id, which joins the lines of one
  request.
- `/unsubscribe` or `/webhooks/resend` go first: the one is a promise to readers and to mail
  providers, and the other feeds the automatic pause.

## The database is slow or away

Alert `AidDatabasePoolFull`, or errors about connections in the logs of all commands. Commands
reconnect by themselves, so do not restart everything at once: that adds a wave of new
connections.

These need the administrator of the server; other roles see only their own sessions.

```sql
SELECT usename, state, wait_event_type, count(*) FROM pg_stat_activity
WHERE datname = 'aid' GROUP BY 1, 2, 3 ORDER BY 4 DESC;

SELECT pid, usename, now() - xact_start AS age, state, left(query, 80) FROM pg_stat_activity
WHERE datname = 'aid' AND xact_start < now() - interval '1 minute' ORDER BY age DESC;
```

- `too many connections`: compare with the table in
  [kubernetes.md](../kubernetes.md#scaling). Stop the content job first.
- One long transaction: find out what it is before ending it with `pg_terminate_backend`. The
  service opens none across a call to another system.
- Disk full: grow it. Do not delete files of the server.
- The server only reads, or another one has taken over: see the next section.

## The database failed over

The processes find the new server by themselves, through the address in `DATABASE_URL`. They drop a
connection to a server that has become read-only, and a worker repeats an unanswered batch under its
key, which the provider recognises. Do not restart anything. If the pods still say `read-only` after a
minute, the address leads to the old server.

First make sure that the old server takes no more writes. Then ask whether the standby that took over
was synchronous. Its administrator knows, or the metric does:

```promql
max_over_time(aid_database_failover_unsafe{job="aid-deliver"}[1h])
```

**It was synchronous** (0): nothing that was confirmed is lost. There is nothing to do.

**It was not, or nobody knows**: the last seconds of commits may be missing, and with them the record
of digests that the provider has taken. The workers would send those again under new keys. Within the
first minute, or as soon as you can:

```bash
aid() { kubectl -n ai-infra-daily exec deploy/aid-operator -- aid "$@"; }
aid admin pause delivery_paused --actor "$(whoami)"
aid admin status
```

1. Leave it paused until today's digests have expired, which is `DELIVERY_CUTOFF_HOURS` (6) after the
   last delivery hour. Some readers get none today. That is better than a second one, which many
   report as spam.
2. Resume before the first delivery hour of the next day:
   `aid admin resume delivery_paused --actor "$(whoami)"`.
3. Other commits of those seconds are gone as well: sign-ups, changed settings, deletions, and
   unsubscriptions. Look for `Unsubscribed.` and `Account deleted.` in the logs of the API from the
   minutes before the failover, and repeat what the database does not have. A deletion is
   repeated with `aid admin user delete <id>`. For an unsubscription, `aid admin user suspend <id>`
   and then `unsuspend <id>` leave the reader unsubscribed.
4. Compare the bounces and complaints at the provider with `email_events` for the same minutes.

Afterwards make the new standby synchronous, or the next failover ends the same way.

## No standby is synchronous

Alert `AidDatabaseNotSynchronous`. `synchronous_standby_names` is empty on the server that the workers
use: it was never set, or somebody or the software of the cluster took the standby out because it was
away. Nothing is wrong yet, and a failover now would lose commits.

The administrator of the server sees the standbys with `SELECT * FROM pg_stat_replication`. Bring the
standby back and set the name again, as in
[kubernetes.md](../kubernetes.md#the-database-server). If the server is a managed one that copies its
volume instead, `DATABASE_REPLICATION` has to be `storage`.

## Restoring a backup

If a backup has to be restored, set `delivery_paused` in the restored database before any
worker is started, and follow [`docs/privacy.md`](../../privacy.md#restoring-a-backup).
Otherwise today's digests go out a second time, and also to people who have left.

## Sign-up is paused

Alert `AidSignupPaused`. `aid admin status` says who set the flag. While it is set, nobody new can
sign up, and no confirmation mail goes out, also not by way of the login page. Readers log in as
usual.

- An operator set it against abuse: ask them.
- A worker (`aid deliver`) set it: too many account mails of the last 20 hours bounced or drew a
  complaint. The usual cause is somebody who signs up invented addresses, or the addresses of
  other people. The confirmation mails that waited were removed. Look at the client addresses in
  the logs of the ingress and block them there, narrow `SIGNUP_ALLOWED_DOMAINS`, or lower
  `SIGNUP_ADDRESSES_PER_IP_PER_HOUR`.

When the requests have stopped:

```bash
kubectl -n ai-infra-daily exec deploy/aid-operator -- \
  aid admin resume signup_paused --actor "$(whoami)"
```

Only mails sent after that count from then on, so events that are still to come about earlier ones
do not pause it again.
