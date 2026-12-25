# Roadmap

What version 4.0 leaves out on purpose. None of it is promised for a date.

| Left out | What there is instead |
| --- | --- |
| A second mail provider, or SMTP | Resend only. When it is away, digests wait and then expire |
| Single sign-on (OIDC) | Login by a link in an email |
| A web interface for administrators, and any HTTP route that lists users or changes roles | `aid admin` in a shell, and `POST /internal/flags` on the internal port |
| Automatic scaling of pods | Fixed numbers. The delivery workers share one send rate, so their number is part of the configuration |
| A page to read a digest in the browser | The email |
| Pinned threads per reader | Nothing |
| Technical depth per reader | One canonical summary of a story for everybody |
| SQLite as a deployment, and `aid backup` | PostgreSQL and its own backup tools. SQLite serves as a double in tests |
| Importing a whole version 3 database | `aid import-legacy` takes one reader's preferences and source choices |

Limits that follow from the design and are not on the list above:

- The pages and the email around the stories are in English.
- Sources that need a person's cookie are off, and stay off without a written approval.
- Somebody with several networks can ask for mail in the name of an address until its limit for
  the day is reached (`SIGNUP_MAILS_PER_ADDRESS_PER_DAY`). Until the next day (UTC) the owner then
  gets no login mail in a browser that was never logged in, and, where the requests were for
  these, no sign-up mail and no mail with an unsubscribe link. A browser that was logged in
  before still gets its login mails, and every link in a digest still works, unsubscribing
  included.
- The model scores stories in batches, and the title of one can tell it to score the others low.
  Three or more scores near zero are asked for again; low scores above that, and one or two near
  zero, are believed and stored.
- One deployment serves one company. 50,000 readers is the target and was reached in a
  [load test](operations/capacity.md); 100,000 is not tested for.

Found while preparing the operation:

- A command that exports the whole list of departures for a restore
  ([privacy.md](privacy.md#restoring-a-backup)). `aid admin users deleted` prints the deleted
  accounts only; the rest is SQL by hand.
- An alert for a failed migration, which needs kube-state-metrics. A maintenance that keeps
  failing has one, from the database.

Found in the [load test](operations/capacity.md#what-was-found), which met its targets without
them:

- Claiming digests in the order of their due time. Those the provider puts off now go behind the
  backlog.
- A breaker that opens after several failures in a row and does not count requests from before it
  opened. A single error now costs a worker 5 to 60 seconds.
- A shorter `CANARY_HOLD_MINUTES` for an edition that is late. One that is published more than
  about 11 minutes after the hour now misses the objective for 50,000 readers.
