# No new edition is published

The content job runs at five minutes past each hour and publishes an edition when it passes
the gate. While none is published, digests use the last one. From `EDITION_MAX_AGE_HOURS` (6)
they wait up to an hour for a newer one, and an edition older than 24 hours is not used.

So a failed run is no emergency. Four in a row before the delivery hour are.

The commands below use this shorthand:

```bash
aid() { kubectl -n ai-infra-daily exec deploy/aid-operator -- aid "$@"; }
```

## The edition is old

Alerts `AidEditionAgeing` (three hours) and `AidEditionStale` (four and a half).

```bash
kubectl -n ai-infra-daily get cronjob,job -l app.kubernetes.io/name=aid-content
kubectl -n ai-infra-daily get pods -l app.kubernetes.io/name=aid-content
kubectl -n ai-infra-daily logs -l app.kubernetes.io/name=aid-content --tail=200
```

```sql
SELECT started_at, finished_at, stage, outcome, detail FROM runs
WHERE kind = 'content' ORDER BY started_at DESC LIMIT 12;
```

- `publish_paused` is set: see [bad-edition.md](bad-edition.md#publishing-is-paused).
- No run started: the CronJob is suspended, its image cannot be pulled, or no node has 4 GiB
  of memory free.
- A run is active: only one runs at a time. Kubernetes ends it after 55 minutes.
- Runs ended: go on below.

To try again without waiting for the hour:

```bash
kubectl -n ai-infra-daily create job --from=cronjob/aid-content "aid-content-manual-$(date +%s)"
```

There is no other way to start a run; the internal port has none. If a scheduled run is active, the second one finds the lease taken and ends.

## Runs end without an edition

Alert `AidContentRunsFailing`; `lease_lost` has an alert of its own. By the outcome of the run:

| Outcome | Meaning | Action |
| --- | --- | --- |
| `gated` | The edition was too thin, or too much of it was made without the model | Read `detail`. Look at the model below, then at the sources. `far_below_median` never means a quiet week: many sources failed, or few entries came of many items |
| `deadline` | The run was not done after 45 minutes | Find the slow stage in `aid_content_stage_seconds`. Summaries that were finished are kept, so the next run has less to do. At a first start with an empty database the slow stage is `score`: some 160 calls, and up to 100 more for low scores that are asked about again (`RANK_DOUBTED_PER_STAGE`). What is beyond that is asked in the runs after it |
| `lease_lost` | Another run took over | See below |
| `failed`, `crashed`, `abandoned` | An error, or the process was killed | The log has it. Exit code 3 is the configuration; `OOMKilled` is memory |

For the sources:

```sql
SELECT source_id, count(*) FILTER (WHERE ok = 0) AS failed, count(*) AS runs, max(error)
FROM source_runs WHERE started_at > app_now_plus(-21600)
GROUP BY source_id ORDER BY failed DESC LIMIT 20;
```

One failing source is normal. If all fail, the pod cannot reach the internet: compare the
network policies with the last change. `out_of_memory`, `out_of_processor_time`,
`too_much_output` and `crashed` mean that what a source sent broke the limits of the process
that reads it. After the second time in a row it is left alone for 6 hours, with the error
`quarantined`. Look at what it sends, and switch it off with
`aid admin source disable <id> --actor <name>`. If the fault was ours and is mended,
`aid admin source retry <id> --actor <name>` has it read in the next run. When most sources break a
limit in one run, none of them rests: look at the memory and the CPU of the node, then at the last
release.

Do not lower the gate to get an edition out in the morning. A thin edition reaches everybody,
while the previous one is only older.

## The edition is thin

Alert `AidEditionThin`. The newest edition was published with less than half of the entries that were
usual in the last two days. In a holiday week that is right, and nothing has to be done. Otherwise look
at the sources with the query above, since many can fail without passing the limit of the gate. The
previous edition was better: `aid admin edition hold <edition> --actor <name>` goes back to it.

## A source rests or is silent

Alerts `AidSourceQuarantined` and `AidSourceSilent`. A source that breaks the limits of its
process twice in a row rests for six hours, and then it is tried again. One rest is too short for the
first alert. It fires when the source broke a limit once more at that try and rests again, or when the
rests of several sources followed one another. The second means that a source answers and its newest
item is over 60 days old, often because the feed has moved. Which ones:

```sql
SELECT s.id, r.started_at, r.error, r.detail FROM sources s
JOIN LATERAL (SELECT * FROM source_runs WHERE source_id = s.id
  ORDER BY started_at DESC LIMIT 1) r ON TRUE
WHERE s.enabled = 1 AND (r.detail LIKE 'newest item of %' OR r.error IN
  ('quarantined', 'out_of_memory', 'out_of_processor_time', 'too_much_output', 'crashed'));
```

Open the address of the source yourself. If it has moved, add the new one and switch the old one off
([sources.md](../../sources.md)); if it sends what nobody can read, only switch it off:
`aid admin source disable <id> --actor <name>`. The other sources go on meanwhile.

## A run lost its lease

Alert `AidContentLeaseLost`. The run could not renew its lease for 90 seconds, so another was
allowed to start. The one that lost it cannot publish. Once is a pause of the node or the
database. If it repeats, look at the CPU of the node and at the database.

## The model fails or its budget is spent

Alerts `AidModelFallbackHigh` and `AidModelBudgetSpent`.

- Entries the model did not score are scored by simple rules. Above half of the entries the
  gate refuses the edition.
- Look at `aid_llm_calls_total` by outcome, then at the status page and the account of the
  model provider: a refused key, an empty balance, a retired model name.
- `LLM_DAILY_TOKEN_BUDGET` is counted per UTC day over all runs. Before raising it, find out
  what used it up: more events than usual, or a stage that repeats its calls. It is a limit
  on cost, so raising it is a decision about money.
