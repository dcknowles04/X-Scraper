# Portal Tracker

Searches X (Twitter) every 15 minutes for college football transfer portal
announcements and forwards each new post to you on Telegram. It runs entirely
on GitHub Actions with a single standard-library Python script (`tracker.py`).

## How it works

1. A scheduled GitHub Actions workflow (`.github/workflows/portal-tracker.yml`)
   runs `tracker.py` at :07, :22, :37 and :52 past every hour.
2. The script calls the X API v2 recent search endpoint with the query in
   `tracker.py`, passing `since_id` = the newest post it has already seen
   (stored in `state.json`). On the very first run it looks back 1 hour.
3. New posts are sent to Telegram oldest first:
   - **20 or fewer:** one message per post (with a link preview), saving
     `state.json` after every message so a crash never causes resends.
   - **More than 20:** packed into digest messages under 4,000 characters,
     link previews off.
   - If the per-run cap (`MAX_POSTS_PER_RUN`) was hit, a warning is sent.
4. The workflow commits `state.json` back to the repo when it changes.

If X rate-limits the request (HTTP 429) the run exits cleanly and tries again
next time. Any other X error fails the run (you'll see a red X in Actions and
GitHub emails you).

## Setup

Two secrets are required, added under **Settings → Secrets and variables →
Actions → New repository secret**:

| Secret | Where it comes from |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | @BotFather (below) |
| `X_BEARER_TOKEN` | console.x.com (below) |

Or from a terminal (`gh` prompts for the value, so it never lands in your shell
history or a file):

```bash
gh secret set TELEGRAM_BOT_TOKEN
```

```bash
gh secret set X_BEARER_TOKEN
```

Until both secrets exist, runs log a "Not configured yet" warning and exit
cleanly. Once they're set, the next scheduled run starts working by itself.

### Telegram bot token (and chat ID, which is automatic)

1. In Telegram, open a chat with **@BotFather**, send `/newbot`, pick a display
   name and a username ending in `bot`. BotFather replies with a token like
   `123456789:AA...` — that's `TELEGRAM_BOT_TOKEN`.
2. Open a chat with your new bot and send it any message (e.g. `hi`).

On its first run the tracker asks Telegram which chat most recently messaged
the bot, sends that chat a "✅ Portal tracker connected" message, and saves the
chat ID in `state.json`. Telegram only keeps unread bot messages for 24 hours,
so if the run warns "No Telegram chat found yet", just message the bot again.

To pin a specific chat instead (e.g. a group), set an optional
`TELEGRAM_CHAT_ID` secret. You can find a chat's ID by opening
`https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and reading
`"chat":{"id":...}`.

### X API bearer token

1. Go to <https://console.x.com>, sign in, and create an app.
2. Buy a small amount of credit (pay-per-use).
3. **Set a monthly spending limit** in the billing settings. Do not skip this.
4. Copy the app's **Bearer Token** — that's `X_BEARER_TOKEN`.

### Optional settings

- `MAX_POSTS_PER_RUN` — add under **Settings → Secrets and variables →
  Actions → Variables** to change the per-run cap (default 300).

## Cost

**X API:** pay-per-use, about **$0.005 per post read**. Because each run only
asks for posts newer than the last one seen, you pay roughly once per matching
post. The workflow runs ~2,880 times a month, so:

| Matching posts per day | Approx. cost per month |
| --- | --- |
| 50 | $7.50 |
| 200 | $30 |
| 1,000 | $150 |
| Worst case (cap of 300 hit every run) | ~$4,300 |

Volume spikes hard during portal windows and coaching-change season. The
monthly spending limit you set in the X console is the real safety net; when
it's reached, X returns errors and the workflow fails until the next month or
until you raise it. Lowering `MAX_POSTS_PER_RUN` limits the damage of any
single run. Check actual spend in the console after the first day.

**GitHub Actions:** free, because the repo is public (public repos get
unlimited standard-runner minutes). Each run is billed as at least 1 minute,
so a private repo would use ~2,880 minutes a month, more than the 2,000 free.

## Editing the search query

The query is the `QUERY` constant at the top of `tracker.py`. It uses
[X search operators](https://docs.x.com/x-api/posts/search/integrate/build-a-query):
`OR` between alternatives, quotes for exact phrases, `-word` to exclude, and
`-is:retweet -is:reply lang:en` to skip retweets, replies and non-English posts.
Recent search queries are limited to 512 characters.

Ideas:

- Exclude other sports that also use the portal: add `-baseball -softball
  -volleyball -soccer -WBB`.
- Narrow to known reporters: add `(from:handle1 OR from:handle2)`.
- Drop `"the portal"` if you get gaming/sci-fi noise.

Test a change without sending anything (this still updates `state.json`, so
point it at a scratch file):

```bash
DRY_RUN=1 STATE_FILE=/tmp/portal-state.json X_BEARER_TOKEN=... python tracker.py
```

Commit and push the change; the next scheduled run uses it.

## Pausing in the off-season

Disable the workflow — nothing runs and nothing is billed:

```bash
gh workflow disable portal-tracker.yml --repo <you>/portal-tracker
```

Or on GitHub: **Actions → Portal tracker → ⋯ → Disable workflow**.

To resume:

```bash
gh workflow enable portal-tracker.yml --repo <you>/portal-tracker
```

After a pause longer than ~7 days, the saved `since_id` is too old for recent
search, so the first run back automatically looks back 1 hour instead.

Note: GitHub automatically disables scheduled workflows in public repos with
no activity for 60 days. The tracker's own `state.json` commits count as
activity while posts are flowing; if it does get disabled, re-enable it the
same way.

## Running the tests

```bash
python -m unittest -v test_tracker
```

The tests start a local mock X API (and mock Telegram), run `tracker.py` with
`DRY_RUN=1`, and check pagination, oldest-first ordering, `since_id` being
saved and reused, the first-run `start_time`, HTML escaping, digest messages
staying under Telegram's 4,096-character limit, X error handling, Telegram 429
retries, and that a failed send never causes resends.

## Notes

- GitHub's scheduler is best-effort; runs often start 5–20 minutes late at busy
  times.
- `state.json` holds only the last seen post ID and your Telegram chat ID. A
  chat ID alone can't be used to message you (that needs the bot token), so
  it's safe in a public repo. Tokens live only in GitHub Secrets and are never
  logged.
