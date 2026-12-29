#!/usr/bin/env python3
"""System Wire printer: polls 40in20out for wire events and prints each one once.

Runs on Python 3.5+ with no extra packages (RPi.GPIO is used if it is installed).

  wire_printer.py                      run (this is what the boot service does)
  wire_printer.py --demo events.json   print the events in a file, then exit
  wire_printer.py --demo events.json --out slip.bin   same, but to a file
"""
import argparse
import configparser
import http.client
import json
import logging
import os
import queue
import signal
import subprocess
import sys
import termios
import textwrap
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

W = 32
MAX_SLIP = 30          # after a long outage, print only the newest items
log = logging.getLogger("wire")
stopping = []          # filled by SIGTERM; the app finishes what it is printing, then exits


def read_version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return "unknown"


VERSION = read_version()


# ---------- layout ----------

ASCII_FOR = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
             "\u2014": "-", "\u2026": "...", "\u2192": "»", "\u00a0": " ", "\u20ac": "EUR"}


def clean(text):
    """Text the printer's CP437 character set can show, on one line."""
    out = []
    for ch in str(text).replace("\n", " "):
        ch = ASCII_FOR.get(ch, ch)
        try:
            ch.encode("cp437")
        except UnicodeEncodeError:
            ch = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode() or "?"
        out.append(ch)
    return "".join(c for c in "".join(out) if c >= " ")


class Slip:
    """A list of printable lines: (text, bold, wide, tall, reverse, align)."""

    def __init__(self):
        self.ops = []

    def line(self, text="", bold=False, wide=False, tall=False, rev=False, align="l"):
        room = W // 2 if wide else W
        self.ops.append((clean(text)[:room] if not rev else text[:room],
                         bold, wide, tall, rev, align))

    def lr(self, left, right, fill=" ", **kw):
        room = W // 2 if kw.get("wide") else W
        left, right = clean(left), clean(right)[:room]
        left = left[:max(0, room - len(right) - 1)]
        text = left + fill * (room - len(left) - len(right)) + right
        self.ops.append((text, kw.get("bold", False), kw.get("wide", False),
                         kw.get("tall", False), False, "l"))

    def wrap(self, text, **kw):
        for part in textwrap.wrap(clean(" ".join(str(text).split())), W):
            self.line(part, **kw)

    def bar(self, title, right=""):
        title, right = " " + clean(title), clean(right) + " "
        self.line(title.ljust(W - len(right)) + right, bold=True, rev=True)

    def image(self, rows, scale=6):
        """Rows of true/false squares, such as a QR code, centered on the 384-dot paper."""
        self.ops.append((rows, scale))

    def encode(self):
        """One bytes object per line, with the time to allow for printing it."""
        for op in self.ops:
            if len(op) == 2:
                yield from encode_image(*op)
                continue
            text, bold, wide, tall, rev, align = op
            mode = (8 if bold else 0) | (16 if tall else 0) | (32 if wide else 0)
            yield (b"\x1ba" + (b"\x01" if align == "c" else b"\x00")
                   + b"\x1b!" + bytes([mode])
                   + b"\x1dB" + (b"\x01" if rev else b"\x00")
                   + text.encode("cp437", "replace") + b"\n",
                   0.12 if tall else 0.08)


