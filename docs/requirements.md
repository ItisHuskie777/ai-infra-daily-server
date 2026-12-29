# Requirements

What the service has to do. Tests name the ids with `@pytest.mark.requirement`. An id without
such a test is not thereby untested: most tests name none.

## Purpose

A daily email with the news of artificial intelligence, for the staff of a company or another
group of up to 50,000 readers. Mainstream media is in scope. What sets the digest apart is the
**individual voice**: posts of bloggers and independent accounts, and comments that carry
first-hand experience. Everybody's digest is made from the same edition; the choice from it is
each reader's own.

## Stakeholders

| Stakeholder | Concern |
| --- | --- |
| Reader | Reads the digest in under ten minutes, gets the subjects they chose, and can leave in one step |
| Operator | Few interventions, clear alarms, a known cost |
| Company | Data protection, its name as a sender, the terms of use of the sources |
| Authors and platforms | Their terms and limits; a digest carries a summary and a link, and no copy of their text |

## FR1 Sources

- FR1.1 The service reads outlets, vendor blogs, papers and personal blogs by RSS and Atom.
- FR1.2 It reads posts of individual accounts on Bluesky and YouTube, and on X and Xiaohongshu
  where that is approved.
- FR1.3 It reads community discussion on Hacker News, with top comments, and on Reddit where
  credentials exist.
- FR1.4 A source is data: a kind with its configuration, a category (media, vendor, author,
  community, paper), a language, a switch, a weight from 0.2 to 2.0, and a note on where its
  terms were checked. An operator adds or switches one without a release.
- FR1.5 A source that fails is skipped and recorded. It never stops a run.

## FR2 Normalisation and duplicates

- FR2.1 The identity of an item comes from its canonical address and from who names that address.
  Tracking parameters, HTTP or HTTPS and `www.` make no difference to the address. One article
  seen on two days is one item. What another source says at the same address is an item beside it
  and never takes its place.
- FR2.2 A reader never gets an item twice.
- FR2.3 Items that tell the same are found by the similarity of their vectors.

## FR3 Events

- FR3.1 Items of a rolling window of 72 hours are grouped into events by similarity, and items
  with one address always. What the publisher of an address says of it comes before what anyone
  else says.
- FR3.2 Within an event, items are labelled as primary source, media coverage, commentary or
  discussion.
- FR3.3 The digest shows events. An entry links to its primary source first.

## FR4 Stories over several days

- FR4.1 An event that continues an earlier one belongs to the same thread, and its entry says
  which day of the story it is.
- FR4.3 Threads are kept in the database.

## FR5 The edition

- FR5.1 The model rates each event once against an editorial brief, which describes the
  publication and no reader. Rules rate it when the model does not answer.
- FR5.2 Posts of individuals keep a share of at least 30 % of a selection when there are enough
  that matter. A post that is no news does not get in for the share.
- FR5.4 Each event has one or two topics from a fixed list.
- FR5.6 The digest has seven sections: models, research, infrastructure, agents and tools,
  business and products, policy and safety, other.
- FR5.7 Entries that tell the same story are merged, also between English and Chinese.
- FR5.8 `RESEARCH_FIELD` limits papers to one field. Without it any paper can be taken.
- FR5.9 A Chinese article is traced to what it was translated from by the links in its text, in
  two steps at most. One that links no original stays as it is.
- FR5.10 An edition that is too thin, or made without the model for too large a part, is not
  published. The previous one stays. In a quiet week a small edition is published; the same
  size is refused when many sources failed, or when few entries came of many items.
- FR5.11 An operator can hold or revoke an edition, or take one event out of every edition,
  made or to be made, and undo that.

## FR6 Texts

- FR6.1 Each entry has a headline and a summary, the same for every reader. Quotes of
  comments appear only when `TAKES_ENABLED` is set.
- FR6.4 An entry is written in the language of its primary source, or of most of its items:
  Chinese in Chinese, everything else in English. Quotes stay as they are.
- FR6.5 Headlines state what happened. Summaries name who did what, and describe the news and
  not the article.
- FR6.6 No address and no active content that the model wrote reaches a reader. Links come from
  the items.

## FR7 The reader's digest

- FR7.1 An active reader gets at most one digest per local day, at the hour and in the timezone
  they chose, and none when there is nothing new for them.
