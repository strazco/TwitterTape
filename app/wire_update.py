#!/usr/bin/env python3
"""Installs new releases of the printer app. Python 3.5+, run as root by a daily timer.

A release is twittertape.zip plus twittertape.zip.sig on GitHub. Nothing in the zip is opened
until its signature matches the public key that was put on this printer when it was set up.
The previous version stays in place, and comes back if the new one doesn't start or can't
reach the site. The settings file, with the printer's key, is only ever read.
"""
import configparser
import fcntl
import io
import json
import logging
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

URL = "https://github.com/strazco/TwitterTape/releases/latest/download/twittertape.zip"
BASE = "/opt/wire-printer"                    # releases/1.2.3/, current -> releases/1.2.3
PUBLIC_KEY = BASE + "/release.pub"
CONFIG = "/etc/wire-printer.ini"
HEALTH = "/run/wire-printer.json"
STATE = "/var/lib/wire-printer/update.json"
SERVICE = "wire-printer"
MAX_BYTES = 2 * 1000 * 1000
TRIES = 3                                     # a release that fails this often is skipped
WEEK = 7 * 86400
PATIENCE, STEADY = 240, 60                    # seconds to become healthy, and to stay up

NAME = re.compile(r"(VERSION|[a-z_]+\.(py|json))\Z")
NEEDED = {"VERSION", "wire_printer.py", "wire_page.py", "wire_update.py", "sample_events.json"}
log = logging.getLogger("wire.update")


class Refused(Exception):
    """The release can't be trusted or used."""


def number(version):
    if not re.match(r"\d{1,6}\.\d{1,6}\.\d{1,6}\Z", version):
        raise Refused("not a version number: %r" % version[:40])
    return tuple(int(n) for n in version.split("."))


# ---------- get a release and check it ----------

