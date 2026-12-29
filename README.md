# TwitterTape

A receipt printer that prints trend-following signals and market headlines from
[40in20out.com](https://40in20out.com) as they happen. It runs on a Raspberry Pi with a
58 mm serial thermal printer, such as the ZJ-58.

It needs a printer key from 40in20out.com. The app holds no signals or keys of its own.

## Inspiration

This project began with Adafruit's
[Internet of Things Printer for Raspberry Pi](https://learn.adafruit.com/pi-thermal-printer) by
Phillip Burgess. The guide's wiring, with the button on GPIO 23 and the light on GPIO 18, is still
used here. The code is new and contains none of Adafruit's.

## What it does

- **Prints new events:** position changes, prices close to a trigger, big moves, headlines,
  recaps and a morning list of the day's orders. It asks the site every 30 seconds and prints
  each event once. Alerts lead with the order, such as `BUY 5 @ 100.00`, and what it would change.
- **Button:** tap it for everything close to a trigger. Hold it for 3 seconds to shut down. If the
  site hasn't loaded a market that this printer usually gets, the slip says so.
- **Light:** it swells at each check with the site, then fades until the next one. Blinking means
  the checks are failing. Off means the app isn't running.
- **Phone page:** open `http://` and the Pi's address on your home network to see recent items or
  change the key. Changing the key needs a code that the printer prints.
- **Updates itself:** see below.

## Hardware

| Part | Connection |
| --- | --- |
| Printer | `/dev/serial0`, 19200 baud |
| Button | GPIO 23 to ground |
| Light | GPIO 18, with a resistor |

Adafruit no longer stocks its [thermal printer](https://www.adafruit.com/products/597).
[SparkFun's](https://www.sparkfun.com/products/14970) lists the same paper size, TTL serial
connection and 19200 baud, but it hasn't been tested with this app. Check that it's in stock.

You can change these in `/etc/wire-printer.ini` with `device`, `baud`, `button_pin` and `led_pin`.

If slips print too faint, set `heat` there to three numbers, such as `heat = 7, 160, 2`: dots heated
at once (in eights, less one), heating time and rest time (both in units of 10 microseconds). These
are the values of the printer's `ESC 7` command. More heat needs a stronger power supply and prints
more slowly. Without this setting, the printer keeps its own.

## Install

On a Raspberry Pi that is already online:

    git clone https://github.com/strazco/TwitterTape.git
    cd TwitterTape
    sudo bash install.sh

Then add your printer key, either on the phone page or in `/etc/wire-printer.ini`. If you edit the
file, run `sudo systemctl restart wire-printer` afterwards.

The app needs Python 3.5 or newer and no extra packages. `RPi.GPIO` is used for the button and
light if it is installed.

To set up a printer as a gift, with Wi-Fi setup by phone, use a new SD card with Raspberry Pi OS 12
or newer and follow the steps at the top of `prepare-gift.sh`. This has been tested only against
simulated Wi-Fi so far.

## Updates

Once a day the printer looks for a new release here. It installs one only if:

1. it is a published release, not a draft, a pre-release or just a commit;
2. it is signed with the release key, whose public half was put on the printer at setup;
3. its version is newer than the one running;
4. it lays out a sample slip correctly on that Pi.

If the new version doesn't start, or can't reach the site when the old one could, the old version
comes back. After three failed tries that release is skipped. Your settings and key are never
changed. An update waits for the slip being printed to finish.

Releases are signed with RSA and SHA-256, which older Raspberry Pi systems can check too. If a
release is refused, doesn't work, or can't be looked for during a whole week, the printer keeps
running its current version, prints one slip about it, and shows it on the phone page.

To turn updates off, add `auto_update = no` to `/etc/wire-printer.ini`. To look for one now, run
`sudo systemctl start wire-update`. To see what happened, run `journalctl -u wire-update`.

## Making a release

This is for the owner of the release key.

1. Once only: run `bash tools/make-key.sh ~/twittertape-release.pem`, then commit `release.pub`.
   Back up the private key and its passphrase. Without them, no printer can be updated by itself.
2. Raise the number in `app/VERSION` and commit.
3. Run `bash tools/make-release.sh ~/twittertape-release.pem` and follow the two steps it prints.

On Windows, run these in Git Bash.

An update replaces only the files in `app/`. Changes to the install scripts or system services need
`sudo bash install.sh` on each printer.

## Tests

    python3 -m unittest discover tests

## License

There is no license yet, so all rights are reserved. You can read the code, but please ask before
reusing it.
