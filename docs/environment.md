# Settings

Every setting is an environment variable, read once at the start of a command by
`app/settings.py`. A process is given only what its command uses. `aid config check` lists
what is missing or malformed for each command and prints no value; `--command NAME` checks
one. A command that lacks something ends with exit code 3. The check also reports names that are
nearly a setting and values from the examples here, which do not stop a command from starting; with
`--database` it asks the database for the version of the schema, for a synchronous standby
(`deliver`) and for the minimum hold of an edition (`content`).

A setting without a default is empty until it is set. **Required** marks the ones a command
in the last column does not start without. A list is separated by commas. In a list of keys
the first entry is used for new values and all are accepted, which is how a key is rotated:
see [secret-rotation.md](operations/runbooks/secret-rotation.md). Each key needs at least 20
characters; `openssl rand -hex 32` makes a good one.

[`.env.example`](../.env.example) has the same settings in the form of a file. Docker Compose
takes a shorter list, in [operations/compose.md](operations/compose.md).

## Every command

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` | `INFO` | migrate, serve, deliver, content, maintain, admin, import-legacy |
| `DATABASE_URL` | PostgreSQL address with the role of the command. Must start with `postgresql://` | **Required** | migrate, serve, deliver, content, maintain, admin, import-legacy |
| `DATABASE_POOL_MIN` | Connections kept open | `1` | serve, deliver, content, maintain, admin, import-legacy |
| `DATABASE_POOL_MAX` | Most connections of one process. Four fifths of `max_connections` is the most all processes should add up to | `10` | serve, deliver, content, maintain, admin, import-legacy |

`DATABASE_URL` for a server on a network ends in
`?sslmode=verify-full&sslrootcert=/path/to/ca.crt`. The file has the certificate of the authority
that signed the server's. It has to be named: no command looks into the system's list, and
`sslrootcert=system` is not known here. Name one host, which follows the writable server. A
connection to a standby is refused, whatever `target_session_attrs` says. A pooler in front has to
keep a session together: PgBouncer in the mode `transaction` or `statement` is not supported, since
the service sets limits for a session and `aid migrate` holds a lock in it.

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `DATABASE_REPLICATION` | What keeps a commit when the database server is lost. `synchronous`: a standby has it, which the workers check. `storage`: the volume of a managed service keeps a second copy, which nothing here can check. `none`: there is one server and no failover. The commands of the operator take it for `aid admin status` | `synchronous` | deliver, admin, import-legacy |

## Keys

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `SECRET_KEYS` | Keys that sign the links in emails and seal queued login mail. List, first entry signs | **Required** | serve, deliver |
| `EMAIL_HMAC_KEYS` | Keys that hash addresses for the suppression list, the rate limits and the codes in login mails. List, must share no entry with `SECRET_KEYS` | **Required** by `serve`, `deliver`, `import-legacy` | serve, deliver, admin, import-legacy |
| `RESEND_WEBHOOK_SECRETS` | Secrets the provider signs its webhook calls with. List | **Required** | serve |
| `OPERATOR_TOKENS` | Bearer tokens for `POST /internal/flags`, at most two. Without one the route does not exist | | serve |

## Web

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `PUBLIC_BASE_URL` | Address readers open; every link in an email starts with it. `https`, or plain HTTP on loopback | **Required** | serve, deliver, import-legacy |
| `API_HOST` | Address the server listens on | `127.0.0.1` | serve |
| `API_PORT` | Port of the pages and the API | `8000` | serve |
| `INTERNAL_PORT` | Port of `/metrics`, and of `/internal` in `serve`. Must differ from `API_PORT`. It is open on every address of the machine, whatever `API_HOST` says, since Prometheus is another machine: close it with a network policy or a firewall | `9090` | serve, deliver |
| `TRUSTED_PROXIES` | Networks whose `X-Forwarded-For` is believed. List. Only the pods of the ingress, such as `192.0.2.0/24`: whoever is inside a listed network can claim any address, so never a whole private network | | serve |

