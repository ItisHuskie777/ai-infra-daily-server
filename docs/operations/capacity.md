# Capacity

What a load test with 50,000 readers showed, and what follows for the size of a deployment. All
figures are from **a single host with a simulated mail provider**, on 2026-12-29. Production has not
been measured.

**All nine mornings met every target.** In seven of them 50,000 readers got exactly one digest each
and nobody else any. In the other two readers unsubscribed, before or while it ran, and the 47,246
who stayed got exactly one. All ran one after the other at commit `038a15b`, on a machine that did
nothing else.

## How it was measured

```bash
uv run python -m scripts.load_test --capacity-workers 2 4 8 --folder reports/load/full
```

It takes about two hours and a quarter, 25 GB of disk and 4 GB of memory, and wants the machine for
itself. With `--scale 0.01 --scenario clean` it takes two minutes and checks the behaviour only.

| Real | Simulated |
| --- | --- |
| `aid migrate`, `aid deliver`, `aid serve` and `aid admin` as processes, with the roles of `deploy/postgres/roles.sh` | The mail provider: `scripts/fake_provider.py`, a process of its own. 10 requests per second, 250 ms per answer, 100 messages per batch, idempotency keys |
| PostgreSQL 16.2 with `fsync`, `synchronous_commit` and `full_page_writes` on, `shared_buffers` 1 GB | The network: everything is on loopback |
| The default settings: 50 messages per second, a tenth of them for account mail, 15 minutes of jitter, 2 workers | Readers, stories and 30 days of history, written directly into the tables |

The machine: Intel Core Ultra 9 285H, 16 cores and 16 GB given to a virtual machine (WSL 2), Linux
6.18, Python 3.14. PostgreSQL, the workers, the API, the provider and the test share it.

The data: 50,000 readers who are due, 5,500 other accounts that must get nothing, 1.5 million
earlier deliveries with the stories they had, and an edition of 600 entries. A digest has 35
stories on average.

One choice makes it harder than a usual morning: all 50,000 readers are due in the same hour (60 %
in one timezone, the others in zones where it is the same moment). The design asks for at least 90
% in one timezone and hour; the hour is what loads the service.

The database clock is moved forward over times in which no digest is claimed or on its way: the
night, the wait of the canary readers, and the wait for a late edition. It is never moved while a
digest is being worked on, so no figure below contains a step.

Who got what is judged from the provider's own record of accepted messages, compared with a list
of who is due that the test works out from the accounts. The database is then checked against that
record.

## Results

The targets are those of the design: exactly one digest for everybody who is due and none for
anybody else, 99 % within 45 minutes of the due time, 95 % of the builds within 50 ms, and 95 % of
the API requests within 200 ms.

| Morning | Exactly one each | Within 45 min | Late: p50, p99, longest | Build p95 | Result |
| --- | --- | --- | --- | --- | --- |
| Clean, default rates | 50,000 of 50,000 | 100 % | 2.5, 4.6, 4.8 min | 5 ms | Met |
| No limit by the provider, 2 workers | 50,000 of 50,000 | 100 % | 1.0, 1.7, 1.8 min | 5 ms | Met |
| The same, 4 workers | 50,000 of 50,000 | 100 % | 0.5, 0.9, 0.9 min | 5 ms | Met |
| The same, 8 workers | 50,000 of 50,000 | 100 % | 0.3, 0.6, 0.6 min | 9 ms | Met |
| Faults | 50,000 of 50,000 | 100 % | 3.4, 6.2, 10.8 min | 5 ms | Met |
| Edition ten minutes after the hour | 50,000 of 50,000 | 100 % | 22.4, 24.7, 40.1 min | 5 ms | Met |
| Held by an operator for five minutes | 50,000 of 50,000 | 100 % | 7.6, 9.7, 9.9 min | 5 ms | Met |
| Web traffic during the peak | 47,246 of 47,246 who stayed | 100 % | 2.4, 4.2, 4.4 min | 5 ms | Met |
| A mail gateway opens every link | 47,246 of 47,246 | 100 % | 1.9, 3.6, 3.7 min | 5 ms | Met |

"Late" is the time from a reader's due time to the acceptance by the provider.

- **Faults**: `kill -9` of a worker four times, a crash of PostgreSQL in the middle, 5 % of the
  requests answered with 500 (half of them after the batch was accepted), 2 % with 429, and 1 %
  accepted and never answered in time. 896 deliveries were claimed a second time and 34 batches
  were asked for again, and the provider's record has nobody twice. The time of a build is that of
  16,442 builds, since the counters of a killed worker are lost.
