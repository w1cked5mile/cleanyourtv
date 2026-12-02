"""Tests for remote-mirror/mirror.py against a fake TV: no ADB, no network beyond 127.0.0.1.

Run from the repository root:  tools/venv/bin/python -m unittest discover -s remote-mirror -v
"""
import http.client
import json
import os
import struct
import sys
import threading
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mirror  # noqa: E402


def png(width=4, height=2):
    """A valid RGB PNG of the given size."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\x00" + b"\x80\x40\x20" * width for _ in range(height))
    return (mirror.PNG + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeTV:
    def __init__(self, picture=None, rc=0):
        self.commands = []
        self.picture = png() if picture is None else picture
        self.rc = rc
        self.closed = False
        self.fail_next = False

    def shell(self, command, read_timeout_s=None):
        if self.fail_next:
            self.fail_next = False
            raise ConnectionResetError("dropped")
        self.commands.append(command)
        if command.startswith("getprop"):
            return "Acme\nTV 55\n"
        if "screencap" in command:
            return f"rc={self.rc}\n"
        return ""

    def close(self):
        self.closed = True


def fake_pull(tv):
    def pull(dev, remote, local):
        assert remote == mirror.REMOTE
        with open(local, "wb") as f:
            f.write(tv.picture)
        return 0
    return pull


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class MirrorTest(unittest.TestCase):
    def setUp(self):
        self.tv = FakeTV()
        self.clock = Clock()
        self.m = mirror.Mirror(connect=lambda: self.tv, pull=fake_pull(self.tv), width=0, clock=self.clock)
        self.addCleanup(self.m.close)

    def test_key_sends_its_keycode(self):
        self.m.press("up")
        self.assertIn("input keyevent KEYCODE_DPAD_UP", self.tv.commands)
        self.assertTrue(self.m.kick.is_set())

    def test_no_power_key(self):
        self.assertNotIn("power", mirror.KEYS)
        self.assertNotIn("KEYCODE_POWER", mirror.KEYS.values())

    def test_text_is_quoted_and_spaces_become_percent_s(self):
        self.assertEqual("input text hello%sworld", mirror.text_command("hello world"))
        self.assertEqual("input text 'a&b'", mirror.text_command("a&b"))
        self.assertEqual("input text 'it'\"'\"'s'", mirror.text_command("it's"))
        self.assertEqual("input text '$(reboot)'", mirror.text_command("$(reboot)"))
        for bad in ("", "x" * (mirror.TEXT_MAX + 1), "café", "a\nb", None, 5):
            self.assertIsNone(mirror.text_command(bad), bad)

    def test_capture_publishes_a_frame_and_cleans_up_on_the_tv(self):
        self.assertTrue(self.m.capture_once())
        self.assertEqual(1, self.m.seq)
        self.assertEqual("image/png", self.m.ctype)
        self.assertEqual(self.tv.picture, self.m.frame)
        self.assertEqual(f"rm -f {mirror.REMOTE}", self.tv.commands[-1])
        self.assertEqual("Acme TV 55", self.m.model)

    def test_empty_capture_keeps_the_last_frame_and_says_why(self):
        self.m.capture_once()
        self.tv.picture = b""
        self.assertFalse(self.m.capture_once())
        self.assertEqual(1, self.m.seq)
        self.assertEqual(mirror.EMPTY_NOTE, self.m.note)

    def test_truncated_png_is_not_published(self):
        self.tv.picture = png()[:-4]
        self.assertFalse(self.m.capture_once())
        self.assertEqual(0, self.m.seq)

    def test_screencap_failure_skips_the_pull(self):
        self.tv.rc = 137
        self.assertFalse(self.m.capture_once())
        self.assertIn("exit status 137", self.m.note)

    def test_dropped_connection_reconnects_on_next_use(self):
        self.m.capture_once()
        self.tv.fail_next = True
        with self.assertRaises(ConnectionResetError):
            self.m.press("ok")
        self.assertIsNone(self.m.dev)
        self.assertTrue(self.tv.closed)
        self.assertIn("ConnectionResetError", self.m.error)
        self.m.press("ok")
        self.assertEqual("", self.m.error)

    def test_viewing_expires_after_idle(self):
        self.assertFalse(self.m.viewing())
        self.m.viewed()
        self.assertTrue(self.m.viewing())
        self.clock.t += self.m.idle + 1
        self.assertFalse(self.m.viewing())

    def test_loop_captures_nothing_without_a_viewer(self):
        t = threading.Thread(target=self.m.loop, daemon=True)
        t.start()
        self.m.stop.wait(1.3)
        self.m.close()
        t.join(3)
        self.assertFalse(any("screencap" in c for c in self.tv.commands))

    def test_jpeg_when_pillow_is_there(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        self.m.width = 2
        body, ctype = self.m.encode(png(4, 2))
        self.assertEqual("image/jpeg", ctype)
        self.assertTrue(body.startswith(b"\xff\xd8"))

    def test_host_check(self):
        for ok in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765", "tv-helper.tail1234.ts.net",
                   "TV-Helper.tail1234.ts.net."):
            self.assertTrue(mirror.host_allowed(ok), ok)
        for bad in ("", "evil.example", "evil.example:8765", "ts.net.evil.example", "192.168.1.50:8765"):
            self.assertFalse(mirror.host_allowed(bad), bad)
        self.assertTrue(mirror.host_allowed("pi.lan:8765", ("pi.lan",)))


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tv = FakeTV()
        self.m = mirror.Mirror(connect=lambda: self.tv, pull=fake_pull(self.tv), width=0, interval=0.05)
        self.server = mirror.make_server(self.m, "127.0.0.1", 0, "192.168.1.50:5555")
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        threading.Thread(target=self.m.loop, daemon=True).start()
        self.addCleanup(self.m.close)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        hdrs.update(headers or {})
        conn.request(method, path, body=body, headers=hdrs)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r, data

    def post(self, path, obj, headers=None):
        hdrs = {"Content-Type": "application/json", "X-Mirror": "1"}
        hdrs.update(headers or {})
        return self.request("POST", path, json.dumps(obj).encode(), hdrs)

    def test_page(self):
        r, data = self.request("GET", "/")
        self.assertEqual(200, r.status)
        self.assertIn(b'data-key="ok"', data)
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))

    def test_frame_long_poll_returns_a_capture(self):
        r, data = self.request("GET", "/frame?after=0")
        self.assertEqual(200, r.status)
        self.assertGreaterEqual(int(r.getheader("X-Seq")), 1)
        self.assertEqual(self.tv.picture, data)

    def test_status(self):
        self.request("GET", "/frame?after=0")
        r, data = self.request("GET", "/status")
        status = json.loads(data)
        self.assertEqual("192.168.1.50:5555", status["tv"])
        self.assertEqual("Acme TV 55", status["model"])
        self.assertTrue(status["capturing"])

    def test_key(self):
        r, _ = self.post("/key", {"key": "home"})
        self.assertEqual(204, r.status)
        self.assertIn("input keyevent KEYCODE_HOME", self.tv.commands)

    def test_unknown_key_sends_nothing(self):
        r, _ = self.post("/key", {"key": "power"})
        self.assertEqual(400, r.status)
        self.assertFalse(any("POWER" in c for c in self.tv.commands))

    def test_text(self):
        r, _ = self.post("/text", {"text": "news"})
        self.assertEqual(204, r.status)
        self.assertIn("input text news", self.tv.commands)
        r, _ = self.post("/text", {"text": "x\ny"})
        self.assertEqual(400, r.status)

    def test_post_without_the_header_is_refused(self):
        r, _ = self.request("POST", "/key", b"key=home", {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(403, r.status)
        r, _ = self.post("/key", {"key": "home"}, {"X-Mirror": ""})
        self.assertEqual(403, r.status)
        self.assertNotIn("input keyevent KEYCODE_HOME", self.tv.commands)

    def test_foreign_host_is_refused(self):
        r, _ = self.post("/key", {"key": "home"}, {"Host": "rebound.example:8765"})
        self.assertEqual(403, r.status)
        r, _ = self.request("GET", "/", headers={"Host": "rebound.example:8765"})
        self.assertEqual(403, r.status)
        self.assertNotIn("input keyevent KEYCODE_HOME", self.tv.commands)

    def test_tv_error_answers_502(self):
        self.post("/key", {"key": "ok"})   # connected, so the failure lands on the key and not on getprop
        self.tv.fail_next = True
        r, data = self.post("/key", {"key": "ok"})
        self.assertEqual(502, r.status)
        self.assertIn("ConnectionResetError", json.loads(data)["error"])


if __name__ == "__main__":
    unittest.main()
