# X (Twitter) source

Adapter: `app/sources/x.py` (class `XAdapter`). Kind `x`, modes `home` and `user`, of which the service accepts `user`. Shared helpers
(login-wall detection, `aria-label` count parsing) live in `app/sources/_social.py`.

The official API is paid and scraping breaks the terms of service, so this source renders the public
page of an account in a headless Chromium driven by Playwright (`app/adapters/browser.py`), with
the session of a person. It is a best-effort source: a failure here
never stops a run (FR1.5, QR2). Replies are not fetched.

No default source uses it. It takes three things to switch it on:

1. An approval by whoever answers for the terms of service and for the account.
   `COOKIE_SOURCES_APPROVED` holds its reference, and `aid content` does not start with a cookie
   and without one. Each run records the reference.
2. A content image built with `--build-arg WITH_BROWSER=1`. Outside an image, install the browser
   with `uv run playwright install chromium`.
3. A source, added switched off and then enabled:

   ```bash
   aid admin source add x-example --name "Example" --category author --language en \
     --config '{"kind": "x", "mode": "user", "handle": "example"}' --actor NAME
   aid admin source enable x-example --actor NAME
   ```

## What it fetches

| Mode   | Page rendered            | Notes                                                            |
| ------ | ------------------------ | ---------------------------------------------------------------- |
| `home` | `https://x.com/home`     | Refused (`not_allowed`): it is the private page of a person       |
| `user` | `https://x.com/{handle}` | Requires `handle` in the source config; a leading `@` is dropped |

For each run:

1. The timeline is rendered with the session cookies and scrolled three times. `fetch`
   returns `not_configured` before rendering when there is no browser, no cookie, or no `handle`.
2. An extract script (a JavaScript expression evaluated in the page, validated with a Pydantic
   `TypeAdapter`) reads every `article[data-testid="tweet"]`: the tweet id and author handle
   from the permalink (`/{handle}/status/{id}`, the link that wraps the `<time>` element), the
   text from `[data-testid="tweetText"]`, the timestamp from `<time datetime>`, and the
   `aria-label`s of the reply, repost and like buttons plus the engagement group.
3. Each tweet becomes a `SourceItem` of kind `commentary`. The canonical URL is
   `https://x.com/{handle}/status/{id}` and the item id is a hash of the
   source and this address. Engagement maps likes to `likes`, replies to `comments` and reposts to `shares`. The title is the first line of the
   text (80 characters); language is detected from the text with `en` as the hint when detection
   is inconclusive.
4. Duplicate cards from scrolling are dropped and at most `MAX_ITEMS_PER_SOURCE` items are kept.

## Obtaining the cookie

The adapter needs the raw `Cookie` request header of a logged-in session, given to the content run
alone as `X_COOKIE`. An empty value means the source is off.

1. Log in at `https://x.com` in a desktop browser with the approved account.
2. Open the developer tools, Network tab, and reload `https://x.com/home`.
3. Select the document request to `x.com/home`, open Request Headers and copy the whole value of
   the `Cookie` header. The entries that matter are `auth_token` and `ct0`; copying everything is
   fine.
4. Store it in the secret of the content run, on one line. The next run uses it.

## Expected breakage modes

| Symptom                                         | Result                                    | Likely cause                                                                                                |
| ----------------------------------------------- | ----------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `not_configured`                                | Source skipped                            | No browser (both cookies empty), `X_COOKIE` empty, or mode `user` without `handle`                          |
| `blocked`                                       | Source skipped | Session expired (redirect to `/i/flow/login`), "Sign in to X" interstitial, captcha or account lock         |
| `fetch_failed`                                  | Source skipped                            | Page timeout (30 s), navigation failure, Chromium not installed                                             |
| `parse_failed`                                  | Source skipped                            | The extract script returned something that is not a list of cards: a `data-testid` was renamed              |
| Empty result with no error                      | Nothing from this source today            | The timeline rendered but no card matched `article[data-testid="tweet"]`, or the account sees an empty feed |
| Items with `@handle` as author and no timestamp | Degraded metadata                         | `User-Name` or `<time>` markup changed                                                                      |

Every selector and URL lives in the `SELECTORS` mapping at the top of the adapter; fix it there.
The extraction script is built from that mapping, so nothing else needs to change.

## Refreshing the cookie

`auth_token` lasts months unless the account logs out or X invalidates sessions. When
`source_runs` shows `blocked` for this source, repeat the steps above.

## Limits

- One page render per run with three scrolls, and there is a run every hour.
- The digest carries a summary in the service's own words and a link to the post.