## Accounts

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `SIGNUP_ALLOWED_DOMAINS` | Domains whose addresses may sign up. List, or `*` alone for everybody | **Required** | serve |
| `SIGNUP_MAILS_PER_HOUR` | Above it people are asked to try later. Account mails per hour for the whole service, counted apart for sign-up, login, login from a browser the reader has used before, and unsubscribing | `2000` | serve |
| `SIGNUP_MAILS_PER_ADDRESS_PER_HOUR` | What one client may ask for in the name of one address, counted apart for sign-up, login and unsubscribing. A browser the reader has used before has as many logins of its own, and after them those of any client | `3` | serve |
| `SIGNUP_MAILS_PER_ADDRESS_PER_DAY` | What all clients together may ask for in the name of one address. Also the logins of one known browser in a day, and of all known browsers of an address in an hour | `10` | serve |
| `SIGNUP_ADDRESSES_PER_IP_PER_HOUR` | Different addresses per hour from one client. A company that signs up faster from behind one address needs this and `SIGNUP_MAILS_PER_HOUR` raised | `1000` | serve |
| `SIGNUP_REQUESTS_PER_IP_PER_HOUR` | Requests per hour from one client address. A company behind NAT shares one | `10000` | serve |
| `SUPPORT_EMAIL` | Address shown on the pages, to which answers to the mails go | **Required** by `serve`, `deliver` | serve, deliver |
| `PRIVACY_URL` | Address of the privacy notice | **Required** | serve |
| `DEFAULT_TIMEZONE` | Timezone of a new account that names none | `UTC` | serve, import-legacy |
| `DEFAULT_DELIVERY_HOUR` | Delivery hour of a new account | `8` | serve, import-legacy |
| `SOFT_BOUNCE_LIMIT` | Temporary bounces in a row after which an address gets no digests for some days | `3` | serve |
| `SOFT_BOUNCE_HOLD_DAYS` | Days without digests after `SOFT_BOUNCE_LIMIT`. The subscription stays, and login mail still goes out | `3` | serve |

## Login through the identity provider

Empty, readers log in by mail. [operations/single-sign-on.md](operations/single-sign-on.md) explains
how to set it up, and when `OIDC_TRUST_EMAIL` may be used.

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `OIDC_ISSUER` | Address of the provider, letter by letter as it writes it. `https`, or plain HTTP on loopback. Switches the login by mail off | | serve, import-legacy |
| `OIDC_CLIENT_ID` | Name of this service at the provider. Needed with `OIDC_ISSUER` | | serve |
| `OIDC_CLIENT_SECRET` | Its secret there. Needed with `OIDC_ISSUER` | | serve |
| `OIDC_TRUST_EMAIL` | `true` believes an address about which the provider says neither yes nor no. Only where nobody but administrators can write addresses there | `false` | serve |
| `OIDC_ALLOW_PRIVATE_ADDRESS` | `true` lets the host and port of `OIDC_ISSUER`, and no other, have an address inside the network | `false` | serve |
| `OIDC_CA_FILE` | File with certificates (PEM) that are believed for the provider besides the public ones | | serve |

