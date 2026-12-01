#!/usr/bin/env python3
"""College football transfer portal tracker.

Searches X (Twitter) recent search for new transfer-portal posts and forwards
each one to a Telegram chat. Designed to run every 15 minutes on GitHub Actions.
Standard library only.

Environment variables:
  X_BEARER_TOKEN       X API v2 bearer token (required)
  TELEGRAM_BOT_TOKEN   Telegram bot token (required unless DRY_RUN=1)
  TELEGRAM_CHAT_ID     Telegram chat ID (optional: if unset, the chat that most
                       recently messaged the bot is detected and saved in state.json)
  MAX_POSTS_PER_RUN    Cost cap on posts read per run (default 300)
  DRY_RUN=1            Print messages to stdout instead of sending them
                       (state.json is still updated)
  STATE_FILE           Path of the state file (default: state.json next to this script)
"""

import datetime as dt
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Edit this to change what gets tracked. Keep it under 512 characters.
QUERY = (
    '("transfer portal" OR #TransferPortal OR "the portal") '
    '(entered OR entering OR enter OR entry OR committed OR commits OR commitment '
    'OR "plans to" OR "will enter" OR "intends to") '
    "-basketball -hoops -MBB -WBB -NBA -is:retweet -is:reply lang:en"
)

X_SEARCH_URL = os.environ.get("X_SEARCH_URL", "https://api.x.com/2/tweets/search/recent")
TELEGRAM_API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")
STATE_FILE = os.environ.get(
    "STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
)

DEFAULT_MAX_POSTS = 300
FIRST_RUN_LOOKBACK = dt.timedelta(hours=1)
# Recent search rejects a since_id older than 7 days (e.g. after an off-season
# pause), so fall back to the first-run lookback a little before that.
SINCE_ID_MAX_AGE = dt.timedelta(days=6, hours=20)
INDIVIDUAL_LIMIT = 20          # <= this many posts: one message each
DIGEST_MAX_CHARS = 4000        # digest messages stay under this (Telegram max is 4096)
DIGEST_HEADER_RESERVE = 100    # room kept for the "digest part i/n" header
SEND_DELAY = 1.1               # seconds between Telegram messages
TELEGRAM_MAX_RETRIES = 5
HTTP_TIMEOUT = 30
TWITTER_EPOCH_MS = 1288834974657
USER_AGENT = "portal-tracker/1.0"
DRY_RUN_MARKER = "===== DRY_RUN MESSAGE"


class XRateLimited(Exception):
    pass


class XApiError(Exception):
    pass


class TelegramError(Exception):
    pass


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def warn(msg):
    # "::warning::" shows up as an annotation on the GitHub Actions run page.
    print(f"::warning::{msg}", flush=True)


