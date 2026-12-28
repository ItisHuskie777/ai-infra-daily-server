# Rollout

A new sending domain has no reputation. Sending 50,000 messages on its first day would be
treated as abuse, so the readers come in stages, and each stage has to hold before the next.

## Gate: DNS

Nothing is sent to readers before every line is true. The exact names and values are shown
by the mail provider for each domain.

- [ ] Digests and login mail have different subdomains (`EMAIL_FROM_DIGEST`,
      `EMAIL_FROM_TRANSACTIONAL`). `aid config check` refuses equal ones.
- [ ] SPF: the record the provider asks for exists on each sending or return-path domain,
      and there is only one SPF record on that name.
- [ ] DKIM: the provider's keys are published for both subdomains and it reports both as
      verified.
- [ ] DMARC: a policy covers both subdomains, and SPF or DKIM is aligned, which means that
      the domain it proves is the domain in `From`.
- [ ] DMARC reports arrive at a mailbox that somebody reads.
- [ ] A message to a mailbox at each large provider your readers use shows `spf=pass`,
      `dkim=pass` and `dmarc=pass` in `Authentication-Results`.
- [ ] The headers of that digest have `List-Unsubscribe` and `List-Unsubscribe-Post`, and
      the button of the mail client unsubscribes.
- [ ] Open and click tracking are off for both domains at the provider.

```bash
dig +short TXT news.example.org
dig +short TXT _dmarc.example.org
```

Start with the DMARC policy `p=none`, and tighten it when the reports show no legitimate
sender failing. That is the decision of whoever owns the domain.

## Stages

| Stage | Readers | `DELIVERY_DAILY_CAP` | At least |
| --- | --- | --- | --- |
| 0 | The team, as canaries | 100 | 3 working days |
| 1 | 500 | 500 | 1 week |
| 2 | 5,000 | 5,000 | 1 week |
| 3 | All | 0 (no limit) | |

The durations are proposals; the numbers of readers come from the design. Ask the provider
whether it wants a slower rise between stage 2 and 3, for example by doubling the cap daily.

The cap limits the digests of a day over all workers. It is a safety net and not a way to
choose who takes part: readers above it get no digest that day, and `AidDailyCapReached` says so.
Limit the audience by
`SIGNUP_ALLOWED_DOMAINS` and by whom you tell.

A company often reaches the service from one IP address. In an hour, one client can ask for
mail to 1,000 different addresses (`SIGNUP_ADDRESSES_PER_IP_PER_HOUR`), and 2,000 sign-up mails
go out in all (`SIGNUP_MAILS_PER_HOUR`). Before telling more people than that at once, raise
both, and set them back afterwards. Whoever is refused sees a page that says so.

Go to the next stage only if, over the whole stage:

- the objective for digests was met on every day ([slo.md](slo.md));
- hard bounces stayed under 2 % and complaints under 0.1 % (the workers pause themselves at
  5 % and 0.3 %);
- no delivery ended `unknown` without an explanation;
- every page that was raised was answered with its runbook, and the runbook was right;
- nobody reported two digests on one day.

Go back one stage by setting the cap, or stop at once:

```bash
kubectl -n ai-infra-daily exec deploy/aid-operator -- \
  aid admin pause delivery_paused --actor "$(whoami)"
```

## Canary editions

`CANARY_PERCENT` of the readers, and those marked with `aid admin user canary`, get a new
edition up to `CANARY_LEAD_MINUTES` before everybody else. For all others an edition counts
only from `CANARY_HOLD_MINUTES` after its publication. Put people who will read it and speak
up into that group, and make sure they know how to reach whoever is on call
([bad-edition.md](runbooks/bad-edition.md)).

## The delivery window

No release, migration, node drain or secret change from 60 minutes before the delivery hour
with the most readers until 75 minutes after it. The canaries are served in the first part.
For readers with 08:00 in one timezone, that is 07:00 to 09:15 there.

A fix for an incident is the exception. Stopping the workers is safe at any time, since what
was not sent stays in the database, but it costs minutes of the 45.
