# The system

How the service is built, for people who change it. What it has to do is in
[requirements.md](requirements.md), and how it is run in
[operations/README.md](operations/README.md).

## Two halves and a table between them

One run an hour turns the news into an **edition**: up to 600 entries with their texts, the
same for everybody. Delivery then chooses from it for each reader, by arithmetic alone. The
model is called in the first half only, so its cost depends on the news and not on the number
of readers.

```text
sources -> aid content -> edition -> aid deliver -> mail provider -> reader
                                         ^                             |
                                    preferences <------ aid serve <----+
```

| Command | Kind of process | Database role |
| --- | --- | --- |
| `aid migrate` | Runs to its end before each release | `aid_migrator`, which owns the schema |
| `aid serve` | Always running, any number | `aid_api`, which cannot change an edition or read a queued mail |
| `aid deliver` | Always running, exactly `DELIVERY_WORKERS` of them | `aid_app` |
| `aid content` | Once an hour | `aid_content`, which cannot read accounts or addresses, and deletes nothing |
| `aid maintain` | Once a day | `aid_maintain` |
| `aid admin`, `aid import-legacy` | An operator's shell | `aid_operator`, the only one that changes sources, editions and the minimum hold |
| `psql` | A person who looks for a fault | `aid_readonly`, which sees no address |
| `psql` | The daily [export for a restore](privacy.md#restoring-a-backup) | `aid_departures`, which reads the status of each account and the suppressions, and no address |

The commands share nothing but the database. PostgreSQL is the only engine of the service.
SQLite implements the same interface for the tests.

## The content run

`app/content/run.py` goes through these stages. A lease in the table `leases` lets one run at a
time write; it is renewed during the run, and every write that counts checks it in the same
transaction.

| Stage | What happens |
| --- | --- |
| seed | Adds missing default sources, and updates the feed addresses of the ones there |
| fetch | Reads all sources that are switched on, 8 at a time, each in a process of its own with limits and without secrets, and stores the new items of each as it ends. A source that fails is recorded and skipped; see [sources.md](sources.md#how-a-source-is-read) |
| embed | Makes a vector of each new item with a local model, on the CPU |
| cluster | Joins items about one happening into an event: first those with one address, whatever they say, then those whose vectors are near. The item from the site at that address gives the title, the link and the text. Discussions add their score and comments, and what anybody else says of the address is not used. When two sources, or the owner of the news, have joined an event since readers were told of it, the model says whether they report a new turn, which then becomes an event of its own in the same thread |
| threads | Links an event to an earlier one that it continues |
| score | The model rates new events against `EDITORIAL_BRIEF` and names their topics. Without an answer, simple rules do |
| pool | Takes the best of each section and topic, and events that match keywords of readers. What one source alone reports has at most 60 places |
| review | The model names entries that tell the same story, and they are merged. Of two events that are alike it says once whether the later one, when two sources or the owner of the news report it, is a new turn or the same news; `story_verdicts` keeps the answer and the reports it was shown. The later one is the one this service saw later; the dates of the feeds count only between events of one run |
| originals | Traces Chinese articles to what they were translated from. The linked pages are read in a process of its own, as a source is |
| summarise | The model writes a headline and a summary per entry |
| assemble | Stores the title, summary and link of each entry, and the pairs that are alike, also with stories of earlier editions. Who only names an address of another source is linked at its own site, until that source reports it |
| gate | Refuses an edition that is too thin, or that was made without the model for too large a part. One that is small for these days passes when the news is few, and not when the run is at fault |
| publish | Makes it the current edition; most readers get it `CANARY_HOLD_MINUTES` later |

Scores and texts are stored as they come, so a run that is stopped has not wasted them. An
entry is summarised again only when its items have changed enough. The review holds the whole
pool, which is about 45,000 tokens at 600 entries. Its last answer is kept in `pool_reviews`
with a fingerprint of the entries, their items and the model, and is used again while the
fingerprint is the same.

An operator can take an event back with `aid admin event unpublish`. The mark is a row in
`withdrawn_events` and lives as long as the event. The score step leaves the event out, and
`publish` checks the draft again in its own transaction. The command and the writes of a run
take the same lock, that of the run's lease, so one of the two always sees the other. Items of
a source that is switched off are left out as well, with the texts written from them.

The run reads pages of strangers, so its role has no right to write an edition. It calls four
functions of the migrator (`migrations/postgres/0002_grants.sql`), which store a draft, refuse or
delete one, and publish it. `publish_edition` does nothing while `publish_paused` is set or for
anything but a draft, takes out what was withdrawn, and holds the edition for the time asked for
or that of `edition_rules`, whichever is longer, and for a day at most. Only the role of the operators changes that
row. What was published can be changed by neither the run nor these functions.

Text from the internet is data for the model: it is marked as such in the prompt, answers are
checked against a schema, and addresses are removed from what the model writes.

## Delivery

Each worker does the following at the same time, and no transaction is open during a
request to the provider:

1. **Enqueue.** A delivery is made for each active reader whose hour has come, once per reader
   and local day. A unique key makes that safe with many workers.
2. **Claim and build.** A worker claims deliveries in the order in which they were due, takes
   the newest edition that is released, and leaves out what the reader has received before. It
   chooses by the reader's topics, keywords and sources, and stores what it chose. The first
   stories come with a summary and the others as a line. When the HTML would be longer than
   95 kB, the stories that matter least to the reader are left out and not stored, so they can
   come the next day. The text of each story is cleaned again here, and rendered once for all
   readers. When the newest released edition is stale, one that is still held for the canary
   readers is used after the least hold in `edition_rules`, which is ten minutes unless an
   operator makes it longer.
3. **Send.** Up to 100 messages go to the provider under one idempotency key. The bytes are
   stored first, so a batch whose answer was lost is repeated as it was and the provider
   sends it once. A reader who has left since is taken out of the repeat, and a batch with a
   withdrawn story or edition is not repeated.
4. **Login mail** goes through its own queue and has its own share of the rate.

```text
queued -> claimed -> built -> sending -> sent
```

A delivery can also end as `skipped` (nothing new), `expired` (past its cutoff),
`cancelled` (the reader left), `failed` or `unknown` (the provider never said). It goes back to
`queued` when it has to wait: for a newer edition, for the provider, or for tomorrow's share
of `DELIVERY_DAILY_CAP`.

What the provider's answer means for a batch:

| Answer | The batch |
| --- | --- |
| No connection, 429, a quota, a refused key | Was not accepted: it is taken apart, and its digests go into another one |
| A message is refused | Was not accepted: halves find the message. It fails alone, once other mail was accepted, and its address is not suppressed |
| 5xx, no answer, anything unclear | May have been accepted: it is asked for again under its key only, never in parts |
| The key was used with other bytes | Was accepted: its digests end as `unknown` |

After three failures in a row a worker waits, twice as long each time up to five minutes, and
then asks with one request at a time. After 20 refusals in a row it stops for five minutes too.

The workers pause the digests, or sign-up, when too many of the digests or of the account mails
of the last 20 hours bounced or drew a complaint (`app/delivery/watch.py`). A mail counts by the
time it was sent, however late the provider reports on it.

A pause of the digests, by the workers or by an operator, holds within about a second: a worker that
waits for its rate gives its digests back, and asks for no batch again until the pause is over. What
the provider has already been asked for is not called back. When the workers pause sign-up, they also
drop the confirmations that were not sent yet.

## Accounts and links

- Signing up and signing in work by a link in an email, which lives for 15 minutes and works
  once. There are no passwords. A page answers the same for a known and an unknown address.
- The link opens only in the browser that asked, by a random value in its cookie. For a mail read
  elsewhere there is a code of eight letters. Its keyed hash covers that value too, so it counts
  only in the browser that waits, and after five attempts in one or two hours it is refused.
- The page behind the link of a sign-up asks for the consent, the hour and the timezone.
- With `OIDC_ISSUER` set, all of the above but the page with the consent gives way to a login at the
  identity provider; see [below](#login-through-the-identity-provider).
- A session is a cookie, or the same token as `Authorization: Bearer` for `/api/me`.
- Links in a digest are signed and carry the reader, the date and the purpose in a few bytes, about
  90 characters in all. `app/links.py` describes the layout. Opening one shows a page; only the
  button on it changes something, because mail scanners open links, some with `HEAD`. A link names
  the language of its email after the token, and the headlines on these pages are kept in memory
  for a minute, so most of the pages need no query.
- Every text is in `app/texts`, once in English and once in Chinese. A page is in the language
  chosen in this browser, else that of the account or of the email that led to it, else that of
  the browser. The digest is in that of the account. The text of the consent has a version for
  each language.
- Addresses that bounced or complained are kept as a keyed hash and get no more mail, also
  after the account is deleted. `aid admin user unsuppress` lifts that.
- After a fault that suppressed many addresses, `lift_suppressions` lifts those of one reason and
  time. It gives a subscription back only if the audit log says last that the suppression ended
  it. Whoever unsubscribed, before or after, stays away, and a complaint is never lifted.
- The webhook of the provider reports bounces, complaints and deliveries.

| Path | For |
| --- | --- |
| `/`, `/login`, `/code`, `/confirm`, `/preferences`, `/account` | The reader's pages |
| `/oidc/start`, `/oidc/callback` | To the identity provider and back, only with `OIDC_ISSUER` |
| `/feedback`, `/quiz`, `/unsubscribe` | Links in a digest |
| `/api/me`, `/api/me/sources`, `/api/me/deliveries`, `/api/me/export` | The same as JSON |
| `/webhooks/resend` | The mail provider |
| `/healthz`, `/readyz` | The process is alive; the database can be written and its schema fits |
| `/metrics`, `/internal/flags` | The internal port only |

### Login through the identity provider

OpenID Connect with the authorization code flow, PKCE and a client secret, in this order:

1. `/oidc/start` puts a state, a nonce and the PKCE verifier into the cookie `__Host-oidc`, signed and
   good for ten minutes, and sends the browser to the provider. It is a link and not a form, because
   the content security policy lets a form lead to no other site.
2. `/oidc/callback` compares the state with the cookie before anything else, so a callback that this
   browser did not begin reaches neither the database nor the provider. The state is then marked as
   used by one statement, so of two callbacks one goes on.
3. `app/adapters/identity_provider.py` exchanges the code, at most 12 at a time per process, and
   `app/adapters/id_token.py` checks the token: the signature by RS256, PS256 or ES256 with a key of
   the provider, then `iss`, `aud`, `azp`, `exp`, `iat`, `nbf` and `nonce`. No token of the provider is
   stored or logged.
4. `app/web/oidc.py` finds the user by issuer and subject in `identities`. Only an identity that is
   not there yet is linked by its address, once, and only by one the provider vouches for.
5. Whoever has not agreed to the digest gets a login token and the page that asks. The others get a
   session of ten hours. It keeps the time at which the person last proved who they are, from the claim
   `auth_time`: an export and a deletion go by that and not by the age of the session.

Every callback is answered with a redirect, so the code does not stay in the address bar; a refusal
is one of the fixed words of `OidcError`, which `/login` turns into a text.

The addresses and keys of the provider are read at the first login and again after an hour. A key
that is not known makes the service ask at once, but no more than one request in 30 seconds leaves a
process, whoever causes it. If the provider is away, what was read last is used for a day. Nothing
else depends on the provider: not the start, not `/readyz`, not the digests.

The signature is checked by `joserfc`, on `cryptography`. It was taken for its explicit list of
algorithms and because it makes no requests itself; the claims are compared here.

## Safety of requests

Every page the service fetches goes through `app/http_guard.py` and `app/adapters/http.py`.
Only public addresses are reached, at the first request and at each redirect. Proxy variables of
the environment are not used, which would go around that check. The one exception is the host of
`OIDC_ISSUER`, if `OIDC_ALLOW_PRIVATE_ADDRESS` allows it, in a client that asks nobody else. A body over 10 MB is refused, and
the limit counts what a compressed one unpacks to.

## Packages

| Path | Contents |
| --- | --- |
| `app/commands` | One module per command |
| `app/content` | The content run |
| `app/pipeline` | Steps on items and events: clustering, ranking, selection, summaries, the email |
| `app/sources` | One adapter per kind of source, and the default sources |
| `app/delivery` | The delivery worker |
| `app/web` | Pages, API, sessions, webhook |
| `app/repositories` | All SQL, one class per subject |
| `app/adapters` | The outside world: database, HTTP, mail, model, browser, clock |
| `migrations` | The schema; see [its README](../migrations/README.md) |

Code that can fail for an expected reason returns an error value instead of raising. Logs are
JSON on standard output with constant messages; `app/redaction.py` removes secrets, and
`tests/contracts/log_records.py` lists the messages that others may rely on. All metrics are in
`app/metrics.py`.
