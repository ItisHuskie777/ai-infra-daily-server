# Capacity

What a load test with 50,000 readers showed, and what follows for the size of a deployment. All
figures are from **a single host with a simulated mail provider**, on 2026-12-25 at commit
`1f428e0`. Production has not been measured.

**All eight mornings met every target.** In seven of them 50,000 readers got exactly one digest
each and nobody else any; in the eighth, readers unsubscribed while it ran, and the 47,283 who
stayed got exactly one. The late edition met the objective by less than a minute; see
[what was found](#what-was-found).

## How it was measured

```bash
uv run python -m scripts.load_test --capacity-workers 2 4 8 --folder reports/load/full
```

It takes about two and a half hours, 25 GB of disk and 4 GB of memory, and wants the machine for
itself. With `--scale 0.01 --scenario clean` it takes two minutes and checks the behaviour only.

| Real | Simulated |
| --- | --- |
| `aid migrate`, `aid deliver`, `aid serve` and `aid admin` as processes, with the roles of `deploy/postgres/roles.sh` | The mail provider: `scripts/fake_provider.py`, a process of its own. 10 requests per second, 250 ms per answer, 100 messages per batch, idempotency keys |
| PostgreSQL 16.2 with `fsync`, `synchronous_commit` and `full_page_writes` on, `shared_buffers` 1 GB | The network: everything is on loopback |
| The default settings: 50 messages per second, a tenth of them for account mail, 15 minutes of jitter, 2 workers | Readers, stories and 30 days of history, written directly into the tables |

The machine: Intel Core Ultra 9 285H, 16 cores and 16 GB given to a virtual machine (WSL 2), Linux
6.18, Python 3.14. PostgreSQL, the workers, the API, the provider and the test share it.

The data: 50,000 readers who are due, 5,500 other accounts that must get nothing, 1.5 million
earlier deliveries with the stories they had, and an edition of 600 entries with fragments of 1.2
KB on average. A digest has 104 stories on average, which is a long one.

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
| Clean, default rates | 50,000 of 50,000 | 100 % | 2.4, 4.4, 4.6 min | 22 ms | Met |
| No limit by the provider, 2 workers | 50,000 of 50,000 | 100 % | 4.2, 7.8, 7.9 min | 23 ms | Met |
| The same, 4 workers | 50,000 of 50,000 | 100 % | 2.0, 3.9, 3.9 min | 24 ms | Met |
| The same, 8 workers | 50,000 of 50,000 | 100 % | 1.4, 2.5, 2.5 min | 24 ms | Met |
| Faults | 50,000 of 50,000 | 100 % | 10.1, 25.5, 31.2 min | 22 ms | Met |
| Edition ten minutes after the hour | 50,000 of 50,000 | 99.96 % | 42.1, 44.1, 58.3 min | 23 ms | Met, barely |
| Held by an operator for five minutes | 50,000 of 50,000 | 100 % | 7.4, 9.4, 9.5 min | 23 ms | Met |
| Web traffic during the peak | 47,283 of 47,283 who stayed | 100 % | 2.1, 3.7, 3.9 min | 23 ms | Met |

"Late" is the time from a reader's due time to the acceptance by the provider.

- **Faults**: `kill -9` of a worker four times, a crash of PostgreSQL in the middle, 5 % of the
  requests answered with 500 (half of them after the batch was accepted), 2 % with 429, and 1 %
  accepted and never answered in time. 8,913 deliveries were claimed a second time and 160 batches
  were asked for again, and the provider's record has nobody twice.
- **Hold**: 15,123 digests were out before `aid admin edition hold`. During the five minutes none
  was accepted and no batch was made.
- **Web**: 2,717 readers unsubscribed. Each who did so before the hour got nothing, and 1,159 of
  the others had their digest already in a batch. Nobody got one that was put together after they
  left.

| Requests to one `aid serve` | Per second | Number | Errors | p50 | p95 | p99 |
| --- | --- | --- | --- | --- | --- | --- |
| Sign-up | 1 | 1,112 | 0 | 22 ms | 33 ms | 51 ms |
| Change of preferences | 5 | 5,556 | 0 | 16 ms | 32 ms | 68 ms |
| Unsubscribe with one click | 2 | 2,223 | 0 | 14 ms | 28 ms | 42 ms |
| Link opened by a scanner | 20 | 22,218 | 0 | 5 ms | 7 ms | 8 ms |

The API used 0.06 of a core and 117 MB for it. The rates are assumptions about a busy hour. The
highest rate it can answer was not looked for.

Nothing else was started on the machine. The load average before each morning was between 0.8 and
3.6 on 16 cores; the higher values follow the runs with 4 and 8 workers. What was used beside the
workers, the API, PostgreSQL and the provider was 0.3 to 1.0 of a core, the test itself included,
so no morning was repeated.

## What limits the throughput

**The agreed send rate, not this service.** Two workers sent 45.0 digests per second, which is the
50 of `EMAIL_SENDS_PER_SECOND` less the tenth for account mail. 50,000 digests took 18 minutes.

Without that limit (`EMAIL_SENDS_PER_SECOND=10000` and a provider that takes 1,000 requests per
second):

| Workers | Digests per second | For each worker | 50,000 digests | Cores per worker | Cores of PostgreSQL |
| --- | --- | --- | --- | --- | --- |
| 2 | 110 | 55 | 7.5 min | 0.65 | 0.16 |
| 4 | 216 | 54 | 3.8 min | 0.70 | 0.30 |
| 8 | 354 | 44 | 2.4 min | 0.73 | 0.63 |

A worker does one thing after the other: it builds a digest in 9 to 13 ms, and waits for the
database in between. So a worker is the limit of its own speed, and more workers add up almost
fully to 4. At 8 the machine is half busy and PostgreSQL is far from its limit. A digest costs 4.5
statements.

How long the digests of one hour take, for the rate the provider agrees to. This table is
calculated, from nine tenths of the rate and the 110 per second of two workers:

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

**The provider's limit on requests can be the lower one.** A digest of this size is about 450 KB
as sent, so the 8 MB of `EMAIL_BATCH_MAX_BYTES` hold 17 to 18 and not 100. 45 digests per second
are 2.6 requests per second. A provider that allows only 2 requests per second would hold the
service at 35 digests per second, and 50,000 would take 24 minutes.

## What follows for 50,000 readers

| | Value in `deploy/` | Why |
| --- | --- | --- |
| Delivery workers | 2 | One can do 55 per second and 45 are needed. The second is there for a failure |
| Their processor | 500m requested, no limit | 0.25 of a core at the default rate, 0.65 to 0.75 at full speed |
| Their memory | 512Mi requested, limit 1Gi | 330 MiB in a clean morning, 500 MiB while a provider that does not answer keeps batches in memory |
| `EMAIL_SENDS_PER_SECOND` | 50 | With less than about 16 the objective is missed for 50,000 readers |
| Connections | see [kubernetes.md](kubernetes.md#scaling) | A worker used 3 to 5 of its 10 |

The database had 15.6 GB, of which 14.9 GB were the 1.5 million deliveries: 10 KB each, nearly all
of it the stories a digest had. For 50,000 readers that is 500 MB a day. The daily maintenance
removes the stories after 14 days and the rows after 30, so 7 GB are in use for deliveries in the
long run, and the test had twice that. The webhook events add 0.4 KB each and are kept for 90
days: about 2 GB when each digest has one. With indexes that grow and room for a vacuum, **plan 30
GB**, and more if write-ahead logs are archived on the same disk. PostgreSQL used less than a
tenth of a core at the default rate and 0.6 with 8 workers; 2 cores and 4 GB of memory
are an estimate that leaves room for the content run and the maintenance, which were not measured.
Its `shared_buffers` were 1 GB here and are 128 MB in `compose.yaml`, which was not tried.

If one of the two workers is away for the whole morning, the other keeps to its share of 22.5 per
second. By calculation, 50,000 digests then take 37 minutes and the last is 22 minutes late, which
is within the objective. This was not run.

## What was found

1. **An edition that is published late leaves almost no room.** Readers other than the canaries
   get an edition 30 minutes after its publication. Published ten minutes after the hour, 99 %
   were within 44.1 minutes, against the 45 of the objective. By calculation the objective is
   missed for 50,000 readers from about 11 minutes after the hour on. A higher send rate hardly
   helps, because the first readers have waited 40 minutes before the first digest goes out. A
   shorter `CANARY_HOLD_MINUTES` for a late edition would.
2. **A digest that the provider puts off loses its place.** After a 429, its batch is taken apart
   and the digests become available again a moment later. Workers take what has been available the
   longest, so in a backlog these digests go behind everybody else. In the late morning 20 readers
   who were due first were sent last, 18 minutes after their first attempt and 58 minutes after
   their due time. By the code, the same holds for the claims of a killed worker. Claiming in the
   order of the due time would mend it.
3. **Single errors of the provider cost much of the speed.** With the faults above, 23 digests per
   second went out instead of 45, and 50,000 took 35 minutes. One error 500 stops the worker for
   five seconds, and then it sends one batch at a time until one is accepted. If another batch
   waits for an answer that does not come, that one counts, and the worker sends nothing until the
   request times out after 60 seconds. The two workers were silent for more than 15 seconds 34
   times, 23 minutes added up, and 22 of these pauses began with a refusal and ended with a
   timeout. In separate runs with 5,000 readers, one kind of fault at a time and no kills, the
   speed was 45 without faults, 36 with 5 % errors, 44 with 2 % of 429, and 37 with 1 % of lost
   answers. To open the breaker after several failures in a row, and not to count old requests
   while probing, would keep more of the speed.
4. **The first requests of a morning are refused now and then.** Each worker may save up 100
   messages of its rate, which are six requests at once with digests this long, so two workers can
   pass the provider's 10 requests in a second. Three to five requests per morning got a 429. They
   are repeated by themselves.
5. **Long digests may be cut by mail programs.** The digests of the test have 140 to 290 KB of
   HTML. Gmail cuts a message at about 100 KB, and the link to unsubscribe was only at its end.
   Since this test a digest is at most 95 kB of HTML, and most stories in it are one line: 28
   made-up stories of usual length make 23 kB, and 70 make 41 kB. The numbers above were not
   measured again with the shorter digests.

All five were looked at after the test, which has not been run again since:

- A late edition can be held for the canary readers for 10 minutes and not 30 when the one before
  it is stale. The least hold in `edition_rules` comes first, and is 30 minutes: until an operator
  lowers it, the first point stands as it is.
- Digests are claimed in the order of their due time.
- The breaker opens after three failures in a row and does not count requests from before it
  opened. In a simulation with the faults above two workers send 40 digests per second, where the
  same simulation of the old breaker gave 24. In half an hour without the provider they make 26
  requests.
- Requests are spread over the second and stay below `EMAIL_REQUESTS_PER_SECOND`.

## What the test cannot say

- How the real provider behaves: its rate and request limits for the account, its latency, how it
  answers when it is busy, and whether it keeps its idempotency keys as documented.
- Anything after the provider accepted a message, such as delivery and the inbox.
- What a network between the pods and the database costs. A digest needs 4.5 statements, one after
  the other in part, so each millisecond of distance counts against the 55 per second of a worker.
- A failover to a standby, and slower disks. The crash here was a restart on the same disk in
  seconds.
- The content run or a backup at the same time as the delivery, on the same database.
- The effect of months of use on the tables. Thirty days of deliveries were written in one go.
- More than 50,000 readers. The figures for 100,000 are calculated.
