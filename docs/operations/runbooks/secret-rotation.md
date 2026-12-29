# Replacing a secret

On schedule, when somebody with access leaves, or after a leak. Stay out of the
[delivery window](../rollout.md#the-delivery-window), unless it is a leak.

A changed secret does not restart pods. After each step that says "restart":

```bash
kubectl -n ai-infra-daily rollout restart \
  deployment/aid-api deployment/aid-deliver deployment/aid-operator
kubectl -n ai-infra-daily rollout status deployment/aid-api
kubectl -n ai-infra-daily rollout status deployment/aid-deliver
kubectl -n ai-infra-daily rollout status deployment/aid-operator
```

The jobs read their secrets at their next start.

## SECRET_KEYS

Signs the links in emails and the tokens that protect forms. In `aid-serve` and `aid-deliver`,
always the same list. The first entry signs, and all are accepted.

1. Generate a key with `openssl rand -hex 32` and add it **at the end** of the list in both
   secrets. Restart. Now every pod accepts it.
2. Move it to the front in both. Restart. Now it signs.
3. Keep the old key. Feedback and quiz links stop working after days, but unsubscribe links do
   not expire, and an old email has to be able to unsubscribe its reader.

After a leak, remove the old key in step 2. The links in all emails sent so far stop working,
the unsubscribe links too; those readers have the form on `/unsubscribe`, and the button in
their mail client fails until the next digest. Whoever has the key can forge such links, which
can unsubscribe a reader or answer in their name, but give no session and no address.

Sessions do not depend on this key.

## EMAIL_HMAC_KEYS

The key under which addresses are stored in the list of people who must not get mail. In
`aid-serve`, `aid-deliver` and `aid-operator`. Add a new one in the same two steps.

**Never remove an old key.** The entries made with it could no longer be found, and people who
complained would get mail again. The entries cannot be converted, because the addresses are not
stored. After a leak, whoever has both the key and the table can test whether an address is in
it; protect the table and decide with whoever is responsible for data protection.

## RESEND_API_KEY

In `aid-deliver`. One value.

1. Make a second key at the provider that may only send, for the same domains.
2. Put it into the secret and restart `aid-deliver`.
3. See that batches end `sent`, then delete the old key at the provider.

After a leak, delete the old key first. Digests wait until the new one is in place. Look at the
provider's log for mail that this service did not send.

## RESEND_WEBHOOK_SECRETS

In `aid-serve`. All entries are accepted. Add the new one and restart, change it at the
provider, wait until events are counted again, then remove the old one and restart. After a
leak, somebody could have reported false bounces: look at the entries in `suppressions` since
then.

## OPERATOR_TOKENS

In `aid-serve`, at most two. Replace the one that is not in use, restart, move the callers to
it, and then replace the other. `audit_log` has the number of the token for each call.

## OIDC_CLIENT_SECRET

In `aid-serve`, with a login through the identity provider. One value. Make a second secret for the
application at the provider, replace it here, restart, log in once, and delete the old one there.
Many providers let secrets expire: write the day into the calendar, since nobody can log in after it.
Sessions that are open go on.

After a leak, delete the old one at the provider first. Alone it opens no account: it needs a code
that the provider sent to a browser, and the verifier of that browser.

## Passwords of the database roles

Each role has one password, so there is a short gap in which new connections fail; open ones
go on.

1. Set it with `\password aid_app` in `psql`, which sends no plain text to the server's log. Or run
   `deploy/postgres/roles.sh` again, which sets all eight.
2. Put the new address into the secret that uses the role, and restart: `aid_api` is in
   `aid-serve`, `aid_app` in `aid-deliver`, `aid_operator` in `aid-operator`, `aid_content` in
   `aid-content`, `aid_maintain` in `aid-maintain`, `aid_migrator` in `aid-migrate` and
   `aid_readonly` in `aid-readonly`. `aid_departures` is used by the job of yours that makes the
   [export for a restore](../../privacy.md#restoring-a-backup), outside this repository.

If the gap cannot be accepted, make a second login that is a member of the first role and of no other.
As the administrator who made the roles, for `aid_api`:

```sql
CREATE ROLE aid_api_2 LOGIN IN ROLE aid_api;
ALTER ROLE aid_api_2 SET role = 'aid_api';
```

Set its password with `\password aid_api_2`, put its address into the secret, restart, and see that
`SELECT DISTINCT usename FROM pg_stat_activity` no longer has `aid_api`. Then close the first one with
`ALTER ROLE aid_api NOLOGIN`. Do not drop it, since the rights and the tables belong to it.
`deploy/postgres/roles.sh` opens it again when it is run.

- The second line makes each session take the place of `aid_api`. For `aid_migrator` it is needed, or
  the new tables would belong to the second login; `aid config check --database` refuses it then.
- A member has the rights on tables, rows and columns, but not what was set for the role itself. For
  `aid_readonly` and `aid_departures` add `ALTER ROLE ... SET default_transaction_read_only = on`,
  and for `aid_readonly` also `ALTER ROLE ... SET statement_timeout = '30s'`.
- The check accepts such a login. It refuses a superuser, and a login that is also a member of the role
  of another program.

## LLM_API_KEY

In `aid-content`. Make a second key, replace it, wait for the next run to publish, and delete the
old one. The model provider sees public articles and no reader.

## Afterwards

Write down which secret was replaced, when, by whom and why, but no value. After a leak, find
out how it happened before the next one goes the same way, and ask whoever is responsible for
data protection whether it has to be reported.
