"""Tests for tracker.py. Standard library only: python -m unittest -v test_tracker

Runs tracker.py as a subprocess against a local mock X API (and mock Telegram),
mostly with DRY_RUN=1, and reads back the generated .xlsx.
"""

import datetime as dt
import email
import email.policy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TRACKER = os.path.join(HERE, "tracker.py")
sys.path.insert(0, HERE)
import tracker  # noqa: E402

TWITTER_EPOCH_MS = 1288834974657
NS = {"m": tracker.NS_MAIN}


def make_ids(n, minutes_ago=30, now=None):
    """n realistic, ascending snowflake IDs from ~minutes_ago."""
    now = now if now is not None else time.time()
    base_ms = int((now - minutes_ago * 60) * 1000) - TWITTER_EPOCH_MS
    return [str(((base_ms + i * 1000) << 22) + i) for i in range(n)]


def x_page(posts, next_token=None, users=None):
    """posts: list of (id, author_id, text), newest first like the real API."""
    data = []
    for i, a, t in posts:
        created = tracker.snowflake_time(i).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        data.append({"id": i, "author_id": a, "text": t, "created_at": created})
    meta = {"result_count": len(data)}
    if data:
        meta["newest_id"], meta["oldest_id"] = data[0]["id"], data[-1]["id"]
    if next_token:
        meta["next_token"] = next_token
    body = {"meta": meta}
    if data:
        body["data"] = data
        body["includes"] = {"users": users or [
            {"id": "u1", "username": "PortalReporter", "name": "Portal Reporter"}]}
    return 200, body


