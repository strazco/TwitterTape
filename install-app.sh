#!/bin/bash
# Used by install.sh and prepare-gift.sh. Puts the app in place and sets up updates.
set -euo pipefail
cd "$(dirname "$0")"
APP=/opt/wire-printer
VERSION=$(cat app/VERSION)
NETWORK=${1:-online}

install -d "$APP/releases/$VERSION" /var/lib/wire-printer
install -m 644 app/* "$APP/releases/$VERSION/"
ln -sfn "releases/$VERSION" "$APP/.current"
sync
mv -T "$APP/.current" "$APP/current"

cat > /etc/systemd/system/wire-printer.service <<UNIT
[Unit]
Description=System Wire printer
$([ "$NETWORK" = online ] && printf 'Wants=network-online.target\nAfter=network-online.target' || echo 'After=NetworkManager.service')

[Service]
ExecStart=/usr/bin/python3 $APP/current/wire_printer.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/wire-update.service <<UNIT
[Unit]
Description=Update the System Wire printer

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -B $APP/current/wire_update.py
UNIT

cat > /etc/systemd/system/wire-update.timer <<UNIT
[Unit]
Description=Look for a System Wire printer update every day

[Timer]
OnCalendar=*-*-* 16:15
RandomizedDelaySec=20min
OnBootSec=10min

[Install]
WantedBy=timers.target
UNIT

# The key that releases must be signed with. Once set, it is never replaced without asking.
if [ -e release.pub ] && [ ! -e "$APP/release.pub" ]; then
    install -m 644 release.pub "$APP/release.pub"
elif [ -e release.pub ] && ! cmp -s release.pub "$APP/release.pub"; then
    echo "WARNING: release.pub here differs from the one on this printer. The old one was kept."
fi
systemctl daemon-reload
systemctl enable wire-printer
if [ -e "$APP/release.pub" ]; then
    systemctl enable --now wire-update.timer
else
    echo "There is no release.pub yet, so automatic updates are off."
fi
