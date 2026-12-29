# Changelog

## 4.0.0 (not released yet)

The service for one person becomes one for many readers.

**A version 3 deployment cannot be upgraded in place.** The database is another engine with
another schema, the settings have other names, and the commands of version 3 are gone. A
version 3 deployment stays on the tag `v3-final`. Version 4 is installed beside it, with an
empty PostgreSQL database.

The preferences of the version 3 owner can be taken along once the new service runs and its
first content run has added the sources:

```bash
aid import-legacy /path/to/version-3.db --email reader@example.org
```

[docs/operations/kubernetes.md](docs/operations/kubernetes.md#taking-over-the-preferences-of-version-3)
shows how the file gets into a pod or a container.

It reads the SQLite file and changes nothing in it. It makes an account for the address with the
timezone, the delivery hour, the length of the digest, the topics, keywords and weights, and
the sources that were muted or weighted, and sends the usual mail to confirm the address.
Items, digests, feedback and secrets are not taken along.

### Added

- Accounts: sign-up for chosen domains, sign-in by a link or a typed code, preferences, export,
  deletion.
- Login through the identity provider of the company (OpenID Connect), instead of by mail. Off by
  default.
- Pages and emails in English and Chinese, and in dark colours where the reader uses them.
- An hourly edition for all readers, behind a gate, and a digest chosen for each from it.
- Delivery workers with claims, one shared send rate, idempotent batches, and a pause on
  bounces and complaints.
- PostgreSQL with a role per command, `aid migrate`, `aid maintain`, `aid admin` with an audit
  log, `aid config check`.
- An autoscaler for the API, sized for mail gateways that open every link.
- A release workflow that a person or a version tag starts: scanned and signed images with a list of
  their contents.
- Metrics, alerts, a dashboard, runbooks, Kubernetes manifests, a Compose file and two images.
- Reddit through its API with credentials.
- Each source is read in a process of its own, with limits of memory and time and without the
  credentials of the service. One that breaks them twice in a row rests for 6 hours;
  `aid admin source retry` ends that.
- The text of new articles of vendors whose feed has headlines only, and a source kind for
  publishers that have a sitemap and no feed.

### Changed

- Events are scored against an editorial brief instead of one person's profile.
- `RESEARCH_FIELD` is empty by default, so any paper can be taken.
- The digest has a few stories with a summary and the others as one line, at most 95 kB of HTML,
  and its subject is the name of the digest and the first headline. A source is muted on the page of the preferences.
- The text part of the digest has its section headings as written, with a line under them, and a
  heading over the questions. Upper case is read letter by letter by some screen readers.
- The review of the pool is asked for only when the pool has changed.
- The length of the digest is a number of stories and no longer one per section: the top
  stories first, the rest in brief.
- "More of this" and "less of this" move the weights of the source and the topics. They add no
  words of the headline to the keywords.
- Items with one address are one event, and the publisher of the address gives its title and text,
  also when others named it first. One address counts once in the coverage of a story.
- The pages that an article links to are read in a process without credentials. The content run
  itself has no client for the web.
- A keyword is found at the beginning of a word: `rag` no longer finds `storage`.

### Removed

- The owner API and its token, `aid run`, `aid api`, `aid prefs`, `aid sources`, `aid verify`,
  `aid backup` and the systemd units.
- SQLite as the database of a deployment. It serves the tests.
- Pinned threads, the question on technical depth, and the personal timelines of X and
  Xiaohongshu.

## 3, after its last numbered release

Forty defects found by testing the service, each fixed with a regression test. The ids D01 to
D40 are the ones the tests and the code comments use. Some entries concern code that version 4
no longer has, and the requirement ids are those of version 3.

### Fixed

Sources and normalisation:

- D01 A feed date at the edge of the calendar with a UTC offset, such as `0001-01-01T00:00:00+08:00`, was parsed and then could not be stored. The run crashed at the fetch stage on every hour the entry stayed in the feed. Such a date now counts as no date (FR1.5, QA2).
- D02 A link that cannot be split, such as `https://[broken/x`, made `canonicalise_url` and `build_item` raise, and one such entry lost the whole source. A malformed address is now a value and not an error (FR1.5).
- D03 The same kind of link inside a fetched page made `read_page` raise in the originals stage. The link is now skipped (FR1.5).
- D04 `canonicalise_url` needed two passes for a path ending in a space and a slash. It now settles in one (FR2.1).
- D05 A written-out default port (`http://example.org:80/a`) gave a different item id from the same address without it. Both now give one id (FR2.1).
- D06 An address with no path and the same address with `/` gave different item ids. Both now give one id (FR2.1).
- D11 `parse_count` raised for a number too large for a float. Such a text is now no count (FR1.5).
- D13 An empty feed body raised `AttributeError` where it should be a parse failure. It is now reported as `parse_failed` (FR1.5).
- D17 Multicast addresses and NAT64 addresses of private hosts, such as `http://[64:ff9b::a00:1]/`, passed the check for public addresses. They are now refused (S2).
- D18 A malformed URL, such as one with a port above 65535, made the HTTP adapter raise where its contract is to return an error value. It is now refused with an error value (S2, FR1.5).

Storage and concurrency:

- D20 Two original lookups that stored the same page side by side broke a primary key, and the run crashed at the originals stage. Storing an item that another task has just stored is now not an error (FR1.5, QA2).
- D22 Five queries bound one value per id in a single statement. With more ids than SQLite takes in one statement (32,766) the run crashed, and so did every later run. Ids are now asked for in pieces of 500 (FR1.5, QA2).
- D25 When two entries of one digest traced to the same original page, the stored page got the source and the event of whichever lookup answered first, and in one order of the writes the source of one entry and the event of the other. The page now belongs to the first entry of the digest in every order (S4, FR2.2).
- D26 A read that failed while the run lease was being taken left the lease held for 90 minutes, and every run in that time was skipped. The run now releases the lease (S1, QA2).
- D40 Of two processes that opened one new database file at the same moment, one was refused with `database is locked`, because SQLite does not apply the busy timeout to the switch to write-ahead logging. The refused connection was left open and kept the process from ending. A connection now asks again, and is closed when its set-up fails (S1b, QA2).

Selection and threads:

- D14 The share of individual voices was met by the selection and then lost when a category was cut to its budget: 2 voice events of 15 where 5 are required. The cut now keeps the share (FR5.2).
- D15 A pinned thread kept by the selection was removed by the same cut. The cut now keeps pinned threads (FR4.2).
- D16 An event older than a thread's last activity added a day to the thread's day count. It now adds none (FR4.1).

Links from the email:

- D07 The last character of a token's signature could be replaced by three others and the token still verified. Only the spelling that `sign` writes is accepted now (FR7.2).
- D08 Two feedback actions shared a scope when their ids held a colon, so a token for one verified for the other. Scopes are now distinct for distinct actions (FR7.2).
- D09 `verify` raised for a signed expiry beyond the year 9999. Such a token is now malformed (FR7.2).
- D19 A response refused by the body limit (413, 411 or 400) carried no security headers. Every response now carries them.
- D21 Feedback was recorded before it was known to apply. A pin for an event with no thread used up its link without acting, and an unknown id raised where it should return `NOT_FOUND`. The check now comes first (FR7.2b).
- D24 A link from the email was applied in several writes. A write that failed in the middle left the weight changed and the link unused, so a second click changed the weight again. A link is now applied in one transaction (FR7.2d).

Prompts and writing:

- D10 Scraped text that ended in an open `<untrusted` tag swallowed the closing tag of the prompt fence, so the rest of the prompt read as untrusted text. A tag left open at the end of the text is now removed as well (QA5).
- D12 `tidy` was not idempotent: tidying the text `"1\n,"` twice gave two results. Tidying a tidy text now changes nothing.
- D23 `tidy` gave up after nine passes and returned text that a second call changed. A tail of line breaks and commas is now removed whole.

Secrets:

- D27 The error text of a library that quoted a key or a cookie was written to the log as it was. The log formatter now replaces each secret by the name of its setting (QA6a).
- D28 The same text was stored in `runs.detail` and `source_runs.detail`, where `GET /api/runs` and `aid runs list` showed it. It is now stored without the secrets (QA6a).
- D29 A command of `aid` that raised printed its traceback, with the exception text, to standard error. The failure is now logged, with secrets removed, and the command exits with 1 (QA6a).

The email:

- D30 The email declared Chinese for the whole body, so a screen reader read the English headings and labels with Chinese pronunciation. Chinese is now declared on the text of a Chinese story only, and each quote in its own language (QR4).
- D31 The email had an HTML part only, so a client that shows plain text showed nothing. It now carries a plain-text part written from the HTML part (QR4).

Log records:

- D32 A link from the email that was refused logged nothing. It now logs a warning with the kind of link and the reason, without the token (QA7).
- D33 The three records that end a manual run carried no `run_id`. They now carry it (QA7).
- D34 The record of a resend named the digest in a field `digest`, where the four other records of a digest use `digest_id`. It now uses `digest_id` (QA7).
- D35 A run that failed ended with `Pipeline run finished.` at info level. It now ends with `Pipeline run failed.` at error level (QA7).
- D36 Nothing scoped the log records of a fetch by source, so a warning during a fetch named a URL and no source. Lines written while a source is fetched now carry its `source_id` (QA7).
- D37 A host that did not resolve was logged as a request to a private address. The message now holds for every cause of the refusal (QA7).
- D38 Too many redirects, and a host whose every address refused the connection, returned an error and logged nothing above debug level. Both now log a warning (QA7).
- D39 Five source adapters turned any status outside 2xx into `fetch_failed` and dropped the status, so a moved feed, a block and an outage looked the same. The status is now logged as a warning with the URL (QA7, FR1.5).

### Added

- `aid verify` checks the invariants of the stored state, and every run logs the ones it finds broken (QA7).
- The regression tests in `tests/`, the checks in `scripts/`, and a CI workflow that runs them on every pull request and every push to `main`.