def encode_image(rows, scale):
    """The picture as one short strip per row of squares, centered on the paper.

    Tested on a ZJ-58: this way works. One tall double-size picture (mode 3) does not;
    the printer prints it as random characters.
    """
    dots = 384
    scale = min(scale, dots // len(rows[0]))
    pad = (dots - scale * len(rows[0])) // 2
    yield b"\x1ba\x00\x1b!\x00\x1dB\x00", 0
    for row in rows:
        bits = "0" * pad + "".join(("1" if on else "0") * scale for on in row)
        bits = bits.ljust(dots, "0")
        strip = bytes(int(bits[i:i + 8], 2) for i in range(0, dots, 8))
        yield b"\x1dv0\x00" + bytes([dots // 8, 0, scale, 0]) + strip * scale, 0.05
    # The ZJ-58 skips the line feed after the first text that follows a picture, which
    # would print two lines on top of each other. Give it blank lines to skip instead.
    yield b" \n \n", 0.2


def local(at):
    """An event's UTC time, in the Pi's own time zone."""
    stamp = at.replace("Z", "+0000")[:19] + "+0000"
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").astimezone()


# What each trigger means: the order's side, then the position before and after it is hit.
ORDERS = {"LONG ENTRY": ("BUY", "FLAT", "LONG"), "SHORT ENTRY": ("SELL", "FLAT", "SHORT"),
          "BUY STOP": ("BUY", "SHORT", "FLAT"), "SELL STOP": ("SELL", "LONG", "FLAT")}
TRADES = {("FLAT", "LONG"): "Bought to open", ("FLAT", "SHORT"): "Sold to open",
          ("LONG", "FLAT"): "Sold to exit", ("SHORT", "FLAT"): "Bought to cover"}


def show_position(s, ev, d):
    s.lr(title_of(ev), d["to"], bold=True, tall=True)
    trade = TRADES.get((d["from"], d["to"]))
    if trade and (d.get("price") or amount(d)):
        done = "%s %s" % (trade.split()[0], units(ev, d)) if amount(d) else trade
        s.lr(done, "@ " + price(d["price"], ev) if d.get("price") else "", bold=True)
    after = d.get("prior_days")
    s.lr("%s » %s" % (d["from"].lower(), d["to"]), "after %dd" % after if after else "")
    if d.get("entry_price"):
        s.lr("Entry was", "@ " + price(d["entry_price"], ev))
    if d.get("result_pct") is not None:
        s.lr("Result", "%+.2f%%" % float(d["result_pct"]))
    next_orders(s, ev, d)
    if d.get("changed_on") and d["changed_on"] != local(ev["at"]).strftime("%Y-%m-%d"):
        s.line("Changed on " + d["changed_on"])           # delayed copy for public access


def amount(d):
    """The quantity as text, such as "12", or nothing if the site didn't send one."""
    quantity = abs(float(d.get("quantity") or 0))
    return ("%.4f" % quantity).rstrip("0").rstrip(".") if quantity else ""


def units(ev, d):
    """The quantity with its unit: "12 contracts"."""
    unit = {"FUTURES": "contract", "EQUITIES": "share"}.get(ev.get("market"), "unit")
    return "%s %s%s" % (amount(d), unit, "" if amount(d) == "1" else "s")


def next_orders(s, ev, d):
    """The orders that now apply: the stop for a position, or both entries when flat."""
    for order in d.get("next") or []:
        s.lr("Next: " + order["trigger"].lower(), at_level(order, ev.get("symbol"), ev.get("market")))


def contract(item):
    """The contract month, such as "H7". An event may carry it beside its symbol or in its data."""
    return item.get("contract") or (item.get("data") or {}).get("contract")


def ticker(item):
    """The symbol, with the contract month for futures: "ES H7"."""
    symbol = item.get("symbol") or item["name"]
    return "%s %s" % (symbol, contract(item)) if contract(item) else symbol


def title_of(ev):
    """An event's name, led by the contract for futures: "KC H7 COFFEE"."""
    return "%s %s" % (ticker(ev), ev["name"]) if contract(ev) else ev["name"]


TREASURIES = ("TU", "FV", "TY", "US")
EIGHTHS = ("", "1", "2", "3", "+", "6", "7", "8")     # of a 32nd, as the exchange writes them


def bond(price):
    """A Treasury price in 32nds: 104.5 is "104-16" and 103.734375 is "103-23+".

    The site may already send 32nds with a last digit: 104-130 is "104-13", 104-295 "104-29+".
    """
    price = str(price)
    if "-" in price:
        if len(price.split("-")[1]) == 3 and price[-1] in "05":
            return price[:-1] + {"0": "", "5": "+"}[price[-1]]
        return price
    whole, eighths = divmod(int(round(float(price) * 256)), 256)
    return "%d-%02d%s" % (whole, eighths // 8, EIGHTHS[eighths % 8])


def price(value, item, market=None):
    """A price the way its market writes it."""
    market = market or item.get("market")
    if market == "EQUITIES":
        return "%.2f" % float(value)
    if market == "FUTURES" and item.get("symbol") in TREASURIES:
        return bond(value)
    return str(value)


def at_level(item, symbol, market):
    """The price, or nothing for printers with public access, which are not sent it."""
    level = item.get("level")
    return "@ " + price(level, {"symbol": symbol}, market) if level else ""


def in_n(distance):
    """A distance in N. Very close ones get a second decimal, so 0.03N isn't shown as 0.0N."""
    distance = float(distance)
    return ("%.2fN" if abs(distance) < 0.095 else "%.1fN") % distance


def gauge(distance):
    full = int(round(max(0.0, min(1.0, 1 - float(distance))) * 8))
    return "%s %s" % ("█" * full + "░" * (8 - full), in_n(distance))


def near_lines(s, item, d, market):
    """A market close to a trigger, in the button list."""
    s.lr(ticker(item), gauge(d["distance_n"]), bold=True)
    s.lr("  " + d["trigger"].capitalize(), at_level(d, item.get("symbol"), market))


def show_near(s, ev, d):
    """A live alert: the order first, then how close it is and what it would do."""
    side, before, after = ORDERS.get(d["trigger"].upper(), ("", "", ""))
    order = [side, amount(d), at_level(d, ev.get("symbol"), ev.get("market"))]
    s.lr(ticker(ev), " ".join(part for part in order if part), bold=True, tall=True)
    s.lr(d["trigger"].capitalize(), gauge(d["distance_n"]), bold=True)
    if after:
        s.lr("If hit", "%s » %s" % (before.lower(), after))
    if d.get("last"):
        s.lr("Last price", price(d["last"], ev))


def order_rows(s, items):
    """One line per order, closest first: "BUY  12 ES H7    7508.00   0.1N"."""
    wide = max([len(amount(i)) for i in items] + [0])
    for title, opens in (("TO OPEN A POSITION", True), ("TO EXIT A POSITION", False)):
        rows = [i for i in items if i["trigger"].upper().endswith("ENTRY") == opens]
        if rows:
            s.line(title, bold=True)
        for i in sorted(rows, key=lambda i: float(i["distance_n"])):
            side = ORDERS.get(i["trigger"].upper(), ("",))[0]
            level = price(i["level"], i) if i.get("level") else ""
            count = amount(i).rjust(wide) + " " if wide else ""
            s.lr("%-4s %s%s" % (side, count, ticker(i)), "%s %6s" % (level, in_n(i["distance_n"])))


def calendar(s, d):
    if d.get("calendar"):
        s.line("COMING UP", bold=True)
    for c in d.get("calendar") or []:
        s.line("%s %s" % (local(c["at"]).strftime("%a %H:%M"), c["event"]))


def show_orders(s, ev, d):
    """Before the open: every order that could be hit today."""
    items = d["items"]
    if items:
        order_rows(s, items)
    else:
        s.line("No orders are close today.")
    calendar(s, d)


def show_move(s, ev, d):
    up = d.get("direction") != "DOWN"
    s.lr(ticker(ev), "%s%.1fN" % ("+" if up else "-", float(d["move_n"])),
         bold=True, wide=True, tall=True)
    s.lr(ev["name"].capitalize(), "model " + d["position"])
    if d["position"] in ("LONG", "SHORT"):
        s.line("Moving with the position" if up == (d["position"] == "LONG")
               else "Moving AGAINST the position")
    if d.get("last"):
        s.lr("Last price", price(d["last"], ev))
    next_orders(s, ev, d)


def show_news(s, ev, d):
    s.wrap(d["headline"].upper(), bold=True, tall=d.get("level") == "FLASH")
    s.lr(d["source"], "")
    if d.get("why"):
        s.wrap(d["why"])
    for m in (d.get("markets") or [])[:3]:
        s.lr("  » " + ticker(m), "model " + m["position"])
        if m.get("trigger") and m.get("distance_n") is not None:
            s.lr("    " + m["trigger"].capitalize(), in_n(m["distance_n"]) + " away")


def show_daily(s, ev, d):
    if d.get("breadth"):
        s.line("TREND BREADTH", bold=True)
        for b in d["breadth"]:
            lng, sht, flat = b["long"], b["short"], b["flat"]
            pct = round(100.0 * (lng + sht) / max(1, lng + sht + flat))
            s.lr(b["market"].capitalize(), "%2dL %2dS %2dF  %3d%%" % (lng, sht, flat, pct), ".")
    if d.get("longest"):
        s.line("LONGEST TREND", bold=True)
        s.lr("%s %s" % (d["longest"]["name"].capitalize(), d["longest"]["position"]),
             "DAY %d" % d["longest"]["days"], ".")
    if d.get("correlations"):
        s.line("CORRELATION SHIFT vs S&P", bold=True)
        for c in d["correlations"]:
            s.lr(c["name"].capitalize(), "%.2f » %.2f" % (c["from"], c["to"]), ".")


def show_recap(s, ev, d):
    """The returns, what is new since the last recap and, after the close, the daily read."""
    s.lr(d["slot"], "As of " + local(d["as_of"]).strftime("%H:%M") if d.get("as_of") else "")
    for label, key in (("TODAY", "day_pct"), ((d.get("month") or "")[:3].upper() + " MTD", "mtd_pct")):
        if d.get(key) is not None:
            s.lr(label, "%+.2f%%" % float(d[key]), bold=True, wide=True, tall=True)
    s.line("NEW SINCE LAST RECAP", bold=True)
    for n in d.get("new") or []:
        s.lr(n["label"], n["value"], ".")
    if not d.get("new"):
        s.line("Nothing new")
    if d.get("near"):
        order_rows(s, d["near"])
    if d.get("most_active"):
        s.line("MOST ACTIVE", bold=True)
        s.lr(d["most_active"]["name"].capitalize(),
             "%.1fN" % float(d["most_active"]["move_n"]), ".")
    show_daily(s, ev, d)
    calendar(s, d)


KINDS = {
    "recap": ("TREND MINUTE", show_recap),
    "position_change": ("POSITION CHANGE", show_position),
    "near_trigger": ("NEAR A TRIGGER", show_near),
    "order_sheet": ("TODAY'S ORDERS", show_orders),
    "big_move": ("BIG MOVE", show_move),
    "news": ("NEWS WIRE", show_news),
    "daily_read": ("DAILY READ", show_daily),
}


def render(events, note=""):
    """One slip for a batch of events, grouped under a heading per type."""
    s = Slip()
    if note:
        s.line(note, align="c")
    last = None
    for ev in events:
        if ev.get("type") not in KINDS:
            continue
        title, show = KINDS[ev["type"]]
        d = ev.get("data") or {}
        if ev["type"] == "news" and d.get("level") == "FLASH":
            title = "*** FLASH ***"
        body = Slip()
        try:
            if ev["type"] == "near_trigger" and float(d["distance_n"]) <= 0.1:
                title = "ABOUT TO TRIGGER"
            when = local(ev["at"]).strftime("%m/%d %H:%M")
            show(body, ev, d)
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            log.warning("event %s is malformed, skipped: %r", ev.get("id"), err)
            continue
        if last is not None:
            s.line()
        if (title, when) != last:
            s.bar(title, when)
        s.ops += body.ops
        last = (title, when)
    return s


def render_near(items, now, as_of=None, within="0.5", missing=(), again="Tap again"):
    """The button slip: every market close to a trigger, closest first in each class.

    `missing` names the classes the site should have sent but hasn't loaded yet.
    """
    s = Slip()
    s.line("CLOSE TO TRIGGER", bold=True, wide=True, tall=True)
    s.lr(now.strftime("%a %d %b %Y").upper(), now.strftime("%H:%M"), bold=True)
    groups = {}
    order = ["FUTURES", "EQUITIES", "CRYPTO"]
    for market in as_of if isinstance(as_of, dict) else ():
        groups[market] = []                               # checked, even if nothing is close
    for market in missing:
        groups[market] = None                             # not checked, so don't say "none"
    for it in items:
        groups.setdefault(it["market"], []).append(it)
    for market in sorted(groups, key=lambda m: (order.index(m) if m in order else 9, m)):
        s.line()
        if groups[market] is None:
            s.bar(market)
            s.wrap("Not loaded yet. %s in 2 minutes." % again)
            continue
        s.bar(market, str(len(groups[market])))
        try:                                              # say so when prices aren't fresh
            priced = local(as_of[market])
            if now.timestamp() - priced.timestamp() > 3600:
                s.line("Prices from " + priced.strftime("%a %m/%d %H:%M"))
        except (KeyError, TypeError, ValueError, AttributeError):
            pass                                          # the site didn't say
        if not groups[market]:
            s.line("None within %sN" % within)
        for it in sorted(groups[market], key=lambda i: float(i["distance_n"])):
            near_lines(s, it, it, market)
    if not groups:
        s.line()
        s.line("Nothing is close right now.")
    return s


# ---------- printer ----------

def heat_setting(text):
    """The printer's heat command and how much longer to allow per line, from "7, 160, 2".

    The numbers are those of ESC 7: dots heated at once (in eights, less one), heating time
    and the rest between heats (both in 10 microseconds). Empty keeps the printer's own.
    """
    if not text.strip():
        return b"", 1
    try:
        dots, burn, rest = [int(n) for n in text.split(",")]
        if burn < 3:
            raise ValueError("the heating time is too short")
        # 80 is the usual time. A solid black line at 160 takes 0.23 s to heat, and the wait per
        # line must cover that, or a long slip overruns the printer's memory.
        return b"\x1b7" + bytes([dots, burn, rest]), max(1, (burn - 40) / 40)
    except ValueError as err:
        log.warning("the heat setting %r is ignored: %s", text, err)
        return b"", 1


class Printer:
    RESET = b"\x1b@\x1c.\x1bt\x00"                        # reset, no Chinese mode, CP437
    FINISH = b"\x1b!\x00\x1dB\x00\x1ba\x00\n\n\n"

    def __init__(self, path, baud=19200, heat=""):
        self.path, self.serial = path, path.startswith("/dev/")
        self.heat, self.slower = heat_setting(heat)
        self.fd = os.open(path, os.O_WRONLY | os.O_NOCTTY
                          | (0 if self.serial else os.O_CREAT | os.O_TRUNC), 0o644)
        if self.serial:
            speed = getattr(termios, "B%d" % baud)
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0            # raw input, output, local
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[4] = attrs[5] = speed
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)

    def write(self, data):
        while data:
            data = data[os.write(self.fd, data):]
        if self.serial:
            termios.tcdrain(self.fd)

    def print_slip(self, slip):
        if not slip.ops:
            return
        self.write(self.RESET)
        time.sleep(0.3 if self.serial else 0)
        if self.heat:                                     # every time: a reset may clear it
            self.write(self.heat)
            time.sleep(0.1 if self.serial else 0)
        for data, pause in slip.encode():
            self.write(data)
            time.sleep(pause * self.slower if self.serial else 0)
        self.write(self.FINISH)


# ---------- state ----------

class State:
    """The last printed ID, the newest items and the known markets, kept across restarts."""

    def __init__(self, path):
        self.lock = threading.Lock()                      # the phone page also calls missing()
        self.markets = self.saved_markets = {}            # name: when it went missing, or None
        self.path, self.cursor, self.recent, self.version = path, None, [], None
        self.told = None                                  # the update note that was printed
        try:
            with open(path) as f:
                saved = json.load(f)
            self.cursor, self.recent = int(saved["cursor"]), list(saved.get("recent", []))
            self.version = saved.get("version")           # the version that ran last
            self.told = saved.get("told")
            self.markets = self.saved_markets = dict(saved.get("markets") or {})
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as err:
            log.warning("state file is damaged, starting from now: %r", err)

    def missing(self, present):
        """Which markets this printer usually gets but the site just left out.

        A printer can be limited to some markets, and the site doesn't say which. So only a
        market that has been sent before counts, until it has been gone for a week.
        """
        with self.lock:
            now, known, gone = time.time(), dict(self.markets), []
            known.update((m, None) for m in present)
            for m in set(known) - set(present):
                known[m] = known[m] or now
                if now - known[m] > 7 * 86400:
                    del known[m]
                else:
                    gone.append(m)
            self.markets = known                          # the main loop saves it
        return gone

    def save(self):
        tmp, markets = self.path + ".tmp", self.markets
        with open(tmp, "w") as f:
            json.dump({"cursor": self.cursor, "recent": self.recent, "version": VERSION,
                       "told": self.told, "markets": markets}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.saved_markets = markets


# ---------- site ----------

class BadKey(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):          # never forward the key elsewhere
        return None


def get_json(url, key, **query):
    if not key:
        raise BadKey()
    if query:
        url += "?" + urllib.parse.urlencode(sorted(query.items()))
    req = urllib.request.Request(url, headers={"X-API-Key": key, "User-Agent": "wire-printer/" + VERSION})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        if err.code in (401, 403):
            raise BadKey()
        raise


def fetch(url, key, after):
    body = get_json(url, key, **({} if after is None else {"after": after, "limit": 50}))
    if not isinstance(body.get("events"), list) or not isinstance(body.get("cursor"), int):
        raise ValueError("unexpected response")
    return body


# ---------- button and light ----------

DIMMEST = 15          # percent power; the light is only ever off when the app has stopped


def power(now, checked=None, due=None):
    """Percent power for the light at a moment on the monotonic clock.

    While the site answers, it swells to full at each check, then fades to DIMMEST until the
    next one is due. It blinks, full to DIMMEST, when checks fail (due is None) or when a
    check is long overdue. Before the first check it stays at DIMMEST.
    """
    if checked is None:
        look = 0.0
    elif due is None or now > due + 90:
        look = 1.0 if now % 1 < 0.5 else 0.0
    else:
        left = max(0.0, min(1.0, (due - now) / max(0.1, due - checked)))
        look = left * min(1.0, (now - checked) / 0.8)     # a gentle swell, not a jump
    return DIMMEST + (100 - DIMMEST) * look ** 2.2        # eyes don't see power evenly


class Panel:
    """Tap the button for what is close to a trigger; hold it 3 seconds to shut down.

    The light counts down to the next check with the site; see power().
    """

    def __init__(self, button, led, jobs):
        self.gpio = None
        try:
            import RPi.GPIO as gpio
            gpio.setwarnings(False)
            gpio.setmode(gpio.BCM)
            gpio.setup(button, gpio.IN, pull_up_down=gpio.PUD_UP)
            gpio.setup(led, gpio.OUT)
        except Exception as err:                          # not a Pi, or no GPIO library
            log.warning("button and light are off: %r", err)
            return
        self.gpio, self.button, self.pin, self.jobs = gpio, button, led, jobs
        self.cycle, self.running = (), True               # (checked, due) after the first check
        self.fader = threading.Thread(target=self.fade, daemon=True)
        self.fader.start()
        threading.Thread(target=self.watch, daemon=True).start()

    def light(self, ok, wait):
        """A check just finished; the next is in `wait` seconds."""
        now = time.monotonic()
        self.cycle = (now, now + wait if ok else None)

    def fade(self):
        try:
            pwm = self.gpio.PWM(self.pin, 100)
            pwm.start(DIMMEST)
            while self.running:
                pwm.ChangeDutyCycle(power(time.monotonic(), *self.cycle))
                time.sleep(0.04)
            pwm.stop()
            self.gpio.output(self.pin, False)
        except Exception as err:                          # the printer matters more than its light
            log.warning("the light stopped: %r", err)

    def off(self):
        if self.gpio:
            self.running = False
            self.fader.join(1)

    def watch(self):
        while True:
            if self.gpio.input(self.button) == 0:
                down = time.monotonic()
                while self.gpio.input(self.button) == 0 and time.monotonic() - down < 3:
                    time.sleep(0.02)
                held = time.monotonic() - down
                if held >= 3:
                    self.jobs.put(("shutdown", None))
                    return
                if held > 0.05:
                    self.jobs.put(("near", None))
            time.sleep(0.05)


def button_held(pin):
    """True if the button is down at startup, which asks for setup."""
    try:
        import RPi.GPIO as gpio
        gpio.setwarnings(False)
        gpio.setmode(gpio.BCM)
        gpio.setup(pin, gpio.IN, pull_up_down=gpio.PUD_UP)
        time.sleep(0.1)
        return gpio.input(pin) == 0
    except Exception as err:                              # not a Pi, or no GPIO library
        log.warning("can't read the button: %r", err)
        return False


# ---------- main loop ----------

def update_note(path):
    """What the updater wants people to know, or None."""
    try:
        with open(path) as f:
            note = json.load(f)["note"]
        return str(note["text"]) if time.time() - note["since"] >= note["wait"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def pass_on_note(cfg, state, printer):
    """Print an update note once. It can print again only after the trouble has ended."""
    note = update_note(cfg["updates"])
    if note != state.told:
        if note:
            printer.print_slip(notice("ABOUT UPDATES", note))
        state.told = note
        if state.cursor is not None:
            state.save()


class Health:
    """A small file that tells the updater whether this version runs and reaches the site."""

    def __init__(self, path):
        self.path, self.last = path, None
        self.data = {"version": VERSION, "started": time.monotonic(), "ok": None}
        self.write(None)

    def write(self, ok):
        self.data["ok"] = ok
        if self.data == self.last:
            return
        try:
            with open(self.path + ".tmp", "w") as f:
                json.dump(self.data, f)
            os.replace(self.path + ".tmp", self.path)
            self.last = dict(self.data)
        except OSError as err:
            log.warning("can't write %s: %s", self.path, err)
            self.last = dict(self.data)


def notice(title, *lines):
    s = Slip()
    s.bar(title, datetime.now().strftime("%m/%d %H:%M"))
    for text in lines:
        s.wrap(text)
    return s


def poll(cfg, state, printer):
    """Fetch everything new, print it as one slip, then remember where we got to."""
    first, cursor, events = state.cursor is None, state.cursor, []
    while True:
        body = fetch(cfg["url"], cfg["api_key"], cursor)
        if first:                                         # new printer: start from now
            cursor = body["cursor"]
            break
        if body["events"] and body["cursor"] <= cursor:
            raise ValueError("cursor did not move forward")
        events += [e for e in body["events"] if e["id"] > cursor]
        cursor = body["cursor"]
        if not (body["events"] and body.get("has_more")):
            break
    if events:
        skipped = max(0, len(events) - MAX_SLIP)
        printer.print_slip(render(events[-MAX_SLIP:],
                                  "%d older items skipped" % skipped if skipped else ""))
        state.recent = (state.recent + events)[-20:]
        log.info("printed %d event(s), up to %s", len(events) - skipped, cursor)
    if cursor != state.cursor:
        state.cursor = cursor
        state.save()                                      # only after printing


def near_slip(cfg, state, again="Tap again"):
    """The list of what is close to a trigger, or None if the site can't give it."""
    try:
        body = get_json(cfg["near_url"], cfg["api_key"], within=cfg["near_within"])
        items, as_of, missing = body["items"], body.get("as_of"), ()
        if isinstance(as_of, dict):                       # it lists the markets that are loaded
            present = {i["market"] for i in items} | {m for m in as_of if as_of[m]}
            missing = set(state.missing(present)) | (set(as_of) - present)
        return render_near(items, datetime.now(), as_of, cfg["near_within"], missing, again)
    except (BadKey, OSError, ValueError, KeyError, TypeError, AttributeError,
            http.client.HTTPException) as err:
        log.warning("the list of near triggers failed: %r", err)
        return None


def run(cfg, printer, state, config_path=None):
    jobs = queue.Queue()
    page = None
    if cfg.getboolean("web_page"):
        import wire_page
        page = wire_page.Page(cfg.getint("web_port"), jobs, state,
                              lambda: render(state.recent[::-1]),
                              lambda: near_slip(cfg, state, "Reload this page"))
        page.has_key = bool(cfg["api_key"])
    panel = Panel(cfg.getint("button_pin"), cfg.getint("led_pin"), jobs)
    try:
        serve(cfg, printer, state, config_path, jobs, page, panel)
    finally:
        panel.off()


def serve(cfg, printer, state, config_path, jobs, page, panel):
    every = max(15, cfg.getint("poll_seconds"))
    health = Health(cfg["health"])
    updated = state.version and state.version != VERSION
    if state.version != VERSION and state.cursor is not None:
        state.save()                                      # so an update is announced, and only once
    printer.print_slip(notice("SYSTEM WIRE", ("Updated to version %s. " % VERSION if updated else "")
                              + "Printer is on. Tap the button for what is "
                              "close to a trigger. Hold it to shut down."))
    fails, told_key, told_ok, next_poll = 0, False, True, 0.0
    while not stopping:
        if time.monotonic() >= next_poll:
            wait = every
            try:
                poll(cfg, state, printer)
                fails, told_key, status = 0, False, "Connected to the site."
                if not told_ok:                           # the first check with a new key
                    printer.print_slip(notice("KEY WORKS", "The site accepted the new key."))
                    told_ok = True
            except BadKey:
                fails += 1
                wait, status = 600, "The key is missing or was refused."
                log.error("API key is missing or was refused")
                if not told_key:
                    printer.print_slip(notice("CHECK API KEY", "The key in /etc/wire-printer.ini is "
                                              "missing or was refused."))
                    told_key = True
            except (OSError, ValueError, KeyError, TypeError,
                    http.client.HTTPException) as err:    # network, HTTP or bad data
                fails += 1
                wait, status = min(600, every * 2 ** min(fails, 5)), "The site isn't answering."
                log.warning("poll failed (%d in a row): %s", fails, err)
            panel.light(fails == 0, wait)
            health.write(fails == 0)
            pass_on_note(cfg, state, printer)
            if state.markets != state.saved_markets and state.cursor is not None:
                state.save()
            if page:
                page.status, page.checked = status, datetime.now()
                page.about = "Version %s. %s" % (VERSION, update_note(cfg["updates"]) or "")
            next_poll = time.monotonic() + wait
        try:
            job, value = jobs.get(timeout=max(0.1, min(1, next_poll - time.monotonic())))
        except queue.Empty:
            continue
        if job == "near":
            printer.print_slip(near_slip(cfg, state) or notice(
                "NOT AVAILABLE", "Could not get the list from the site. Try again in a minute."))
        elif job == "code":
            printer.print_slip(notice("CODE FOR A NEW KEY", "Type this on the printer's page:",
                                      value, "If you didn't ask for it, ignore this slip."))
        elif job == "key":
            import wire_page
            wire_page.save_key(config_path, value)
            cfg["api_key"], page.has_key = value, True
            told_key, told_ok, next_poll = False, False, 0.0
        elif job == "shutdown":
            printer.print_slip(notice("SYSTEM WIRE", "Shutting down."))
            subprocess.call(["systemctl", "poweroff"])
            return


DEFAULTS = {"url": "https://40in20out.com/api/wire/events", "api_key": "",
            "near_url": "https://40in20out.com/api/wire/near", "near_within": "0.5", "poll_seconds": "30",
            "device": "/dev/serial0", "baud": "19200", "heat": "", "button_pin": "23", "led_pin": "18",
            "state": "/var/lib/wire-printer/state.json", "health": "/run/wire-printer.json",
            "updates": "/var/lib/wire-printer/update.json", "wifi_setup": "no",
            "web_page": "no", "web_port": "80", "auto_update": "yes"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="/etc/wire-printer.ini")
    ap.add_argument("--demo", metavar="FILE", help="print the events in a JSON file, then exit")
    ap.add_argument("--out", metavar="PATH", help="print to this path instead of the printer")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ini = configparser.ConfigParser(interpolation=None)
    ini.read_dict({"wire": DEFAULTS})
    ini.read(args.config)
    cfg = ini["wire"]
    printer = Printer(args.out or cfg["device"], cfg.getint("baud"), cfg["heat"])
    if args.demo:
        with open(args.demo, encoding="utf-8") as f:
            demo = json.load(f)
        printer.print_slip(render(demo["events"], "*** SAMPLE ***"))
        if demo.get("near"):
            printer.print_slip(render_near(demo["near"], datetime.now()))
        return
    if not (cfg["url"].startswith("https://") and cfg["near_url"].startswith("https://")):
        sys.exit("url and near_url must start with https://")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if cfg.getboolean("wifi_setup"):
        import wire_setup                                 # gift printers only
        wire_setup.ensure_online(printer, Slip, notice, args.config, bool(cfg["api_key"]),
                                 forced=button_held(cfg.getint("button_pin")))
        ini.read(args.config)                             # setup may have saved a key
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
    run(cfg, printer, State(cfg["state"]), args.config)


if __name__ == "__main__":
    main()
