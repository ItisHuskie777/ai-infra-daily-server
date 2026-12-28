# Operations

The service is a few processes and one PostgreSQL database. [../system.md](../system.md)
explains how they work together, and [../environment.md](../environment.md) lists the settings.

| Page | For |
| --- | --- |
| [compose.md](compose.md) | Running everything on one host |
| [kubernetes.md](kubernetes.md) | Installing, releasing and rolling back on a cluster |
| [single-sign-on.md](single-sign-on.md) | Login through the identity provider of the company |
| [slo.md](slo.md) | What the service promises and how that is measured |
| [capacity.md](capacity.md) | What the load test showed, and the size of a deployment for 50,000 readers |
| [rollout.md](rollout.md) | The DNS records and the stages from 500 readers to all |
| [go-live.md](go-live.md) | What has to be true before the first stage |
| [verification.md](verification.md) | What has been checked, where, and what has not |
| [../privacy.md](../privacy.md) | The personal data, and the decisions the company still has to take |
| [../roadmap.md](../roadmap.md) | What the service leaves out |

Runbooks:

| Runbook | Incident |
| --- | --- |
| [digests-late.md](runbooks/digests-late.md) | Digests are late, waiting or lost |
| [edition-stale.md](runbooks/edition-stale.md) | No new edition is published |
| [maintenance-failed.md](runbooks/maintenance-failed.md) | The daily purge does not succeed |
| [bad-edition.md](runbooks/bad-edition.md) | An edition has something in it that must not go out |
| [mail-provider.md](runbooks/mail-provider.md) | The provider refuses, readers bounce or complain, login mail waits |
| [service-unavailable.md](runbooks/service-unavailable.md) | The API or the database is away |
| [secret-rotation.md](runbooks/secret-rotation.md) | A secret is replaced, on schedule or after a leak |

The alert rules are in `deploy/monitoring/alerts.yaml`, and each names a section of a
runbook. The dashboard "Morning delivery" is `deploy/monitoring/morning-delivery.json`;
import it into Grafana and choose the Prometheus data source at the top.
