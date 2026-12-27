"""The printer's phone page, for devices on the home network. Python 3.5+.

Shows recent items and what is close to a trigger, and accepts a new key. Changing the
key needs a code that comes out of the printer, so only someone standing at it can.
The saved key is never shown.
"""
import hmac
import html
import http.server
import logging
import os
import random
import re
import socket
import socketserver
import threading
import time
import urllib.parse

log = logging.getLogger("wire.page")

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>%s</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#e9e7e1;color:#111;font:17px/1.45 ui-monospace,Menlo,Consolas,monospace}
main{max-width:26rem;margin:0 auto;min-height:100vh;background:#fdfcf9;padding:1.5rem 1.25rem 3rem}
h1{font-size:1.6rem;line-height:1.1;margin:0 0 .5rem;text-transform:uppercase;letter-spacing:.04em}
h2{background:#111;color:#fff;font-size:1rem;margin:1.75rem 0 .9rem;padding:.3rem .6rem;text-transform:uppercase}
p{margin:.4rem 0 1rem}label{display:block;font-weight:700;margin:1rem 0 .3rem}
input,select,button{width:100%%;font:inherit;padding:.75rem;border:2px solid #111;border-radius:0;background:#fff;color:#111}
input[type=checkbox]{width:1.3rem;height:1.3rem;margin:0 .5rem 0 0;vertical-align:-.2rem;padding:0}
.row{font-weight:400}button{margin-top:1.75rem;background:#111;color:#fff;font-weight:700}
button.quiet{background:#fff;color:#111;margin-top:.5rem}
:focus-visible{outline:3px solid #c2410c;outline-offset:2px}
.err,.ok{border:2px solid #b42318;color:#b42318;padding:.6rem .75rem;font-weight:700}
.ok{border-color:#1a6b3c;color:#1a6b3c}
.slip{font-size:min(17px,4.35vw);line-height:1.4;white-space:pre;overflow:hidden;width:32ch;max-width:100%%;margin:0 auto}
.slip div{min-height:1.4em}.b{font-weight:700}.c{text-align:center}.r{background:#111;color:#fff}
.w{font-size:1.9em;letter-spacing:0;line-height:1.2}
</style></head><body><main>%s</main></body></html>"""


# ---------- settings ----------

KEY_OK = re.compile(r"[A-Za-z0-9._~+/=-]{8,200}\Z")


def save_key(path, key):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    text, n = re.subn(r"(?m)^api_key[ \t]*=.*$", lambda m: "api_key = " + key, text)
    if not n:
        raise ValueError("no api_key line in " + path)
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------- page ----------

def slip_html(slip):
    """A slip on screen, looking the way it prints."""
    out = []
    for op in slip.ops:
        if len(op) != 6:
            continue
        text, bold, wide, tall, rev, align = op
        names = [n for n, on in (("b", bold), ("w", wide), ("r", rev),
                                 ("c", align == "c")) if on]
        out.append('<div class="%s">%s</div>' % (" ".join(names), html.escape(text)))
    return '<div class="slip">%s</div>' % "".join(out)


class Page:
    """Runs beside the main loop. It only reads shared state and queues jobs;
    the main loop does all printing and saving."""

    def __init__(self, port, jobs, state, recent_slip, near_slip):
        self.jobs, self.state = jobs, state
        self.recent_slip, self.near_slip = recent_slip, near_slip
        self.status, self.checked, self.has_key = "Starting.", None, False
        self.code, self.code_ends, self.tries = None, 0, 0
        self.near_at, self.near_html = 0, ""
        self.about = ""                                   # the version, and any trouble updating
        self.lock, self.near_lock = threading.Lock(), threading.Lock()
        self.server = None
        try:
            self.server = Server(("", port), type("H", (Handler,), {"page": self}))
        except OSError as err:
            log.warning("the phone page is off: %s", err)
            return
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def home(self, message="", good=False):
        note = ('<p class="%s" role="status">%s</p>' % ("ok" if good else "err", html.escape(message))
                if message else "")
        seen = self.checked.strftime(" Last checked %H:%M.") if self.checked else ""
        recent = self.recent_slip()
        return PAGE % ("System Wire", (
            "<h1>System Wire</h1>" + note + "<p>" + html.escape(self.status + seen) + "</p>"
            '<h2>Close to a trigger</h2><div id="near" aria-live="polite">Loading...</div>'
            '<form method="post" action="/print"><button class="quiet">Print this list</button></form>'
            "<h2>Recent items</h2>"
            + (slip_html(recent) if recent.ops else "<p>Nothing has printed yet.</p>")
            + "<h2>Printer key</h2><p>"
            + ("A key is saved. It isn't shown here." if self.has_key else "No key is saved yet.")
            + " To change it, print a code first. The code works for 10 minutes.</p>"
            '<form method="post" action="/code"><button class="quiet">Print a code</button></form>'
            '<form method="post" action="/key"><label for="c">Code from the printer</label>'
            '<input id="c" name="code" inputmode="numeric" maxlength="6" autocomplete="off" required>'
            '<label for="k">New key</label><input id="k" name="key" type="password" maxlength="200" '
            'autocomplete="off" required><button>Save key</button></form>'
            "<p>" + html.escape(self.about) + "</p>"
            "<script>fetch('/near').then(function(r){return r.text()}).then(function(t){"
            "document.getElementById('near').innerHTML=t}).catch(function(){"
            "document.getElementById('near').textContent='Could not load the list.'})</script>"))

    def near(self):
        with self.near_lock:                              # at most one request to the site per 15 s
            if time.monotonic() - self.near_at > 15 or not self.near_html:
                slip = self.near_slip()
                self.near_html = (slip_html(slip) if slip else
                                  "<p>Not available. The site didn't send the list.</p>")
                self.near_at = time.monotonic()
            return self.near_html

    def new_code(self):
        with self.lock:
            if self.code and time.monotonic() < self.code_ends - 570:
                return False                              # one code per 30 seconds
            self.code = "%06d" % random.SystemRandom().randrange(10 ** 6)
            self.code_ends, self.tries = time.monotonic() + 600, 0
            self.jobs.put(("code", self.code))
            return True

    def take_key(self, code, key):
        """Return an error message, or an empty string if the key was accepted."""
        with self.lock:
            if not self.code or time.monotonic() > self.code_ends or self.tries >= 5:
                self.code = None
                return "That code has expired. Print a new one."
            self.tries += 1
            if not hmac.compare_digest(self.code.encode(), code.encode()):
                return "That code doesn't match the slip."
            if not KEY_OK.match(key):
                return "That key has characters it shouldn't. Check it and try again."
            self.code = None
            self.jobs.put(("key", key))
            return ""


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class Handler(http.server.BaseHTTPRequestHandler):
    page = None
    timeout = 15

    def log_message(self, *args):
        pass

    def reply(self, body, code=200):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def ours(self):
        """Refuse requests that another website makes through someone's browser."""
        host = self.headers.get("Host", "")
        name = host.rsplit(":", 1)[0].lower()
        mine = socket.gethostname().lower()
        if not (re.match(r"\d+\.\d+\.\d+\.\d+\Z", name) or name in (mine, mine + ".local")):
            return False
        origin = self.headers.get("Origin")
        return self.command == "GET" or origin in (None, "http://" + host)

    def do_GET(self):
        if not self.ours():
            self.reply("Not allowed.", 403)
        elif self.path == "/":
            self.reply(self.page.home())
        elif self.path == "/near":
            self.reply(self.page.near())
        else:
            self.reply("Not found.", 404)

    def do_POST(self):
        size = self.headers.get("Content-Length", "")
        if not self.ours() or not size.isdigit() or int(size) > 2048:
            self.reply("Not allowed.", 403)
            return
        fields = urllib.parse.parse_qs(self.rfile.read(int(size)).decode("utf-8", "replace"))
        if self.path == "/print":
            self.page.jobs.put(("near", None))
            self.reply(self.page.home("Sent to the printer.", True))
        elif self.path == "/code":
            sent = self.page.new_code()
            self.reply(self.page.home("The code is printing." if sent else
                                      "A code just printed. Use that one, or wait 30 seconds.", sent))
        elif self.path == "/key":
            error = self.page.take_key(fields.get("code", [""])[0].strip(),
                                       fields.get("key", [""])[0].strip())
            self.reply(self.page.home(error or "Key saved. A slip will say whether it works.",
                                      not error), 400 if error else 200)
        else:
            self.reply("Not found.", 404)