- **Late edition**: everybody but the canary readers got it 10 minutes after its publication. The
  449 digests that were more than 30 minutes late are those of the canary readers, who are due half
  an hour before the others.
- **Hold**: 15,101 digests were out before `aid admin edition hold`. During the five minutes none
  was accepted and no batch was made.
- **Web**: 2,754 readers unsubscribed. Each who did so before the hour got nothing, and 1,118 of
  the others had their digest already in a batch. Nobody got one that was put together after they
  left.
- **Gateway**: see [below](#when-a-mail-gateway-opens-every-link).

| Requests to one `aid serve` | Per second | Number | Errors | p50 | p95 | p99 |
| --- | --- | --- | --- | --- | --- | --- |
| Sign-up | 1 | 1,130 | 0 | 24 ms | 33 ms | 38 ms |
| Change of preferences | 5 | 5,644 | 0 | 22 ms | 32 ms | 41 ms |
| Unsubscribe with one click | 2 | 2,258 | 0 | 18 ms | 30 ms | 37 ms |
| Link opened by a scanner | 20 | 22,570 | 0 | 5 ms | 8 ms | 10 ms |

The API used 0.05 of a core and 132 MB for it. The rates are assumptions about a busy hour. The
highest rate it can answer was not looked for.

## What limits the throughput

**The agreed send rate, not this service.** Two workers sent 44.2 digests per second, which is the
50 of `EMAIL_SENDS_PER_SECOND` less the tenth for account mail. 50,000 digests took 18 minutes.

Without that limit (`EMAIL_SENDS_PER_SECOND=10000` and a provider that takes 1,000 requests per
second):

| Workers | Digests per second | For each worker | 50,000 digests | Cores per worker | Cores of PostgreSQL |
| --- | --- | --- | --- | --- | --- |
| 2 | 550 | 275 | 1.5 min | 0.86 | 0.25 |
| 4 | 932 | 233 | 0.9 min | 0.84 | 0.43 |
| 8 | 1,368 | 171 | 0.6 min | 0.88 | 0.85 |

A worker builds a digest in 3 to 4 ms and is busy for most of the time, so the processor limits it.
More workers add less each. A digest costs 0.5 to 0.7 statements, because a worker reads and writes
those of many readers at once.

How long the digests of one hour take, for the rate the provider agrees to. This table is
calculated, from nine tenths of the rate. Two workers can do more than any of these rates:

| `EMAIL_SENDS_PER_SECOND` | 10,000 readers | 50,000 readers | 100,000 readers |
| --- | --- | --- | --- |
| 10 | 19 min | **93 min** | **185 min** |
| 14 | 15 min | **66 min** | **132 min** |
| 25 | 15 min | 37 min | **74 min** |
| 50 | 15 min | 19 min | 37 min |
| 100 | 15 min | 15 min | 19 min |
| 200 | 15 min | 15 min | 15 min |

Bold misses the objective. It never takes less than the 15 minutes of the jitter, and the last
digest is late by what goes beyond them.

The provider's limit on requests hardly matters any more. A request holds 99 digests of this size,
so the default rate needs about one request in two seconds.

## What follows for 50,000 readers

| | Value in `deploy/` | Why |
| --- | --- | --- |
| Delivery workers | 2 | One could do all 45 per second that are needed. The second is there for a failure |
| Their processor | 500m requested, no limit | 0.1 of a core at the default rate, 0.9 at full speed |
| Their memory | 512Mi requested, limit 1Gi | 195 MB in a clean morning, 236 MB with the faults |
| `EMAIL_SENDS_PER_SECOND` | 50 | With less than about 16 the objective is missed for 50,000 readers |
| The API | 3 to 6 pods, a core requested for each | The links that a [mail gateway](#when-a-mail-gateway-opens-every-link) opens. Readers alone need a tenth of a core |
| Connections | see [kubernetes.md](kubernetes.md#scaling) | A worker had 3 of its 10 open, with 2, 4 and 8 of them |

The database had 7.5 GB, of which 6.8 GB were the 1.5 million deliveries: 4.5 KB each, most of it
the stories a digest had. For 50,000 readers that is 225 MB a day. The daily maintenance removes the
stories after 14 days and the rows after 30, so deliveries take about half of what the test had. The
webhook events add 0.4 KB each and are kept for 90 days: about 2 GB when each digest has one. With
indexes that grow, room for a vacuum and longer digests, **plan 30 GB**, and more if write-ahead logs
are archived on the same disk. PostgreSQL used 0.04 of a core at the default rate and 0.9 with 8
workers; 2 cores and 4 GB of memory are an estimate that leaves room for the content run and the
maintenance, which were not measured. Its `shared_buffers` were 1 GB here and are 128 MB in
`compose.yaml`, which was not tried.

If one of the two workers is away for the whole morning, the other keeps to its share of 22.5 per
second. By calculation, 50,000 digests then take 37 minutes and the last is 22 minutes late, which
is within the objective. This was not run.

## When a mail gateway opens every link

Many companies have a gateway that opens the links of a mail before it is delivered. If it opens all
of them, the API and not the workers has the most to do. A digest has about 24 links to this service
and 45 digests leave in a second, so that is **about 1,100 requests per second** for the 18 minutes
that 50,000 digests take.

This morning was run with three `aid serve`, as in `deploy/k8s`, and a scanner for each:

| Requests to three `aid serve` | Per second | Number | Errors | p50 | p95 | p99 |
| --- | --- | --- | --- | --- | --- | --- |
| Link opened by the gateway | 1,100 | 1,196,061 | 0 | 1.8 ms | 2.8 ms | 3.4 ms |

- Each process used a quarter of a core and 130 MB. The digests went out as fast as without it.
- By calculation from that, one core answers about 1,450 of them per second, three pods 4,300 and two
  2,900. The highest rate was not looked for. Cores of a cloud are often slower: measure one pod there
  and divide.
- **This is an even rate.** Digests leave about 99 at a time, and a gateway that opens the links of a
  whole batch at once sends bursts. In a separate probe on a busy machine one process got 833 links at
  once every 2.2 seconds, beside 30 webhooks per second and a few readers. No request failed and it used
  less than 0.3 of a core, but 95 % took up to 481 ms, for readers who saved their preferences up to
  353 ms. That misses the 200 ms, for as long as the burst lasts.
- The scanner kept its connections open and ran on the same machine. A gateway that opens a new
  connection for each link costs the proxy in front of the pods more.

Ask the mail team of the company whether their gateway does this ([go-live.md](go-live.md#mail)). If
it opens links more slowly than the mail comes in, the same requests are spread over a longer time.

## What changed since the test before

On 2026-12-25 the same mornings ran at commit `1f428e0`. The digests were three times as long then,
so a part of the difference comes from the shorter mail and not from faster code.

| | 2026-12-25 | 2026-12-29 |
| --- | --- | --- |
| Digests per second, no limit, 2, 4 and 8 workers | 110, 216, 354 | 550, 932, 1,368 |
| Digests per second with the faults | 23 | 41 |
| 99 % within, with the faults | 25.5 min | 6.2 min |
| 99 % within, edition ten minutes late | 44.1 min | 24.7 min |
| Statements for each digest | 4.5 | 0.7 |

- **Late edition.** It is held for the canary readers for 10 minutes and not 30 when the one before
  it is stale. How late it may be published depends on the send rate. By calculation, all but the
  canary readers are in time up to about 30 minutes after the hour at 50 messages per second, 13
  minutes at 25, and 4 at 20. One worker that is away halves the rate, with the same effect. The
  canary readers are due half an hour earlier and miss the objective from 15 minutes on. They are the
  1 % that the objective allows, so from then on it has no room for anybody else.
- **Errors of the provider.** A worker stops for a while only after three failures in a row, and not
  after each. A digest that was put off keeps its place, since they are claimed by due time.
- **Requests** are spread over the second. The clean morning had no 429; before, each had three to
  five.
- **Length.** A digest is at most 95 kB of HTML, so that Gmail does not cut it.

## What the test cannot say

- How the real provider behaves: its rate and request limits for the account, its latency, how it
  answers when it is busy, and whether it keeps its idempotency keys as documented.
- Anything after the provider accepted a message, such as delivery and the inbox.
- What a network between the pods and the database costs. A digest
  needs 0.5 to 0.7 statements, so the distance counts for less than before.
- A failover to a standby, and slower disks. The crash here was a restart on the same disk in
  seconds.
- The content run or a backup at the same time as the delivery, on the same database.
- The effect of months of use on the tables. Thirty days of deliveries were written in one go.
- More than 50,000 readers. The figures for 100,000 are calculated.
