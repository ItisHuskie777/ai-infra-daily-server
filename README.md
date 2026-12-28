# AI Infra Daily

AI Infra Daily sends a daily email with the news of artificial intelligence. It reads news
sites, vendor blogs, papers and the posts of individual people, joins reports of one event,
has a language model write a short summary of each, and sends every subscriber a choice that
fits their topics, at the hour they picked. It is meant for a company or another group of up
to 50,000 readers, and it runs on PostgreSQL with Docker Compose or Kubernetes.

Version 4.0.0 is not released yet, and it has not run in production.
[verification.md](docs/operations/verification.md) says what has been checked and what has not.

## Contents

- [Quick start](#quick-start)
- [Requirements](#requirements)
- [How it works](#how-it-works)
- [Configuration](#configuration)
- [Commands](#commands)
- [Development](#development)
- [Tests](#tests)
- [Project layout](#project-layout)
- [Limitations](#limitations)
- [Documentation](#documentation)

## Quick start

This starts everything on one machine with Docker Compose. You need a key of an
OpenAI-compatible model provider, and an account at [Resend](https://resend.com) with two
sending subdomains.

1. Create `.env` in the root of the repository with the variables listed in
   [docs/operations/compose.md](docs/operations/compose.md#settings), and make it readable by
   you alone:

   ```bash
   chmod 600 .env
   ```

2. Start the services. The first build downloads an embedding model of about 2 GB.

   ```bash
   docker compose up -d --build
   docker compose ps
   curl http://localhost:8000/readyz
   ```

3. Follow the first content run, which publishes the first edition:

   ```bash
   docker compose logs -f content
   ```

4. Open `http://localhost:8000`, sign up with an address of an allowed domain, and follow the
   link in the mail. The digest comes at the delivery hour in your preferences.

To see the delivery of a digest without Docker, a model or a mail account, run the smoke test
described under [Tests](#tests).

## Requirements

| What | Version or size |
| --- | --- |
| PostgreSQL | 16 |
| Docker with Compose, or Kubernetes | Kubernetes 1.30 or later |
| Memory for the content run | About 3 GB while the embedding model works; the Compose file allows 6 GB |
| Python, for development | 3.14, installed by [uv](https://docs.astral.sh/uv/) |
| Model provider | Any with a chat completions API compatible with OpenAI's |
| Mail provider | Resend |

## How it works

Once an hour, `aid content` reads the sources, groups new items into events, scores them,
writes the summaries and publishes an **edition** of up to 600 entries. `aid deliver` then makes
a digest for each reader whose hour has come. It takes the newest edition, leaves out what the
reader has had before, and chooses by their topics, keywords and sources. The model is called
for the edition only, so its cost does not grow with the number of readers.

`aid serve` has the pages for signing up, preferences, feedback and unsubscribing, the same as
JSON under `/api/me`, and the webhook of the mail provider.

[docs/system.md](docs/system.md) describes each step and the packages.

## Configuration

Settings are environment variables. [docs/environment.md](docs/environment.md) lists all of
them with their defaults, and [.env.example](.env.example) is a file to start from when you do
not use Compose. Each command needs only some, and names what is missing before it starts:

```bash
uv run aid config check --command serve
```

## Commands

| Command | What it does |
| --- | --- |
| `aid migrate` | Applies the migrations that are missing |
| `aid serve` | Serves the pages, the API and the internal port until stopped |
| `aid deliver` | Sends the digests and the login mail until stopped |
| `aid content --once` | Makes one edition. `--dry-run` publishes nothing |
| `aid maintain` | Deletes what is past its retention |
| `aid config check` | Says what each command still needs, without showing values |
| `aid import-legacy FILE --email ADDRESS` | Adds a user with the preferences of a version 3 database and mails them a link to confirm. Needs one content run first |
| `aid admin ...` | Operator commands, each written to an audit log |

All of them but `status` take `--actor NAME`:

| `aid admin` | What it does |
| --- | --- |
| `status` | Prints the flags, the newest editions and runs, digests by state, and failing sources |
| `pause FLAG`, `resume FLAG` | Stops or starts `delivery_paused`, `publish_paused` or `signup_paused` |
| `edition hold`, `release`, `revoke` | Stops using an edition for a while, uses it again, or stops for good |
| `editions min-hold` | Sets how long readers wait for a new edition at the least |
| `event unpublish`, `republish` | Takes one event out of every edition, or puts it back |
| `digests requeue` | Sends the failed digests of a day again, if they are still in time |
| `suppressions lift` | Undoes the suppressions that a fault made in a period |
| `user status` | Prints the last digests of a reader and what the provider reported |
| `user suspend`, `unsuspend` | Stops all digests to a reader, or lets them sign in again |
| `user unsuppress` | Lets an address that bounced or complained get mail again |
| `user unlink` | Lets a person with a new account at the identity provider have their account here |
| `user canary`, `export`, `delete` | Gives a reader each edition first, prints or deletes their data |
| `users deprovision`, `deleted` | Deletes the accounts of a list, or prints the ids of deleted ones |
| `source add`, `enable`, `disable` | Manages the [sources](docs/sources.md) |
| `source retry` | Reads a source again that [rests](docs/operations/runbooks/edition-stale.md#a-source-rests-or-is-silent) after it broke its limits |

## Development

```bash
uv sync --all-groups
uv run python -m scripts.local_postgres
```

The second command starts a private PostgreSQL server without Docker and prints its address.
Put that into `DATABASE_URL`, copy `.env.example` to `.env`, fill in what the command you want
needs, and start it with uv:

```bash
uv run --env-file .env aid migrate
uv run --env-file .env aid serve
```

The checks that CI makes on the code:

```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run python -m scripts.check_style
uv run python -m scripts.check_secrets
uv run python -m scripts.test_smells
```

## Tests

```bash
uv run --env-file tests/test.env pytest -m "not slow"
```

The tests use no network. Those marked `postgres` use the server in `TEST_DATABASE_URL`, or
start a private one. On CI such a test fails when there is no server; elsewhere it is skipped.
Without `-m "not slow"` the long tests run too. `HYPOTHESIS_PROFILE=nightly` and
`LONG_SCHEDULES=1` make the random tests longer, as the weekly workflow does.

The smoke test runs the real commands against PostgreSQL and a fake mail provider, and checks
that one digest is sent exactly once. It needs an empty database `aid` with the roles that
`deploy/postgres/roles.sh` makes. The addresses are those of `aid_migrator`, `aid_api` and `aid_app`:

```bash
uv run python -m scripts.smoke_test --migrator-url URL --api-url URL --app-url URL
```

## Project layout

| Path | Contents |
| --- | --- |
| `app/` | The service; its packages are listed in [docs/system.md](docs/system.md#packages) |
| `templates/` | The email and the web pages |
| `migrations/` | The database schema, with [rules for changing it](migrations/README.md) |
| `deploy/` | Dockerfile, Kubernetes manifests, database roles, alerts and dashboard |
| `compose.yaml` | The service on one host |
| `scripts/` | Checks, the fake mail provider, the smoke test |
| `tests/` | Unit, integration, web, PostgreSQL and timed tests |
| `docs/` | The documents below |

## Limitations

- Resend is the only mail provider. While it is away digests wait, and after
  `DELIVERY_CUTOFF_HOURS` they are given up.
- The pages and the frame of the email are in English or Chinese, as the reader chooses. Summaries
  are in one of the two after the language of the source, and are not translated.
- There is no page to read a digest in the browser, and no web interface for administrators.
- Login through a company's identity provider (OpenID Connect) is optional. It was tested with a
  provider made for the tests, not with a real one, and it does not end the digest of somebody who
  leaves the company; see [single-sign-on.md](docs/operations/single-sign-on.md#when-somebody-leaves).
- Reddit needs credentials. X and Xiaohongshu need a person's cookie and a written approval.
  All of them are off by default.
- An article is traced to its original only through the links in its text.
- The thresholds for joining events were set with the embedding model `BAAI/bge-m3`. The one
  that links events over several days rests on a single day of data.
- 50,000 readers is what the design aims at. A [load test](docs/operations/capacity.md) with a
  simulated mail provider reached it on one host. No such number has been served.
- A version 3 deployment cannot be upgraded in place; see the [changelog](CHANGELOG.md).

[docs/roadmap.md](docs/roadmap.md) lists what is left out on purpose.

## Documentation

| Document | Contents |
| --- | --- |
| [docs/system.md](docs/system.md) | How the service is built |
| [docs/requirements.md](docs/requirements.md) | What it has to do, with the ids that tests name |
| [docs/environment.md](docs/environment.md) | Every setting |
| [docs/operations/README.md](docs/operations/README.md) | Installing, releasing, objectives and runbooks |
| [docs/privacy.md](docs/privacy.md) | The personal data, and what the company has to decide |
| [docs/sources.md](docs/sources.md) | The sources, with pages on [X](docs/x.md) and [Xiaohongshu](docs/xiaohongshu.md) |
| [docs/roadmap.md](docs/roadmap.md) | What is left out |
| [CHANGELOG.md](CHANGELOG.md) | Changes, and the way from version 3 |
