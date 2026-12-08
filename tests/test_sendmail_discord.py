import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sendmail_discord as sd  # noqa: E402


def make_spool():
    d = tempfile.mkdtemp()
    for sub in ("tmp", "new", "failed"):
        os.mkdir(os.path.join(d, sub))
    return d


class Args(unittest.TestCase):
    def test_typical_invocations(self):
        self.assertEqual(sd.parse_args(["-t", "-oi", "-f", "root"]), ({"dot_ends": False, "mode": "queue"}, []))
        opts, rcpts = sd.parse_args(["-i", "-Fcron daemon", "root", "admin@example"])
        self.assertEqual(rcpts, ["root", "admin@example"])
        self.assertFalse(opts["dot_ends"])
        self.assertEqual(sd.parse_args(["-h", "17", "root"])[1], ["root"])   # -h is hop count, not help
        self.assertEqual(sd.parse_args(["-q"])[0]["mode"], "flush")
        self.assertEqual(sd.parse_args(["-bp"])[0]["mode"], "list")
        self.assertEqual(sd.parse_args(["-bs"])[0]["mode"], "unsupported")

    def test_dot_terminates_only_without_i(self):
        data = b"Subject: x\n\nline\n.\nafter\n"
        self.assertEqual(sd.read_message(io.BytesIO(data), dot_ends=True), b"Subject: x\n\nline\n")
        self.assertEqual(sd.read_message(io.BytesIO(data), dot_ends=False), data)


class Queue(unittest.TestCase):
    def test_atomic_write_into_new(self):
        spool = make_spool()
        name = sd.queue_message(b"Subject: hi\n\nbody\n", spool)
        self.assertEqual(os.listdir(os.path.join(spool, "tmp")), [])
        with open(os.path.join(spool, "new", name), "rb") as f:
            self.assertEqual(f.read(), b"Subject: hi\n\nbody\n")


class Payload(unittest.TestCase):
    def test_plain(self):
        raw = (b"From: smartd <root@tycho>\nTo: root\nSubject: SMART error on /dev/sda\n"
               b"Date: Tue, 08 Dec 2026 02:00:00 +0000\n\nDevice: /dev/sda\n")
        p, att = sd.build_payload(raw, "tycho")
        e = p["embeds"][0]
        self.assertEqual(e["title"], "SMART error on /dev/sda")
        self.assertIn("Device: /dev/sda", e["description"])
        self.assertTrue(e["description"].startswith("```\n"))
        self.assertEqual(e["footer"]["text"], "smartd <root@tycho> → root")
        self.assertEqual(e["timestamp"], "2026-12-08T02:00:00+00:00")
        self.assertEqual(p["allowed_mentions"], {"parse": []})
        self.assertIsNone(att)

    def test_encoded_subject_and_multipart_prefers_plain(self):
        raw = (b"Subject: =?utf-8?b?w6lkZ2Ugw6l0w6k=?=\nMIME-Version: 1.0\n"
               b"Content-Type: multipart/alternative; boundary=XX\n\n"
               b"--XX\nContent-Type: text/html\n\n<p>html</p>\n"
               b"--XX\nContent-Type: text/plain; charset=utf-8\n\nplain text\n--XX--\n")
        e = sd.build_payload(raw, "h")[0]["embeds"][0]
        self.assertEqual(e["title"], "édge été")
        self.assertIn("plain text", e["description"])
        self.assertNotIn("html", e["description"])

    def test_html_only_is_stripped(self):
        raw = b"Subject: x\nContent-Type: text/html\n\n<p>a &amp; b</p><script>evil()</script><br>c"
        desc = sd.build_payload(raw, "h")[0]["embeds"][0]["description"]
        self.assertIn("a & b", desc)
        self.assertIn("c", desc)
        self.assertNotIn("evil", desc)

    def test_no_headers_and_empty(self):
        e = sd.build_payload(b"", "h")[0]["embeds"][0]
        self.assertEqual(e["title"], "(no subject)")
        self.assertIn("(empty message)", e["description"])

    def test_long_body_truncated_and_attached(self):
        raw = b"Subject: big\n\n" + b"x" * 10000
        p, att = sd.build_payload(raw, "h")
        desc = p["embeds"][0]["description"]
        self.assertLessEqual(len(desc), 4096)
        self.assertIn("truncated", desc)
        self.assertEqual(att, raw)

    def test_code_fence_in_body_cannot_break_out(self):
        desc = sd.build_payload(b"Subject: x\n\na ``` b", "h")[0]["embeds"][0]["description"]
        self.assertEqual(desc.count("```"), 2)


