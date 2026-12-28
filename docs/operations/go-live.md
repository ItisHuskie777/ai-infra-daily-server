# Go-live checklist

Each line is done by a person in staging or production. None of them has been done yet.
Write the date and a name beside it, in a copy.

## Decisions

- [ ] The open decisions in [`../privacy.md`](../privacy.md) are taken by the company.
- [ ] The privacy notice is published at `PRIVACY_URL`, and `SUPPORT_EMAIL` is read.
- [ ] Contracts with the mail and the model provider allow this use and volume.
- [ ] The terms of every enabled source were checked. Sources that need a person's cookie
      stay off unless there is a written approval (`COOKIE_SOURCES_APPROVED`).
- [ ] Somebody is on call in the hours around delivery, and pages reach them.

## Software

- [ ] The job "smoke test" of `.github/workflows/operations.yml` passed for this commit.
- [ ] The figures in [capacity.md](capacity.md) are for the rate the provider agreed to and for
      the number of readers expected.
- [ ] Both images were scanned for known vulnerabilities by the registry or a scanner.
- [ ] `aid config check --command serve` prints `ok` in a pod of the API, and so does the
      check of `deliver`, `content` and `maintain` in theirs.

## Database

- [ ] `SELECT datcollate FROM pg_database WHERE datname = 'aid'` gives `C`.
- [ ] `max_connections` is above the sum in [kubernetes.md](kubernetes.md#scaling).
- [ ] The role `aid_content` is refused by `SELECT 1 FROM users` and by `DELETE FROM editions`.
- [ ] A backup was restored into another server by the procedure in `../privacy.md`, and it
      took an acceptable time.
- [ ] The failover of the database was tried while digests were being sent in staging.

## Cluster

- [ ] Query strings do not reach the access log. Send a marker and look for it in the logs
      of the ingress controller and of everything in front of it, such as a load balancer
      or a firewall. Nothing may be found:

      ```bash
      curl -s -o /dev/null "https://digest.example.org/unsubscribe?token=log-probe-1"
      kubectl -n traefik logs --since=5m --tail=-1 \
        --selector app.kubernetes.io/name=traefik > /tmp/traefik.log
      grep -c /unsubscribe /tmp/traefik.log   # above 0, or the request is not in these lines
      grep log-probe /tmp/traefik.log         # nothing
      ```

      Without `--tail=-1`, `kubectl logs` with a selector shows the last ten lines only.

- [ ] The network policies are enforced. From a pod of the API, both of these time out:

      ```bash
      kubectl -n ai-infra-daily exec deploy/aid-api -- python -c \
        "import socket; socket.create_connection(('example.org', 443), 5)"
      kubectl -n ai-infra-daily exec deploy/aid-api -- python -c \
        "import socket; socket.create_connection(('kubernetes.default', 443), 5)"
      ```

- [ ] The internal port is reached by Prometheus and by nothing else: from a pod in another
      namespace, `aid-api-internal.ai-infra-daily:9090` does not answer, and
      `https://digest.example.org/metrics` is not found.
- [ ] The address in the consent record of a test sign-up is that of the client and not of
      the proxy, and a forged `X-Forwarded-For` does not change it.
- [ ] A drained node and a killed delivery worker cost no digest and sent none twice.

## Monitoring

- [ ] Prometheus shows both jobs, with one target per pod.
- [ ] A test alert reached the person on call and named its runbook.
- [ ] The dashboard shows figures for a whole morning.
- [ ] A probe from outside the cluster checks `/healthz` and the page `/unsubscribe`.
- [ ] A failed migration is noticed by whoever releases. The rules here see a missing edition
      and a maintenance that has not succeeded for 50 hours, but not a failed job as such;
      that needs kube-state-metrics.

## Mail

- [ ] Every line of the DNS gate in [rollout.md](rollout.md#gate-dns) is true.
- [ ] The webhook of the provider points at `/webhooks/resend`, and a test event was counted
      in `aid_email_events_total`.
- [ ] A mail to a test address that bounces suppressed that address.
- [ ] `EMAIL_SENDS_PER_SECOND` is the rate the provider agreed to for the account.

## Practice

- [ ] The team paused and resumed delivery once, and held and released an edition.
- [ ] The team rotated `SECRET_KEYS` in staging, and a link from before still worked.
