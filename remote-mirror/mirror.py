#!/usr/bin/env python3
"""Remote assistance: the TV's screen and a remote control in a web page, published with `tailscale serve`.

usage:
    TV_HOST=<tv ip> tools/venv/bin/python -I remote-mirror/mirror.py [--port 8765] [--interval 1.0]
                    [--width 1280] [--idle 30] [--bind 127.0.0.1] [--allow-host NAME]
    tailscale serve --bg 8765        # then open https://<this machine>.<tailnet>.ts.net/

The page refreshes the TV's screen about once a second while it is open (`screencap` over ADB, so it is
a series of pictures, not video) and sends remote keys with `input keyevent`. Nothing is captured while
no page is open. It connects the way tools/tv.py does: TV_HOST, TV_PORT and TV_ADB_BINARY mean the same.
The server listens on 127.0.0.1 only; `tailscale serve` is what makes it reachable, inside your tailnet.
See remote-mirror/README.md for setup, and for what keeping ADB open on the TV means.
"""
import argparse
import io
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TOOLS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")

# Its own file, so a `tv.py --screenshot` run at the same time does not pull this capture or delete it.
REMOTE = "/data/local/tmp/cleanyourtv-mirror.png"
PNG = b"\x89PNG\r\n\x1a\n"
PNG_END = b"IEND\xaeB`\x82"

# Page button -> keycode. No POWER: a TV switched off over ADB often drops its network too, and then only
# someone in the room can bring it back. WAKEUP only ever turns the screen on.
KEYS = {
    "up": "KEYCODE_DPAD_UP", "down": "KEYCODE_DPAD_DOWN", "left": "KEYCODE_DPAD_LEFT",
    "right": "KEYCODE_DPAD_RIGHT", "ok": "KEYCODE_DPAD_CENTER", "back": "KEYCODE_BACK",
    "home": "KEYCODE_HOME", "menu": "KEYCODE_MENU", "vol_up": "KEYCODE_VOLUME_UP",
    "vol_down": "KEYCODE_VOLUME_DOWN", "mute": "KEYCODE_VOLUME_MUTE", "play": "KEYCODE_MEDIA_PLAY_PAUSE",
    "input": "KEYCODE_TV_INPUT", "settings": "KEYCODE_SETTINGS", "wake": "KEYCODE_WAKEUP",
}
TEXT_MAX = 100
TEXT_OK = re.compile(r"^[\x20-\x7e]+$")   # `input text` types ASCII only
KEY_SETTLE_S = 0.35                        # after a key, before the next capture: let the UI move first
LONG_POLL_S = 15.0
EMPTY_NOTE = ("The capture came back empty: Live TV, HDMI inputs and some streaming apps (Netflix) cannot "
              "be captured. The keys still work.")
ALLOWED_HOSTS = ("localhost", "127.0.0.1", "::1")


class CaptureError(RuntimeError):
    pass


def text_command(text):
    """The `input text` command for `text`, or None when the TV could not type it."""
    if not isinstance(text, str) or not 0 < len(text) <= TEXT_MAX or not TEXT_OK.match(text):
        return None
    # `input text` reads %s as a space; the rest is passed through the TV's shell, so it is quoted.
    return "input text " + shlex.quote(text.replace(" ", "%s"))


def host_allowed(host_header, extra=()):
    """Whether a request's Host header names this server: localhost, a *.ts.net name (tailscale serve
    keeps the name the browser used), or one passed with --allow-host. Anything else is refused, so a web
    page that rebinds its own name to 127.0.0.1 cannot press keys on the TV."""
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        name = host[1:host.find("]")] if "]" in host else ""
    elif host.count(":") == 1:
        name = host.split(":", 1)[0]
    else:
        name = host
    name = name.rstrip(".")
    return bool(name) and (name in ALLOWED_HOSTS or name.endswith(".ts.net") or name in extra)


