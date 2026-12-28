# The mail provider refuses, readers complain, login mail waits

```bash
aid() { kubectl -n ai-infra-daily exec deploy/aid-operator -- aid "$@"; }
```

## Delivery is paused

Alerts `AidDeliveryPaused`, and before it `AidBouncesOrComplaintsRising`.

Find out who set the flag:

```bash
aid admin status
```

An operator: ask them. A worker: over the last 1,000 digests, hard bounces were above
`BOUNCE_PAUSE_RATIO` (5 %) or complaints above `COMPLAINT_PAUSE_RATIO` (0.3 %). Resuming
without knowing why harms the sending domain, and the provider may close the account.

- Bounces: does one domain stand out in the provider's log? A company domain that refuses
  everything is a blocklist or a filter there; talk to its administrators. Many unknown
  addresses mean that people who left are still subscribed. Put their addresses into a file,
  one in each line, copy it into a pod, since the command reads it there, and remove them:

  ```bash
  pod=$(kubectl -n ai-infra-daily get pods -l app.kubernetes.io/name=aid-deliver \
    --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')
  kubectl -n ai-infra-daily exec -i "$pod" -- sh -c 'cat > /tmp/left.txt' < left.txt
  kubectl -n ai-infra-daily exec "$pod" -- \
    aid admin users deprovision --file /tmp/left.txt --actor <name>
  kubectl -n ai-infra-daily exec "$pod" -- rm /tmp/left.txt
  ```
- Complaints: look at what readers got that day, whether the unsubscribe link works, and
  whether many people were signed up at once who had not asked for it.

Addresses that bounced hard or complained are suppressed already, so the same ones do not
count again. When the cause is dealt with:

```bash
aid admin resume delivery_paused --actor <name>
```

If a fault, here or at the provider, reported many addresses as bounced, lift those of its time
together (UTC). Complaints are left out:

```bash
aid admin suppressions lift --reason hard_bounce \
  --since 2026-12-24T08:00 --until 2026-12-24T09:30 --actor "$(whoami)"
```

An address suppressed by mistake, or one that works again, gets mail after
`aid admin user unsuppress <email> --actor <name>`. A reader who was suspended can sign in
after `aid admin user unsuspend <email> --actor <name>`. The digests start only when they sign up
again and press "Subscribe". Both are written to the audit log.

Watch the ratios for the next hour. If the workers pause again, leave it.

## The provider refuses or is away

Alert `AidBreakerOpen`. The workers stopped claiming for most of the last ten minutes, because the
provider answered with 429, or several times in a row with 5xx or not at all. They try again by themselves, and no attempt of a digest is used up.

- See `aid_email_provider_responses_total` by status, and the provider's status page.
- 429 without an incident: something else uses the same account, `EMAIL_SENDS_PER_SECOND` is
  above what was agreed, `EMAIL_REQUESTS_PER_SECOND` is above the limit of the account, or
  `DELIVERY_WORKERS` is below the number of pods.
- 5xx or timeouts: wait. Batches whose outcome is open are repeated under the same key, and
  the provider sends them once. Restarting workers does not help.
- There is no second provider. If it lasts beyond the cutoff, today's digests expire. Tell
  readers through another channel if the company wants that.

## The key, the domain or the quota

Alert `AidProviderRefusesAccess`. Waiting does not mend this.

- `not_authorised` (401 or 403): the key was revoked or is wrong, or the sending domain is no
  longer verified. Check both on the provider's pages. A new key goes in by
  [secret-rotation.md](secret-rotation.md#resend_api_key). For the domain, compare the DNS
  records with [rollout.md](../rollout.md#gate-dns).
- `not_authorised` with 400 or 422: the provider refused 20 batches in a row for what is in
  them, or the key is malformed. The log line `The provider refuses every batch; sending stops
  for a while.` has its `code`. Nobody is suppressed, and the digests wait until their cutoff.
  If the key and the domain are right, look for a fault in what a release sends.
- `quota`: the plan's volume is used up. Somebody with access to billing has to raise it.
  Login mail counts too, so nobody can sign in until then.

## A batch ended in a conflict

Alert `AidEmailConflict`. A batch was repeated under its key with other bytes. The provider
refused it, so nothing was sent twice, and its digests are counted as sent. The first request
may or may not have been accepted; the provider's log shows it under the key.

A batch from which a reader was taken out, because they left before the repeat, ends in the same
way on purpose: its error is `reader_left`, and it raises no alert.

This must not happen, since a batch is repeated from the bytes that were stored. Open a bug
with the row of `send_batches` (without `payload`), the release, and whether a deployment ran
at that time. If conflicts continue, pause delivery.

## The webhook is silent

Alert `AidProviderEventsMissing`. Digests went out and no event came back. The automatic pause
does not see bounces now.

- On the provider's page of the webhook, see what the endpoint answered.
- 401 or 400: the signing secret does not match. The endpoint accepts every entry of
  `RESEND_WEBHOOK_SECRETS`; add the current one.
- Timeouts or 5xx: see [service-unavailable.md](service-unavailable.md).
- No attempts: the webhook is switched off, or it points to another address.

When it works again, let the provider repeat the events it kept. An event that comes twice is
recognised.

## Login mail is waiting

Alert `AidLoginMailWaiting`. Login and confirmation mail go through the delivery workers on
their own share of the rate, also while digests are paused. A link lives for 15 minutes, and a
mail is not sent after that; the reader has to ask again.

- No worker ticks: see [digests-late.md](digests-late.md#a-worker-is-stalled-or-gone).
- The provider refuses: see above.
- Many are waiting (`aid_outbox_depth`): a wave of sign-ups, or abuse. If the requests are not
  from people, stop them with `aid admin pause signup_paused --actor <name>`.
