# Kubernetes

The manifests are in `deploy/k8s`, built with kustomize:

| Directory | Contents |
| --- | --- |
| `base` | API, delivery workers, the pod for operator commands, content and purge jobs, ingress, network policies |
| `settings` | The settings of every command |
| `migrate` | The migration Job, run to its end before each release |
| `check` | A Job that checks settings, secrets and database with the new image before a rollout |
| `sql/pod.yaml` | A pod with `psql` for a person who looks for a fault; in no kustomization |
| `overlays/<name>/images`, `overlays/<name>/settings` | The images of the release and the settings of the installation, named once for all parts |
| `overlays/<name>/migrate`, `overlays/<name>/check`, `overlays/<name>/app` | What is applied, in this order |
| `secrets.example.yaml` | The names of the secrets; in no kustomization |

Every host, address and digest in the overlays is a placeholder.

## What the cluster has to provide

- Kubernetes 1.30 or later, for the `sleep` hook.
- A network plugin that enforces NetworkPolicy. Without one the policies do nothing.
- An ingress controller. The annotations are those of Traefik 3 in a namespace named
  `traefik`; for another one, change the annotations, the class and the policy
  `allow-ingress-controller`.
- Prometheus in a namespace named `monitoring`, with the label
  `app.kubernetes.io/name: prometheus` on its pods. `deploy/monitoring/prometheus.yaml`
  has the scrape jobs; the alert rules depend on their names. The job `aid-outside` needs a
  blackbox exporter that runs somewhere else than in this cluster.
- The metrics server, or something else that serves `metrics.k8s.io`. The API is scaled by its use of
  the processor; without that figure it stays at three pods.
