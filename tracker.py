#!/usr/bin/env python3
"""College football transfer portal tracker: daily Excel report.

Once a day (7 AM US Eastern), searches X recent search for transfer-portal posts
published since the last report, builds an .xlsx file (posted time, poster name,
@handle, post text, link) and sends it to a Telegram chat. Designed to run on
GitHub Actions. Standard library only.

Environment variables:
  X_BEARER_TOKEN       X API v2 bearer token (required)
  TELEGRAM_BOT_TOKEN   Telegram bot token (required unless DRY_RUN=1)
  TELEGRAM_CHAT_ID     Telegram chat ID (optional: if unset, the chat that most
                       recently messaged the bot is detected and saved in state.json)
  MAX_POSTS_PER_RUN    Cost cap on posts read per report (default 1000)
  DRY_RUN=1            Write the .xlsx to REPORT_DIR (default: current directory)
                       and print the caption instead of sending (state.json is
                       still updated)
  STATE_FILE           Path of the state file (default: state.json next to this script)
  GITHUB_EVENT_NAME    Set by GitHub Actions. Automatic runs ("schedule", and
                       "push" of .github/daily-trigger) send the report only
                       once per day, at or after REPORT_HOUR_ET.
"""

import datetime as dt
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from xml.sax.saxutils import escape as xml_escape

try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - no tz database: fall back to UTC
    EASTERN = dt.timezone.utc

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

# Automatic runs (a daily push to .github/daily-trigger, plus GitHub's own cron
# as a backup) send the report only once per Eastern date, at or after this hour.
# Any run at or after this hour records the date, so later runs that day skip.
REPORT_HOUR_ET = 7
DEFAULT_MAX_POSTS = 1000
FIRST_RUN_LOOKBACK = dt.timedelta(hours=24)
# Recent search rejects a since_id older than 7 days (e.g. after an off-season
# pause), so fall back to the first-run lookback a little before that.
SINCE_ID_MAX_AGE = dt.timedelta(days=6, hours=20)
TELEGRAM_MAX_RETRIES = 5
HTTP_TIMEOUT = 60
TWITTER_EPOCH_MS = 1288834974657
USER_AGENT = "portal-tracker/2.0"
DRY_RUN_MARKER = "===== DRY_RUN"


class XRateLimited(Exception):
    pass


class XApiError(Exception):
    pass


class TelegramError(Exception):
    pass


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def error(msg):
    # "::error::" shows up as an annotation on the run page and via the checks API.
    print(f"::error::{msg}", flush=True)
    log(f"ERROR: {msg}")


def warn(msg):
    # "::warning::" shows up as an annotation on the GitHub Actions run page.
    print(f"::warning::{msg}", flush=True)


def esc(text):
    return html.escape(str(text), quote=True)


def env(name):
    return os.environ.get(name, "").strip()


def utc_now():
    fake = env("FAKE_NOW")  # tests only
    if fake:
        return dt.datetime.strptime(fake, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc)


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
    state["updated_at"] = utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_FILE)


def snowflake_time(post_id):
    ms = (int(post_id) >> 22) + TWITTER_EPOCH_MS
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)


def post_time(post):
    raw = post.get("created_at")
    if raw:
        try:
            return dt.datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=dt.timezone.utc)
        except ValueError:
            pass
    return snowflake_time(post["id"])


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
    """Return (posts newest-first, users_by_id, cap_hit)."""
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


# ---------------------------------------------------------------- excel

_ILLEGAL_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
XLSX_COLUMNS = [("Posted (ET)", 20), ("Name", 26), ("Handle", 20), ("Post", 90), ("Link", 52)]
SHEET_NAME = "Portal posts"
NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def xml_text(value):
    return xml_escape(_ILLEGAL_XML.sub("", str(value)), {'"': "&quot;"})


def excel_serial(when):
    """Naive local datetime -> Excel date serial number."""
    return (when - dt.datetime(1899, 12, 30)).total_seconds() / 86400


def col_letter(i):
    return "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[i]


def report_rows(posts, users):
    """posts oldest-first -> list of dicts for build_xlsx."""
    rows = []
    for p in posts:
        author = users.get(p.get("author_id")) or {}
        handle = author.get("username")
        rows.append({
            "posted": post_time(p).astimezone(EASTERN).replace(tzinfo=None),
            "name": author.get("name") or handle or "Unknown",
            "handle": f"@{handle}" if handle else "",
            "text": p.get("text", ""),
            "url": f"https://x.com/{handle or 'i'}/status/{p['id']}",
        })
    return rows