## Email

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `RESEND_API_KEY` | Key of the mail provider. It needs the right to send and no other | **Required** | deliver |
| `EMAIL_PROVIDER_BASE_URL` | Address of the provider's API. The tests point it at a fake one | `https://api.resend.com` | deliver |
| `EMAIL_FROM_DIGEST` | Sender of the digests | **Required** | deliver |
| `EMAIL_FROM_TRANSACTIONAL` | Sender of login mail. Must be on another subdomain | **Required** | deliver |
| `COMPANY_ADDRESS` | Postal address in the footer of each digest | **Required** | deliver |
| `EMAIL_SENDS_PER_SECOND` | Messages per second over all workers that the provider agreed to | `50.0` | deliver |
| `DIGEST_SENDS_PER_SECOND` | Digests per second over all workers, for the [warm-up](operations/rollout.md#stages) of a new domain. It slows no login mail, and cannot raise the share of the digests in `EMAIL_SENDS_PER_SECOND`. `0` is no limit of its own | `0` | deliver |
| `EMAIL_REQUESTS_PER_SECOND` | Requests per second the provider takes from the account. The workers together stay a tenth below it | `10.0` | deliver |
| `TRANSACTIONAL_SHARE` | Part of that rate kept for login mail | `0.1` | deliver |
| `EMAIL_BATCH_MAX_BYTES` | Largest request to the provider | `8000000` | deliver |

## Delivery

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `DELIVERY_WORKERS` | Number of `aid deliver` processes. Each takes its share of the rate, so it has to be true | `2` | deliver |
| `DELIVERY_DAILY_CAP` | Most digests per day; `0` is no limit | `0` | deliver |
| `DELIVERY_JITTER_MINUTES` | Digests of one hour are spread over this many minutes | `15` | deliver |
| `DELIVERY_CUTOFF_HOURS` | Hours after its due time at which a digest is given up | `6` | deliver |
| `MIN_DELIVERY_GAP_HOURS` | Least time between two digests of a reader. At most 24 - `DELIVERY_CUTOFF_HOURS` - 1 | `12` | deliver |
| `MAX_DELIVERY_ATTEMPTS` | Attempts to hand over a digest | `5` | deliver |
| `BOUNCE_PAUSE_RATIO` | Part of the digests of the last 20 hours that bounce, softly too unless the mail arrived, at which they pause themselves; the same for account mail and sign-up. At most `0.04`, the limit of the provider | `0.03` | deliver |
| `COMPLAINT_PAUSE_RATIO` | The same for complaints. At most `0.0008` | `0.0006` | deliver |
| `CANARY_PERCENT` | Percentage of readers who get an edition first | `1.0` | deliver |
| `CANARY_LEAD_MINUTES` | How much earlier those readers are due | `30` | deliver |
| `CANARY_HOLD_MINUTES` | How long a new edition is held for all other readers. The database has a minimum of its own (`edition_rules`, 10 minutes at first), which `aid admin editions min-hold` sets. The longer one counts, but an edition that is late is held for the minimum only. `aid config check --database` reports a setting below the minimum | `30` | content |
| `EDITION_MAX_AGE_HOURS` | Age above which a digest waits for a newer edition | `6` | deliver |
| `EDITION_DEFER_MINUTES` | Longest such wait | `60` | deliver |
| `EDITION_FALLBACK_MAX_AGE_HOURS` | Age above which an edition is not sent, even after the wait | `24` | deliver |

## Content run

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `LLM_API_KEY` | Key of the model provider | **Required** | content |
| `LLM_BASE_URL` | Its address, for a chat completions API compatible with OpenAI's | **Required** | content |
| `LLM_MODEL` | Name of the model | **Required** | content |
| `EMBEDDING_MODEL` | Local embedding model. The image holds `BAAI/bge-m3`, and the thresholds were set with it | **Required** | content |
| `LLM_DAILY_TOKEN_BUDGET` | Tokens per UTC day over all runs. When they are spent, the model is not called | `5000000` | content |
| `CONTENT_RUN_DEADLINE_MINUTES` | Longest run | `45` | content |
| `LLM_STAGE_DEADLINE_MINUTES` | Longest time one stage may use the model | `15` | content |
| `EDITORIAL_BRIEF` | What each event is scored against. It describes the publication and never a reader | in `app/settings.py` | content |
| `RESEARCH_FIELD` | Field a paper must belong to, for example `software testing`. Empty takes any paper | | content |
| `TAKES_ENABLED` | `true` quotes readers' and authors' comments word for word | `false` | content |
| `LINK_DOMAIN_BLOCKLIST` | Domains that no link in an edition or an email may point to. List | | content, deliver |
| `COOKIE_SOURCES_APPROVED` | Reference of the approval to read X and Xiaohongshu with a person's cookie. Required when a cookie is set | | content |
| `XIAOHONGSHU_COOKIE` | Cookie header of a logged-in account; see [xiaohongshu.md](xiaohongshu.md) | | content |
| `X_COOKIE` | Cookie header of a logged-in account; see [x.md](x.md) | | content |
| `REDDIT_CLIENT_ID` | Reddit application. Goes with the secret; without both, Reddit is not read | | content |
| `REDDIT_CLIENT_SECRET` | Its secret | | content |

## Pool, gate and retention

| Setting | What it does | Default | Read by |
| --- | --- | --- | --- |
| `POOL_PER_SECTION` | Events taken per section | `100` | content |
| `POOL_PER_TOPIC` | Events taken per topic | `30` | content |
| `POOL_MAX_EVENTS` | Most events of an edition | `600` | content |
| `POOL_KEYWORDS_MAX` | Most reader keywords the content run looks for | `200` | content, maintain |
| `POOL_KEYWORD_MIN_USERS` | Readers who must share a keyword before the content run may see it | `5` | maintain |
| `POOL_KEYWORD_SLOTS` | Places in the pool kept for keyword matches | `100` | content |
| `POOL_TOPIC_FLOOR` | Places kept per topic after them | `10` | content |
| `EDITION_MIN_ENTRIES` | Entries below which an edition is refused | `20` | content |
| `EDITION_MIN_SECTIONS_WITH_ENTRIES` | Sections that must have an entry | `3` | content |
| `EDITION_MIN_MEDIAN_RATIO` | Size, as a part of the median of the last two days, below which an edition is refused when the run is at fault. It is, when the entries per item are below the same part of their median, or by the next setting | `0.5` | content |
| `EDITION_MAX_SOURCE_FAILURE_RATIO` | Part of the sources that failed, above which the run is at fault | `0.3` | content |
| `EDITION_MAX_SUMMARY_FAILURE_RATIO` | Largest part of summaries that may have failed | `0.2` | content |
| `EDITION_MAX_HEURISTIC_RATIO` | Largest part of events scored without the model | `0.5` | content |
| `EDITION_RETENTION_HOURS` | How long an edition is kept | `72` | maintain |

## Other variables

| Variable | Read by |
| --- | --- |
| `TEST_DATABASE_URL` | The tests: a PostgreSQL server they may create databases on. Without it they start a private one |
| `HYPOTHESIS_PROFILE`, `LONG_SCHEDULES` | The tests; see the [README](../README.md#tests) |
| `FASTEMBED_CACHE_PATH`, `HF_HUB_OFFLINE`, `PLAYWRIGHT_BROWSERS_PATH` | The libraries of the content image, which sets them |
