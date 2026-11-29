#!/usr/bin/env bash
# One-shot setup for a new FMlink station computer: system packages, the
# ota_sim checkout next to fmlink, the web interface's venv, PTT permission,
# station.env, and (optionally) a systemd user service - GettingStarted.md's
# steps 1-4, 7 and 9 (5 and 6 need the radio connected, so they're left to
# you). See GettingStarted.md (at the top of the fmlink repo) for what each
# step does and how to do it by hand instead. Safe to re-run (e.g. after a git pull) - it skips anything
# already done.
#
# Verified 2026-11-07 re-run on two already-set-up stations (K0MDT-1,
# K0MDT-2/hampi): every step correctly detected its prior work and
# skipped, and the running station was undisturbed.
#
#   ./install.sh
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "== 1. System packages =="
sudo apt-get update
sudo apt-get install -y python3-venv python3-numpy python3-scipy python3-serial alsa-utils git

echo
echo "== 2. ota_sim, next to fmlink =="
FMLINK_DIR="$(dirname "$SCRIPT_DIR")"      # this script is fmlink/web/install.sh
OTA_SIM_DIR="$(dirname "$FMLINK_DIR")/ota_sim"
if [ -d "$OTA_SIM_DIR" ]; then
    echo "ota_sim: already at $OTA_SIM_DIR"
else
    git clone https://github.com/md-thomas/ota_sim.git "$OTA_SIM_DIR"
fi

echo
echo "== 3. Python venv =="
if [ -x .venv/bin/python3 ]; then
    echo "venv already set up"
else
    python3 -m venv --system-site-packages .venv
fi
.venv/bin/pip install -e '.[test]'

echo
echo "== 4. PTT permission =="
# Set up for every interface type, so a different one can be plugged in
# later: the AIOC/Digirig serial port is dialout's, and the TOADs' CM108
# GPIO (/dev/hidraw*) gets plugdev access from a udev rule that matches
# only its USB ID.
NEEDS_RELOGIN=0
for group in dialout plugdev; do
    if groups "$USER" | grep -qw "$group"; then
        echo "already in $group"
    else
        sudo usermod -aG "$group" "$USER"
        NEEDS_RELOGIN=1
    fi
done
TOADS_RULE_FILE=/etc/udev/rules.d/70-toads-ptt.rules
TOADS_RULE='SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0d8c", ATTRS{idProduct}=="0012", MODE="0660", GROUP="plugdev"'
if [ -f "$TOADS_RULE_FILE" ] && grep -qxF "$TOADS_RULE" "$TOADS_RULE_FILE"; then
    echo "TOADs PTT udev rule already installed"
else
    echo "$TOADS_RULE" | sudo tee "$TOADS_RULE_FILE" > /dev/null
    sudo udevadm control --reload
    sudo udevadm trigger --subsystem-match=hidraw
    echo "Installed the TOADs PTT udev rule: $TOADS_RULE_FILE"
fi

echo
echo "== 7. station.env =="
CALLSIGN_RE='^[A-Za-z0-9/.-]{1,9}$'
if [ -f station.env ]; then
    echo "station.env already exists - leaving it alone"
elif [ -t 0 ]; then
    read -rp "This station's callsign (e.g. K0MDT-1): " STATION_ID
    while ! [[ "$STATION_ID" =~ $CALLSIGN_RE ]]; do
        echo "up to 9 characters: A-Z, 0-9, /, -, . only"
        read -rp "This station's callsign (e.g. K0MDT-1): " STATION_ID
    done
    read -rp "The other station's callsign, --dst (e.g. K0MDT-2): " DST_ID
    while ! [[ "$DST_ID" =~ $CALLSIGN_RE ]]; do
        echo "up to 9 characters: A-Z, 0-9, /, -, . only"
        read -rp "The other station's callsign, --dst (e.g. K0MDT-2): " DST_ID
    done
    cat > station.env <<EOF
RUN_ARGS=(
    --station-id ${STATION_ID^^}
    --dst ${DST_ID^^}
    --radio
    --tx-level 0.6
)
EOF
    echo "Wrote station.env for ${STATION_ID^^} <-> ${DST_ID^^}."
else
    cp station.env.example station.env
    echo "Not an interactive shell - copied station.env.example to station.env." \
         "Edit its RUN_ARGS before running."
fi

echo
echo "== 9. systemd user service (optional) =="
SERVICE_FILE="$HOME/.config/systemd/user/fmlink-station.service"
SERVICE_INSTALLED=0
if [ -f "$SERVICE_FILE" ]; then
    echo "already installed: $SERVICE_FILE"
    SERVICE_INSTALLED=1
elif [ -t 0 ]; then
    read -rp "Start this station on boot/login and restart it if it crashes (systemd --user)? [Y/n] " ANSWER
    if [[ ! "$ANSWER" =~ ^[Nn] ]]; then
        mkdir -p "$HOME/.config/systemd/user"
        sed "s#%INSTALL_DIR%#$SCRIPT_DIR#" systemd/fmlink-station.service.example > "$SERVICE_FILE"
        systemctl --user daemon-reload
        systemctl --user enable --now fmlink-station.service
        loginctl enable-linger "$USER" 2>/dev/null \
            || echo "loginctl enable-linger failed - the service needs you logged in until this is run (as root, or check polkit)"
        echo "Installed, enabled and started: systemctl --user status fmlink-station"
        SERVICE_INSTALLED=1
    fi
else
    echo "Not an interactive shell - skipped. See GettingStarted.md's systemd step to set it up."
fi

echo
echo "================================================================"
echo "Setup done."
[ "$NEEDS_RELOGIN" = 1 ] && echo "- Log out and back in for the new groups (PTT permission) to take effect."
echo "- Check the radio interface is found and keys (GettingStarted.md step 5):"
echo "    $FMLINK_DIR/radio_stations.py"
echo "- Set the receive level (step 6): $FMLINK_DIR/level_meter.py"
if [ "$SERVICE_INSTALLED" = 1 ]; then
    echo "- Review station.env, then: systemctl --user restart fmlink-station"
else
    echo "- Review station.env, then run the station: ./run.sh"
fi