def download(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": "wire-printer"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise Refused("the download is too big")
    return data


def verify(data, signature):
    """Raise Refused unless the signature was made with the private half of PUBLIC_KEY."""
    with tempfile.TemporaryDirectory() as d:
        zip_path, sig_path = os.path.join(d, "zip"), os.path.join(d, "sig")
        for path, content in ((zip_path, data), (sig_path, signature)):
            with open(path, "wb") as f:
                f.write(content)
        done = subprocess.run(["openssl", "dgst", "-sha256", "-verify", PUBLIC_KEY,
                               "-signature", sig_path, zip_path],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if done.returncode != 0:
        raise Refused("the signature doesn't match")


def unpack(data):
    """The files of a verified release, as {name: bytes}."""
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_BYTES:
            raise Refused("the release is too big")
        for info in z.infolist():
            if not NAME.match(info.filename):
                raise Refused("unexpected file: %r" % info.filename[:80])
            files[info.filename] = z.read(info)
    if NEEDED - set(files):
        raise Refused("missing files: " + ", ".join(sorted(NEEDED - set(files))))
    return files


def stage(files, version):
    """Write the files beside the running version and try them out there."""
    releases = os.path.join(BASE, "releases")
    tmp = tempfile.mkdtemp(prefix=".new-", dir=releases)
    try:
        os.chmod(tmp, 0o755)
        for name, content in files.items():
            with open(os.path.join(tmp, name), "wb") as f:
                f.write(content)
            os.chmod(os.path.join(tmp, name), 0o644)
        for name in files:
            if name.endswith(".py"):
                py_compile.compile(os.path.join(tmp, name), cfile=os.path.join(tmp, ".check"),
                                   doraise=True)
        os.remove(os.path.join(tmp, ".check"))
        # Lay out the sample slips with this Pi's own Python, into a file instead of the printer.
        out = os.path.join(tmp, ".slip")
        subprocess.run([sys.executable, "-B", os.path.join(tmp, "wire_printer.py"), "--demo",
                        os.path.join(tmp, "sample_events.json"), "--out", out],
                       check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.getsize(out) < 100:
            raise Refused("the sample slip came out empty")
        os.remove(out)
        home = os.path.join(releases, version)
        shutil.rmtree(home, ignore_errors=True)           # left over from a failed try
        os.rename(tmp, home)
    except (py_compile.PyCompileError, subprocess.SubprocessError) as err:
        shutil.rmtree(tmp, ignore_errors=True)
        raise Refused("it doesn't work with this Python: %s" % type(err).__name__)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


# ---------- switch versions ----------

def current():
    return os.path.basename(os.readlink(os.path.join(BASE, "current")))


def switch(version):
    """Point `current` at a version in one step, so a power cut can't leave a mix."""
    link = os.path.join(BASE, ".current")
    if os.path.lexists(link):
        os.remove(link)
    os.symlink(os.path.join("releases", version), link)
    os.sync()                                             # the files must be on the card first
    os.replace(link, os.path.join(BASE, "current"))
    os.sync()


def systemctl(*args):
    return subprocess.call(["systemctl"] + list(args), timeout=300)


def restart():
    """The app finishes the slip it is printing before it stops."""
    systemctl("restart", SERVICE)


def load(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(state):
    with open(STATE + ".tmp", "w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(STATE + ".tmp", STATE)


def tell(text, wait=0):
    """Leave a note that the app prints once and shows on its page, or clear it with None.

    With `wait`, the app stays quiet until the same trouble has lasted that many seconds.
    """
    state = load(STATE)
    note = state.pop("note", None) or {}
    if text:
        since = note["since"] if note.get("text") == text else time.time()
        state["note"] = {"text": text, "since": since, "wait": wait}
    if text or note:
        save(state)


def works(version, need_site):
    """Wait until a version has been up for a while and, if needed, has reached the site."""
    end, started, since = time.monotonic() + PATIENCE, None, 0
    while time.monotonic() < end:
        time.sleep(min(2, STEADY / 4))
        health, now = load(HEALTH), time.monotonic()
        if health.get("version") != version:
            continue
        if health.get("started") != started:              # it (re)started
            started, since = health.get("started"), now
        up = systemctl("is-active", "--quiet", SERVICE) == 0
        if up and now - since >= STEADY and (health.get("ok") or not need_site):
            return True
    return False


def settle(state):
    """Finish a switch: keep the new version if it works, else bring the old one back.

    Also runs after a power cut in the middle of an update.
    """
    new, old, need_site = (state["pending"][k] for k in ("new", "old", "need_site"))
    if current() == new and works(new, need_site):
        log.info("version %s is running", new)
        state.pop("failed", None)
        state.pop("note", None)
    else:
        log.error("version %s didn't work, going back to %s", new, old)
        failed = state.setdefault("failed", {})
        failed[new] = failed.get(new, 0) + 1
        state["note"] = {"text": "Version %s didn't work here, so version %s is still running."
                         % (new, old), "since": time.time(), "wait": 0}
        if current() != old:
            switch(old)
            restart()
    del state["pending"]
    save(state)
    keep = {current(), old}
    for name in os.listdir(os.path.join(BASE, "releases")):
        if name not in keep:
            shutil.rmtree(os.path.join(BASE, "releases", name), ignore_errors=True)


def update():
    state = load(STATE)
    if state.get("pending"):
        settle(state)
        return
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(CONFIG)
    if not ini.getboolean("wire", "auto_update", fallback=True):
        log.info("auto_update is off")
        tell(None)
        return
    try:
        data = download(URL, MAX_BYTES)
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
        log.info("nothing has been released yet")
        return
    verify(data, download(URL + ".sig", 10000))
    files = unpack(data)
    version, old = files["VERSION"].decode("ascii", "replace").strip(), current()
    if number(version) <= number(old):                    # never go back to an older release
        log.info("version %s is up to date", old)
        tell(None)
        return
    if state.get("failed", {}).get(version, 0) >= TRIES:
        log.info("skipping version %s, which failed %d times", version, TRIES)
        return
    log.info("updating from %s to %s", old, version)
    stage(files, version)
    # If the site can't be reached now, that isn't the new version's fault.
    state["pending"] = {"new": version, "old": old, "need_site": load(HEALTH).get("ok") is True}
    save(state)
    switch(version)
    restart()
    settle(state)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with open(STATE + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            update()
        except (Refused, zipfile.BadZipFile) as err:
            tell("An update was refused because it failed a safety check. The printer keeps "
                 "working on version %s." % current())
            sys.exit("Refused the release: %s" % err)
        except OSError as err:                            # offline, or GitHub isn't trusted
            tell("The printer hasn't been able to look for updates for a week. It keeps working "
                 "on version %s." % current(), WEEK)
            sys.exit("Could not check for updates: %s" % err)


if __name__ == "__main__":
    main()