def parse_multipart(content_type, body):
    msg = email.message_from_bytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body, policy=email.policy.default)
    fields, files = {}, {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if part.get_filename():
            files[name] = (part.get_filename(), part.get_payload(decode=True))
        else:
            fields[name] = part.get_content().rstrip("\r\n")
    return fields, files


def read_xlsx(data):
    """Return (rows as lists of strings/floats, {cell_ref: hyperlink target})."""
    z = zipfile.ZipFile(io.BytesIO(data))
    for name in z.namelist():
        if name.endswith(".xml") or name.endswith(".rels"):
            ET.fromstring(z.read(name))  # every part must be well-formed XML
    sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    rows = []
    for row in sheet.find("m:sheetData", NS):
        vals = []
        for c in row:
            if c.get("t") == "inlineStr":
                vals.append("".join(t.text or "" for t in c.iter(f"{{{tracker.NS_MAIN}}}t")))
            else:
                vals.append(float(c.find("m:v", NS).text))
        rows.append(vals)
    rels = {r.get("Id"): r.get("Target") for r in
            ET.fromstring(z.read("xl/worksheets/_rels/sheet1.xml.rels"))}
    links = {}
    hl = sheet.find("m:hyperlinks", NS)
    for h in (hl if hl is not None else []):
        links[h.get("ref")] = rels[h.get(f"{{{tracker.NS_REL}}}id")]
    return rows, links


class MockServer:
    """Serves queued (status, json) responses and records each request."""

    def __init__(self):
        self.responses = []
        self.requests = []
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                ctype = self.headers.get("Content-Type") or ""
                parsed = urllib.parse.urlparse(self.path)
                req = {"method": self.command, "path": parsed.path,
                       "params": dict(urllib.parse.parse_qsl(parsed.query)),
                       "auth": self.headers.get("Authorization"), "body": None}
                if ctype.startswith("application/json"):
                    req["body"] = json.loads(raw)
                elif ctype.startswith("multipart/form-data"):
                    req["fields"], req["files"] = parse_multipart(ctype, raw)
                mock.requests.append(req)
                status, body = mock.responses.pop(0) if mock.responses else x_page([])
                out = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = _respond

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


OK = (200, {"ok": True, "result": {}})


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.x = MockServer()
        self.tmp = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.tmp.name, "state.json")

    def tearDown(self):
        self.x.close()
        self.tmp.cleanup()

    def run_tracker(self, dry_run=True, **extra_env):
        env = {k: v for k, v in os.environ.items()
               if k not in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "MAX_POSTS_PER_RUN",
                            "DRY_RUN", "TELEGRAM_API_BASE", "GITHUB_EVENT_NAME", "FAKE_NOW")}
        env.update({
            "X_BEARER_TOKEN": "test-bearer",
            "X_SEARCH_URL": self.x.url + "/2/tweets/search/recent",
            "STATE_FILE": self.state_file,
            "REPORT_DIR": self.tmp.name,
        })
        if dry_run:
            env["DRY_RUN"] = "1"
        env.update(extra_env)
        proc = subprocess.run([sys.executable, TRACKER], env=env, capture_output=True,
                              text=True, timeout=60)
        return proc

    def dry_outputs(self, proc):
        """Return list of ('MESSAGE', text) / ('DOCUMENT', path, caption)."""
        outs = []
        for chunk in proc.stdout.split(tracker.DRY_RUN_MARKER)[1:]:
            head, _, body = chunk.partition("=====\n")
            head = head.strip()
            if head.startswith("DOCUMENT"):
                outs.append(("DOCUMENT", head.split(" ", 1)[1].strip(), body.strip()))
            else:
                outs.append(("MESSAGE", body.strip()))
        return outs

    def report(self, proc):
        docs = [o for o in self.dry_outputs(proc) if o[0] == "DOCUMENT"]
        self.assertEqual(len(docs), 1, proc.stdout + proc.stderr)
        with open(docs[0][1], "rb") as f:
            rows, links = read_xlsx(f.read())
        return docs[0], rows, links

    def read_state(self):
        with open(self.state_file) as f:
            return json.load(f)

    def write_state(self, **state):
        with open(self.state_file, "w") as f:
            json.dump(state, f)

    # ------------------------------------------------------------------

    def test_first_run_pagination_order_xlsx_and_since_id(self):
        ids = make_ids(5)
        evil_user = {"id": "u2", "username": "Coach_Smith", "name": 'Coach <Smith> & "Co"'}
        users = [{"id": "u1", "username": "PortalReporter", "name": "Portal Reporter"}, evil_user]
        evil_text = "<script>alert(1)</script> & \x07bell \U0001F3C8 enters the portal"
        self.x.responses = [
            x_page([(ids[4], "u1", "QB John Doe has entered the transfer portal"),
                    (ids[3], "u2", evil_text),
                    (ids[2], "u1", "WR commits after entering #TransferPortal")],
                   next_token="PAGE2", users=users),
            x_page([(ids[1], "u1", "LB plans to enter the transfer portal"),
                    (ids[0], "u1", "OL will enter the transfer portal")]),
        ]
        before = dt.datetime.now(dt.timezone.utc)
        proc = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # Pagination: two requests, second carries next_token.
        self.assertEqual(len(self.x.requests), 2)
        r1, r2 = (r["params"] for r in self.x.requests)
        self.assertEqual(self.x.requests[0]["auth"], "Bearer test-bearer")
        self.assertEqual(r1["query"], tracker.QUERY)
        self.assertEqual(r1["max_results"], "100")
        self.assertEqual(r1["tweet.fields"], "created_at,author_id")
        self.assertEqual(r1["expansions"], "author_id")
        self.assertEqual(r1["user.fields"], "username,name")
        self.assertNotIn("next_token", r1)
        self.assertEqual(r2["next_token"], "PAGE2")

        # First run: start_time ~24 hours ago, no since_id.
        self.assertNotIn("since_id", r1)
        start = dt.datetime.strptime(r1["start_time"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc)
        self.assertLess(abs((before - start) - dt.timedelta(hours=24)), dt.timedelta(minutes=1))

        # One .xlsx: header + 5 rows, oldest first, with clickable links.
        (_, path, caption), rows, links = self.report(proc)
        self.assertTrue(path.endswith(".xlsx"))
        self.assertIn("5 posts", caption)
        self.assertEqual(rows[0], ["Posted (ET)", "Name", "Handle", "Post", "Link"])
        self.assertEqual(len(rows), 6)
        urls = [r[4] for r in rows[1:]]
        self.assertEqual(urls[0], f"https://x.com/PortalReporter/status/{ids[0]}")
        self.assertEqual([u.rsplit("/", 1)[1] for u in urls], ids)
        self.assertEqual(links, {f"E{n}": u for n, u in enumerate(urls, 2)})

        # Special characters survive (illegal control char stripped), name too.
        evil = rows[4]
        self.assertEqual(evil[1], 'Coach <Smith> & "Co"')
        self.assertEqual(evil[2], "@Coach_Smith")
        self.assertEqual(evil[3], evil_text.replace("\x07", ""))
        self.assertEqual(evil[4], f"https://x.com/Coach_Smith/status/{ids[3]}")

        # Posted column is a real Excel date in Eastern time.
        expected = tracker.snowflake_time(ids[0]).astimezone(tracker.EASTERN).replace(
            tzinfo=None, microsecond=0)
        self.assertAlmostEqual(rows[1][0], tracker.excel_serial(expected), places=4)

        # since_id saved...
        self.assertEqual(self.read_state()["since_id"], ids[4])

        # ...and reused next run (no start_time); no posts -> short message, state kept.
        self.x.requests.clear()
        proc = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.dry_outputs(proc),
                         [("MESSAGE", "🏈 <b>Transfer portal report</b>: no new posts since the "
                                      "last report.")])
        p = self.x.requests[0]["params"]
        self.assertEqual(p["since_id"], ids[4])
        self.assertNotIn("start_time", p)
        self.assertEqual(self.read_state()["since_id"], ids[4])

        # A newer post on the following run advances since_id.
        newer = make_ids(1, minutes_ago=1)[0]
        self.x.responses = [x_page([(newer, "u1", "S commits to Oregon")])]
        proc = self.run_tracker()
        _, rows, _ = self.report(proc)
        self.assertEqual(len(rows), 2)
        self.assertIn("1 post,", self.report(proc)[0][2])
        self.assertEqual(self.read_state()["since_id"], newer)

    def test_xlsx_opens_with_many_rows(self):
        ids = make_ids(250)
        pages = [list(reversed(ids[150:])), list(reversed(ids[50:150])), list(reversed(ids[:50]))]
        self.x.responses = [
            x_page([(i, "u1", "entered the portal " * 20) for i in pages[0]], next_token="T2"),
            x_page([(i, "u1", "entered the portal " * 20) for i in pages[1]], next_token="T3"),
            x_page([(i, "u1", "entered the portal " * 20) for i in pages[2]]),
        ]
        proc = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.x.requests), 3)
        _, rows, links = self.report(proc)
        self.assertEqual([r[4].rsplit("/", 1)[1] for r in rows[1:]], ids)
        self.assertEqual(len(links), 250)
        self.assertEqual(self.read_state()["since_id"], ids[-1])

    def test_cap_stops_paging_and_warns(self):
        ids = make_ids(300)
        pages = [list(reversed(ids[200:300])), list(reversed(ids[100:200]))]
        self.x.responses = [
            x_page([(i, "u1", "entered the portal") for i in pages[0]], next_token="T2"),
            x_page([(i, "u1", "entered the portal") for i in pages[1][:50]], next_token="T3"),
        ]
        proc = self.run_tracker(MAX_POSTS_PER_RUN="150")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.x.requests), 2)
        self.assertEqual(self.x.requests[1]["params"]["max_results"], "50")
        (_, _, caption), rows, _ = self.report(proc)
        self.assertIn("Hit the 150-post cap", caption)
        self.assertEqual(len(rows), 151)
        self.assertEqual(self.read_state()["since_id"], ids[-1])

    def test_x_429_exits_zero_without_state_change(self):
        old = make_ids(1)[0]
        self.write_state(since_id=old)
        self.x.responses = [(429, {"title": "Too Many Requests"})]
        proc = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.dry_outputs(proc), [])
        self.assertEqual(self.read_state(), {"since_id": old})

    def test_x_other_error_exits_one(self):
        old = make_ids(1)[0]
        self.write_state(since_id=old)
        self.x.responses = [(401, {"title": "Unauthorized"})]
        proc = self.run_tracker()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("HTTP 401", proc.stderr)
        self.assertEqual(self.read_state(), {"since_id": old})

    def test_stale_since_id_falls_back_to_start_time(self):
        stale = make_ids(1, minutes_ago=8 * 24 * 60)[0]
        self.write_state(since_id=stale)
        proc = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        p = self.x.requests[0]["params"]
        self.assertNotIn("since_id", p)
        self.assertIn("start_time", p)

    def test_daily_schedule_gate(self):
        old = make_ids(1)[0]
        self.write_state(since_id=old)
        sched = dict(GITHUB_EVENT_NAME="schedule")

        # 11:05 UTC in December = 6:05 AM EST: too early, X not called.
        proc = self.run_tracker(FAKE_NOW="2026-12-01T11:05:00Z", **sched)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("before 7 AM ET", proc.stderr)
        self.assertEqual(self.x.requests, [])

        # 12:05 UTC = 7:05 AM EST: report goes out and the date is recorded.
        proc = self.run_tracker(FAKE_NOW="2026-12-01T12:05:00Z", **sched)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.x.requests), 1)
        self.assertEqual(len(self.dry_outputs(proc)), 1)
        self.assertEqual(self.read_state()["last_report_date"], "2026-12-01")

        # 13:05 UTC backup run the same day: skipped.
        proc = self.run_tracker(FAKE_NOW="2026-12-01T13:05:00Z", **sched)
        self.assertIn("already sent", proc.stderr)
        self.assertEqual(len(self.x.requests), 1)

        # A manual run always goes, and doesn't block tomorrow's scheduled one.
        proc = self.run_tracker(FAKE_NOW="2026-12-01T15:00:00Z")
        self.assertEqual(len(self.x.requests), 2)
        self.assertEqual(self.read_state()["last_report_date"], "2026-12-01")

        # A manual run before 7 AM doesn't count as the day's report...
        proc = self.run_tracker(FAKE_NOW="2026-12-02T10:00:00Z")
        self.assertEqual(len(self.x.requests), 3)
        self.assertEqual(self.read_state()["last_report_date"], "2026-12-01")
        # ...but a manual run after 7 AM does, so the backup cron won't resend.
        proc = self.run_tracker(FAKE_NOW="2026-12-02T12:30:00Z")
        self.assertEqual(self.read_state()["last_report_date"], "2026-12-02")
        proc = self.run_tracker(FAKE_NOW="2026-12-02T13:05:00Z", **sched)
        self.assertIn("already sent", proc.stderr)
        self.assertEqual(len(self.x.requests), 4)

        # Next day: the daily-trigger push is gated the same way.
        push = dict(GITHUB_EVENT_NAME="push")
        proc = self.run_tracker(FAKE_NOW="2026-12-03T11:30:00Z", **push)  # 6:30 AM
        self.assertIn("before 7 AM ET", proc.stderr)
        self.assertEqual(len(self.x.requests), 4)
        proc = self.run_tracker(FAKE_NOW="2026-12-03T12:02:00Z", **push)  # 7:02 AM
        self.assertEqual(len(self.x.requests), 5)
        self.assertEqual(self.read_state()["last_report_date"], "2026-12-03")
        proc = self.run_tracker(FAKE_NOW="2026-12-03T12:05:00Z", **sched)  # backup cron
        self.assertIn("already sent", proc.stderr)
        self.assertEqual(len(self.x.requests), 5)

    def test_daily_schedule_gate_summer_time(self):
        # 11:05 UTC in July = 7:05 AM EDT: the first slot sends the report.
        proc = self.run_tracker(FAKE_NOW="2026-07-01T11:05:00Z", GITHUB_EVENT_NAME="schedule")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.x.requests), 1)
        self.assertEqual(self.read_state()["last_report_date"], "2026-07-01")

    def test_not_configured_exits_zero_without_calling_x(self):
        proc = self.run_tracker(dry_run=False, X_BEARER_TOKEN="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("::warning::Not configured yet", proc.stdout)
        self.assertEqual(self.x.requests, [])

    def test_partial_config_fails(self):
        proc = self.run_tracker(dry_run=False)  # X token set, Telegram token missing
        self.assertEqual(proc.returncode, 1)
        self.assertIn("TELEGRAM_BOT_TOKEN", proc.stderr)
        self.assertEqual(self.x.requests, [])

    def test_telegram_send_document_retry_and_failure_keeps_state(self):
        tg = MockServer()
        self.addCleanup(tg.close)
        old = make_ids(1, minutes_ago=60)[0]
        self.write_state(since_id=old, chat_id="42")
        ids = make_ids(3)
        page = x_page([(i, "u1", f"post {n}") for n, i in reversed(list(enumerate(ids)))])
        env = dict(dry_run=False, TELEGRAM_API_BASE=tg.url, TELEGRAM_BOT_TOKEN="123:abc")

        # Telegram fails: exit 1 and since_id is NOT advanced, so nothing is lost.
        self.x.responses = [page]
        tg.responses = [(500, {"ok": False, "description": "boom"})]
        proc = self.run_tracker(**env)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.read_state()["since_id"], old)

        # Retry after 429, then success: one document with all 3 posts.
        tg.requests.clear()
        self.x.responses = [page]
        tg.responses = [(429, {"ok": False, "parameters": {"retry_after": 1}}), OK]
        proc = self.run_tracker(**env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Telegram 429, waiting 1s", proc.stderr)
        self.assertNotIn("123:abc", proc.stderr + proc.stdout)  # token never logged
        self.assertEqual(len(tg.requests), 2)
        req = tg.requests[1]
        self.assertEqual(req["path"], "/bot123:abc/sendDocument")
        self.assertEqual(req["fields"]["chat_id"], "42")
        self.assertEqual(req["fields"]["parse_mode"], "HTML")
        self.assertIn("3 posts", req["fields"]["caption"])
        filename, content = req["files"]["document"]
        self.assertRegex(filename, r"^portal-posts-\d{4}-\d{2}-\d{2}\.xlsx$")
        rows, _ = read_xlsx(content)
        self.assertEqual([r[4].rsplit("/", 1)[1] for r in rows[1:]], ids)
        self.assertEqual(self.read_state()["since_id"], ids[-1])

    def test_chat_id_autodetected_saved_and_reused(self):
        tg = MockServer()
        self.addCleanup(tg.close)
        tg.responses = [
            (200, {"ok": True, "result": [
                {"update_id": 1, "message": {"chat": {"id": 111}, "text": "old"}},
                {"update_id": 2, "message": {"chat": {"id": 555, "type": "private"}, "text": "hi"}},
            ]}),
            OK, OK,
        ]
        post = make_ids(1)[0]
        self.x.responses = [x_page([(post, "u1", "entered the portal")])]
        env = dict(dry_run=False, TELEGRAM_API_BASE=tg.url, TELEGRAM_BOT_TOKEN="123:abc")
        proc = self.run_tracker(**env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(tg.requests[0]["path"], "/bot123:abc/getUpdates")
        self.assertIn("connected", tg.requests[1]["body"]["text"])
        self.assertEqual(tg.requests[1]["body"]["chat_id"], "555")
        self.assertEqual(tg.requests[2]["fields"]["chat_id"], "555")
        self.assertEqual(self.read_state()["chat_id"], "555")

        # Next run reuses the saved chat without calling getUpdates.
        tg.requests.clear()
        tg.responses = [OK]
        self.x.responses = [x_page([(make_ids(1, minutes_ago=1)[0], "u1", "commits")])]
        proc = self.run_tracker(**env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["path"] for r in tg.requests], ["/bot123:abc/sendDocument"])
        self.assertEqual(tg.requests[0]["fields"]["chat_id"], "555")

    def test_no_chat_yet_skips_x_search(self):
        tg = MockServer()
        self.addCleanup(tg.close)
        tg.responses = [(200, {"ok": True, "result": []}),
                        (200, {"ok": True, "result": {"id": 123, "username": "my_portal_bot"}})]
        proc = self.run_tracker(dry_run=False, TELEGRAM_API_BASE=tg.url,
                                TELEGRAM_BOT_TOKEN="123:abc")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("::warning::No Telegram chat found yet", proc.stdout)
        self.assertIn("belongs to @my_portal_bot", proc.stdout)
        self.assertEqual(self.x.requests, [])
        self.assertFalse(os.path.exists(self.state_file))


if __name__ == "__main__":
    unittest.main(verbosity=2)
