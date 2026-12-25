# Verification status

What has been checked, and where. A line moves only when the check has been run. State of the
operations package before integration: the version 4 commands are stubs, so nothing below
says that the running service works.

- **Locally**: run by the author of the change on a development machine without a Docker
  daemon or a cluster.
- **CI**: a job in `.github/workflows/operations.yml` runs it. The entry does not say that the
  job has passed; see the workflow.
- **Unverified, needs staging**: nothing in this repository can show it.

| Subject | Status |
| --- | --- |
| The fake provider keeps its rules, and its record survives a kill | Locally, CI (unit tests) |
| The manifests build and match the schemas of Kubernetes 1.34 | Locally, CI (kustomize, kubeconform) |
| The Compose file is valid | Locally, CI (`docker compose config`) |
| Each command is given what it requires, and only settings it knows, in the manifests and in Compose | Locally, CI (unit test) |
| Alert rules parse; six situations raise the right alerts or none | Locally, CI (promtool) |
| Alerts and dashboard use only metrics and label values that exist; every runbook link has a target | Locally, CI (unit test) |
| `deploy/postgres/roles.sh` makes the roles, and the grants keep `aid_content` from `users` | Locally, once, on PostgreSQL 16 with the migrations of the storage branch |
| The Dockerfile is well formed, and the reduced package set installs without the model and the browser | Locally (hadolint, uv) |
| The images build | CI |
| Contents of the images: user, no tests or scripts, no Chromium by default, no `fastembed` or `playwright` in `runtime`, the model loads without a network and on a read-only file system | CI |
| The command line starts in the `runtime` image | CI, switched off until integration |
| Smoke test: migration, one digest exactly once, readiness, metrics, SIGTERM | CI, switched off until integration |
| `compose.v4.yaml` starts and stays up | Unverified |
| The dashboard displays as intended in Grafana | Unverified |
| Pods start under the restricted pod security level; probes, spreading and disruption budgets work | Unverified, needs staging |
| Network policies are enforced | Unverified, needs staging |
| The ingress writes no tokens to its log | Unverified, needs staging |
| The client address is right behind the real proxies | Unverified, needs staging |
| Failover of the database, drained nodes | Unverified, needs staging |
| The real mail provider: rate, idempotency, webhook signature, bounces | Unverified, needs staging |
| SPF, DKIM, DMARC, and whether mail reaches the inbox | Unverified, needs staging |
| The real model provider: quality, cost, limits | Unverified, needs staging |
| Alerts reach a person | Unverified, needs staging |
| Backup and restore, including the replay of deletions | Unverified, needs staging |
| The runbooks lead to the right action | Unverified, needs a rehearsal |
| Both service level objectives | Unverified, needs the load test and then production |
