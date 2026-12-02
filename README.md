# Portal Tracker

Every morning at about 7 AM Eastern, searches X (Twitter) for college football
transfer portal posts from the past day and sends you an Excel file of them on
Telegram. It runs entirely on GitHub Actions with a single standard-library
Python script (`tracker.py`).

## What you get

One Telegram message a day with `portal-posts-YYYY-MM-DD.xlsx` attached and a
caption like *"42 posts, Nov 30, 7:04 AM – Dec 1, 6:51 AM ET"*. The spreadsheet
has one row per post, oldest first, with a frozen header and filters:

| Posted (ET) | Name | Handle | Post | Link |
| --- | --- | --- | --- | --- |
| 2026-12-01 6:58 AM | Portal Reporter | @PortalReporter | BREAKING: QB John Doe has entered the transfer portal | https://x.com/PortalReporter/status/… (clickable) |

If nothing new was posted, you get a one-line "no new posts" message instead,
so you know it's still running.

## How it works

1. At 7:02 AM Eastern every day, a Claude scheduled task updates
   `.github/daily-trigger`, and that push starts the workflow
   (`.github/workflows/portal-tracker.yml`). GitHub's own cron scheduler
   dropped nearly every run on this repo, so it's kept only as an hourly
   backup. `tracker.py` sends at most one report per Eastern date, at or after
   7 AM; every other automatic run exits without calling X.
2. The script calls the X API v2 recent search endpoint with the query in
   `tracker.py`, passing `since_id` = the newest post already reported (stored
   in `state.json`), and pages through results with `next_token` up to
   `MAX_POSTS_PER_RUN` posts. With no state it looks back 24 hours.
3. It builds the `.xlsx` and sends it with the Telegram Bot API. Only after
   Telegram accepts it does `state.json` move forward, so a failed send is
   retried in full the next day (or on a manual run) rather than lost.
4. The workflow commits `state.json` back to the repo when it changes.

If X rate-limits the request (HTTP 429) the run exits cleanly without changing
state. Any other X error fails the run (red X in Actions; GitHub emails you).

**Get a report right now:** Actions → Portal tracker → Run workflow. Manual
runs always send, covering everything since the last report. One run after
7 AM counts as that day's report, so the automatic ones skip; it never affects
the next day's.

## Setup

Two secrets are required, added under **Settings → Secrets and variables →
Actions → New repository secret**:

| Secret | Where it comes from |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | @BotFather (below) |
| `X_BEARER_TOKEN` | console.x.com (below) — the **Bearer Token**, not the consumer keys |

Or from a terminal (`gh` prompts for the value, so it never lands in your shell
history or a file):

```bash
gh secret set TELEGRAM_BOT_TOKEN
```

```bash
gh secret set X_BEARER_TOKEN
```

Until both secrets exist, runs log a "Not configured yet" warning and exit
cleanly.

Also make sure **Settings → Actions → General → Workflow permissions** is set
to **Read and write permissions**, so the workflow can save `state.json`.

### Telegram bot token (and chat ID, which is automatic)

1. In Telegram, open a chat with **@BotFather**, send `/newbot`, pick a display
   name and a username ending in `bot`. BotFather replies with a token like
   `123456789:AA...` — that's `TELEGRAM_BOT_TOKEN`.
2. Open a chat with your new bot and send it any message (e.g. `hi`).

On its first run the tracker asks Telegram which chat most recently messaged
the bot, sends that chat a "✅ Portal tracker connected" message, and saves the
chat ID in `state.json`. Telegram only keeps unread bot messages for 24 hours,
so if the run warns "No Telegram chat found yet", message the bot again. The
warning names the bot the token belongs to, in case it's a different one.

