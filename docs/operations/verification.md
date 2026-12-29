# Verification status

What has been checked, and where. A line moves only when the check has been run.

- **Locally**: run on a development machine, without a Docker daemon and without a cluster.
- **CI**: a job in `.github/workflows` runs it. The entry does not say that the job has
  passed; see the workflow.
- **Unverified, needs staging**: nothing in this repository can show it.

| Subject | Status |
| --- | --- |
| Unit, integration and web tests; format, lint, types, style, secrets, dependencies | Locally, CI |
| The storage, the races between workers and the rights of the roles on PostgreSQL 16 | Locally, CI (tests marked `postgres`, which fail instead of being skipped in CI) |
| Smoke test: a second migration changes nothing, one digest exactly once, readiness, every metric, SIGTERM | Locally, CI |
| The fake provider keeps its rules, and its record survives a kill | Locally, CI (unit tests) |
| The manifests build and match the schemas of Kubernetes 1.34 | Locally, CI (kustomize, kubeconform) |
| The Compose file is valid | Locally, CI (`docker compose config`) |
| Each command is given what it requires, and only settings it knows, in the manifests and in Compose | Locally, CI (unit test) |
| Alert rules parse; each alert is raised in a situation made for it | Locally, CI (promtool) |
| Alerts and dashboard use only metrics and label values that exist; every runbook link has a target | Locally, CI (unit test) |
| `deploy/postgres/roles.sh` makes the roles, and the migrations and the service run with them | Locally, CI (smoke test) |
| The pool metrics are true while connections are in use | Locally, CI (`tests/postgres/test_pool_metrics.py`) |
| The Dockerfile is well formed, and the reduced package set installs without the model and the browser | Locally (hadolint, uv) |
| The files that the model stage copies are enough to load the model code | Locally, CI (unit test) |
| The images build | CI |
| Contents of the images: user, no tests or scripts, no Chromium by default, no `fastembed` or `playwright` in `runtime`, the model loads without a network and on a read-only file system | CI |
| The command line starts in the `runtime` image | CI |
| `compose.yaml` starts and stays up | Unverified |
| The dashboard displays as intended in Grafana | Unverified |
| With two standbys, promoting the one that received the most doubles no digest | Locally, once, on one host; not in CI |
| Commits that a missing standby holds are noticed by `aid config check` and the workers, and a pause made meanwhile is stored | Locally, CI (two PostgreSQL servers on one host) |
| Three API processes stand a gateway that opens every link, at an even rate | Locally, [load test](capacity.md#when-a-mail-gateway-opens-every-link) |
| The autoscaler adds API pods with the load | Unverified, needs staging |
| Pods start under the restricted pod security level; probes, spreading and disruption budgets work | Unverified, needs staging |
| Network policies are enforced | Unverified, needs staging |
| The ingress writes no tokens to its log | Unverified, needs staging |
| The client address is right behind the real proxies | Unverified, needs staging |
| Failover to a synchronous standby while digests are sent costs none and doubles none; to an asynchronous one it doubles some | Locally, CI (two PostgreSQL servers on one host) |
| A migration waits for a busy table without stopping the service | Locally, CI |
| The certificate of the database server is checked against the file in `DATABASE_URL` | Locally, CI (a TLS proxy before the server) |
| `roles.sh` works for an administrator without superuser rights, and twice | Locally, CI |
| The SQL of the runbooks works for the role `aid_readonly` | Locally, CI |
| Failover of the real database service, and its address; drained nodes | Unverified, needs staging |
| A second login for a role, as [secret-rotation.md](runbooks/secret-rotation.md) makes it, has the same rights and passes the check | Locally, CI |
| `deploy/k8s/wait-for-job.sh` ends soon when a Job fails | Locally, CI (against a `kubectl` that answers from a list); unverified on a cluster |
| The Job `aid-check`, the pods `aid-operator` and `aid-sql`, and the mounted certificate | Unverified, needs staging |
| Login through an identity provider, and the attacks on it | Locally, CI (a fake provider that speaks HTTP and signs with keys of its own) |
| The same with Entra ID, Okta, Google Workspace or Keycloak, by whose documentation it was written | Unverified, needs staging |
| The release workflow: scan, signature, SBOM | Unverified, has not run |
| The probe from outside the cluster | Unverified, needs staging |
| The real mail provider: rate, idempotency, webhook signature, bounces | Unverified, needs staging |
| SPF, DKIM, DMARC, and whether mail reaches the inbox | Unverified, needs staging |
| A content run with real sources, the real model and the embedding model: result, time, memory | Unverified, needs staging |
| The real model provider: quality, cost, limits | Unverified, needs staging |
| Alerts reach a person | Unverified, needs staging |
| The export for a restore, as the role of `roles.sh`, and its replay on small tables | Locally, CI |
| Backup and restore as a whole, including the replay of deletions | Unverified, needs staging |
| The runbooks lead to the right action | Unverified, needs a rehearsal |
| 50,000 readers in one hour: each digest exactly once and in time, also with killed workers, a crash of the database and a failing provider | Locally, on one host with the fake provider ([capacity.md](capacity.md)) |
| Both service level objectives in production | Unverified |
