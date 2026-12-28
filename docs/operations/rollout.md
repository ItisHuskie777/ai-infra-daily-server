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
- [ ] An answer to that digest and one to a login mail arrive at `SUPPORT_EMAIL`, the address in
      `Reply-To`, and somebody reads them. Nothing has to arrive at the two senders.
- [ ] Both sending domains are verified in
      [Google Postmaster Tools](https://postmaster.google.com), and somebody looks at the spam rate
      there. Gmail sends no complaint to the provider, so neither the webhook nor the automatic
      pause ever sees one.
- [ ] Both DKIM domains are enrolled in Yahoo's
      [Complaint Feedback Loop](https://senders.yahooinc.com/complaint-feedback-loop/), if readers
      use Yahoo or AOL.
- [ ] The webhook at the provider sends the events `sent`, `delivered`, `delivery_delayed`,
      `bounced`, `complained`, `failed` and `suppressed`, and nothing else uses the account: the
      provider judges all of its mail together.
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
| 1 | Up to 2,000 | By the table below | 7 days of sending |
| 2 | Up to 50,000 | By the table below | 10 days of sending |
| 3 | All | 0 (no limit) | |

The first seven days are the
[schedule of the provider for a new domain](https://resend.com/guides/email/deliverability/warm-up)
(read 2026-12-28). After them each day is at most 1.5 times the one before, which goes on at the
pace of that schedule and is a proposal: ask the provider about it. Google gives no numbers and asks
to [increase slowly](https://support.google.com/a/answer/81126).

| Day | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `DELIVERY_DAILY_CAP` | 150 | 250 | 400 | 700 | 1,000 | 1,500 | 2,000 | 2,800 | 4,000 |
| `DIGEST_SENDS_PER_SECOND` | 0.09 | 0.14 | 0.23 | 0.39 | 0.56 | 0.84 | 1.2 | 1.6 | 2.3 |

| Day | 10 | 11 | 12 | 13 | 14 | 15 | 16 | 17 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `DELIVERY_DAILY_CAP` | 5,000 | 7,500 | 11,000 | 16,000 | 23,000 | 32,000 | 42,000 | 50,000 |
| `DIGEST_SENDS_PER_SECOND` | 2.8 | 4.2 | 6.2 | 8.9 | 13 | 18 | 24 | 28 |

- A day counts only if digests went out on it. After a day with too many bounces or complaints, stay
  at the last good cap for some days.
- Set both values each day. The second row is the cap divided by 1,800 and rounded up, so the digests
  of the day take half an hour even if all are due in the same hour. That keeps the 45 minutes and
  stays below the 20 minutes of `AidDigestsWaiting`, which a much lower value would not. After day 17
  set it to 0.
- `EMAIL_SENDS_PER_SECOND` stays what the provider agreed to. It is the limit of the login mails
  too, and their links work for 15 minutes. From day 17 on it has to be at least 32, because the
  digests get nine tenths of it.
- The provider spreads the mails of a day over its hours, 50 in an hour on day 4. This service sends
  them within the half hour, because a digest has 45 minutes. If the provider insists, invite readers
  with different delivery hours, or take more days.
- A domain that has sent mail like this for months can start higher; the same page has the numbers.
- Invite no more people than the cap of the day. Above 5,000 mails a day, Gmail, Yahoo and
  Outlook.com ask for SPF, DKIM, DMARC and the unsubscribe button, which the gate above covers.

The cap limits the digests of a day over all workers. It is a safety net and not a way to
choose who takes part: readers above it get no digest that day, and `AidDailyCapReached` says so.
Limit the audience by
`SIGNUP_ALLOWED_DOMAINS` and by whom you tell.

### Sign-ups at once

2,000 sign-up mails go out in an hour (`SIGNUP_MAILS_PER_HOUR`), so 50,000 people who sign up on one
morning need 25 hours. Whoever comes after the limit gets no mail and is asked to try again later,
and `AidAccountMailLimitReached` is raised. In an hour, one client can ask for mail to 1,000
different addresses (`SIGNUP_ADDRESSES_PER_IP_PER_HOUR`), and a company often reaches the service
from one address.

Tell people in groups that fit the table above; then neither limit is met. The mails of a sign-up are
sent from a new domain too, so a higher limit for one large announcement works against the warm-up.
If both have to be raised, set them back afterwards.

Go to the next stage only if, over the whole stage:

- the objective for digests was met on every day ([slo.md](slo.md));
- `aid_mail_unwelcome_level` stayed under 0.5, which is 1.5 % bounces and 0.03 % complaints, or two
  bounces and no complaint among a hundred readers (the workers pause themselves at 1);
- the spam rate in Postmaster Tools stayed under 0.1 %, which
  [Google asks for](https://support.google.com/a/answer/81126), and never came to 0.3 %. It is a day
  or two late, and with few readers it is empty; then ask the readers with Gmail whether the digest
  was in the inbox;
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
