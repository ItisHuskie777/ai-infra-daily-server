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

An operator: ask them. A worker (`aid deliver`): of the digests sent in the last 20 hours, or since
the flag was last changed, `BOUNCE_PAUSE_RATIO` (3 %) bounced or `COMPLAINT_PAUSE_RATIO` (0.06 %)
drew a complaint. The provider may close the account from 4 % and 0.08 %
([its limits](https://resend.com/docs/knowledge-base/account-quotas-and-limits), read 2026-12-28),
so do not resume without knowing why. Fewer than five bounces or two complaints never pause, and
in a large service fewer than 0.1 % and 0.01 % of all mail. Temporary bounces count too. The alert
comes at half of it. Account mail is judged by the same rule and pauses sign-up instead
([service-unavailable.md](service-unavailable.md#sign-up-is-paused)).

The log line "Mail paused: too many bounces or complaints." has the numbers. The addresses are in
the provider's log only:

- Bounces: does one domain stand out in the provider's log? A company domain that refuses
  everything is a blocklist or a filter there; talk to its administrators.
- Bounces that are temporary: automatic replies can be reported as such, for example in a holiday
  week. They do not count when the provider also reported the mail as delivered, so see on its page
  of the webhook that `email.delivered` is sent. `ContentRejected` or `MessageTooLarge` is about the digest itself: look at what it held.
- Bounces of many unknown addresses: people who left are still subscribed. Put their addresses
  into a file, one in each line, copy it into a pod, since the command reads it there, and
  remove them:

  ```bash
  pod=deploy/aid-operator
  kubectl -n ai-infra-daily exec -i "$pod" -- sh -c 'cat > /tmp/left.txt' < left.txt
  kubectl -n ai-infra-daily exec "$pod" -- \
    aid admin users deprovision --file /tmp/left.txt --actor <name>
  kubectl -n ai-infra-daily exec "$pod" -- rm /tmp/left.txt
  ```
- Complaints: look at what readers got that day, whether the unsubscribe link works, and
  whether many people were signed up at once who had not asked for it.

Addresses that bounced hard or complained are suppressed already, so the same ones do not
bounce again. An address with several temporary bounces gets no digests for `SOFT_BOUNCE_HOLD_DAYS`
and then goes on by itself. When the cause is dealt with:

```bash
aid admin resume delivery_paused --actor <name>
```

Only digests sent after that count from then on. Events about the earlier ones may still come for
hours and do not pause it again.

If a fault, here or at the provider, reported many addresses as bounced, lift those of its time
together (UTC), and remove them from the list of the provider as below. A reader whose subscription
the bounce ended is subscribed again, but for one who left as well. Complaints are left out:

```bash
aid admin suppressions lift --reason hard_bounce \
  --since 2026-12-24T08:00 --until 2026-12-24T09:30 --actor "$(whoami)"
```

An address suppressed by mistake, or one that works again, is on two lists. Remove it from both,
or the provider goes on refusing it and the service suppresses it again:

1. On the page "Suppressions" of the provider, for the whole account.
2. `aid admin user unsuppress <email> --actor <name>`.

After temporary bounces the reader is still subscribed, and digests go on at once; without the
command they do so when the hold ends. After a hard bounce or a complaint the reader is unsubscribed,
and digests start only when they sign up again and press "Subscribe". The command says which it is. A
reader who was suspended can sign in after `aid admin user unsuspend <email> --actor <name>`. Both are
written to the audit log.

Watch `aid_mail_unwelcome_level` for the next hour; at 1 the workers pause. If they do so again,
leave it.

Gmail reports complaints to nobody but the owner of the domain, in
[Postmaster Tools](https://postmaster.google.com). No alert covers them: look there when readers of
Gmail or Google Workspace stop getting digests.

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
  With the log line `The provider refuses every account mail; they wait.` it was 20 login mails, and
  sending goes on. If other login mails arrive, somebody asks for mail to addresses that the provider
  does not take.
- `quota`: the plan's volume is used up. Somebody with access to billing has to raise it.
  Login mail counts too, so nobody can sign in until then.

## A batch ended in a conflict

Alert `AidEmailConflict`. A batch was repeated under its key with other bytes. The provider
refused it, so nothing was sent twice. Its digests end as `unknown`: they are not sent again, and they
count against [the objective](../slo.md#digests-on-time). The first request may or may not have been
accepted; the provider's log shows it under the key.

A batch from which a reader was taken out, because they left before the repeat, ends in the same
way on purpose: its error is `reader_left`, and it raises no alert.

This must not happen, since a batch is repeated from the bytes that were stored. Open a bug
with the row of `send_batches` (without `payload`), the release, and whether a deployment ran
at that time. If conflicts continue, pause delivery.

## The webhook is silent

Alert `AidProviderEventsMissing`. More than 20 digests went out within two hours, and none was
reported as delivered. The panel of `aid_email_events_total` by type says which of two it is.

Other events arrive: `email.delivered` is not among the types that the webhook sends. Add it on the
provider's page, with the others named in [go-live.md](../go-live.md#mail). Until then an automatic
reply counts as a bounce, so a holiday can pause the digests. If the type is there, look at the
provider's log: it may hold the mails back, or the readers' servers may.

Nothing arrives: the automatic pause does not see bounces now.

- On the provider's page of the webhook, see what the endpoint answered.
- 401 or 400: the signing secret does not match. The endpoint accepts every entry of
  `RESEND_WEBHOOK_SECRETS`; add the current one.
- Timeouts or 5xx: see [service-unavailable.md](service-unavailable.md).
- No attempts: the webhook is switched off, or it points to another address.

When it works again, let the provider repeat the events it kept. An event that comes twice is
recognised.

## The hourly limit of account mail is reached

Alert `AidAccountMailLimitReached`. `SIGNUP_MAILS_PER_HOUR` was used up for one kind of mail, and
whoever asks is told to try again later, whatever the address. The limit starts anew at the full
hour.

- `sign_up` after an announcement: these are people. Raise the limit as in
  [rollout.md](../rollout.md#sign-ups-at-once).
- `sign_up` without one: probably abuse. See
  [Sign-up is paused](service-unavailable.md#sign-up-is-paused).
- `login`: somebody asks for logins of many addresses. Readers with a browser they used before have
  a limit of their own (`known_browser`) and still get in.

## Login mail is waiting

Alert `AidLoginMailWaiting`. Login and confirmation mail go through the delivery workers on
their own share of the rate, also while digests are paused. A link lives for 15 minutes, and a
mail is not sent after that; the reader has to ask again.

- No worker ticks: see [digests-late.md](digests-late.md#a-worker-is-stalled-or-gone).
- The provider refuses: see above.
- Many are waiting (`aid_outbox_depth`): a wave of sign-ups, or abuse. If the requests are not
  from people, stop them with `aid admin pause signup_paused --actor <name>`.