To pin a specific chat instead (e.g. a group), set an optional
`TELEGRAM_CHAT_ID` secret. You can find a chat's ID by opening
`https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and reading
`"chat":{"id":...}`.

### X API bearer token

1. Go to <https://console.x.com>, sign in, and create an app.
2. Buy a small amount of credit (pay-per-use).
3. **Set a monthly spending limit** in the billing settings. Do not skip this.
4. Copy the app's **Bearer Token** — that's `X_BEARER_TOKEN`. The consumer
   keys and access tokens aren't used.

### Optional settings

Under **Settings → Secrets and variables → Actions → Variables**:

- `MAX_POSTS_PER_RUN` — cap on posts read per report (default 1000). If a day
  has more matching posts than this, only the newest ones make the report and
  the caption says the cap was hit.

## Cost

**X API:** pay-per-use, about **$0.005 per post read**. Each matching post is
read once, whether the tracker runs daily or every 15 minutes, so cost depends
only on how many posts match:

| Matching posts per day | Approx. cost per month |
| --- | --- |
| 50 | $7.50 |
| 200 | $30 |
| 1,000 (the default cap) | $150 |

The cap limits any single day to about $5. Volume spikes during portal windows
and coaching-change season; the monthly spending limit in the X console is the
real safety net. When it's reached, X returns errors and the workflow fails
until you raise it or the month rolls over.

**GitHub Actions:** free, because the repo is public (public repos get
unlimited standard-runner minutes). Backup runs that skip take a few seconds.

## Changing the time

Change `REPORT_HOUR_ET` in `tracker.py` (0–23, Eastern), and ask Claude to move
its scheduled task to a minute or two after that hour. The hourly backup cron
needs no change.

If the Claude scheduled task is ever removed, the hourly GitHub cron still
sends the report on the first run it manages after 7 AM, just less reliably.

## Editing the search query

The query is the `QUERY` constant at the top of `tracker.py`. It uses
[X search operators](https://docs.x.com/x-api/posts/search/integrate/build-a-query):
`OR` between alternatives, quotes for exact phrases, `-word` to exclude, and
`-is:retweet -is:reply lang:en` to skip retweets, replies and non-English posts.
Recent search queries are limited to 512 characters.

Ideas:

- Exclude other sports that also use the portal: add `-baseball -softball
  -volleyball -soccer`.
- Narrow to known reporters: add `(from:handle1 OR from:handle2)`.
- Drop `"the portal"` if you get gaming/sci-fi noise.

Test a change without sending anything. This writes the `.xlsx` to the current
directory and still updates `state.json`, so point it at a scratch file:

```bash
DRY_RUN=1 STATE_FILE=/tmp/portal-state.json X_BEARER_TOKEN=... python tracker.py
```

Commit and push the change; the next report uses it.

## Pausing in the off-season

Disable the workflow — nothing runs and nothing is billed:

```bash
gh workflow disable portal-tracker.yml
```

Or on GitHub: **Actions → Portal tracker → ⋯ → Disable workflow**.

To resume:

```bash
gh workflow enable portal-tracker.yml
```

After a pause longer than ~7 days, the saved `since_id` is too old for recent
search, so the first report back covers the previous 24 hours instead.

Note: GitHub automatically disables scheduled workflows in public repos with
no activity for 60 days. The daily `state.json` commits count as activity; if
it does get disabled, re-enable it the same way.

## Running the tests

```bash
python -m unittest -v test_tracker
```

The tests start a local mock X API (and mock Telegram), run `tracker.py`, and
read back the generated spreadsheet. They check pagination, oldest-first
ordering, `since_id` being saved and reused, the first-run `start_time`,
escaping of special characters in the spreadsheet, the 7 AM Eastern schedule
gate (winter and summer), the post cap, X error handling, Telegram retries,
and that a failed send never moves `state.json` forward.

## Notes

- GitHub's scheduler is best-effort; runs often start 5–20 minutes late.
- `state.json` holds the last reported post ID, the last report date and your
  Telegram chat ID. A chat ID alone can't be used to message you (that needs
  the bot token), so it's safe in a public repo. Tokens live only in GitHub
  Secrets and are never logged.