class Mirror:
    """One ADB connection to the TV, shared by the capture loop and the key presses."""

    def __init__(self, connect, pull, describe=None, interval=1.0, idle=30.0, width=1280,
                 clock=time.monotonic):
        self._connect, self._pull, self._describe = connect, pull, describe or (lambda e: None)
        self.interval, self.idle, self.width, self.clock = interval, idle, width, clock
        self.dev = None
        self.dev_lock = threading.Lock()
        self.cond = threading.Condition()
        self.seq, self.frame, self.ctype, self.frame_time = 0, None, None, None
        self.model, self.note, self.error = "", "", ""
        self.last_view = None
        self.kick = threading.Event()
        self.stop = threading.Event()
        self.tmp = tempfile.mkdtemp(prefix="tv-mirror-")

    # -- connection -------------------------------------------------------------------------------
    def _device(self):
        """The connected TV; call with dev_lock held."""
        if self.dev is None:
            self.dev = self._connect()
            self.error = ""
            try:
                said = self.dev.shell("getprop ro.product.manufacturer; getprop ro.product.model")
                self.model = " ".join(said.split())
            except Exception:
                self.model = ""
        return self.dev

    def _drop(self, e):
        """Forget a connection that failed; call with dev_lock held. The next use connects again."""
        self.error = self._describe(e) or f"{type(e).__name__}: {e}"
        dev, self.dev = self.dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass

    def _shell(self, command):
        with self.dev_lock:
            try:
                return self._device().shell(command)
            except Exception as e:
                self._drop(e)
                raise

    # -- keys and text ----------------------------------------------------------------------------
    def press(self, name):
        self._shell(f"input keyevent {KEYS[name]}")
        self.kick.set()

    def type_text(self, text):
        self._shell(text_command(text))
        self.kick.set()

    # -- capture ----------------------------------------------------------------------------------
    def viewed(self):
        self.last_view = self.clock()

    def viewing(self):
        return self.last_view is not None and self.clock() - self.last_view < self.idle

    def capture_once(self):
        """Capture the screen and publish it as a new frame. Returns True for a new frame, False when the
        TV answered without a usable picture (the reason is in self.note). Raises when the connection
        failed; it is dropped and the next call connects again."""
        local = os.path.join(self.tmp, "shot.png")
        if os.path.exists(local):
            os.remove(local)
        with self.dev_lock:
            try:
                dev = self._device()
                said = dev.shell(f"rm -f {REMOTE}; screencap -p {REMOTE}; echo rc=$?", read_timeout_s=60.0)
                rc = next((int(m.group(1)) for m in re.finditer(r"^rc=(-?\d+)\s*$", said, re.M)), None)
                if rc not in (None, 0, 1):
                    dev.shell(f"rm -f {REMOTE}", read_timeout_s=30.0)
                    other = " ".join(line.strip() for line in said.splitlines() if not line.startswith("rc="))
                    self.note = f"screencap failed on the TV (exit status {rc}): {other or 'no output'}"
                    return False
                if self._pull(dev, REMOTE, local) != 0:
                    raise CaptureError("the TV did not send the screenshot")
                dev.shell(f"rm -f {REMOTE}", read_timeout_s=30.0)
            except Exception as e:
                self._drop(e)
                raise
        with open(local, "rb") as f:
            data = f.read()
        if not data:
            self.note = EMPTY_NOTE
            return False
        if not (data.startswith(PNG) and data.endswith(PNG_END)):
            self.note = "The capture came back damaged; trying again."
            return False
        self.note = ""
        body, ctype = self.encode(data)
        with self.cond:
            self.seq += 1
            self.frame, self.ctype, self.frame_time = body, ctype, self.clock()
            self.cond.notify_all()
        return True

    def encode(self, png):
        """A JPEG no wider than self.width when Pillow is installed (a 1080p PNG is 1-3 MB, the JPEG about
        a tenth of that), otherwise the PNG as captured."""
        if not self.width:
            return png, "image/png"
        try:
            from PIL import Image
        except ImportError:
            return png, "image/png"
        with Image.open(io.BytesIO(png)) as im:
            im = im.convert("RGB")
            if im.width > self.width:
                im = im.resize((self.width, round(im.height * self.width / im.width)), Image.BILINEAR)
            out = io.BytesIO()
            im.save(out, "JPEG", quality=75)
        return out.getvalue(), "image/jpeg"

    def wait_frame(self, after, timeout=LONG_POLL_S):
        """The newest frame once its number is above `after`, or None when none came within `timeout`."""
        arrived = not self.viewing()
        self.viewed()
        if arrived:
            self.kick.set()   # a viewer who just arrived should not wait out the idle loop's second
        with self.cond:
            self.cond.wait_for(lambda: self.seq > after or self.stop.is_set(), timeout)
            if self.seq > after and self.frame is not None:
                return self.seq, self.frame, self.ctype
        return None

    def status(self):
        age = None if self.frame_time is None else max(0.0, self.clock() - self.frame_time)
        return {"model": self.model, "seq": self.seq, "age": age, "note": self.note, "error": self.error,
                "capturing": self.viewing()}

    def loop(self):
        """Capture while a page is open; sleep while none is."""
        backoff = 1.0
        while not self.stop.is_set():
            if not self.viewing():
                self.kick.wait(1.0)
                self.kick.clear()
                continue
            try:
                self.capture_once()
                backoff = 1.0
            except Exception:
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            if self.kick.wait(self.interval):
                time.sleep(KEY_SETTLE_S)
            self.kick.clear()

    def close(self):
        self.stop.set()
        self.kick.set()
        with self.cond:
            self.cond.notify_all()
        with self.dev_lock:
            if self.dev is not None:
                try:
                    self.dev.close()
                except Exception:
                    pass
                self.dev = None
        shutil.rmtree(self.tmp, ignore_errors=True)


