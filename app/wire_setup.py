"""Phone setup for a gift printer: a temporary Wi-Fi network and one web page.

Needs NetworkManager (Raspberry Pi OS 12 or newer). Used by wire_printer.py when
wifi_setup = yes. If the printer starts with no network, or with the button held,
it prints joining instructions and serves the page until it is online.
"""
import html
import http.server
import logging
import re
import secrets
import subprocess
import threading
import time
import urllib.parse

from wire_page import KEY_OK, PAGE, save_key

log = logging.getLogger("wire.setup")
ADDRESS = "10.42.0.1"
AP_NAME = "wire-setup"
LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"          # no look-alikes such as l and 1


# ---------- network ----------

def nmcli(*args, timeout=60):
    """Run nmcli and return (worked, output)."""
    try:
        p = subprocess.run(["nmcli"] + list(args), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as err:
        log.warning("nmcli %s failed: %s", args[0], type(err).__name__)   # never log a password
        return False, ""
    return p.returncode == 0, p.stdout.decode("utf-8", "replace")


def online():
    """True when some connection other than our own setup network is up."""
    ok, out = nmcli("-t", "-f", "TYPE,STATE,CONNECTION", "device")
    for row in out.splitlines() if ok else []:
        kind, state, name = (row.split(":", 2) + ["", ""])[:3]
        if kind in ("wifi", "ethernet") and state == "connected" and name != AP_NAME:
            return True
    return False


def wait_online(seconds):
    end = time.monotonic() + seconds
    while not online():
        if time.monotonic() >= end:
            return False
        time.sleep(2)
    return True


def nearby():
    """Names of visible Wi-Fi networks, strongest first."""
    ok, out = nmcli("-t", "-f", "SIGNAL,SSID", "device", "wifi", "list", "--rescan", "yes")
    found = {}
    for row in out.splitlines() if ok else []:
        strength, _, name = row.partition(":")
        name = re.sub(r"\\(.)", r"\1", name)
        if name and strength.isdigit():
            found[name] = max(found.get(name, 0), int(strength))
    return sorted(found, key=lambda n: -found[n])


def start_ap(ssid, password):
    nmcli("connection", "delete", AP_NAME)
    ok, out = nmcli("connection", "add", "type", "wifi", "ifname", "wlan0", "con-name", AP_NAME,
                    "autoconnect", "no", "ssid", ssid, "802-11-wireless.mode", "ap",
                    "802-11-wireless.band", "bg", "ipv4.method", "shared",
                    "ipv4.addresses", ADDRESS + "/24", "ipv6.method", "disabled",
                    "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn",
                    "wifi-sec.pairwise", "ccmp", "wifi-sec.psk", password)
    if ok:
        ok, out = nmcli("connection", "up", AP_NAME)
    if not ok:
        log.error("could not start the setup network: %s", out.strip())
    return ok


def stop_ap():
    nmcli("connection", "down", AP_NAME)
    nmcli("connection", "delete", AP_NAME)


def join(ssid, password, hidden):
    """Join the recipient's Wi-Fi. A failed attempt keeps whatever was saved before."""
    new, saved = "home-wifi-new", "home-wifi"
    for security in ("wpa-psk", "sae") if password else ("",):      # WPA2, then WPA3-only
        nmcli("connection", "delete", new)
        args = ["connection", "add", "type", "wifi", "ifname", "wlan0", "con-name", new,
                "ssid", ssid, "802-11-wireless.hidden", "yes" if hidden else "no"]
        if security:
            args += ["wifi-sec.key-mgmt", security, "wifi-sec.psk", password]
        if nmcli(*args)[0] and nmcli("--wait", "45", "connection", "up", new)[0]:
            nmcli("connection", "delete", saved)
            nmcli("connection", "modify", new, "connection.id", saved)
            return True
    nmcli("connection", "delete", new)
    return False


# ---------- web page ----------

def form(networks, has_key, error=""):
    options = "".join("<option>%s</option>" % html.escape(n) for n in networks)
    return PAGE % ("Printer setup",
        "<h1>Set up your printer</h1><p>Connect it to your Wi-Fi. This takes about a minute.</p>"
        + ('<p class="err" role="alert">%s</p>' % html.escape(error) if error else "")
        + '<form method="post" action="/save"><h2>Your Wi-Fi</h2>'
        '<label for="n">Network</label><select id="n" name="network">' + options
        + '<option value="">My network isn\'t listed</option></select>'
        '<label for="o">Network name, if it isn\'t listed</label>'
        '<input id="o" name="other" maxlength="32" autocapitalize="none" autocorrect="off">'
        '<label for="p">Wi-Fi password</label>'
        '<input id="p" name="password" type="password" maxlength="63" autocomplete="off">'
        '<label class="row"><input type="checkbox" onclick="p.type=this.checked?\'text\':\'password\'">'
        "Show password</label>"
        "<h2>Printer key</h2>"
        + ("<p>Already set. Leave this empty unless you were given a new one.</p>" if has_key
           else "<p>Enter the key you were given with the printer.</p>")
        + '<label for="k">Key</label><input id="k" name="key" maxlength="200" autocapitalize="none" '
        'autocorrect="off" autocomplete="off"' + ("" if has_key else " required") + ">"
        "<button>Connect the printer</button></form>")


DONE = PAGE % ("Printer setup", "<h1>Look at the printer</h1><p>It's connecting now, and this setup Wi-Fi will "
               "disappear. Your phone will go back to its usual network.</p><p>The printer prints "
               "a slip to say whether it worked. If it didn't, join the setup Wi-Fi again.</p>")


def check(fields, has_key):
    """Return (answers, error) for a submitted form."""
    get = lambda name: fields.get(name, [""])[0]
    ssid, password, key = get("network") or get("other").strip(), get("password"), get("key").strip()
    if not 1 <= len(ssid.encode()) <= 32:
        return None, "Choose your network, or type its name."
    if password and not (8 <= len(password) <= 63 and password.isprintable()):
        return None, "A Wi-Fi password has 8 to 63 characters."
    if key and not KEY_OK.match(key):
        return None, "That key has characters it shouldn't. Check it and try again."
    if not key and not has_key:
        return None, "Enter the printer key."
    return {"ssid": ssid, "password": password, "hidden": not get("network"), "key": key}, ""


def serve(networks, has_key, port=80, address=ADDRESS):
    """Start the page. Returns (server, answers); answers fills when the form is sent."""
    answers, done = {}, threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, *args):
            pass

        def reply(self, body, code=200):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/":
                self.reply(form(networks, has_key))
            else:                                    # phones probe other addresses, so send them here
                self.send_response(302)
                self.send_header("Location", "http://%s/" % ADDRESS)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_POST(self):
            size = self.headers.get("Content-Length", "")
            if not size.isdigit() or int(size) > 4096:
                self.reply(form(networks, has_key, "Something went wrong. Try again."), 400)
                return
            fields = urllib.parse.parse_qs(self.rfile.read(int(size)).decode("utf-8", "replace"))
            got, error = check(fields, has_key)
            if error:
                self.reply(form(networks, has_key, error), 400)
                return
            self.reply(DONE)
            if not done.is_set():
                answers.update(got)
                done.set()

    server = http.server.ThreadingHTTPServer((address, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, answers, done


# ---------- the whole flow ----------

def qr_matrix(text):
    try:
        import qrcode
    except ImportError:
        return None
    qr = qrcode.QRCode(border=4, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    return qr.get_matrix()


def instructions(slip, ssid, password):
    slip.line("HELLO!", bold=True, wide=True, tall=True, align="c")
    slip.line()
    slip.wrap("Let's connect this printer to your Wi-Fi. You need your phone.")
    slip.line()
    slip.bar("1. JOIN THIS WI-FI")
    code = qr_matrix("WIFI:T:WPA;S:%s;P:%s;;" % (ssid, password))
    if code:
        slip.wrap("Point your phone's camera at the code, or type it in:")
        slip.image(code)
    slip.lr("Network", ssid, bold=True)
    slip.lr("Password", password, bold=True)
    slip.line()
    slip.bar("2. FILL IN THE PAGE")
    slip.wrap("It should open by itself. If it doesn't, open this in your browser:")
    slip.line("http://" + ADDRESS, bold=True, align="c")
    slip.line()
    slip.wrap("Or plug in a network cable, and skip all this.")
    return slip


def ensure_online(printer, new_slip, notice, config_path, has_key, forced=False, patience=45):
    """Return once the printer is online, running phone setup as often as it takes."""
    if not forced and wait_online(patience):
        return
    was_online = online()                            # set up by choice, with a cable plugged in
    ssid = "SystemWire-" + "".join(secrets.choice("23456789") for _ in range(3))
    password = "".join(secrets.choice(LETTERS) for _ in range(10))
    told = False
    while True:
        networks = nearby()                          # the radio can't scan while it is a hotspot
        if not start_ap(ssid, password):
            if not told:
                printer.print_slip(notice("WI-FI PROBLEM", "Couldn't start setup. Plug in a "
                                          "network cable, or turn the printer off and on."))
                told = True
            if wait_online(60):
                return
            continue
        try:
            server, answers, done = serve(networks, has_key)
        except OSError:
            stop_ap()
            raise
        if not told:
            printer.print_slip(instructions(new_slip(), ssid, password))
            told = True
        end = time.monotonic() + 900
        while not done.wait(3) and time.monotonic() < end:
            if not was_online and online():          # someone plugged in a cable
                break
        time.sleep(2 if done.is_set() else 0)        # let the phone receive the last page
        server.shutdown()
        server.server_close()
        stop_ap()
        if done.is_set():
            if answers["key"]:
                save_key(config_path, answers["key"])
                has_key = True
            if join(answers["ssid"], answers["password"], answers["hidden"]):
                printer.print_slip(notice("CONNECTED", "Joined %s. You're all set. Slips print "
                                          "when something happens." % answers["ssid"]))
                return
            printer.print_slip(notice("DIDN'T CONNECT", "Couldn't join %s. Check the password, "
                                      "then join %s again." % (answers["ssid"], ssid)))
        elif wait_online(90) or was_online:          # maybe the home Wi-Fi is back
            return
