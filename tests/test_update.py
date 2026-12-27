"""Updates, with a stand-in site, service manager and app. Run: python3 -m unittest discover tests"""
import functools
import http.server
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import wire_update as u  # noqa: E402

# Stands in for wire_printer.py: --demo writes a slip, otherwise it reports its health.
APP = """import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
if "--demo" in sys.argv:
    open(sys.argv[-1], "wb").write(b"x" * 200); sys.exit()
%s
json.dump({"version": open(here + "/VERSION").read().strip(), "started": time.monotonic(), "ok": %s},
          open(%r, "w"))
time.sleep(600)
"""


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class Updates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.mkdtemp()
        for name in ("good", "other"):
            pem = os.path.join(cls.keys, name)
            subprocess.check_call(["openssl", "genrsa", "-out", pem, "2048"], stderr=subprocess.DEVNULL)
            subprocess.check_call(["openssl", "rsa", "-in", pem, "-pubout", "-out", pem + ".pub"],
                                  stderr=subprocess.DEVNULL)

    def setUp(self):
        d = self.dir = tempfile.mkdtemp()
        for sub in ("base/releases", "site"):
            os.makedirs(os.path.join(d, sub))
        u.BASE, u.STATE, u.HEALTH = d + "/base", d + "/update.json", d + "/health.json"
        u.CONFIG, u.PUBLIC_KEY = d + "/printer.ini", self.keys + "/good.pub"
        u.PATIENCE, u.STEADY = 3, 0.6
        self.settings = "[wire]\napi_key = made-up-key\n"
        with open(u.CONFIG, "w") as f:
            f.write(self.settings)
        self.app, self.restarts = None, 0
        u.systemctl = self.systemctl
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Quiet, directory=d + "/site"))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        u.URL = "http://127.0.0.1:%d/twittertape.zip" % self.server.server_port
        self.install("1.0.0")
        self.systemctl("restart")
        time.sleep(0.4)

    def tearDown(self):
        self.stop()
        self.server.shutdown()
        self.server.server_close()
        with open(u.CONFIG) as f:
            self.assertEqual(f.read(), self.settings)     # never touched

    def stop(self):
        if self.app and self.app.poll() is None:
            self.app.send_signal(signal.SIGKILL)
        if self.app:
            self.app.wait()

    def systemctl(self, *args):
        if args[0] == "is-active":
            return 0 if self.app.poll() is None else 3
        self.stop()
        self.restarts += 1
        self.app = subprocess.Popen([sys.executable, u.BASE + "/current/wire_printer.py"],
                                    stderr=subprocess.DEVNULL)
        return 0

    def files(self, version, ok=True, before="", **extra):
        got = {"VERSION": version + "\n", "wire_printer.py": APP % (before, ok, u.HEALTH),
               "wire_page.py": "", "wire_update.py": "", "sample_events.json": "{}"}
        got.update(extra)
        return got

    def install(self, version, **kw):
        home = u.BASE + "/releases/" + version
        os.makedirs(home)
        for name, text in self.files(version, **kw).items():
            with open(os.path.join(home, name), "w") as f:
                f.write(text)
        u.switch(version)

    def publish(self, files, key="good"):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            for name, text in files.items():
                z.writestr(name, text)
        path = self.dir + "/site/twittertape.zip"
        with open(path, "wb") as f:
            f.write(data.getvalue())
        subprocess.check_call(["openssl", "dgst", "-sha256", "-sign", os.path.join(self.keys, key),
                               "-out", path + ".sig", path])
        return path

    def refused(self, why):
        with self.assertRaisesRegex(u.Refused, why):
            u.update()
        self.assertEqual((u.current(), self.restarts), ("1.0.0", 1))      # nothing happened

    def test_good_release(self):
        self.publish(self.files("1.1.0"))
        u.update()
        self.assertEqual(u.current(), "1.1.0")
        self.assertEqual(sorted(os.listdir(u.BASE + "/releases")), ["1.0.0", "1.1.0"])
        u.update()                                        # the same release again
        self.assertEqual(self.restarts, 2)

    def test_changed_after_signing(self):
        path = self.publish(self.files("1.1.0"))
        with open(path, "ab") as f:
            f.write(b"x")
        self.refused("signature")

    def test_signed_with_another_key(self):
        self.publish(self.files("1.1.0"), key="other")
        self.refused("signature")

    def note(self):
        with self.assertRaises(SystemExit):
            u.main()
        self.assertEqual((u.current(), self.restarts), ("1.0.0", 1))
        return u.load(u.STATE)["note"]

    def test_notes_about_trouble(self):
        self.publish(self.files("1.1.0"), key="other")
        self.assertEqual(self.note()["wait"], 0)
        self.server.shutdown()
        self.server.server_close()                        # offline from here
        first = self.note()
        self.assertEqual(first["wait"], u.WEEK)
        self.assertEqual(self.note(), first)              # the week counts from the first time

    def test_note_clears_when_updates_work(self):
        u.tell("Trouble.")
        self.publish(self.files("1.0.0"))
        u.update()
        self.assertNotIn("note", u.load(u.STATE))

    def test_no_release_or_no_signature(self):
        u.update()
        self.assertNotIn("note", u.load(u.STATE))
        os.remove(self.publish(self.files("1.1.0")) + ".sig")
        with self.assertRaises(OSError):
            u.update()
        self.assertEqual((u.current(), self.restarts), ("1.0.0", 1))

    def test_older_release_is_ignored(self):
        self.publish(self.files("0.9.9"))
        u.update()
        self.assertEqual((u.current(), self.restarts), ("1.0.0", 1))

    def test_bad_contents(self):
        for files, why in ((self.files("1.1.0", **{"../evil.py": ""}), "unexpected file"),
                           (self.files("latest"), "version number"),
                           (self.files("1.1.0", **{"wire_page.py": "def ("}), "this Python")):
            self.publish(files)
            self.refused(why)
        files = self.files("1.1.0")
        del files["wire_page.py"]
        self.publish(files)
        self.refused("missing files")

    def test_crash_goes_back_and_gives_up_after_three(self):
        self.publish(self.files("1.1.0", before="sys.exit(1)"))
        for n in (1, 2, 3):
            u.update()
            self.assertEqual((u.current(), u.load(u.STATE)["failed"]), ("1.0.0", {"1.1.0": n}))
            self.assertIsNone(self.app.poll())            # the old version runs again
            self.assertIn("1.1.0 didn't work", u.load(u.STATE)["note"]["text"])
            time.sleep(0.4)
        u.update()
        self.assertEqual(self.restarts, 7)                # not tried a fourth time
        self.publish(self.files("1.1.1"))
        u.update()
        self.assertEqual(u.current(), "1.1.1")

    def test_cannot_reach_the_site(self):
        self.publish(self.files("1.1.0", ok=False))
        u.update()
        self.assertEqual(u.current(), "1.0.0")

    def test_site_was_already_down(self):
        with open(u.HEALTH) as f:
            health = json.load(f)
        with open(u.HEALTH, "w") as f:
            json.dump(dict(health, ok=False), f)
        self.publish(self.files("1.1.0", ok=False))
        u.update()
        self.assertEqual(u.current(), "1.1.0")

    def test_power_cut_during_an_update(self):
        for ok, stays in ((False, "1.0.0"), (True, "1.2.0")):
            version = "1.2.0" if ok else "1.1.0"
            self.install(version, ok=ok)
            u.save({"pending": {"new": version, "old": "1.0.0", "need_site": True}})
            self.systemctl("restart")     # what booting does
            u.update()
            self.assertEqual(u.current(), stays)
            self.assertNotIn("pending", u.load(u.STATE))

    def test_power_cut_before_the_switch(self):
        u.save({"pending": {"new": "1.1.0", "old": "1.0.0", "need_site": True}})
        u.update()
        self.assertEqual((u.current(), self.restarts), ("1.0.0", 1))

    def test_turned_off(self):
        self.settings += "auto_update = no\n"
        with open(u.CONFIG, "w") as f:
            f.write(self.settings)
        self.publish(self.files("1.1.0"))
        u.update()
        self.assertEqual(u.current(), "1.0.0")


if __name__ == "__main__":
    unittest.main()