class FakeDiscord(BaseHTTPRequestHandler):
    responses = []   # list of (status, body) consumed in order
    received = []
    on_post = None   # optional callable run on each request (e.g. to queue more mail mid-flush)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeDiscord.received.append((self.headers["Content-Type"], body))
        if FakeDiscord.on_post:
            FakeDiscord.on_post()
        status, payload = FakeDiscord.responses.pop(0) if FakeDiscord.responses else (204, b"")
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


class Flush(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeDiscord)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/webhook"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeDiscord.responses, FakeDiscord.received, FakeDiscord.on_post = [], [], None
        self.spool = make_spool()
        self.cfg = {"spool": self.spool, "webhook_url": self.url, "username": "tycho"}
        self.log = []

    def run_flush(self):
        sleeps = []
        rc = sd.flush(self.cfg, sleep=sleeps.append, log=self.log.append)
        return rc, sleeps

    def queued(self, sub="new"):
        return os.listdir(os.path.join(self.spool, sub))

    def test_success_deletes(self):
        sd.queue_message(b"Subject: a\n\n1\n", self.spool)
        sd.queue_message(b"Subject: b\n\n2\n", self.spool)
        rc, _ = self.run_flush()
        self.assertEqual(rc, 0)
        self.assertEqual(self.queued(), [])
        titles = [json.loads(b)["embeds"][0]["title"] for _, b in FakeDiscord.received]
        self.assertEqual(titles, ["a", "b"])   # delivered oldest first

    def test_mail_queued_during_flush_is_delivered_in_same_run(self):
        sd.queue_message(b"Subject: first\n\n1\n", self.spool)
        late = []

        def queue_late():
            if not late:
                late.append(sd.queue_message(b"Subject: late\n\n2\n", self.spool))
        FakeDiscord.on_post = queue_late
        rc, _ = self.run_flush()
        self.assertEqual(rc, 0)
        self.assertEqual(self.queued(), [])
        self.assertEqual(len(FakeDiscord.received), 2)

    def test_rate_limit_is_honoured(self):
        sd.queue_message(b"Subject: a\n\n1\n", self.spool)
        FakeDiscord.responses = [(429, b'{"retry_after": 2.5}')]
        rc, sleeps = self.run_flush()
        self.assertEqual((rc, sleeps), (0, [2.5]))
        self.assertEqual(self.queued(), [])

    def test_server_error_keeps_message(self):
        sd.queue_message(b"Subject: a\n\n1\n", self.spool)
        FakeDiscord.responses = [(500, b"")]
        rc, _ = self.run_flush()
        self.assertEqual(rc, sd.EX_TEMPFAIL)
        self.assertEqual(len(self.queued()), 1)

    def test_rejected_message_moves_to_failed(self):
        sd.queue_message(b"Subject: a\n\n1\n", self.spool)
        sd.queue_message(b"Subject: b\n\n2\n", self.spool)
        FakeDiscord.responses = [(400, b'{"message": "bad"}')]
        rc, _ = self.run_flush()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.queued("failed")), 1)
        self.assertEqual(self.queued(), [])     # the second one still went through

    def test_attachment_is_multipart(self):
        sd.queue_message(b"Subject: big\n\n" + b"y" * 9000, self.spool)
        self.run_flush()
        ctype, body = FakeDiscord.received[0]
        self.assertTrue(ctype.startswith("multipart/form-data"))
        self.assertIn(b'name="payload_json"', body)
        self.assertIn(b'filename="message.eml"', body)

    def test_no_webhook_is_tempfail(self):
        self.cfg["webhook_url"] = ""
        rc, _ = self.run_flush()
        self.assertEqual(rc, sd.EX_TEMPFAIL)


class Config(unittest.TestCase):
    def test_webhook_from_file_and_defaults(self):
        d = tempfile.mkdtemp()
        hook = os.path.join(d, "hook")
        with open(hook, "w") as f:
            f.write("https://discord.example/hook\n")
        conf = os.path.join(d, "c.conf")
        with open(conf, "w") as f:
            f.write(f"[discord]\nwebhook_url_file = {hook}\nusername = relay\n")
        cfg = sd.load_config(conf)
        self.assertEqual((cfg["webhook_url"], cfg["username"], cfg["spool"]),
                         ("https://discord.example/hook", "relay", sd.DEFAULT_SPOOL))

    def test_missing_config_still_allows_queueing(self):
        cfg = sd.load_config("/nonexistent/sendmail-discord.conf")
        self.assertEqual((cfg["spool"], cfg["webhook_url"]), (sd.DEFAULT_SPOOL, ""))


if __name__ == "__main__":
    unittest.main()