def build_xlsx(rows):
    """Build a one-sheet .xlsx (bytes). Style ids: 1 header, 2 date, 3 wrap, 4 link, 5 top."""
    last = len(rows) + 1
    ref = f"A1:{col_letter(len(XLSX_COLUMNS) - 1)}{last}"

    def cell(r, c, value, style):
        return (f'<c r="{col_letter(c)}{r}" t="inlineStr" s="{style}">'
                f'<is><t xml:space="preserve">{xml_text(value)}</t></is></c>')

    out = [f'<row r="1">' + "".join(cell(1, i, name, 1) for i, (name, _) in enumerate(XLSX_COLUMNS))
           + "</row>"]
    links = []
    for n, row in enumerate(rows, 2):
        links.append(f'<hyperlink ref="E{n}" r:id="rId{n - 1}"/>')
        out.append(
            f'<row r="{n}">'
            f'<c r="A{n}" s="2"><v>{excel_serial(row["posted"]):.10f}</v></c>'
            + cell(n, 1, row["name"], 5) + cell(n, 2, row["handle"], 5)
            + cell(n, 3, row["text"], 3) + cell(n, 4, row["url"], 4) + "</row>")

    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                   for i, (_, w) in enumerate(XLSX_COLUMNS))
    sheet = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<worksheet xmlns="{NS_MAIN}" xmlns:r="{NS_REL}">'
        f'<dimension ref="{ref}"/>'
        '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        '</sheetView></sheetViews>'
        '<sheetFormatPr defaultRowHeight="15"/>'
        f'<cols>{cols}</cols>'
        f'<sheetData>{"".join(out)}</sheetData>'
        f'<autoFilter ref="{ref}"/>'
        + (f'<hyperlinks>{"".join(links)}</hyperlinks>' if links else "")
        + '</worksheet>')
    sheet_rels = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{NS_PKG}">'
        + "".join(f'<Relationship Id="rId{n}" Type="{NS_REL}/hyperlink" '
                  f'Target="{xml_text(row["url"])}" TargetMode="External"/>'
                  for n, row in enumerate(rows, 1))
        + '</Relationships>')
    workbook = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<workbook xmlns="{NS_MAIN}" xmlns:r="{NS_REL}">'
        f'<sheets><sheet name="{SHEET_NAME}" sheetId="1" r:id="rId1"/></sheets>'
        '<definedNames><definedName name="_xlnm._FilterDatabase" localSheetId="0" hidden="1">'
        f"'{SHEET_NAME}'!$A$1:$E${last}</definedName></definedNames>"
        '</workbook>')
    workbook_rels = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{NS_PKG}">'
        f'<Relationship Id="rId1" Type="{NS_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{NS_REL}/styles" Target="styles.xml"/>'
        '</Relationships>')
    styles = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<styleSheet xmlns="{NS_MAIN}">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd h:mm AM/PM"/></numFmts>'
        '<fonts count="3">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font>'
        '<font><u/><sz val="11"/><color rgb="FF0563C1"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="6">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" '
        'applyAlignment="1"><alignment vertical="top"/></xf>'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
        '<alignment vertical="top" wrapText="1"/></xf>'
        '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1" '
        'applyAlignment="1"><alignment vertical="top"/></xf>'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
        '<alignment vertical="top"/></xf>'
        '</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '</styleSheet>')
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.'
        'openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.spreadsheetml.styles+xml"/>'
        '</Types>')
    root_rels = (
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<Relationships xmlns="{NS_PKG}">'
        f'<Relationship Id="rId1" Type="{NS_REL}/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>')

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        z.writestr("xl/styles.xml", styles)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
        z.writestr("xl/worksheets/_rels/sheet1.xml.rels", sheet_rels)
    return buf.getvalue()


# ---------------------------------------------------------------- telegram

def telegram_call(token, method, body, content_type):
    """POST to the Bot API, retrying on 429. Never logs the URL (it holds the token)."""
    url = f"{TELEGRAM_API_BASE}/bot{token}/{method}"
    for attempt in range(TELEGRAM_MAX_RETRIES + 1):
        status, _, raw = http_request(url, data=body, headers={"Content-Type": content_type},
                                      method="POST")
        try:
            resp = json.loads(raw) if raw else {}
        except ValueError:
            resp = {}
        if status == 200 and resp.get("ok"):
            return resp
        if status == 429 and attempt < TELEGRAM_MAX_RETRIES:
            wait = (resp.get("parameters") or {}).get("retry_after", 5)
            log(f"Telegram 429, waiting {wait}s before retrying")
            time.sleep(float(wait))
            continue
        raise TelegramError(f"{method} HTTP {status}: {resp.get('description') or raw[:500]!r}")
    raise TelegramError("still rate limited after retries")


