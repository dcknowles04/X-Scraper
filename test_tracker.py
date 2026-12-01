"""Tests for tracker.py. Standard library only: python -m unittest -v test_tracker

Runs tracker.py as a subprocess (DRY_RUN=1) against a local mock X API server.
"""

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
TRACKER = os.path.join(HERE, "tracker.py")
sys.path.insert(0, HERE)
import tracker  # noqa: E402

TWITTER_EPOCH_MS = 1288834974657


def make_ids(n, minutes_ago=30):
    """n realistic, ascending snowflake IDs from ~minutes_ago."""
    base_ms = int((time.time() - minutes_ago * 60) * 1000) - TWITTER_EPOCH_MS
    return [str(((base_ms + i * 1000) << 22) + i) for i in range(n)]


def x_page(posts, next_token=None, users=None):
    """posts: list of (id, author_id, text), newest first like the real API."""
    data = [{"id": i, "author_id": a, "text": t, "created_at": "2026-12-01T00:00:00.000Z"}
            for i, a, t in posts]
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


class MockServer:
    """Serves queued (status, json) responses and records each request."""

    def __init__(self):
        self.responses = []
        self.requests = []
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def _respond(self):
                length = int(self.headers.get("Content-Length") or 0)
                parsed = urllib.parse.urlparse(self.path)
                mock.requests.append({
                    "method": self.command,
                    "path": parsed.path,
                    "params": dict(urllib.parse.parse_qsl(parsed.query)),
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads(self.rfile.read(length)) if length else None,
                })
                status, body = mock.responses.pop(0) if mock.responses else x_page([])
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _respond

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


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
               if k not in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "MAX_POSTS_PER_RUN", "DRY_RUN",
                            "TELEGRAM_API_BASE")}
        env.update({
            "X_BEARER_TOKEN": "test-bearer",
            "X_SEARCH_URL": self.x.url + "/2/tweets/search/recent",
            "STATE_FILE": self.state_file,
        })
        if dry_run:
            env["DRY_RUN"] = "1"
        env.update(extra_env)
        proc = subprocess.run([sys.executable, TRACKER], env=env, capture_output=True,
                              text=True, timeout=60)
        messages = [m.split("\n", 1)[1].rstrip("\n")
                    for m in proc.stdout.split(tracker.DRY_RUN_MARKER)[1:]]
        return proc, messages

    def read_state(self):
        with open(self.state_file) as f:
            return json.load(f)

    def write_state(self, since_id):
        with open(self.state_file, "w") as f:
            json.dump({"since_id": since_id}, f)

    @staticmethod
    def ids_in(text, ids):
        return [i for i in ids if f"/status/{i}\"" in text]

    # ------------------------------------------------------------------

    def test_first_run_pagination_order_escaping_and_since_id(self):
        ids = make_ids(5)
        evil_user = {"id": "u2", "username": "Coach_Smith", "name": 'Coach <Smith> & "Co"'}
        users = [{"id": "u1", "username": "PortalReporter", "name": "Portal Reporter"}, evil_user]
        self.x.responses = [
            x_page([(ids[4], "u1", "QB John Doe has entered the transfer portal"),
                    (ids[3], "u2", "<script>alert(1)</script> & <b>bold</b> enters the portal"),
                    (ids[2], "u1", "WR commits after entering #TransferPortal")],
                   next_token="PAGE2", users=users),
            x_page([(ids[1], "u1", "LB plans to enter the transfer portal"),
                    (ids[0], "u1", "OL will enter the transfer portal")]),
        ]
        before = dt.datetime.now(dt.timezone.utc)
        proc, msgs = self.run_tracker()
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

        # First run: start_time ~1 hour ago, no since_id.
        self.assertNotIn("since_id", r1)
        start = dt.datetime.strptime(r1["start_time"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=dt.timezone.utc)
        self.assertLess(abs((before - start) - dt.timedelta(hours=1)), dt.timedelta(minutes=1))
        self.assertEqual(r2["start_time"], r1["start_time"])

        # Oldest first, one message per post.
        self.assertEqual(len(msgs), 5)
        self.assertEqual([self.ids_in(m, ids)[0] for m in msgs], ids)

        # HTML escaping of text and author name; link format.
        evil = msgs[3]
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; &lt;b&gt;bold&lt;/b&gt;", evil)
        self.assertNotIn("<script>", evil)
        self.assertIn("<b>Coach &lt;Smith&gt; &amp; &quot;Co&quot;</b> (@Coach_Smith)", evil)
        self.assertIn(f'<a href="https://x.com/Coach_Smith/status/{ids[3]}">', evil)
        self.assertIn(f"https://x.com/PortalReporter/status/{ids[0]}", msgs[0])
        self.assertIn("(preview=on", proc.stdout)

        # since_id saved...
        self.assertEqual(self.read_state()["since_id"], ids[4])

        # ...and reused on the next run (no start_time); empty result keeps state.
        self.x.requests.clear()
        proc, msgs = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(msgs, [])
        p = self.x.requests[0]["params"]
        self.assertEqual(p["since_id"], ids[4])
        self.assertNotIn("start_time", p)
        self.assertEqual(self.read_state()["since_id"], ids[4])

        # A newer post on the following run advances since_id.
        newer = make_ids(1, minutes_ago=1)[0]
        self.x.responses = [x_page([(newer, "u1", "S commits to Oregon")])]
        proc, msgs = self.run_tracker()
        self.assertEqual(len(msgs), 1)
        self.assertEqual(self.read_state()["since_id"], newer)

    def test_digest_packing_under_limit(self):
        ids = make_ids(75)
        # Long, escape-heavy, emoji-heavy text to stress the length limits.
        text = ("🏈🔥 <Breaking> & \"news\": " * 12)[:280]
        page1 = [(i, "u1", f"{text} #{n}") for n, i in reversed(list(enumerate(ids[25:], 25)))]
        page2 = [(i, "u1", f"{text} #{n}") for n, i in reversed(list(enumerate(ids[:25])))]
        self.x.responses = [x_page(page1, next_token="P2"), x_page(page2)]
        proc, msgs = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)

        self.assertGreater(len(msgs), 1)
        self.assertLess(len(msgs), 75)
        for m in msgs:
            self.assertLessEqual(tracker.tg_len(m), 4000)
            self.assertLess(tracker.tg_len(m), 4096)
            self.assertIn("Transfer portal digest", m)
        self.assertEqual(proc.stdout.count("(preview=off"), len(msgs))
        self.assertNotIn("(preview=on", proc.stdout)
        seen = [i for m in msgs for i in self.ids_in(m, ids)]
        self.assertEqual(seen, ids)  # every post exactly once, oldest first
        for m in msgs:  # and in order inside each message
            found = self.ids_in(m, ids)
            self.assertEqual(sorted(found, key=lambda i: m.index(i)), found)
        self.assertEqual(self.read_state()["since_id"], ids[-1])

    def test_cap_stops_paging_and_warns(self):
        ids = make_ids(300)
        pages = [list(reversed(ids[200:300])), list(reversed(ids[100:200])),
                 list(reversed(ids[0:100]))]
        self.x.responses = [
            x_page([(i, "u1", "entered the portal") for i in pages[0]], next_token="T2"),
            x_page([(i, "u1", "entered the portal") for i in pages[1][:50]], next_token="T3"),
        ]
        proc, msgs = self.run_tracker(MAX_POSTS_PER_RUN="150")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.x.requests), 2)
        self.assertEqual(self.x.requests[1]["params"]["max_results"], "50")
        self.assertIn("Hit the cap of 150 posts", msgs[-1])
        seen = [i for m in msgs for i in self.ids_in(m, ids)]
        self.assertEqual(len(seen), 150)
        self.assertEqual(self.read_state()["since_id"], ids[-1])

    def test_x_429_exits_zero_without_state_change(self):
        old = make_ids(1)[0]
        self.write_state(old)
        self.x.responses = [(429, {"title": "Too Many Requests"})]
        proc, msgs = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(msgs, [])
        self.assertEqual(self.read_state(), {"since_id": old})

    def test_x_other_error_exits_one(self):
        old = make_ids(1)[0]
        self.write_state(old)
        self.x.responses = [(401, {"title": "Unauthorized"})]
        proc, msgs = self.run_tracker()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("HTTP 401", proc.stderr)
        self.assertEqual(self.read_state(), {"since_id": old})

    def test_stale_since_id_falls_back_to_start_time(self):
        stale = make_ids(1, minutes_ago=8 * 24 * 60)[0]
        self.write_state(stale)
        proc, _ = self.run_tracker()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        p = self.x.requests[0]["params"]
        self.assertNotIn("since_id", p)
        self.assertIn("start_time", p)

    def test_telegram_send_retry_and_crash_safety(self):
        tg = MockServer()
        self.addCleanup(tg.close)
        ids = make_ids(3)
        self.x.responses = [x_page([(i, "u1", f"post {n}") for n, i in reversed(list(enumerate(ids)))])]
        ok = (200, {"ok": True, "result": {}})
        tg.responses = [(429, {"ok": False, "parameters": {"retry_after": 1}}), ok, ok,
                        (500, {"ok": False, "description": "boom"})]
        proc, _ = self.run_tracker(dry_run=False, TELEGRAM_API_BASE=tg.url,
                                   TELEGRAM_BOT_TOKEN="123:abc", TELEGRAM_CHAT_ID="42")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Telegram 429, waiting 1s", proc.stderr)
        self.assertNotIn("123:abc", proc.stderr + proc.stdout)  # token never logged
        self.assertEqual(len(tg.requests), 4)
        body = tg.requests[0]["body"]
        self.assertEqual(tg.requests[0]["path"], "/bot123:abc/sendMessage")
        self.assertEqual((body["chat_id"], body["parse_mode"]), ("42", "HTML"))
        self.assertEqual(tg.requests[1]["body"], body)  # retried same message
        self.assertIn(f"/status/{ids[0]}", body["text"])
        # Third post failed: state points at the second, so only it gets resent.
        self.assertEqual(self.read_state()["since_id"], ids[1])

    def test_not_configured_exits_zero_without_calling_x(self):
        proc, _ = self.run_tracker(dry_run=False, X_BEARER_TOKEN="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("::warning::Not configured yet", proc.stdout)
        self.assertEqual(self.x.requests, [])

    def test_partial_config_fails(self):
        proc, _ = self.run_tracker(dry_run=False)  # X token set, Telegram token missing
        self.assertEqual(proc.returncode, 1)
        self.assertIn("TELEGRAM_BOT_TOKEN", proc.stderr)
        self.assertEqual(self.x.requests, [])

    def test_chat_id_autodetected_saved_and_reused(self):
        tg = MockServer()
        self.addCleanup(tg.close)
        ok = (200, {"ok": True, "result": {}})
        tg.responses = [
            (200, {"ok": True, "result": [
                {"update_id": 1, "message": {"chat": {"id": 111}, "text": "old"}},
                {"update_id": 2, "message": {"chat": {"id": 555, "type": "private"}, "text": "hi"}},
            ]}),
            ok, ok,
        ]
        post = make_ids(1)[0]
        self.x.responses = [x_page([(post, "u1", "entered the portal")])]
        env = dict(dry_run=False, TELEGRAM_API_BASE=tg.url, TELEGRAM_BOT_TOKEN="123:abc")
        proc, _ = self.run_tracker(**env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(tg.requests[0]["path"], "/bot123:abc/getUpdates")
        self.assertIn("connected", tg.requests[1]["body"]["text"])
        self.assertEqual(tg.requests[1]["body"]["chat_id"], "555")
        self.assertEqual(tg.requests[2]["body"]["chat_id"], "555")
        self.assertEqual(self.read_state()["chat_id"], "555")
        self.assertEqual(self.read_state()["since_id"], post)

        # Next run reuses the saved chat without calling getUpdates.
        tg.requests.clear()
        newer = make_ids(1, minutes_ago=1)[0]
        tg.responses = [ok]
        self.x.responses = [x_page([(newer, "u1", "commits to Texas")])]
        proc, _ = self.run_tracker(**env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["path"] for r in tg.requests], ["/bot123:abc/sendMessage"])
        self.assertEqual(tg.requests[0]["body"]["chat_id"], "555")

    def test_no_chat_yet_skips_x_search(self):
        tg = MockServer()
        self.addCleanup(tg.close)
        tg.responses = [(200, {"ok": True, "result": []}),
                        (200, {"ok": True, "result": {"id": 123, "username": "my_portal_bot"}})]
        proc, _ = self.run_tracker(dry_run=False, TELEGRAM_API_BASE=tg.url,
                                   TELEGRAM_BOT_TOKEN="123:abc")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("::warning::No Telegram chat found yet", proc.stdout)
        self.assertIn("belongs to @my_portal_bot", proc.stdout)
        self.assertEqual(tg.requests[1]["path"], "/bot123:abc/getMe")
        self.assertEqual(self.x.requests, [])
        self.assertFalse(os.path.exists(self.state_file))


if __name__ == "__main__":
    unittest.main(verbosity=2)
