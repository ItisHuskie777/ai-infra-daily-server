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
- [ ] Both images come from `.github/workflows/release.yml`, and `cosign verify` accepts them with
      the identity of that workflow.
- [ ] The Job `aid-check` of the release ended well, and each of its six containers printed `ok`
      and no `warning`.

## Database

- [ ] `SELECT datcollate FROM pg_database WHERE datname = 'aid'` gives `C`.
- [ ] `max_connections` is above the sum in [kubernetes.md](kubernetes.md#scaling), with room for
      backups, standbys and monitoring.
- [ ] The role `aid_content` is refused by `SELECT 1 FROM users` and by `DELETE FROM editions`.
- [ ] A backup was restored into another server by the procedure in `../privacy.md`, and it
      took an acceptable time.
- [ ] The export of departures in `../privacy.md` runs at least once a day into a place outside the
      database, and somebody was told when it was made to fail. Without it a restore writes to
      everybody who left since the backup.
- [ ] The connection checks the certificate of the server: with another file in the config map
      `aid-database-ca`, the Job `aid-check` fails.
- [ ] `SELECT sync_state FROM pg_stat_replication`, asked by the administrator of the server, gives
      two rows with `quorum`; or the managed service documents that it copies the volume before it
      confirms a commit, and `DATABASE_REPLICATION` is `storage`.
- [ ] The failover of the database was tried in staging while digests were being sent. The address
      led to the new server without a restart of any pod, the old server took no more writes, and
      no reader got two digests.
- [ ] Whoever or whatever promotes a standby compares what each has received and takes the highest
      ([kubernetes.md](kubernetes.md#the-database-server)). It was tried with one standby that lagged.
- [ ] With one standby stopped, digests go on. With both stopped, **while digests are sent and several
      forms a second are posted to `/login`**, `AidDatabaseCommitsHang` reached the person on call, who
      ended it with the runbook. Without that traffic the pods stay ready and the test shows less than
      a real morning.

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

- [ ] The network policies are enforced. From a pod of the API, both of these time out; with a
      [login through the company](single-sign-on.md) the first one connects:

      ```bash
      kubectl -n ai-infra-daily exec deploy/aid-api -- python -c \
        "import socket; socket.create_connection(('example.org', 443), 5)"
      kubectl -n ai-infra-daily exec deploy/aid-api -- python -c \
        "import socket; socket.create_connection(('kubernetes.default', 443), 5)"
      ```

- [ ] The internal port is reached by Prometheus and by nothing else: from a pod in another
      namespace, `aid-api-internal.ai-infra-daily:9090` does not answer, and
      `https://digest.example.org/metrics` is not found.
- [ ] `TRUSTED_PROXIES` is the range of the ingress pods and nothing wider: whoever is inside it can
      claim any address.
- [ ] The address in the consent record of a test sign-up is that of the client and not of
      the proxy, and a forged `X-Forwarded-For` does not change it.
- [ ] With a [login through the company](single-sign-on.md): a guest, a private account and an account
      without a verified address were refused, and the access log has no `/oidc/callback?` with a code.
- [ ] With a login through the company: a test reader pressed "Log in again" on the account page,
      downloaded their data and deleted the account.
- [ ] With login by mail: `/signup` is reached from the company network only, by a rule of the ingress
      or a firewall. Otherwise anybody can sign up invented addresses, whose bounces pause sign-up
      for everybody; in a small service five are enough. `/login`, `/confirm`, `/unsubscribe`,
      `/feedback` and `/webhooks/resend` stay open.
- [ ] `kubectl -n ai-infra-daily get hpa aid-api` shows a percentage and not `<unknown>`.
- [ ] A drained node and a killed delivery worker cost no digest and sent none twice.

## Monitoring

- [ ] Prometheus shows the jobs `aid-api` and `aid-deliver`, with one target per pod.
- [ ] A test alert reached the person on call and named its runbook.
- [ ] The dashboard shows figures for a whole morning.
- [ ] The job `aid-outside` checks `/healthz` and the page `/unsubscribe` from outside the cluster,
      and `probe_ssl_earliest_cert_expiry` has a value.
- [ ] `aid admin status` and the pod of `deploy/k8s/sql` were used once by those on call.
- [ ] A failed migration is noticed by whoever releases. The rules here see a missing edition
      and a maintenance that has not succeeded for 50 hours, but not a failed job as such;
      that needs kube-state-metrics.

## Mail

- [ ] Every line of the DNS gate in [rollout.md](rollout.md#gate-dns) is true.
- [ ] The webhook of the provider points at `/webhooks/resend`, and a test event was counted
      in `aid_email_events_total`. It sends the event types `sent`, `delivered`, `delivery_delayed`,
      `bounced`, `complained`, `failed` and `suppressed`.
- [ ] Both sending domains are in Google Postmaster Tools, and somebody looks at the spam rate there
      while readers are added: no alert covers it.
- [ ] The mail team of the company answered: does the gateway open every link of a mail before it
      delivers it, how fast, and from which addresses? Does it hold back or rewrite mail of a new
      sender? If it opens links, the API was sized for it
      ([capacity.md](capacity.md#when-a-mail-gateway-opens-every-link)).
- [ ] A mail to a test address that bounces suppressed that address.
- [ ] `EMAIL_SENDS_PER_SECOND` is the rate the provider agreed to for the account.

## Practice

- [ ] The team paused and resumed delivery once, and held and released an edition.
- [ ] The team rotated `SECRET_KEYS` in staging, and a link from before still worked.
