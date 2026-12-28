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
- Failover: the client has to follow the address. Batches that were on their way are repeated
  under their keys after the restart.

If a backup has to be restored, set `delivery_paused` in the restored database before any
worker is started, and follow [`docs/privacy.md`](../../privacy.md#restoring-a-backup).
Otherwise today's digests go out a second time, and also to people who have left.

## Sign-up is paused

Alert `AidSignupPaused`. `system_flags` says who set the flag. While it is set, nobody new can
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
kubectl -n ai-infra-daily exec deploy/aid-api -- \
  aid admin resume signup_paused --actor "$(whoami)"
```

Only mails sent after that count from then on, so events that are still to come about earlier ones
do not pause it again.
