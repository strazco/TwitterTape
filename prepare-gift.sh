#!/bin/bash
# Turns a Raspberry Pi with a fresh Raspberry Pi OS into a gift printer.
#   sudo bash prepare-gift.sh install US   install everything, then reboot
#   sudo bash prepare-gift.sh test         print a sample slip
#   sudo bash prepare-gift.sh seal         forget your Wi-Fi, turn SSH off, shut down
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" = 0 ] || { echo "Run this with sudo."; exit 1; }
INI=/etc/wire-printer.ini
APP=/opt/wire-printer/current

case "${1:-}" in
install)
    COUNTRY=${2:-}
    [[ $COUNTRY =~ ^[A-Z]{2}$ ]] || { echo "Add the recipient's two-letter country, such as US."; exit 1; }
    systemctl is-active --quiet NetworkManager || {
        echo "This needs Raspberry Pi OS 12 or newer. Use a freshly written SD card."; exit 1; }
    [ -e /sys/class/net/wlan0 ] || { echo "This Pi has no Wi-Fi."; exit 1; }

    apt-get update
    apt-get install -y python3-qrcode unattended-upgrades
    python3 -c "import RPi.GPIO" 2>/dev/null || apt-get install -y python3-rpi-lgpio

    raspi-config nonint do_wifi_country "$COUNTRY"
    raspi-config nonint do_serial_cons 1        # stop the login prompt using the printer's port
    raspi-config nonint do_serial_hw 0          # and turn the port on
    PORT=/dev/serial0
    if grep -q "Raspberry Pi 5" /proc/device-tree/model; then PORT=/dev/ttyAMA0; fi

    install -d /etc/NetworkManager/dnsmasq-shared.d
    bash install-app.sh offline                 # it may start before there is a network
    # On the setup Wi-Fi, every address leads to the setup page.
    echo "address=/#/10.42.0.1" > /etc/NetworkManager/dnsmasq-shared.d/wire-setup.conf

    if [ ! -e "$INI" ]; then
        install -m 600 wire-printer.ini "$INI"
        printf 'wifi_setup = yes\ndevice = %s\n' "$PORT" >> "$INI"
        read -rsp "Paste this printer's own key (nothing shows), or press Enter to let the recipient type it: " KEY
        echo
        if [ -n "$KEY" ]; then
            printf '%s' "$KEY" | python3 -c "import sys; sys.path.insert(0, '$APP'); import wire_setup as w
key = sys.stdin.read().strip()
w.KEY_OK.match(key) or sys.exit('That key has characters it should not. Remove $INI and run this again.')
w.save_key('$INI', key)"
        fi
    fi

    echo "Installed. Reboot, then run: sudo bash prepare-gift.sh test"
    ;;
test)
    systemctl stop wire-printer
    python3 "$APP/wire_printer.py" --demo "$APP/sample_events.json"
    systemctl start wire-printer
    echo "If two slips came out, run: sudo bash prepare-gift.sh seal"
    ;;
seal)
    systemctl is-enabled --quiet wire-printer || { echo "Run the install step first."; exit 1; }
    read -rp "This forgets your Wi-Fi, turns SSH off and shuts down. Type yes to go on: " OK
    [ "$OK" = yes ] || exit 1
    systemctl stop wire-printer
    rm -f /var/lib/wire-printer/state.json
    systemctl disable ssh
    # Last, because it cuts a Wi-Fi SSH session off.
    nohup bash -c 'nmcli -t -f UUID,TYPE connection show | grep ":802-11-wireless$" | cut -d: -f1 |
        while read -r id; do nmcli connection delete "$id"; done; sync; poweroff' >/dev/null 2>&1 &
    echo "Sealed. When the green light stops, unplug it. It's ready to give."
    ;;
*)
    sed -n '2,5p' "$0"; exit 1;;
esac
