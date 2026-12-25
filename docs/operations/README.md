# Operating version 4

Version 4 serves many subscribers from PostgreSQL. The single-user server of version 3 is
described in [`../deployment.md`](../deployment.md) and is not affected by these pages.

| Page | For |
| --- | --- |
| [compose.md](compose.md) | Running everything on one host |
| [kubernetes.md](kubernetes.md) | Installing, releasing and rolling back on a cluster |
| [slo.md](slo.md) | What the service promises and how that is measured |
| [rollout.md](rollout.md) | The DNS records and the stages from 500 readers to all |
| [go-live.md](go-live.md) | What has to be true before the first stage |
| [verification.md](verification.md) | What has been checked, where, and what has not |
| [../privacy.md](../privacy.md) | The personal data, and the decisions the company still has to take |
| [../roadmap.md](../roadmap.md) | What version 4.0 leaves out |

Runbooks:

| Runbook | Incident |
| --- | --- |
| [digests-late.md](runbooks/digests-late.md) | Digests are late, waiting or lost |
| [edition-stale.md](runbooks/edition-stale.md) | No new edition is published |
| [bad-edition.md](runbooks/bad-edition.md) | An edition has something in it that must not go out |
| [mail-provider.md](runbooks/mail-provider.md) | The provider refuses, readers bounce or complain, login mail waits |
| [service-unavailable.md](runbooks/service-unavailable.md) | The API or the database is away |
| [secret-rotation.md](runbooks/secret-rotation.md) | A secret is replaced, on schedule or after a leak |

The alert rules are in `deploy/monitoring/alerts.yaml`, and each names a section of a
runbook. The dashboard "Morning delivery" is `deploy/monitoring/morning-delivery.json`;
import it into Grafana and choose the Prometheus data source at the top.
