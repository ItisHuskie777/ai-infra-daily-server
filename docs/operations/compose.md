# One host with Docker Compose

`compose.yaml` runs PostgreSQL, the migration, the API, one delivery worker, a container for operator
commands, the hourly content run and the daily purge. It suits development and a small installation. It has
one of everything: when the host is down, no digest is sent.

## Settings

Create `.env` in the root of the repository, readable by you alone (`chmod 600`). Git
ignores it. Compose stops and names the variable when one of these is missing:

| Variable | Value |
| --- | --- |
| `POSTGRES_PASSWORD` | Password of the superuser |
| `AID_MIGRATOR_PASSWORD`, `AID_API_PASSWORD`, `AID_APP_PASSWORD`, `AID_OPERATOR_PASSWORD`, `AID_CONTENT_PASSWORD`, `AID_MAINTAIN_PASSWORD`, `AID_READONLY_PASSWORD`, `AID_DEPARTURES_PASSWORD` | Passwords of the eight roles. They become part of an address, so use letters and digits only |
| `SECRET_KEYS`, `EMAIL_HMAC_KEYS` | One `openssl rand -hex 32` each, not the same one |
| `RESEND_API_KEY` | A key that may only send |
| `RESEND_WEBHOOK_SECRETS` | From the page of the webhook at the provider |
| `EMAIL_FROM_DIGEST`, `EMAIL_FROM_TRANSACTIONAL` | Two senders on different subdomains |
| `COMPANY_ADDRESS`, `SUPPORT_EMAIL`, `PRIVACY_URL` | Shown to readers |
| `PUBLIC_BASE_URL` | `https://...`, or `http://localhost:8000` for development |
| `SIGNUP_ALLOWED_DOMAINS` | Domains whose addresses may sign up |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | The model provider |

Optional: `OPERATOR_TOKENS`, `TRUSTED_PROXIES`, `DEFAULT_TIMEZONE`, `EMAIL_SENDS_PER_SECOND`,
`DIGEST_SENDS_PER_SECOND`, `DELIVERY_DAILY_CAP`, `LINK_DOMAIN_BLOCKLIST`, `API_PUBLISH_PORT`,
`INTERNAL_PUBLISH_PORT`, and
`OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_TRUST_EMAIL` and
`OIDC_ALLOW_PRIVATE_ADDRESS` for a [login through the company](single-sign-on.md).

## Running

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f content deliver
```

The passwords of the roles are set when the volume is empty. Changing one in `.env`
later does not change it in the database.

Operator commands run in the container `operator`, which has the database role for them, and SQL
by a role that only reads and sees no address:

```bash
docker compose exec operator aid admin status
docker compose exec postgres psql -h 127.0.0.1 -U aid_readonly -d aid
```

There is one database server, so `DATABASE_REPLICATION` is `none`: nothing takes over when it is
lost, and what was written after the last backup is gone.

Both ports are published on the loopback address and speak plain HTTP. Put a TLS proxy in
front of port 8000 and leave port 9090 closed. The proxy must not write query strings to
its access log, because the links in the emails carry their tokens there.

## Without sending mail

The profile `fake` starts the provider of the tests beside the delivery worker:

```bash
EMAIL_PROVIDER_BASE_URL=http://127.0.0.1:8025 \
  docker compose --profile fake up -d --build
docker compose exec fake-provider cat /tmp/sent.jsonl
```

Each line is one accepted recipient. The file disappears with the container.

## Taking over the preferences of version 3

Make the small file `v3-import.sqlite3` as in
[kubernetes.md](kubernetes.md#taking-over-the-preferences-of-version-3), after the first content
run, and pass it into the container `operator`:

```bash
docker compose exec -T operator sh -c 'cat > /tmp/v3.sqlite3' < v3-import.sqlite3
docker compose exec operator aid import-legacy /tmp/v3.sqlite3 --email reader@example.org
docker compose exec operator rm /tmp/v3.sqlite3
```

## Backups

Nothing here makes a backup. Schedule `pg_dump` of the database `aid` to another machine,
and read the restore procedure in [`../privacy.md`](../privacy.md) before you need it: a
restored backup brings back readers who have left since.