- A certificate in the secret `aid-tls`.
- PostgreSQL 16 outside these manifests, with backups and two standbys as described
  [below](#the-database-server).

## The database server

**One address that follows the writable server.** The clients refuse a server that only reads, and
drop their connections when one becomes read-only. A list of hosts in the address is not enough: a
host that does not answer can use up the whole time for connecting.

**Two standbys, of which one confirms.** PostgreSQL confirms a commit to the service only when a standby
has it too. Without that a failover loses the last commits, and with them the record of batches that the
provider has already taken: those digests are built anew under other keys and arrive twice. In a
failover with five seconds of lag, 257 of 2,000 readers got two.

```sql
-- As the administrator of the server.
ALTER SYSTEM SET synchronous_standby_names = 'ANY 1 (*)';
SELECT pg_reload_conf();
SELECT application_name, state, sync_state FROM pg_stat_replication;  -- `quorum` or `sync`
```

Two are required. With only one, a standby that is away stops every write until it is back or taken
out of the setting; the alert `AidDatabaseCommitsHang` reports that.

With two, each commit is on one of them and not always on both. So **only the standby that has received
the most may be promoted**. In a failover in which the one that lagged was promoted, 200 of 2,000
readers got two digests; when the other one was, nobody did. The software that promotes must

- ask every standby for `pg_last_wal_receive_lsn()` and promote the highest, and leave the decision to
  a person when one of them does not answer;
- make sure that the old server accepts no writes any more.

Otherwise pause delivery after a failover, as the
[runbook](runbooks/service-unavailable.md#the-database-failed-over) says. `ANY 2 (*)` allows either to
be promoted, and stops every write when one of the two is away.

`DATABASE_REPLICATION` in `deploy/k8s/settings` says how this installation does it. With
`synchronous`, the check before each release and the alert `AidDatabaseNotSynchronous` notice when no
standby is named. Some managed services copy the volume to a second zone before a commit is
confirmed, and name no standby in PostgreSQL. Where the documentation of the service says so, set
`storage`; nothing here can check that.

**No pooler that shares sessions.** PgBouncer with `pool_mode` `transaction` or `statement` is not
supported. The service sets limits for a session, and `aid migrate` holds a lock in one.

## First installation

1. Make the roles and the database on the PostgreSQL server with
   `deploy/postgres/roles.sh`. It needs `psql` and `setsid`, and the address and password of a
   superuser or of an administrator with `CREATEROLE` and `CREATEDB`:

   ```bash
   export PGHOST=db.example.org PGUSER=admin PGPASSWORD=...
   export AID_MIGRATOR_PASSWORD=... AID_API_PASSWORD=... AID_APP_PASSWORD=...
   export AID_OPERATOR_PASSWORD=... AID_CONTENT_PASSWORD=... AID_MAINTAIN_PASSWORD=...
   export AID_READONLY_PASSWORD=... AID_DEPARTURES_PASSWORD=...
   deploy/postgres/roles.sh
   ```

   If it stops, mend the cause and run it again.
2. Take the digests of both images from the run of `.github/workflows/release.yml`, or build and
   push them, and write the digests into `overlays/production/images`:

   ```bash
   docker build -f deploy/Dockerfile --target runtime -t registry.example.org/aid-runtime .
   docker build -f deploy/Dockerfile --target content -t registry.example.org/aid-content .
   ```

3. In `overlays/production/app`, replace the host of the ingress and the address of the database. In
   `overlays/production/settings`, replace `TRUSTED_PROXIES` and add the remaining settings that are
   placeholders in `deploy/k8s/settings`: the senders, `COMPANY_ADDRESS`, `SUPPORT_EMAIL`,
   `PRIVACY_URL`, `SIGNUP_ALLOWED_DOMAINS`, `LLM_BASE_URL` and `LLM_MODEL`. The check of the release
   names each one that is left.
4. Create the namespace, the certificate of the authority that signed the one of the database server,
   and the secrets named in `secrets.example.yaml`:

   ```bash
   kubectl apply -f deploy/k8s/base/namespace.yaml
   kubectl -n ai-infra-daily create configmap aid-database-ca --from-file=ca.crt=database-ca.crt
   ```

   Every pod mounts that file, and does not start while the config map is missing.

5. Continue as for a release.

## Release

Releases stay out of the delivery window; see [rollout.md](rollout.md#the-delivery-window).

```bash
kubectl -n ai-infra-daily delete job aid-migrate aid-check --ignore-not-found
kubectl apply -k deploy/k8s/overlays/production/migrate &&
  deploy/k8s/wait-for-job.sh aid-migrate &&
  kubectl apply -k deploy/k8s/overlays/production/check &&
  deploy/k8s/wait-for-job.sh aid-check
```

The script waits for the end of a Job, prints its logs, and stops the chain as soon as the Job has
failed: `aid-check FAILED`. Any other end of the script, such as `Unable to connect to the server`,
says nothing about the Job, which goes on: start the chain again at the line of that script, and
delete no Job. Go on only after `aid-check ended well`:

```bash
kubectl diff -k deploy/k8s/overlays/production/app
kubectl apply -k deploy/k8s/overlays/production/app
kubectl -n ai-infra-daily rollout status deployment/aid-api
kubectl -n ai-infra-daily rollout status deployment/aid-deliver
```

A Job whose image cannot be pulled fails when its own time is up, after 30 minutes for the migration
and 20 for the check; `kubectl -n ai-infra-daily get pods` shows it earlier. Do not go on after a
failed migration: the running version keeps working on the old schema. One that fails with
`permission denied to create role` needs a role that is new: run `deploy/postgres/roles.sh` of the
release first, as in the first installation. A migration waits at
most three seconds at a time for a table that is in use, and tries again for about ten minutes, so
the service goes on meanwhile. If it gives up, find the long transaction and apply it again.

The check runs `aid config check --database` for each command with the image, the settings, the
secrets and the database role that the rollout is going to use. It reports what is missing, names that
are nearly a setting, values from the examples of this repository, an address with the role of another
command, a schema that does not fit, a missing synchronous standby, a database that confirms no
commit, and a `CANARY_HOLD_MINUTES` below the least hold of the database. Do
not go on while a line says `not ready`.

A line with `warning` stops nothing. There is one, about [connections](#scaling): the server allows
fewer than this deployment can open. A small installation may never need them.

The delivery workers are stopped before the new ones start (`Recreate`), because both
together would send above the agreed rate. Nothing is sent in between, and digests that
are due wait.

## Rolling back

Put the previous digests back into `overlays/production/images` and apply `app`. Do not run
the migration of the older version. Migrations only go forward and are written so that the
previous release works on the new schema.

The numbers of the migrations say whether that is so. `/readyz` accepts a schema from
version 2 to 99, and a migration that only adds something has a number in that range. One
that removes something has a number from 100, and a release that does not know it stays
unready. Before a rollback, compare the newest migration with the release you go back to:

```sql
SELECT max(name) FROM schema_migrations;
```

If it is 100 or above and the release accepts only 99, do not roll back; mend forward. The
rules for authors are in [`migrations/README.md`](../../migrations/README.md).

A new secret does not restart pods. After changing one:

```bash
kubectl -n ai-infra-daily rollout restart \
  deployment/aid-api deployment/aid-deliver deployment/aid-operator
```

## Operator commands

They run in the pod `aid-operator`, which does nothing by itself. It has a database role of its own:
the roles of the API and of the workers have the rights of their own statements and no more.

```bash
kubectl -n ai-infra-daily exec deploy/aid-operator -- aid admin status
kubectl -n ai-infra-daily exec deploy/aid-operator -- \
  aid admin pause delivery_paused --actor "$(whoami)"
```

`status` shows the flags and who set them, the newest editions and runs, digests by state and error,
open batches and failing sources. `aid admin user status <address> --actor "$(whoami)"` shows the last
digests of one reader. `--actor` is written to the audit log. If that pod does not run, the flags
can still be set by `POST /internal/flags` on the internal port of the API, with one of the
`OPERATOR_TOKENS`.

How long an edition is held for the readers who are no canaries is a rule in the database as well, so
that a content run that somebody else controls cannot go below it. The rule is 10 minutes after the
first migration and `CANARY_HOLD_MINUTES` is 30; the longer of the two counts. Only when the edition
before is stale do all readers get a new one as soon as the rule allows. A longer rule gives the
canary readers more time to report a fault and makes the digests of such a morning later. To change it:

```bash
kubectl -n ai-infra-daily exec deploy/aid-operator -- \
  aid admin editions min-hold --minutes 60 --actor "$(whoami)"
```

Whoever may `exec` into this namespace can do everything the service can, so restrict it.

## Looking into the database

For what `aid admin status` does not show. The role `aid_readonly` reads, sees no address, token,
mail or choice of a reader, and a statement of it is stopped after 30 seconds:

```bash
kubectl apply -f deploy/k8s/sql/pod.yaml
kubectl -n ai-infra-daily wait --for=condition=Ready --timeout=3m pod/aid-sql
kubectl -n ai-infra-daily exec -it aid-sql -- psql
kubectl -n ai-infra-daily delete pod aid-sql
```

The SQL in the runbooks works with it. Queries on `pg_stat_activity` and `pg_stat_replication` are
the exception: other roles see little there, so they need the administrator of the server.

## Taking over the preferences of version 3

`aid import-legacy` reads a file, and a pod has none of yours. It needs three tables of the old
database, so copy only those; digests and the rest stay where they are, and the file is far
below the 64 MiB that `/tmp` of a pod may hold. In the folder of the old database,
here `version-3.db`:

```bash
sqlite3 v3-import.sqlite3 "ATTACH 'version-3.db' AS old;
  CREATE TABLE schema_migrations AS SELECT name FROM old.schema_migrations;
  CREATE TABLE preferences AS SELECT key, value_json FROM old.preferences;
  CREATE TABLE sources AS SELECT id, enabled, weight, config_json FROM old.sources;"
```

Then, with one pod that has the role for it:

```bash
pod=deploy/aid-operator
kubectl -n ai-infra-daily exec -i "$pod" -- sh -c 'cat > /tmp/v3.sqlite3' < v3-import.sqlite3
kubectl -n ai-infra-daily exec "$pod" -- \
  aid import-legacy /tmp/v3.sqlite3 --email reader@example.org
kubectl -n ai-infra-daily exec "$pod" -- rm /tmp/v3.sqlite3
```

Do this after the first content run, which adds the sources; choices for a source that is not
there are passed over. The link in the mail works for 15 minutes; with a
[login through the company](single-sign-on.md) there is no mail, and the first login finds the account. Delete `v3-import.sqlite3` too:
it has the old owner's address, and the addresses of feeds can contain a key.

## Scaling

`replicas` of `aid-deliver` and `DELIVERY_WORKERS` have to be equal, since each worker
sends its share of `EMAIL_SENDS_PER_SECOND`. With fewer workers than the setting says, the
rate is not used; with more, it is exceeded.

At 50 messages per second, of which a tenth is kept for login mail, two workers handed over
50,000 digests in 18 minutes in the load test. One worker can send about 200 per second, so two are
enough for this rate, and the second is there for a failure. Add workers when the provider agrees to
more than 400 messages per second.
[capacity.md](capacity.md) has the figures and what they do not say.

The API has 3 to 6 pods (`HorizontalPodAutoscaler`), more when they use over 60 % of the processor they
ask for. One pod is one process and can use one core, so each asks for a whole one. The number matters
where a [mail gateway opens every link](capacity.md#when-a-mail-gateway-opens-every-link) of every
digest. Where none does, the pods are nearly idle, and `cpu: 250m` with two pods is enough. Do not
write `replicas` into the Deployment: each release would set the number back in the middle of the
load. A node that is drained takes one pod at a time (`PodDisruptionBudget`).

Database connections with the values in `base`:

| Process | Pods | Pool | Connections |
| --- | --- | --- | --- |
| API at its largest, one more during a release | 7 | 10 | 70 |
| Delivery workers | 2 | 10 | 20 |
| Content run, with one for its lease | 1 | 5 | 6 |
| Purge, with one for its lease | 1 | 2 | 3 |
| Migration, or the check with one for each of its containers | 1 | 6 | 6 |
| One operator command and one `psql` | 2 | 2 and 1 | 3 |
| Sum | | | 108 |

PostgreSQL allows 100 connections unless `max_connections` is raised, so **set it to 200**, on the
standbys first. A few belong to superusers, and backups, standbys and monitoring need some too.

The Job `aid-check` compares this sum (`--connections` in `deploy/k8s/check/job.yaml`) with
`max_connections` less what the server reserves, and warns when it is short. Change the number there
with the pods or the pools. It does not fail: a server behind a pooler that keeps sessions apart gets
fewer connections than the pods open.
