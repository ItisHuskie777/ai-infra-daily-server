# Login through the identity provider

By default readers log in by a link in an email. With `OIDC_ISSUER` set they log in with
their company account instead, by OpenID Connect: whoever loses the account loses access here,
and no stranger can make this service send a mail. One provider is supported, and it replaces
the login by mail completely. The other settings are in [environment.md](../environment.md#login-through-the-identity-provider).

It has been tested against a provider made for the tests, and never against a real one. Try it
in staging first.

## What changes

| | By mail | Through the provider |
| --- | --- | --- |
| Pages | A form for an address | One button |
| Session | 30 days, 14 without use | 10 hours |
| Mail for sign-up and login | Yes | None |
| Consent, hour and timezone | On the page behind the link | On the same page, after the first login |
| Unsubscribe links, and the form that mails one | Without a login | Without a login |

Logging out ends the session here and not at the provider, so the button may log somebody in
again without a question. On a shared computer, readers log out of the company account too.

## Setting it up

1. Register an application at the provider, of the kind that keeps a secret ("web",
   "confidential client"), for the authorization code flow. The only redirect address is
   `<PUBLIC_BASE_URL>/oidc/callback`, with the `https://` that the setting has. Refresh tokens,
   implicit flow and API permissions are not needed. PKCE with S256 is always sent, and can be made obligatory.
2. Let only the people who may use the service have the application, where the provider can say so.
3. Set the issuer exactly as the provider writes it, with or without the slash at the end:

   ```bash
   curl -s https://<issuer>/.well-known/openid-configuration | jq .issuer
   ```

4. Settle how addresses are believed, below.
5. On Kubernetes, put `OIDC_ISSUER` and `OIDC_CLIENT_ID` into the settings of `aid-serve` in the
   overlay, `OIDC_ISSUER` into those of `aid-operator` too, and `OIDC_CLIENT_SECRET` into the secret
   `aid-serve`. Add `../../../components/single-sign-on` to the components of the overlay's `app`,
   or the network policy keeps the API from the provider. With Compose, put the settings into `.env`.
6. Run `aid config check --command serve`. It reads the settings and does not ask the provider.
7. Before the switch, delete the accounts of people who have left
   (`aid admin users deprovision`): see [first login](#the-first-login-of-somebody-with-an-account).
8. Log in once with a test account, look at `aid_oidc_logins_total`, and search the logs of the ingress
   for the parameter `code` as in [go-live.md](go-live.md).

## Which address is believed

Alert `AidCompanyAddressRefused`: more than five logins in an hour had no address that is believed.
Whoever is linked already still gets in, so look at the claims of the token, not at the provider.

The first login finds an account by its address, so a wrong address opens the account of somebody
else. The provider has to vouch for it:

- `email_verified` is true, or
- `xms_edov` is true, which Microsoft sends when the domain of the address was verified by the
  tenant of the user, or
- `OIDC_TRUST_EMAIL=true`, by which you say that **only administrators write addresses at this
  provider**. Do not set it where users edit their own profile, or where anybody can register.

An address with `email_verified: false` is refused in every case. The claims `preferred_username` and
`upn` are never used. The domain has to be in `SIGNUP_ALLOWED_DOMAINS` as well.

| Provider | `OIDC_ISSUER` | Addresses |
| --- | --- | --- |
| Microsoft Entra ID | `https://login.microsoftonline.com/<tenant id>/v2.0`. The shared addresses `common`, `organizations` and `consumers` are refused | It sends no `email_verified`. Add the optional claims `email` and `xms_edov` to the ID token. If `xms_edov` does not come, `OIDC_TRUST_EMAIL=true` is the other way. It needs the optional claim `acct` too: only a token with `acct` 0, a member of the tenant, is believed, and without the claim everybody is refused. Add `auth_time` as well, see [below](#export-and-deletion) |
| Okta | `https://<name>.okta.com`, or that of an authorization server | `email_verified` belongs to the primary address |
| Google Workspace | `https://accounts.google.com` | Besides `email_verified`, the claim `hd` has to be one of `SIGNUP_ALLOWED_DOMAINS`: a private Google account can keep a company address after its owner has left |
| Keycloak | `https://<host>/realms/<realm>` | Turn on "Verify email", or let administrators alone change addresses. Otherwise the realm says `email_verified: false` or lets a user take any address |

What this relies on, read on 29 December 2026:
[claims of an ID token](https://learn.microsoft.com/en-us/entra/identity-platform/id-token-claims-reference),
[optional claims](https://learn.microsoft.com/en-us/entra/identity-platform/optional-claims-reference) and
[key rollover](https://learn.microsoft.com/en-us/entra/identity-platform/signing-key-rollover) of Microsoft;
[OpenID Connect at Google](https://developers.google.com/identity/openid-connect/openid-connect);
[the API of Okta](https://developer.okta.com/docs/api/openapi/okta-oauth/guides/overview/);
[OpenID Connect in Keycloak](https://www.keycloak.org/securing-apps/oidc-layers).

## Export and deletion

Both need somebody who proved in the last 15 minutes who they are, and the provider logs a browser in
again without a question. So the login that the account page asks for has `max_age` of five minutes, and
the claim `auth_time` has to show that the provider kept to it. A session from any other login allows
neither.

- Microsoft Entra ID: add the optional claim `auth_time` to the ID token. Its documents do not say whether
  it comes without that when `max_age` is sent; try "Log in again" on the account page.
- A provider that names `auth_time` in `claims_supported` of its discovery document and leaves it out of
  the token: the login for the account page ends with `misconfigured`, and the log says so.
- Google neither takes `max_age` nor names the claim. There each login counts as a proof, so whoever sits
  at an unlocked browser can export and delete. The same holds for any provider that does not name it.

If it cannot be mended at the provider, `aid admin user export` and `aid admin user delete` do the same
for a reader who writes to `SUPPORT_EMAIL`.

## A provider inside the network

The service reaches public addresses only. With `OIDC_ALLOW_PRIVATE_ADDRESS=true` the host and port
of `OIDC_ISSUER`, and no other, may have a private address. Its token and key addresses have to be on
the same host. `OIDC_CA_FILE` names a file with the certificate of your own authority, which is
believed besides the public ones. Certificates are checked strictly: an old authority without the
extension "key usage" is refused, and needs a new certificate. On Kubernetes, mount the file, and put the address of the
provider into the network policy of the component.

## The first login of somebody with an account

An account from the time of login by mail goes to whoever logs in first with its address. The mailbox
opened that account until then, so nobody gains what they could not reach before. A new
employee who was given the address of somebody who left would get that account, with its topics and
the list of its last digests; that is why step 7 comes first. All sessions and login links of the
account end at that moment, and `audit_log` has the entry `user.link`.

From then on the account belongs to the identity, which is the pair of issuer and subject, and the
address opens it no more. A second identity with the same address is refused and the page says to
write to `SUPPORT_EMAIL`. Then either:

- the address was given to somebody new: `aid admin user delete <address> --actor <name>`. They log in
  again and begin anew;
- it is the same person with a new account at the provider: `aid admin user unlink <address> --actor
  <name>`. The next login with the address gets the account.

A new application at the provider, or a new issuer, can give everybody a new subject. Microsoft
makes subjects for each application, for example. Then unlink all, as the role that owns the tables:

```sql
DELETE FROM identities WHERE issuer = 'https://the-old-issuer.example.org';
```

If the address changes at the provider, the digest goes to the new one from the next login on, if it is
believed by the rules above and nobody else has it. Otherwise the old one stays, and the login works
all the same. Somebody who deletes the account here and logs in again begins anew, consent included.

## When somebody leaves

OpenID Connect tells this service nothing when an account is closed at the provider.

| | Covered |
| --- | --- |
| Logging in again | At once: the provider refuses |
| A session that is open | Ends 10 hours after its login at the latest |
| **The daily email** | **Not covered.** It goes on until the mailbox refuses it for good, which ends the subscription, or until an operator acts |
| A mailbox that is kept, forwarded or given to a colleague | Not covered; the digest goes on arriving there |

So give the list of people who have left to the service, best each day, from the directory or the
staff office. One address, or id of a user, per line:

```bash
aid admin users deprovision --file left.txt --actor <name>
```

It deletes the accounts. `aid admin user suspend <address> --actor <name>` stops the digest of one
person and ends the sessions, and keeps the account closed also to a login that still works. SCIM, by
which a provider would report this itself, is not built.

## When login does not work

Alert `AidCompanyLoginFailing`. `aid_oidc_logins_total` counts how logins ended. `session` and `consent` are successes; every other
value is the reason that the reader sees.

| Outcome | What it is |
| --- | --- |
| `unavailable` | The provider does not answer, or not as it should. The log says `The identity provider cannot be used.` with a reason |
| `misconfigured` | The two do not fit together. `invalid_client`: the secret is wrong or has expired, see [secret-rotation.md](runbooks/secret-rotation.md#oidc_client_secret). `ID token refused.` names the check. `The identity provider does not say when somebody logged in.`: see [export and deletion](#export-and-deletion). `The identity provider refused a login request.`: the redirect address or a scope is not registered |
| `address_missing`, `address_unverified`, `domain` | See [which address is believed](#which-address-is-believed). Many of them after the switch mean that a claim is missing |
| `address_taken`, `closed` | See [the first login](#the-first-login-of-somebody-with-an-account); an operator suspended the account |
| `cancelled` | The reader stopped, or may not use the application |
| `start_again` | More than ten minutes at the provider, two windows, or somebody who tries things out |
| `busy` | Too many logins at one moment, or over `SIGNUP_REQUESTS_PER_IP_PER_HOUR` from one address |

| Reason in the log | What it is |
| --- | --- |
| `forbidden_address` | The host has no public address or does not resolve: `OIDC_ALLOW_PRIVATE_ADDRESS` |
| `network`, `timeout` | No connection: the network policy, the certificate (`OIDC_CA_FILE`), or the provider |
| `document_status`, `document_size`, `discovery_malformed`, `keys_malformed` | The address of the issuer leads somewhere else |
| `discovery_issuer` | `OIDC_ISSUER` is not written as the provider writes it |
| `discovery_endpoint` | An address of the provider is not `https` |
| `token_status`, `token_answer` | The provider fails when it exchanges a code |

While the provider is away, open sessions, digests, links in digests and `/readyz` go on, and nobody can
log in. The API also starts without it. What it last said of its addresses and keys is used for a
day. There is no way back to the login by mail while it is away but to empty `OIDC_ISSUER` and
`OIDC_CLIENT_ID` and to restart `aid-api`; accounts keep their identity meanwhile.
