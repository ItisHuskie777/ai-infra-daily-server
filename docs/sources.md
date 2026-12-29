# Sources

`app/sources/seeds.py` holds 49 default sources. Each content run adds the ones that are
missing and updates the name, category, language and configuration of the others, so a
corrected feed address reaches an existing database. It never touches whether a source is
switched on, nor its weight.

| Kind | Default sources | How it is read |
| --- | --- | --- |
| `rss` | 30 | RSS and Atom feeds: vendor blogs, media, papers, personal blogs |
| `sitemap` | 1 | The list of pages of a publisher without a feed, then its new articles |
| `bluesky` | 9 | Author feeds from the public API |
| `hn` | 4 | Hacker News through the Algolia API, with the top comments |
| `youtube` | 3 | The Atom feed of each channel |
| `reddit` | 2 | Reddit's API. Switched off until an operator has credentials |
| `x`, `xiaohongshu` | 0 | A logged-in browser, only with an approval; see [x.md](x.md) and [xiaohongshu.md](xiaohongshu.md) |

An operator adds a source, which starts switched off, then enables it:

```bash
aid admin source add example-blog --name "Example" --category author --language en \
  --config '{"kind": "rss", "url": "https://example.org/feed"}' \
  --terms-reference "https://example.org/terms, read on 2026-12-01" --actor NAME
aid admin source enable example-blog --actor NAME
```

`--terms-reference` says where the terms of use were checked. It is stored with the source and
changes nothing by itself. A source at a private address is refused.

`aid admin source disable` stops the fetching, and the next edition uses none of the items that
are stored.

A reader mutes a source or gives it a weight in the preferences. That concerns this reader's
digest only.

## How a source is read

Each source is read by a process of its own (`app/sources/worker.py`), started for one fetch.
The pages that a Chinese article links to are read the same way (`app/sources/page_worker.py`).
It has no setting that holds a secret, except the credentials for that site where it needs some.
It gets 512 MB of memory and 40 seconds of processor time, a browser 2 GB and 90 seconds, and
each source has a deadline. A process that goes over is killed, and the other sources go on. What
a source gave is stored as soon as it ends.

An answer has at most 4 MB. When the items of a source would be more, each keeps as many of its
comments as fit into a fortieth of that. A linked page gets about an eighth: its last links are left
out, and a page that is still larger is left out alone, with a warning in the log.

| `error` in `source_runs` | Meaning |
| --- | --- |
| `fetch_failed` | No usable answer, or the deadline, which `detail` then says |
| `parse_failed` | The answer was no feed |
| `adapter_raised` | A fault of the service; the log has the traceback |
| `out_of_memory`, `out_of_processor_time`, `too_much_output`, `crashed` | The process broke a limit or died |
| `quarantined` | One of the four above ended the last two reads, so the source rests and was not asked |

A source that rests counts as failed for `EDITION_MAX_SOURCE_FAILURE_RATIO`: its news is missing
from the edition like that of any source that failed. A source rests for 6 hours after two reads in
a row that broke a limit. When more than half of the sources that were read break one in the same
run, and at least three, the cause is the machine or the service: the log has an error, and it counts
against none of them. After a repair, `aid admin source retry <id> --actor <name>` ends a rest.

A source that answers and whose newest item is more than 60 days old stays healthy. Its
`detail` names the day of that item, and the log has a warning, since a feed that moved often
goes on answering.

Several vendors publish headlines without a text. For a source of the category `vendor`, the
page of a new article at the vendor's own site is read once, at most 10 in a run and one after
another.

The identity of an item is its address together with who names it. An announcement and a
discussion of it at Hacker News are therefore two items at one address, whichever was seen
first. The lists of Hacker News count as one, and so do the feeds of one archive of papers.
HTTP and HTTPS, an address with and without `www.`, and the abstract, the file and every version of
a paper on arXiv are the same address.

## Reddit

Anonymous requests are refused or limited to about one a minute, so Reddit is read through its
API as a registered application. Set `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`, then enable
`reddit-machinelearning` and `reddit-localllama`. Whether the use is covered by Reddit's terms
is for the operator to check.

## Live audit, 2026-11-05

All 47 feeds that are switched on by default returned items on that day, from a residential
connection and from a server. That was version 3, which used the same adapters for them.
Feeds move, so look at `source_runs` for the present state.

On 2026-12-28 two feeds had changed. `semianalysis` had moved to
`https://newsletter.semianalysis.com/feed`; the old address still answers and ends in September
2025. `anthropic-news` was read from a private person's copy, since Anthropic publishes no feed.
It is now read from the sitemap of the site.

An earlier audit the same day found ten broken seeds. What replaced them:

| Source id                | Was                                   | Now                                                  |
| ------------------------ | ------------------------------------- | ---------------------------------------------------- |
| `bsky-sebastianraschka`  | Profile not found                     | Handle `rasbt.bsky.social`                           |
| `bsky-ylecun`            | Profile not found                     | Handle `yann-lecun.bsky.social`                      |
| `bsky-jeremyphoward`     | Stale handle, reposts only            | Handle `howard.fm`                                   |
| `yt-karpathy`            | HTTP 404 (mistyped channel id)        | Channel `UCXUPKJO5MZQN11PqgIvyuvQ`                   |
| `mistral-news`           | HTTP 404                              | Official feed `https://mistral.ai/rss.xml`           |
| `the-batch`              | HTTP 404                              | Official feed `https://charonhub.deeplearning.ai/rss/` |
| `meta-ai-blog`           | HTTP 404, Meta AI publishes no feed   | Replaced by `meta-ai-research` (Engineering at Meta) |
| `jiqizhixin`             | Publishes no feed                     | Replaced by `infoq-cn` and `zhidx`                   |