def make_handler(mirror, tv_name, extra_hosts=()):
    class Handler(BaseHTTPRequestHandler):
        server_version = "tv-mirror"
        protocol_version = "HTTP/1.1"

        def _send(self, code, body=b"", ctype="application/json", headers=()):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj).encode())

        def _host_ok(self):
            if host_allowed(self.headers.get("Host"), extra_hosts):
                return True
            self._json(403, {"error": "unknown Host; add it with --allow-host"})
            return False

        def do_GET(self):
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            if url.path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8",
                           [("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; "
                             "style-src 'unsafe-inline'; script-src 'unsafe-inline'")])
            elif url.path == "/frame":
                try:
                    after = int(parse_qs(url.query).get("after", ["0"])[0])
                except ValueError:
                    after = 0
                got = mirror.wait_frame(after)
                if got is None:
                    self._send(204, headers=[("X-Seq", str(mirror.seq))])
                else:
                    seq, body, ctype = got
                    self._send(200, body, ctype, [("X-Seq", str(seq))])
            elif url.path == "/status":
                self._json(200, dict(mirror.status(), tv=tv_name))
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._host_ok():
                return
            # A cross-site form cannot set this header or a JSON content type without a CORS preflight,
            # which this server never answers: only the page itself can press keys.
            if self.headers.get("X-Mirror") != "1" or not (self.headers.get("Content-Type") or "").startswith(
                    "application/json"):
                self._json(403, {"error": "missing X-Mirror header"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= 1024:
                self._json(400, {"error": "bad request body"})
                return
            try:
                body = json.loads(self.rfile.read(length))
            except ValueError:
                self._json(400, {"error": "bad JSON"})
                return
            if not isinstance(body, dict):
                self._json(400, {"error": "bad JSON"})
                return
            who = self.headers.get("Tailscale-User-Login") or self.client_address[0]
            path = urlsplit(self.path).path
            try:
                if path == "/key":
                    name = body.get("key")
                    if name not in KEYS:
                        self._json(400, {"error": f"unknown key {name!r}"})
                        return
                    mirror.press(name)
                    self._log(f"{who} key {name}")
                elif path == "/text":
                    if text_command(body.get("text")) is None:
                        self._json(400, {"error": f"text must be 1-{TEXT_MAX} plain ASCII characters"})
                        return
                    mirror.type_text(body["text"])
                    self._log(f"{who} typed {len(body['text'])} characters")
                else:
                    self._json(404, {"error": "not found"})
                    return
            except Exception:
                self._json(502, {"error": mirror.error or "the TV did not take the key"})
                return
            self._send(204)

        def _log(self, line):
            sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")

        def log_message(self, fmt, *args):
            pass   # frames and status arrive every second; key presses are logged by _log

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A browser that closes the page drops its waiting /frame request: not an error worth a traceback.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


def make_server(mirror, bind, port, tv_name, extra_hosts=()):
    return Server((bind, port), make_handler(mirror, tv_name, tuple(extra_hosts)))


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TV Mirror</title>
<style>
:root{--bg:#0d0f12;--panel:#171a1f;--fg:#e8eaed;--dim:#9aa0a6;--btn:#262a31;--btn-hi:#323843;--accent:#1a73e8;--warn:#f6c26b}
@media (prefers-color-scheme: light){:root{--bg:#f4f5f7;--panel:#fff;--fg:#1f2328;--dim:#5f6368;--btn:#e8eaed;--btn-hi:#d5d8dc;--warn:#a05a00}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
main{display:flex;flex-wrap:wrap;gap:16px;padding:16px;align-items:flex-start}
#view{flex:1 1 640px;min-width:0}
#screen{display:block;width:100%;aspect-ratio:16/9;object-fit:contain;background:#000;border-radius:8px}
#status{margin-top:8px;color:var(--dim);min-height:1.4em}
#status .warn{color:var(--warn)}
#remote{flex:0 0 280px;display:grid;gap:12px;padding:16px;background:var(--panel);border-radius:12px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}
button{font:inherit;color:var(--fg);background:var(--btn);border:0;border-radius:8px;padding:12px 4px;cursor:pointer;touch-action:manipulation}
button:hover{background:var(--btn-hi)}
button:active{transform:scale(.97)}
button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button.ok{background:var(--accent);color:#fff;font-weight:600}
form{display:flex;gap:6px}
input{flex:1;min-width:0;font:inherit;padding:10px;border-radius:8px;border:1px solid var(--btn-hi);background:var(--bg);color:var(--fg)}
.hint{color:var(--dim);font-size:13px}
@media (max-width:640px){main{padding:12px}#remote{flex:1 1 100%}}
</style></head>
<body><main>
<section id="view"><img id="screen" alt="The TV's screen"><div id="status">Connecting&hellip;</div></section>
<section id="remote" aria-label="Remote control">
<div class="grid">
<span></span><button data-key="up" aria-label="Up">&#9650;</button><span></span>
<button data-key="left" aria-label="Left">&#9664;</button><button data-key="ok" class="ok">OK</button><button data-key="right" aria-label="Right">&#9654;</button>
<span></span><button data-key="down" aria-label="Down">&#9660;</button><span></span>
</div>
<div class="grid"><button data-key="back">Back</button><button data-key="home">Home</button><button data-key="menu">Menu</button></div>
<div class="grid"><button data-key="vol_down">Vol &minus;</button><button data-key="mute">Mute</button><button data-key="vol_up">Vol +</button></div>
<div class="grid"><button data-key="play">Play/Pause</button><button data-key="input">Input</button><button data-key="settings">Settings</button></div>
<button data-key="wake">Wake screen</button>
<form id="type"><input id="text" maxlength="100" placeholder="Type into a search box" autocomplete="off" aria-label="Text to type"><button>Send</button></form>
<div class="hint">Keyboard: arrows, Enter = OK, Esc or Backspace = Back, H = Home, + and &minus; = volume, M = Menu.</div>
</section></main>
<script>
const img = document.getElementById('screen'), statusEl = document.getElementById('status');
let seq = 0, shown = null, info = {}, postError = '';
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function frames() {
  for (;;) {
    try {
      const r = await fetch('frame?after=' + seq, {cache: 'no-store'});
      if (r.status === 200) {
        seq = Number(r.headers.get('X-Seq')) || seq;
        const u = URL.createObjectURL(await r.blob());
        img.src = u;
        if (shown) URL.revokeObjectURL(shown);
        shown = u;
      } else if (r.status !== 204) await sleep(2000);
    } catch (e) { await sleep(2000); }
  }
}
function show() {
  const parts = ['TV ' + (info.tv || '?') + (info.model ? ' \\u00b7 ' + info.model : '')];
  if (info.age != null) parts.push('picture ' + Math.round(info.age) + ' s old');
  statusEl.textContent = parts.join(' \\u00b7 ');
  for (const m of [postError, info.error, info.note]) {
    if (!m) continue;
    const d = document.createElement('div'); d.className = 'warn'; d.textContent = m; statusEl.append(d);
  }
}
async function poll() {
  for (;;) {
    try { info = await (await fetch('status', {cache: 'no-store'})).json(); }
    catch (e) { info = {tv: info.tv, error: 'The mirror server is not reachable.'}; }
    show(); await sleep(2000);
  }
}
async function post(path, body) {
  try {
    const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Mirror': '1'},
                                 body: JSON.stringify(body)});
    postError = r.ok ? '' : ((await r.json().catch(() => ({}))).error || 'HTTP ' + r.status);
  } catch (e) { postError = 'The mirror server is not reachable.'; }
  show();
}
document.querySelectorAll('[data-key]').forEach(b => b.addEventListener('click', () => post('key', {key: b.dataset.key})));
document.getElementById('type').addEventListener('submit', e => {
  e.preventDefault();
  const t = document.getElementById('text');
  if (t.value) { post('text', {text: t.value}); t.value = ''; }
});
const KB = {ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right', Enter: 'ok',
            Escape: 'back', Backspace: 'back', h: 'home', H: 'home', '+': 'vol_up', '=': 'vol_up',
            '-': 'vol_down', m: 'menu', M: 'menu'};
document.addEventListener('keydown', e => {
  if (e.target.tagName === 'INPUT' || e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.target.tagName === 'BUTTON' && (e.key === 'Enter' || e.key === ' ')) return;
  const k = KB[e.key];
  if (k) { e.preventDefault(); post('key', {key: k}); }
});
frames(); poll();
</script>
</body></html>
"""


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mirror the TV to a web page for tailscale serve.")
    ap.add_argument("--port", type=int, default=8765, help="local port (default 8765)")
    ap.add_argument("--bind", default="127.0.0.1",
                    help="address to listen on (default 127.0.0.1; tailscale serve reaches it there)")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="seconds between captures while a page is open (default 1.0)")
    ap.add_argument("--width", type=int, default=1280,
                    help="JPEG width when Pillow is installed; 0 sends the PNG (default 1280)")
    ap.add_argument("--idle", type=float, default=30.0,
                    help="stop capturing this many seconds after the last page went away (default 30)")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="another Host name the page may be opened under (localhost and *.ts.net are allowed)")
    args = ap.parse_args(argv)
    sys.path.insert(0, TOOLS)
    import tv   # exits with tv.py's own message when TV_HOST is unset or is not an address
    mirror = Mirror(connect=lambda: tv.connect(timeout=60),
                    pull=lambda dev, remote, local: tv.pull(dev, remote, local, announce=False),
                    describe=tv.connect_error, interval=args.interval, idle=args.idle, width=args.width)
    tv_name = f"{tv.HOST}:{tv.PORT}"
    try:
        server = make_server(mirror, args.bind, args.port, tv_name, [h.lower() for h in args.allow_host])
    except OSError as e:
        mirror.close()
        print(f"could not listen on {args.bind}:{args.port}: {e}", file=sys.stderr)
        return 2
    threading.Thread(target=mirror.loop, daemon=True).start()
    print(f"Mirroring {tv_name} on http://{args.bind}:{args.port}/\n"
          f"Publish it in your tailnet with:  tailscale serve --bg {args.port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        mirror.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
