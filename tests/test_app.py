"""The printer app against a stand-in site. All data is made up."""
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app")
sys.path.insert(0, APP)
import wire_printer as w  # noqa: E402

with open(os.path.join(APP, "sample_events.json")) as f:
    SAMPLE = json.load(f)
LAST = SAMPLE["events"][-1]["id"]


class FakePrinter:
    def __init__(self, seconds=0):
        self.slips, self.seconds = [], seconds

    def print_slip(self, slip):
        time.sleep(self.seconds)
        self.slips.append("\n".join(op[0] for op in slip.ops))


class Site(http.server.BaseHTTPRequestHandler):
    events, near = [], {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        after = int(self.path.split("after=")[1].split("&")[0]) if "after=" in self.path else None
        new = [e for e in self.events if after is not None and e["id"] > after]
        body = json.dumps({"events": new, "cursor": max([e["id"] for e in self.events] + [after or 0]),
                           "has_more": False}).encode()
        if self.path.startswith("/near"):
            body = json.dumps(self.near).encode()
        self.send_response(200 if self.headers.get("X-API-Key") == "made-up-key" else 401)
        self.end_headers()
        self.wfile.write(body)


class App(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        Site.events = []
        ini = w.configparser.ConfigParser(interpolation=None)
        ini.read_dict({"wire": dict(w.DEFAULTS, api_key="made-up-key", health=self.dir + "/health",
                                    updates=self.dir + "/updates",
                                    url="http://127.0.0.1:%d/events" % self.server.server_port,
                                    near_url="http://127.0.0.1:%d/near" % self.server.server_port)})
        self.cfg = ini["wire"]
        del w.stopping[:]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def state(self):
        return w.State(self.dir + "/state.json")

    def test_prints_each_event_once(self):
        state, printer = self.state(), FakePrinter()
        w.poll(self.cfg, state, printer)
        Site.events = SAMPLE["events"]
        w.poll(self.cfg, state, printer)
        w.poll(self.cfg, self.state(), printer)           # after a restart
        self.assertEqual(len(printer.slips), 1)
        for text in ("*** FLASH ***", "ZZ H0 SAMPLE MARKET", "» ZZ "):
            self.assertIn(text, printer.slips[0])

    def test_lines_fit_the_paper(self):
        near = w.render_near(SAMPLE["near"], w.datetime.now(), {"CRYPTO": "2030-01-02T16:44:00Z"})
        for op in w.render(SAMPLE["events"]).ops + near.ops:
            self.assertLessEqual(len(op[0]), 16 if op[2] else 32)
        text = "\n".join(op[0] for op in near.ops)
        for part in ("ZZ H0", "@ 1234.50", "@ 100.00", "None within 0.5N"):
            self.assertIn(part, text)

    def slip(self, kind, data, **event):
        """The printed lines of one event."""
        ev = dict({"id": 1, "at": "2030-01-02T16:42:00Z", "type": kind, "symbol": "ZZ", "contract": "H0",
                   "name": "SAMPLE MARKET", "market": "FUTURES", "data": data}, **event)
        ops = w.render([ev]).ops
        for op in ops:
            self.assertLessEqual(len(op[0]), 16 if op[2] else 32)
        return [" ".join(op[0].split()) for op in ops]

    def test_near_alert_leads_with_the_order(self):
        for trigger, order, result in (
                ("LONG ENTRY", "BUY", "flat » LONG"), ("SHORT ENTRY", "SELL", "flat » SHORT"),
                ("BUY STOP", "BUY", "short » FLAT"), ("SELL STOP", "SELL", "long » FLAT")):
            lines = self.slip("near_trigger", {"trigger": trigger, "distance_n": 0.2, "level": "104-295",
                                               "last": "104-160"}, symbol="US")
            self.assertTrue(lines[0].startswith("NEAR A TRIGGER"))
            self.assertEqual(lines[1], "US H0 %s @ 104-29+" % order)
            self.assertEqual(lines[3:], ["If hit " + result, "Last price 104-16"])

    def test_near_alert_from_a_site_that_sends_less(self):
        lines = self.slip("near_trigger", {"trigger": "SOMETHING NEW", "distance_n": 0.03})
        self.assertTrue(lines[0].startswith("ABOUT TO TRIGGER"))
        self.assertEqual(lines[1], "ZZ H0")
        self.assertTrue(lines[2].endswith("0.03N"))

    def test_position_change(self):
        data = {"from": "LONG", "to": "FLAT", "prior_days": 6, "changed_on": "2030-01-02"}
        self.assertEqual(self.slip("position_change", data)[1:],
                         ["ZZ H0 SAMPLE MARKET FLAT", "long » FLAT after 6d"])
        data.update(changed_on="2029-12-26", price="99.5", result_pct=-1.234,
                    next=[{"trigger": "LONG ENTRY", "level": "120.5"}, {"trigger": "SHORT ENTRY"}])
        self.assertEqual(self.slip("position_change", data)[2:],
                         ["Sold to exit @ 99.5", "long » FLAT after 6d", "Result -1.23%",
                          "Next: long entry @ 120.5", "Next: short entry", "Changed on 2029-12-26"])

    def test_trade_shows_quantity_and_price(self):
        for before, after, market, quantity, text in (
                ("FLAT", "LONG", "FUTURES", 12, "Bought 12 contracts @ 99.50"),
                ("LONG", "FLAT", "FUTURES", 1, "Sold 1 contract @ 99.50"),
                ("FLAT", "SHORT", "EQUITIES", -1250, "Sold 1250 shares @ 99.50"),
                ("SHORT", "FLAT", "CRYPTO", "0.250", "Bought 0.25 units @ 99.50"),
                ("LONG", "FLAT", "FUTURES", 0, "Sold to exit @ 99.50"),
                ("LONG", "FLAT", "FUTURES", None, "Sold to exit @ 99.50")):
            lines = self.slip("position_change", {"from": before, "to": after, "quantity": quantity,
                                                  "price": "99.50"}, market=market)
            self.assertEqual(lines[2], text)
        lines = self.slip("position_change", {"from": "LONG", "to": "FLAT", "quantity": 100,
                                              "entry_price": "90.25"})
        self.assertEqual(lines[2:], ["Sold 100 contracts", "long » FLAT", "Entry was @ 90.25"])

    def test_orders_show_quantity(self):
        data = {"trigger": "BUY STOP", "distance_n": 0.2, "level": "7508.00", "quantity": 12}
        self.assertEqual(self.slip("near_trigger", data)[1], "ZZ H0 BUY 12 @ 7508.00")
        items = [dict(SAMPLE["near"][0], quantity=5), dict(SAMPLE["near"][1], quantity=250),
                 dict(SAMPLE["near"][1], symbol="BTCUSD", market="CRYPTO", level="123456.78")]
        lines = self.slip("order_sheet", {"items": items})
        for text in ("BUY 250 SMPL 100.00 0.3N", "BUY BTCUSD 123456.78 0.3N", "SELL 5 ZZ H0 1234.50 0.1N"):
            self.assertIn(text, lines)

    def test_big_move_says_which_way(self):
        for direction, position, text in (("UP", "LONG", "with"), ("DOWN", "SHORT", "with"),
                                          ("UP", "SHORT", "AGAINST"), ("DOWN", "LONG", "AGAINST")):
            lines = self.slip("big_move", {"move_n": 2.1, "direction": direction, "position": position})
            self.assertEqual(lines[3], "Moving %s the position" % text)
        self.assertEqual(len(self.slip("big_move", {"move_n": 2, "position": "FLAT"})), 3)

    def test_order_sheet(self):
        items = [dict(SAMPLE["near"][0], distance_n=0.4), dict(SAMPLE["near"][0], symbol="YY"),
                 SAMPLE["near"][1]]
        lines = self.slip("order_sheet", {"items": items})
        self.assertEqual(lines[1:], ["TO OPEN A POSITION", "BUY SMPL 100.00 0.3N", "TO EXIT A POSITION",
                                     "SELL YY H0 1234.50 0.1N", "SELL ZZ H0 1234.50 0.4N"])
        self.assertIn("No orders are close today.", self.slip("order_sheet", {"items": []}))

    def test_treasury_prices(self):
        for price, text in ((104.5, "104-16"), ("103.734375", "103-23+"), ("104-130", "104-13"),
                            ("104-295", "104-29+"), ("101-186", "101-186")):
            self.assertEqual(w.bond(price), text)

    def test_heat_is_sent_after_every_reset(self):
        for heat, command in (("7, 160, 2", b"\x1b7\x07\xa0\x02"), ("", b""), ("dark", b""),
                              ("7, 160", b""), ("7, 300, 2", b""), ("7, 0, 2", b"")):
            path = self.dir + "/slip.bin"
            printer = w.Printer(path, heat=heat)
            for _ in range(2):
                printer.print_slip(w.notice("TEST", "Line"))
            os.close(printer.fd)
            with open(path, "rb") as f:
                sent = f.read()
            self.assertEqual(sent.count(printer.RESET + command), 2)
            self.assertEqual(sent.count(b"\x1b7"), 2 if command else 0)
            self.assertEqual(printer.slower, 3 if command else 1)

    def test_light_is_never_off_while_running(self):
        for cycle in ((), (100, 130), (100, None)):
            levels = [w.power(100 + t / 20, *cycle) for t in range(4000)]
            self.assertGreaterEqual(min(levels), 10)
        self.assertGreater(w.power(101, 100, 130), 85)

    def run_app(self, printer):
        app = threading.Thread(target=w.run, args=(self.cfg, printer, self.state()))
        app.start()
        return app

    def health(self):
        with open(self.dir + "/health") as f:
            return json.load(f)

    def test_health_and_a_clean_stop(self):
        state = self.state()
        state.cursor = 0
        state.save()
        Site.events = SAMPLE["events"]
        printer = FakePrinter(seconds=1)
        app = self.run_app(printer)
        time.sleep(1.4)                                   # it is printing the events now
        w.stopping.append(True)
        app.join(5)
        self.assertFalse(app.is_alive())
        self.assertEqual(len(printer.slips), 2)           # the slip was finished
        self.assertEqual(self.state().cursor, LAST)          # and won't print again
        self.assertEqual((self.health()["ok"], self.health()["version"]), (True, w.VERSION))

    def test_health_with_a_bad_key(self):
        self.cfg["api_key"] = "wrong"
        app = self.run_app(FakePrinter())
        time.sleep(0.5)
        w.stopping.append(True)
        app.join(5)
        self.assertIs(self.health()["ok"], False)

    def test_update_note_prints_once(self):
        state, printer = self.state(), FakePrinter()
        state.cursor = 0
        for age, wait, slips in ((0, 0, 1), (0, 0, 1), (None, 0, 1), (0, 100, 1), (200, 100, 2),
                                 (300, 100, 2)):
            note = {} if age is None else {"note": {"text": "Trouble.", "since": time.time() - age,
                                                    "wait": wait}}
            with open(self.dir + "/updates", "w") as f:
                json.dump(note, f)
            w.pass_on_note(self.cfg, state, printer)
            state = self.state()                          # a restart doesn't repeat it
            self.assertEqual(len(printer.slips), slips)

    def test_says_it_was_updated_once(self):
        with open(self.dir + "/state.json", "w") as f:
            json.dump({"cursor": 0, "recent": [], "version": "0.0.1"}, f)
        for expected in (True, False):
            printer = FakePrinter()
            app = self.run_app(printer)
            time.sleep(0.5)
            w.stopping.append(True)
            app.join(5)
            del w.stopping[:]
            self.assertEqual("Updated to" in printer.slips[0], expected)

    def test_version_is_saved_without_new_events(self):
        with open(self.dir + "/state.json", "w") as f:
            json.dump({"cursor": LAST, "recent": SAMPLE["events"]}, f)      # from before 1.0.0
        Site.events = SAMPLE["events"]                    # all printed already
        printer = FakePrinter()
        app = self.run_app(printer)
        time.sleep(0.5)
        w.stopping.append(True)
        app.join(5)
        self.assertEqual(len(printer.slips), 1)
        self.assertNotIn("Updated to", printer.slips[0])
        state = self.state()
        self.assertEqual((state.version, state.cursor, state.recent),
                         (w.VERSION, LAST, SAMPLE["events"]))

    def near(self, state, *loaded, **kw):
        """The button slip when the site has loaded these markets, with one future close."""
        Site.near = {"items": [i for i in SAMPLE["near"] if i["market"] == "FUTURES"],
                     "as_of": {m: "2030-01-02T16:44:00Z" for m in loaded}}
        return "\n".join(op[0] for op in w.near_slip(self.cfg, state, **kw).ops)

    def test_market_that_is_not_loaded_yet(self):
        state = self.state()
        state.cursor = 0
        full = self.near(state, "FUTURES", "EQUITIES", "CRYPTO")
        self.assertEqual((full.count("None within 0.5N"), full.count("Not loaded")), (2, 0))
        state.save()
        state = self.state()                              # it remembers after a restart
        short = self.near(state, "FUTURES", "CRYPTO")
        self.assertIn(" EQUITIES".ljust(32) + "\nNot loaded yet. Tap again in 2\nminutes.", short)
        self.assertEqual((short.count("None within 0.5N"), short.count("Not loaded")), (1, 1))
        self.assertIn("ZZ H0", short)
        self.assertIn("Reload this page", self.near(state, "FUTURES", again="Reload this page"))
        self.assertNotIn("Not loaded", self.near(state, "FUTURES", "EQUITIES", "CRYPTO"))

    def test_printer_limited_to_futures(self):
        state = self.state()
        for _ in range(2):
            slip = self.near(state, "FUTURES")
            for text in ("Not loaded", "EQUITIES", "CRYPTO"):
                self.assertNotIn(text, slip)

    def test_market_gone_for_a_week_is_forgotten(self):
        state = self.state()
        state.markets = {"FUTURES": None, "EQUITIES": time.time() - 8 * 86400,
                         "CRYPTO": time.time() - 6 * 86400}
        slip = self.near(state, "FUTURES")
        self.assertNotIn("EQUITIES", slip)
        self.assertIn("CRYPTO", slip)

    def test_market_sent_without_a_time(self):
        state = self.state()
        self.near(state, "FUTURES")
        Site.near["as_of"]["EQUITIES"] = None
        text = "\n".join(op[0] for op in w.near_slip(self.cfg, state).ops)
        self.assertIn("Not loaded yet", text)
        self.assertNotIn("None within", text)

    def test_known_markets_are_saved_by_the_main_loop(self):
        state = self.state()
        self.near(state, "FUTURES", "EQUITIES")
        app = threading.Thread(target=w.run, args=(self.cfg, FakePrinter(), state))
        app.start()
        time.sleep(0.5)
        w.stopping.append(True)
        app.join(5)
        self.assertEqual(set(self.state().markets), {"FUTURES", "EQUITIES"})


if __name__ == "__main__":
    unittest.main()
