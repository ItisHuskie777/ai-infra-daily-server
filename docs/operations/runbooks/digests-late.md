# Digests are late, waiting or lost

Readers get their digest late or not at all. The clock of the objective is 45 minutes from
the reader's due time; after `DELIVERY_CUTOFF_HOURS` (6) a digest expires and is not sent.

The commands below use this shorthand:

```bash
aid() { kubectl -n ai-infra-daily exec deploy/aid-operator -- aid "$@"; }
```

## First look

Open the dashboard "Morning delivery" and read the top row from right to left.

1. **Paused** is on: go to [Delivery is paused](mail-provider.md#delivery-is-paused).
2. **Age of the edition** is over six hours: workers hold digests back on purpose, for up to
   `EDITION_DEFER_MINUTES` (60), and then use the last edition younger than 24 hours. Go to
   [edition-stale.md](edition-stale.md).
3. `aid_breaker_open` is 1, or batches end other than `sent`: go to
   [mail-provider.md](mail-provider.md#the-provider-refuses-or-is-away).
4. None of these: the workers or the database are slow. Go on here.

## The objective is missed

Alert `AidDigestObjectiveMissed`. Less than 99 % of the digests that ended in the last two
hours reached the provider in time. Find out which kind of end it was:

```promql
sum by (state) (increase(aid_deliveries_total[2h]))
```

- Mostly `sent`: they were late. See [Digests are waiting](#digests-are-waiting) for why.
- `expired`, `failed` or `unknown`: see
  [below](#deliveries-end-failed-expired-or-unknown).

What is late is not lost. Do not restart workers that make progress.

## Digests are waiting

Alert `AidDigestsWaiting`. Something that may be sent has waited for 20 minutes, and at the pace of the
last ten minutes the queue will not be empty in time. A queue that is only slow on purpose, as in a
[warm-up](../rollout.md#stages), raises nothing while it is fast enough.

- Compare what is sent per second with the rate: `EMAIL_SENDS_PER_SECOND` less
  `TRANSACTIONAL_SHARE`, or `DIGEST_SENDS_PER_SECOND` if that is set and lower. If they are equal,
  the queue is only long. It will be empty after open deliveries divided by that rate; if
  that is too late, the provider has to agree to a higher rate before the setting is raised.
- If less is sent, look at whether both workers run and tick
  ([below](#a-worker-is-stalled-or-gone)), whether `replicas` equals `DELIVERY_WORKERS`, and
  how long a batch takes at the provider.
- If `aid_delivery_build_seconds` or the database is slow, go to
  [service-unavailable.md](service-unavailable.md#the-database-is-slow-or-away).
- What `DELIVERY_DAILY_CAP` holds back does not raise this alert; see
  [below](#the-daily-cap-is-reached).

## Digests are not queued

Alert `AidDigestsNotQueued`. The workers run, and the step that finds the readers whose hour has come
fails each time. Nothing is late by the other figures, because nothing exists yet. The line
`Queueing the digests failed; trying again.` has the reason: the database, or a fault of a release,
which is then [rolled back](../kubernetes.md#rolling-back). Readers whose hour passed meanwhile get
their digest when it works again, up to `DELIVERY_CUTOFF_HOURS` after it.

## The daily cap is reached

Alert `AidDailyCapReached`. As many digests as `DELIVERY_DAILY_CAP` allows went out since 00:00
UTC, and more readers are due. They get theirs after midnight UTC, or none when
`DELIVERY_CUTOFF_HOURS` end before that: then they end `expired`, and `AidDeliveriesFailing`
follows.

- The cap is one of a [stage](../rollout.md#stages), and more people signed up than the stage is
  for: go to the next stage only as described there, or pause `signup_paused`.
- The number of digests is higher than the number of readers: something is wrong. Pause
  `delivery_paused` and find out what was sent before you raise the cap.

While the cap holds digests back, and for two hours after, `AidDigestObjectiveMissed` is
silent. Look at the lateness on the dashboard if you suspect another fault on that day.

## A worker is stalled or gone

Alerts `AidDeliveryWorkerStalled`, `AidDeliveryWorkersDown` and, when one of the two is missing for a
quarter of an hour, `AidDeliveryWorkerMissing`. One worker sends its half of the rate, so with many
readers the digests get late; it is not an emergency by itself.

```bash
kubectl -n ai-infra-daily get pods -l app.kubernetes.io/name=aid-deliver
kubectl -n ai-infra-daily describe pod -l app.kubernetes.io/name=aid-deliver
kubectl -n ai-infra-daily logs -l app.kubernetes.io/name=aid-deliver --since=15m --tail=-1
```

- Exit code 3 is the configuration: the log names each setting that is missing or wrong.
- `OOMKilled`: raise the memory limit and note the size of the edition for the review.
- Running, but no tick: often the database does not answer. If it does, delete that one pod.
  Another worker takes over its deliveries when their claim ends, and a batch that was on
  its way is repeated under the same key, which the provider recognises.

Do not add replicas without changing `DELIVERY_WORKERS` too.

## Deliveries end failed, expired or unknown

Alert `AidDeliveriesFailing`. `aid admin status` shows the counts by state and error since
yesterday. The same as SQL, for another period:

```sql
SELECT state, error, count(*) FROM deliveries
WHERE local_date >= to_char(now() - interval '1 day', 'YYYY-MM-DD')
  AND state IN ('failed', 'expired', 'unknown')
GROUP BY state, error ORDER BY count(*) DESC;
```

- `failed`: the provider refused the message itself (`refused`), or the delivery failed
  `MAX_DELIVERY_ATTEMPTS` times. Many with one error point to a fault in the rendering. A
  refused address is not suppressed, so the reader is tried again the next day.
- `failed` with `lost_claims`: four workers died, or lost the database, while they held this
  digest. The last two times it was alone in their hands, so it is probably what killed them.
  The log line `Digests ended because their workers were lost every time.` names the first twenty.
  When all of them ended in minutes in which the database
  [confirmed nothing](service-unavailable.md#the-database-answers-and-confirms-no-write) or was away,
  that was the cause: send them again as below. Otherwise look at how the workers ended (`OOMKilled`, a signal) before you look at the digest.
- `expired`: nobody sent it in time. The cause is in the sections above.
- `unknown` with `withdrawn_or_left` or `reader_left`: the first request got no answer, and
  before the repeat the edition or a story was withdrawn, or a reader left.
- `unknown`: the provider may have it. It is never repeated, because two digests are worse than none,
  and it counts against the objective. Look the batch up at the provider by its idempotency key,
  which is the `batch_id`.

Digests that ended `failed` can be sent again while they are in time, once the cause is mended. None
of them reached the provider, so nobody gets two:

```bash
aid admin digests requeue --date YYYY-MM-DD --actor "$(whoami)"
```

`expired` and `unknown` are not sent again. Tomorrow's digest has the stories the reader missed, as
long as they are still in the edition.

## One reader got nothing

Ask for the address and look up the account, the last deliveries and what the provider reported:

```bash
aid admin user status reader@example.org --actor "$(whoami)"
```

- `suppressed`: bounces or a complaint ended the mail. `aid admin user unsuppress` lifts that and
  says whether the reader has to sign up again.
- No line for the day: the account is not `active`, or the hour in its timezone is not here yet.
- `sent`: the provider took it. Look for the `batch_id`, which is the idempotency key there, and
  for a bounce among the events.
- Any other end: the reason behind the state, and the lines of the workers about the batch:

  ```bash
  kubectl -n ai-infra-daily logs -l app.kubernetes.io/name=aid-deliver --since=24h --tail=-1 \
    | grep <batch_id>
  ```

## Afterwards

Note when it began, how many digests were late or lost, and what would have shown it earlier.
