# Kubernetes

The manifests are in `deploy/k8s`, built with kustomize:

| Directory | Contents |
| --- | --- |
| `base` | API, delivery workers, content and purge jobs, ingress, network policies |
| `migrate` | The migration Job, run to its end before each release |
| `overlays/<name>/images` | The images of the release, named once for both parts |
| `overlays/<name>/app`, `overlays/<name>/migrate` | What is applied |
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
  has the two scrape jobs; the alert rules depend on their names.
- A certificate in the secret `aid-tls`.
- PostgreSQL 16 outside these manifests, with backups and a standby.

## First installation

1. Make the roles and the database on the PostgreSQL server with
   `deploy/postgres/roles.sh`.
2. Build and push both images, and write their digests into `overlays/production/images`:

   ```bash
   docker build -f deploy/Dockerfile --target runtime -t registry.example.org/aid-runtime .
   docker build -f deploy/Dockerfile --target content -t registry.example.org/aid-content .
   ```

3. In `overlays/production/app`, replace the host, `TRUSTED_PROXIES` and the address of the
   database, and add the remaining settings that are placeholders in `base`: the senders,
   `COMPANY_ADDRESS`, `SUPPORT_EMAIL`, `PRIVACY_URL`, `SIGNUP_ALLOWED_DOMAINS`,
   `LLM_BASE_URL` and `LLM_MODEL`.
4. Create the namespace, then the secrets named in `secrets.example.yaml`:

   ```bash
   kubectl apply -f deploy/k8s/base/namespace.yaml
   ```

5. Continue as for a release.

## Release

Releases stay out of the delivery window; see [rollout.md](rollout.md#the-delivery-window).

```bash
kubectl -n ai-infra-daily delete job aid-migrate --ignore-not-found
kubectl apply -k deploy/k8s/overlays/production/migrate
kubectl -n ai-infra-daily wait --for=condition=complete --timeout=30m job/aid-migrate
kubectl diff -k deploy/k8s/overlays/production/app
kubectl apply -k deploy/k8s/overlays/production/app
kubectl -n ai-infra-daily rollout status deployment/aid-api
kubectl -n ai-infra-daily rollout status deployment/aid-deliver
```

`wait` also ends when the time is up, so read the logs of the job if it fails. Do not go on
after a failed migration: the running version keeps working on the old schema.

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
kubectl -n ai-infra-daily rollout restart deployment/aid-api deployment/aid-deliver
```

## Operator commands

They run in a pod of the API, which has the database role they need:

```bash
kubectl -n ai-infra-daily exec deploy/aid-api -- \
  aid admin pause delivery_paused --actor "$(whoami)"
```

`--actor` is written to the audit log. If no pod of the API runs, use `deploy/aid-deliver`.
Whoever may `exec` into this namespace can do everything the service can, so restrict it.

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

Name one pod, since `deploy/aid-api` can mean another one each time:

```bash
pod=$(kubectl -n ai-infra-daily get pods -l app.kubernetes.io/name=aid-api \
  --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')
kubectl -n ai-infra-daily exec -i "$pod" -- sh -c 'cat > /tmp/v3.sqlite3' < v3-import.sqlite3
kubectl -n ai-infra-daily exec "$pod" -- \
  aid import-legacy /tmp/v3.sqlite3 --email reader@example.org
kubectl -n ai-infra-daily exec "$pod" -- rm /tmp/v3.sqlite3
```

Do this after the first content run, which adds the sources; choices for a source that is not
there are passed over. The link in the mail works for 15 minutes. Delete `v3-import.sqlite3` too:
it has the old owner's address, and the addresses of feeds can contain a key.

## Scaling

`replicas` of `aid-deliver` and `DELIVERY_WORKERS` have to be equal, since each worker
sends its share of `EMAIL_SENDS_PER_SECOND`. With fewer workers than the setting says, the
rate is not used; with more, it is exceeded.

At 50 messages per second, of which a tenth is kept for login mail, two workers handed over
50,000 digests in 18 minutes in the load test. One worker can send about 55 per second, so two are
enough for this rate, and the second is there for a failure. Add workers when the provider agrees to
more than 100 messages per second. The provider's own limit counts requests. One request may hold 100
messages, but only 17 or 18 of the size in the test, because `EMAIL_BATCH_MAX_BYTES` is reached first.
[capacity.md](capacity.md) has the figures and what they do not say.

Database connections with the values in `base`:

| Process | Pods | Pool | Connections |
| --- | --- | --- | --- |
| API, one more during a release | 4 | 10 | 40 |
| Delivery workers | 2 | 10 | 20 |
| Content run, with one for its lease | 1 | 5 | 6 |
| Purge, with one for its lease | 1 | 2 | 3 |
| Migration | 1 | 1 | 1 |
| One operator command | 1 | 10 | 10 |
| Sum | | | 80 |

PostgreSQL allows 100 connections unless `max_connections` is raised. A few belong to
superusers, and backups and monitoring need some too.
