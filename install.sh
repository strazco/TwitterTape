#!/bin/bash
# Installs the printer app on a Raspberry Pi that is already online, and starts it at boot.
#   sudo bash install.sh
# Running it again installs this copy's version. Settings in /etc/wire-printer.ini are kept.
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }

[ -e /etc/wire-printer.ini ] || install -m 600 wire-printer.ini /etc/wire-printer.ini
# The phone page, for devices on the home network.
grep -q '^web_page' /etc/wire-printer.ini || printf 'web_page = yes\n' >> /etc/wire-printer.ini
bash install-app.sh online
systemctl restart wire-printer
echo "Installed. Check it with: systemctl status wire-printer"