def telegram_send(token, chat_id, text, dry_run):
    if dry_run:
        print(f"{DRY_RUN_MARKER} MESSAGE =====\n{text}", flush=True)
        return
    body = json.dumps({"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                       "link_preview_options": {"is_disabled": True}}).encode("utf-8")
    telegram_call(token, "sendMessage", body, "application/json")


def telegram_send_document(token, chat_id, filename, content, caption, dry_run):
    if dry_run:
        path = os.path.join(env("REPORT_DIR") or ".", filename)
        with open(path, "wb") as f:
            f.write(content)
        print(f"{DRY_RUN_MARKER} DOCUMENT {path} =====\n{caption}", flush=True)
        return
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("chat_id", chat_id), ("caption", caption), ("parse_mode", "HTML")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
                     f"{value}\r\n".encode("utf-8"))
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
        "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n"
        .encode("utf-8") + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    telegram_call(token, "sendDocument", b"".join(parts),
                  f"multipart/form-data; boundary={boundary}")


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

def fmt_et(when):
    return when.astimezone(EASTERN).strftime("%b %-d, %-I:%M %p")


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
        error(f"missing environment variable(s): {', '.join(missing)}")
        return 1

    raw_cap = env("MAX_POSTS_PER_RUN")
    try:
        max_posts = int(raw_cap) if raw_cap else DEFAULT_MAX_POSTS
        if max_posts < 1:
            raise ValueError
    except ValueError:
        error(f"MAX_POSTS_PER_RUN must be a positive integer, got {raw_cap!r}")
        return 1

    now = utc_now()
    today_et = now.astimezone(EASTERN).date().isoformat()
    state = load_state()

    hour_et = now.astimezone(EASTERN).hour
    automatic = env("GITHUB_EVENT_NAME") in ("schedule", "push")
    if automatic:
        if hour_et < REPORT_HOUR_ET:
            log(f"Scheduled run at {hour_et}:xx ET, before {REPORT_HOUR_ET} AM ET; nothing to do")
            return 0
        if state.get("last_report_date") == today_et:
            log(f"Today's report ({today_et}) was already sent; nothing to do")
            return 0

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
                              "✅ Portal tracker connected. A daily Excel report of transfer "
                              "portal posts will arrive here.", dry_run=False)
            except (TelegramError, urllib.error.URLError, TimeoutError, OSError) as e:
                error(f"could not set up the Telegram chat: {e}")
                return 1
            state["chat_id"] = chat_id
            save_state(state)
            log(f"Detected Telegram chat {chat_id} and saved it to state.json")

    since_id = state.get("since_id")
    start_time = None
    if since_id and snowflake_time(since_id) < now - SINCE_ID_MAX_AGE:
        log(f"since_id {since_id} is older than ~7 days; falling back to a 24-hour lookback")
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
        error(f"X API request failed: {e}")
        return 1

    log(f"Found {len(posts)} new posts (cap {max_posts}{', HIT' if cap_hit else ''})"
        f"{' [DRY_RUN]' if dry_run else ''}")
    posts.sort(key=lambda p: int(p["id"]))  # oldest first

    try:
        if posts:
            first, last = post_time(posts[0]), post_time(posts[-1])
            caption = (f"🏈 <b>Transfer portal report</b> · {esc(now.astimezone(EASTERN).strftime('%a %b %-d'))}\n"
                       f"{len(posts)} post{'s' if len(posts) != 1 else ''}, "
                       f"{esc(fmt_et(first))} – {esc(fmt_et(last))} ET")
            if cap_hit:
                caption += (f"\n⚠️ Hit the {max_posts}-post cap (MAX_POSTS_PER_RUN); "
                            "older posts in this window were skipped.")
            filename = f"portal-posts-{today_et}.xlsx"
            telegram_send_document(tg_token, chat_id, filename,
                                   build_xlsx(report_rows(posts, users)), caption, dry_run)
            state["since_id"] = posts[-1]["id"]
        else:
            telegram_send(tg_token, chat_id,
                          "🏈 <b>Transfer portal report</b>: no new posts since the last report.",
                          dry_run)
    except (TelegramError, urllib.error.URLError, TimeoutError, OSError) as e:
        error(f"Telegram send failed: {e}")
        return 1

    record_date = hour_et >= REPORT_HOUR_ET and state.get("last_report_date") != today_et
    if record_date:
        state["last_report_date"] = today_et
    if posts or record_date:
        save_state(state)
    log(f"Done: {'wrote' if dry_run else 'sent'} report with {len(posts)} posts; "
        f"since_id is now {state.get('since_id')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
