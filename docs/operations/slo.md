# Service level objectives

Both are objectives of the design. Neither has been measured in production, because
the service has not run there. A load test on one host, with a simulated mail provider, met the
first one for 50,000 readers; [capacity.md](capacity.md) has the figures. The second is about
30 days and was not tested.

## Digests on time

99 % of the digests are handed to the mail provider within 45 minutes of their due time.

- The due time is the reader's delivery hour plus a fixed delay of up to
  `DELIVERY_JITTER_MINUTES` that spreads the load.
- A reader has one digest per local date. One who moves west across the date line meets the
  same date again and gets nothing on it: from Auckland to Honolulu the next digest comes
  47 hours after the last. This is no fault and appears in no figure.
- On time: `aid_delivery_lateness_seconds_bucket{le="2700.0"}`.
- All: deliveries that ended `sent`, `failed`, `expired` or `unknown`. `skipped` (nothing
  new for this reader) and `cancelled` (the reader left) are not counted, on either side.
- It is evaluated over the last two hours, so it covers one morning. For a report, use the
  same two series over 28 days:

  ```promql
  sum(increase(aid_delivery_lateness_seconds_bucket{le="2700.0"}[28d]))
    / sum(increase(aid_deliveries_total{state=~"sent|failed|expired|unknown"}[28d]))
  ```

"Handed over" is where this service's part ends. When the provider delivers the mail, and
whether it reaches the inbox, is not covered.

An edition that is late uses up the 45 minutes. When the one before it is stale, most readers get it
after the least hold of `edition_rules` (10 minutes) and not after `CANARY_HOLD_MINUTES` (30). With
50,000 readers in one hour and an edition ten minutes after the hour, 99 % were within 24.7 minutes in
the load test of 2026-12-29. From about 15 minutes after the hour the canary readers miss the
objective, which is the whole 1 % it allows; see [capacity.md](capacity.md#what-changed-since-the-test-before).

A digest that has not ended yet is in neither figure. `AidDigestsWaiting` watches those: it
is raised when one has waited 20 minutes and the queue moves too slowly to be empty in time, which
leaves time to act.

Digests that `DELIVERY_DAILY_CAP` holds back until they expire miss the objective and are in
the figure above. They page nobody: `AidDailyCapReached` opens a ticket, and the two alerts on
late digests are silent while the cap holds and, for the objective, two hours longer.

## API availability

99.9 % of the requests over 30 days are answered without a 5xx status.

- `aid_http_requests_total`, by status, without the routes `/healthz`, `/readyz` and `/metrics`.
  Those are probes and scrapes, which succeed while every reader gets an error. This is counted in the pods, so a request that never
  reached one is missing. `AidApiDown` and `AidApiNotReady` cover the case that no pod answers or none
  can work, and `AidSiteUnreachable` what lies in front of the pods. The exporter that asks from
  outside is not part of this repository and is on the [go-live list](go-live.md).
- 0.1 % is about 43 minutes of complete failure in 30 days.
- `AidApiErrorsFast` pages when the budget would be gone in about two days (14.4 times the
  allowed rate, over one hour and over five minutes). `AidApiErrorsSlow` opens a ticket
  when it would be gone in five (6 times, over six hours and 30 minutes). Both need more than
  five errors, in one hour and in six: at night two can be half of all requests.

The unsubscribe link is part of this objective. Mail providers require it to work.

## When an objective is missed

The design sets no error budget policy. Until the company has one, the proposal is: a
missed morning gets a written review, and releases other than fixes stop while the 30-day
budget of the API is spent.
