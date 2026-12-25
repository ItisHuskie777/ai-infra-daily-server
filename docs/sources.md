# Sources

`app/sources/seeds.py` holds 49 default sources. Each content run adds the ones that are
missing and updates the name, category, language and configuration of the others, so a
corrected feed address reaches an existing database. It never touches whether a source is
switched on, nor its weight.

| Kind | Default sources | How it is read |
| --- | --- | --- |
| `rss` | 31 | RSS and Atom feeds: vendor blogs, media, papers, personal blogs |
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

## Reddit

Anonymous requests are refused or limited to about one a minute, so Reddit is read through its
API as a registered application. Set `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`, then enable
`reddit-machinelearning` and `reddit-localllama`. Whether the use is covered by Reddit's terms
is for the operator to check.

## Live audit, 2026-11-05

All 47 feeds that are switched on by default returned items on that day, from a residential
connection and from a server. That was version 3, which used the same adapters for them.
Feeds move, so look at `source_runs` for the present state.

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
