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


class FakePrinter:
    def __init__(self, seconds=0):
        self.slips, self.seconds = [], seconds

    def print_slip(self, slip):
        time.sleep(self.seconds)
        self.slips.append("\n".join(op[0] for op in slip.ops))


class Site(http.server.BaseHTTPRequestHandler):
    events = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        after = int(self.path.split("after=")[1].split("&")[0]) if "after=" in self.path else None
        new = [e for e in self.events if after is not None and e["id"] > after]
        body = json.dumps({"events": new, "cursor": max([e["id"] for e in self.events] + [after or 0]),
                           "has_more": False}).encode()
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
                                    url="http://127.0.0.1:%d/events" % self.server.server_port)})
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

    def test_treasury_prices(self):
        for price, text in ((104.5, "104-16"), ("103.734375", "103-23+"), ("104-130", "104-13"),
                            ("104-295", "104-29+"), ("101-186", "101-186")):
            self.assertEqual(w.bond(price), text)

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
        self.assertEqual(self.state().cursor, 3)          # and won't print again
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
            json.dump({"cursor": 3, "recent": SAMPLE["events"]}, f)      # from before 1.0.0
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
                         (w.VERSION, 3, SAMPLE["events"]))


if __name__ == "__main__":
    unittest.main()