- FR7.2 Links under the top stories say more or less of this. They move the reader's own weights
  for the source and the topics, which the preferences page shows, and nobody else's. They add
  no keywords. A source is left out on the preferences page.
- FR7.2a The HTML of a digest is at most 95 kB, because Gmail cuts longer ones. The brief stories
  that matter least to the reader are left out until it fits, and can come on the next day.
- FR7.2b At most two questions stand at the foot of the email. Each takes one answer per digest.
- FR7.2d A link is applied wholly or not at all, and only after a button on its page.
- FR7.5 A digest has two parts, chosen over all sections by what matters to the reader: the top
  stories, best first, and the rest in brief, by section. One section, one source and the forums
  each have a largest share while there is something else to show.
- FR7.4 A reader chooses topics, keywords to include and exclude, sources to mute, and the length
  of the digest: 5 top stories and 10 in brief, 8 and 20, or 12 and what gives each section ten,
  70 in all at most. On a quiet day it is shorter, since what is no news does not fill it up.
- FR7.6 A reader does not get a story again that another event told them within
  `REPEAT_LOOKBACK_DAYS`, unless it has taken a new turn that two sources, or the owner of
  the news, report. The model decides once whether it has. When it does not answer, a rule does,
  which wants three sources half a day later and within six hours of each other. No single date
  that a feed writes makes or hides a turn, unless the model is silent and only three sources have
  the turn. Who had neither part gets the latest one, in the place the story has earned.

## FR8 Accounts

- FR8.1 Anybody with an address in `SIGNUP_ALLOWED_DOMAINS` can sign up. No digest is sent
  before the address is confirmed.
- FR8.2 Signing in works by a link in an email, or by the code beside it, typed into the page
  that asked. Both live for 15 minutes and work once. Five wrong codes end the attempt.
- FR8.2a The pages and the frame of the email are in English or Chinese. The browser's language
  decides first, and the reader can change it.
- FR8.2b With an identity provider configured, signing in goes through it (OpenID Connect) and no
  mail is sent for it. An account is found by issuer and subject. An address opens one only at the
  first login, and only if the provider vouches for it.
- FR8.3 The answer to a sign-up or sign-in does not tell whether an address is known.
- FR8.4 Every digest can be unsubscribed from in one step, with the button of the mail client too.
- FR8.5 A reader can export and delete what is stored about them.
- FR8.6 An address that bounced or complained gets no more mail, until an operator lifts that.
- FR8.7 Every change by an operator is written to the audit log in the transaction that makes it.

## Quality

- QA1 A content run ends within 45 minutes. One that would take longer is stopped, and the next
  goes on from what it stored.
- QA1a 99 % of the digests are handed to the provider within 45 minutes of their due time.
- QA2 A source that is down affects only itself.
- QA3 The same item or event is not twice in a digest.
- QA4 The cost of the model depends on the news and not on the number of readers.
- QA4a A daily budget of tokens limits it, and one question costs at most two completions.
- QA5 Every answer of the model is checked against a schema. One that does not fit is asked for
  again or left out, and never sent.
- QA6 Secrets are never in the repository. Each process holds only those it needs.
- QA6a No secret appears in a log record, an email, an answer or a stored row.
- QA7 Every failure leaves a log record that names what failed. Alarms rest on metrics.

## Other qualities

- QR2 The service degrades: without the model, the rules rate; without a new edition, the last
  one is used for a day; without the provider, digests wait.
- QR3 The code follows one style, which `scripts/check_style.py` checks in part.
- QR4 The email reads well in any client and with a screen reader: it has a text part, names the
  language of each part, and has a contrast of at least 4.5 to 1, in light and in dark.

## Safety

- S1 At most one content run writes at a time. The lease of one that died runs out after 90
  seconds.
- S1b Of several processes that ask for the lease at once, exactly one gets it.
- S2 The service connects only to public addresses, on the first request and at every redirect.
- S3 The internal port changes a flag only for a token of `OPERATOR_TOKENS`. The public port has
  no route for operators.
- S4 An edition is the same in whatever order its concurrent calls finish.
- S5 A digest is not sent twice when a worker dies or an answer is lost, as far as the provider
  keeps its idempotency keys.

Numbers that are missing belonged to version 3 and are no longer required: pinned topics
(FR4.2), selection of comments by the model (FR5.3), the penalty on repeats in ranking (FR5.5) and
the chat interface (FR7.3), among others.