def tg_len(text):
    """Length as Telegram counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le")) // 2


def esc(text):
    return html.escape(str(text), quote=True)


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log(f"WARNING: could not read {STATE_FILE} ({e}); treating as first run")
        return {}


def save_state(state):
    state["updated_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_FILE)


def snowflake_time(post_id):
    ms = (int(post_id) >> 22) + TWITTER_EPOCH_MS
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)


# ---------------------------------------------------------------- http

def http_request(url, headers=None, data=None, method="GET"):
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


# ---------------------------------------------------------------- X search

def search_posts(bearer, since_id, start_time, max_posts):
    """Return (posts, users_by_id, cap_hit). Posts are deduplicated, unordered."""
    posts = {}
    users = {}
    next_token = None
    cap_hit = False
    page = 0
    while True:
        remaining = max_posts - len(posts)
        params = {
            "query": QUERY,
            # X requires 10..100. Only drop below 100 near the cap, to avoid
            # paying for posts we would throw away.
            "max_results": str(max(10, min(100, remaining))),
            "tweet.fields": "created_at,author_id",
            "expansions": "author_id",
            "user.fields": "username,name",
        }
        if since_id:
            params["since_id"] = since_id
        else:
            params["start_time"] = start_time
        if next_token:
            params["next_token"] = next_token

        url = X_SEARCH_URL + "?" + urllib.parse.urlencode(params)
        status, headers, body = http_request(url, headers={"Authorization": f"Bearer {bearer}"})
        page += 1
        if status == 429:
            reset = headers.get("x-rate-limit-reset") if headers else None
            raise XRateLimited(f"rate limited (x-rate-limit-reset={reset})")
        if status != 200:
            raise XApiError(f"HTTP {status}: {body[:2000].decode('utf-8', 'replace')}")
        try:
            payload = json.loads(body)
        except ValueError as e:
            raise XApiError(f"invalid JSON from X: {e}")

        data = payload.get("data") or []
        meta = payload.get("meta") or {}
        if payload.get("errors"):
            if not data and "result_count" not in meta:
                raise XApiError(f"X returned errors: {json.dumps(payload['errors'])[:2000]}")
            log(f"note: X returned partial errors: {json.dumps(payload['errors'])[:500]}")

        for u in (payload.get("includes") or {}).get("users") or []:
            users[u.get("id")] = u
        for p in data:
            posts.setdefault(p["id"], p)
        log(f"X page {page}: {len(data)} posts (total {len(posts)})")

        next_token = meta.get("next_token")
        if len(posts) >= max_posts:
            if next_token or len(posts) > max_posts:
                cap_hit = True
            break
        if not next_token:
            break

    ordered = sorted(posts.values(), key=lambda p: int(p["id"]), reverse=True)
    return ordered[:max_posts], users, cap_hit


# ---------------------------------------------------------------- formatting

def format_post(post, users, limit):
    author = users.get(post.get("author_id")) or {}
    handle = author.get("username")
    name = author.get("name") or handle or "Unknown author"
    url = f"https://x.com/{handle or 'i'}/status/{post['id']}"
    head = f"<b>{esc(name)}</b>" + (f" (@{esc(handle)})" if handle else "")
    link = f'<a href="{esc(url)}">View post on X</a>'

    text = post.get("text", "")
    while True:
        msg = f"{head}\n{esc(text)}\n{link}"
        if tg_len(msg) <= limit or not text:
            return msg
        text = text[: int(len(text) * 0.8)].rstrip() + "…"


def pack_digests(entries):
    """entries: list of (post_id, formatted_text), oldest first.

    Returns list of (last_post_id, message_text), each under DIGEST_MAX_CHARS.
    """
    sep = "\n\n"
    body_limit = DIGEST_MAX_CHARS - DIGEST_HEADER_RESERVE
    chunks, cur, cur_len = [], [], 0
    for post_id, text in entries:
        add = tg_len(text) + (len(sep) if cur else 0)
        if cur and cur_len + add > body_limit:
            chunks.append(cur)
            cur, cur_len = [], 0
            add = tg_len(text)
        cur.append((post_id, text))
        cur_len += add
    if cur:
        chunks.append(cur)

    total = len(entries)
    messages = []
    for i, chunk in enumerate(chunks, 1):
        header = f"🏈 <b>Transfer portal digest</b> ({total} new posts) · part {i}/{len(chunks)}"
        msg = header + sep + sep.join(t for _, t in chunk)
        assert tg_len(msg) <= DIGEST_MAX_CHARS, "digest packing overflow"
        messages.append((chunk[-1][0], msg))
    return messages


# ---------------------------------------------------------------- telegram

def telegram_send(token, chat_id, text, disable_preview, dry_run):
    if dry_run:
        print(f"{DRY_RUN_MARKER} (preview={'off' if disable_preview else 'on'}, "
              f"{tg_len(text)} chars) =====", flush=True)
        print(text, flush=True)
        return
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": bool(disable_preview)},
    }).encode("utf-8")
    for attempt in range(TELEGRAM_MAX_RETRIES + 1):
        # Never log the URL: it contains the bot token.
        status, _, body = http_request(
            url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            resp = json.loads(body) if body else {}
        except ValueError:
            resp = {}
        if status == 200 and resp.get("ok"):
            return
        if status == 429 and attempt < TELEGRAM_MAX_RETRIES:
            wait = (resp.get("parameters") or {}).get("retry_after", 5)
            log(f"Telegram 429, waiting {wait}s before retrying")
            time.sleep(float(wait))
            continue
        raise TelegramError(f"HTTP {status}: {resp.get('description') or body[:500]!r}")
    raise TelegramError("still rate limited after retries")


def bot_username(token):
    """Best-effort @username of the bot this token belongs to (for log messages)."""
    try:
        status, _, body = http_request(f"{TELEGRAM_API_BASE}/bot{token}/getMe")
        resp = json.loads(body) if body else {}
        if status == 200 and resp.get("ok"):
            return "@" + resp["result"]["username"]
    except Exception:  # noqa: BLE001 - diagnostics only
        pass
    return None


def detect_chat_id(token):
    """Return the chat ID of the most recent chat that messaged the bot, or None."""
    status, _, body = http_request(f"{TELEGRAM_API_BASE}/bot{token}/getUpdates")
    try:
        resp = json.loads(body) if body else {}
    except ValueError:
        resp = {}
    if status != 200 or not resp.get("ok"):
        raise TelegramError(f"getUpdates HTTP {status}: {resp.get('description') or body[:500]!r}")
    for update in reversed(resp.get("result") or []):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat") or {}
            if "id" in chat:
                return str(chat["id"])
    return None


# ---------------------------------------------------------------- main

def env(name):
    return os.environ.get(name, "").strip()


def main():
    dry_run = env("DRY_RUN") == "1"
    bearer = env("X_BEARER_TOKEN")
    tg_token = env("TELEGRAM_BOT_TOKEN")
    if not dry_run and not bearer and not tg_token:
        warn("Not configured yet: add the X_BEARER_TOKEN and TELEGRAM_BOT_TOKEN repository "
             "secrets. Skipping this run.")
        return 0
    missing = [n for n, v in (("X_BEARER_TOKEN", bearer), ("TELEGRAM_BOT_TOKEN", tg_token))
               if not v and not (dry_run and n == "TELEGRAM_BOT_TOKEN")]
    if missing:
        log(f"ERROR: missing environment variable(s): {', '.join(missing)}")
        return 1

    raw_cap = os.environ.get("MAX_POSTS_PER_RUN", "").strip()
    try:
        max_posts = int(raw_cap) if raw_cap else DEFAULT_MAX_POSTS
        if max_posts < 1:
            raise ValueError
    except ValueError:
        log(f"ERROR: MAX_POSTS_PER_RUN must be a positive integer, got {raw_cap!r}")
        return 1

    now = dt.datetime.now(dt.timezone.utc)
    state = load_state()

    chat_id = None
    if not dry_run:
        chat_id = env("TELEGRAM_CHAT_ID") or state.get("chat_id")
        if not chat_id:
            try:
                chat_id = detect_chat_id(tg_token)
                if not chat_id:
                    name = bot_username(tg_token) or "your bot"
                    warn(f"No Telegram chat found yet: TELEGRAM_BOT_TOKEN belongs to {name}. "
                         f"Open {name} in Telegram and send it any message, then run again. "
                         "(Skipping the X search so nothing is wasted.)")
                    return 0
                telegram_send(tg_token, chat_id,
                              "✅ Portal tracker connected. New transfer portal posts from X "
                              "will arrive here every 15 minutes.",
                              disable_preview=True, dry_run=False)
            except (TelegramError, urllib.error.URLError, TimeoutError, OSError) as e:
                log(f"ERROR: could not set up the Telegram chat: {e}")
                return 1
            state["chat_id"] = chat_id
            save_state(state)
            log(f"Detected Telegram chat {chat_id} and saved it to state.json")
    since_id = state.get("since_id")
    start_time = None
    if since_id and snowflake_time(since_id) < now - SINCE_ID_MAX_AGE:
        log(f"since_id {since_id} is older than ~7 days; falling back to a 1-hour lookback")
        since_id = None
    if since_id:
        log(f"Searching for posts newer than {since_id}")
    else:
        start_time = (now - FIRST_RUN_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
        log(f"No usable state; searching posts since {start_time}")

    try:
        posts, users, cap_hit = search_posts(bearer, since_id, start_time, max_posts)
    except XRateLimited as e:
        log(f"X API {e}; exiting without changing state")
        return 0
    except (XApiError, urllib.error.URLError, TimeoutError, OSError) as e:
        log(f"ERROR: X API request failed: {e}")
        return 1

    log(f"Found {len(posts)} new posts (cap {max_posts}{', HIT' if cap_hit else ''})"
        f"{' [DRY_RUN]' if dry_run else ''}")
    if not posts:
        return 0

    posts.sort(key=lambda p: int(p["id"]))  # oldest first
    sent = 0
    try:
        if len(posts) <= INDIVIDUAL_LIMIT:
            for p in posts:
                if sent and not dry_run:
                    time.sleep(SEND_DELAY)
                telegram_send(tg_token, chat_id, format_post(p, users, DIGEST_MAX_CHARS),
                              disable_preview=False, dry_run=dry_run)
                sent += 1
                state["since_id"] = p["id"]
                save_state(state)
        else:
            entries = [(p["id"], format_post(p, users, DIGEST_MAX_CHARS - DIGEST_HEADER_RESERVE))
                       for p in posts]
            for last_id, msg in pack_digests(entries):
                if sent and not dry_run:
                    time.sleep(SEND_DELAY)
                telegram_send(tg_token, chat_id, msg, disable_preview=True, dry_run=dry_run)
                sent += 1
                state["since_id"] = last_id
                save_state(state)

        if cap_hit:
            if not dry_run:
                time.sleep(SEND_DELAY)
            telegram_send(
                tg_token, chat_id,
                f"⚠️ Hit the cap of {max_posts} posts this run (MAX_POSTS_PER_RUN). "
                "Some older posts from this window were skipped.",
                disable_preview=True, dry_run=dry_run,
            )
            sent += 1
    except (TelegramError, urllib.error.URLError, TimeoutError, OSError) as e:
        log(f"ERROR: Telegram send failed after {sent} messages: {e}")
        return 1

    log(f"Done: {'printed' if dry_run else 'sent'} {sent} Telegram message(s); "
        f"since_id is now {state.get('since_id')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
