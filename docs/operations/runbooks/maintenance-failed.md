# The daily maintenance fails

`aid maintain` runs once a day. It deletes what is past its retention, counts the keywords the
content run may see, and copies approvals to use cookies into the audit log. No digest depends
on it, so this can wait for working hours. It cannot wait for weeks: personal data is then kept
for longer than [`../../privacy.md`](../../privacy.md) says, and the tables grow.

## The maintenance has not succeeded

Alert `AidMaintenanceStale`. The last success is over 50 hours old, so two daily runs in a row
did not succeed. On an installation where none ever has, the time counts from the first
migration. The delivery workers read the age from the database.

```sql
SELECT id, started_at, finished_at, stage, outcome, detail FROM runs
WHERE kind = 'maintain' ORDER BY started_at DESC LIMIT 5;
```

```bash
kubectl -n ai-infra-daily get cronjob,job -l app.kubernetes.io/name=aid-maintain
kubectl -n ai-infra-daily logs -l app.kubernetes.io/name=aid-maintain --tail=200
```

With Compose: `docker compose logs --tail=200 maintain`.

- No row for the last days: the job did not start or did not reach the database. The CronJob is
  suspended, its image cannot be pulled, or the password of `aid_maintain` is wrong. Exit code 3
  is the configuration, and the log names the setting.
- `failed`: a step failed or the run lost its lease. `detail` has `"is_done": false` at the step
  that failed, and the log line `Maintenance step failed.` has the type of the error. The other
  steps did their work. `InsufficientPrivilegeError` is a right that `aid_maintain` lacks:
  compare the database with `migrations/postgres/0002_grants.sql`.
- `cancelled`: the job was told to stop, by a drained node or after its hour.
  `abandoned`: the process was killed; `OOMKilled` is memory. `stage` says how far it came.
- No outcome: it is running, or it was killed and the next run will mark it.

Every step can be repeated, and a run goes on where the last one stopped. After the cause is
removed, do not wait for the night:

```bash
kubectl -n ai-infra-daily create job --from=cronjob/aid-maintain "aid-maintain-manual-$(date +%s)"
```

With Compose: `docker compose exec maintain aid maintain`. It prints a line for each step, and
the alert ends within minutes of a success. A run beside another one finds the lease taken and
does nothing.
