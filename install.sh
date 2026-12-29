#!/bin/bash
# Installs or updates Docker Container Updater for Pi on this Pi. Run it with: sudo ./install.sh
# It keeps existing settings, updates no containers, and does not turn on the daily run.
set -euo pipefail
cd "$(dirname "$0")"
fail() { echo "Not installed: $1" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run it with sudo: sudo ./install.sh"
[ "$(dpkg --print-architecture 2>/dev/null)" = arm64 ] || fail "this needs a 64-bit Raspberry Pi OS (arm64)."
for c in systemctl python3 docker tar zstd runuser; do
  command -v "$c" >/dev/null || fail "$c is missing. See Requirements in INSTRUCTIONS.md."
done
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || fail "this needs Python 3.11 or newer."
docker compose version >/dev/null 2>&1 || fail "the Docker Compose plugin is missing ('docker compose version' must work)."
[ "$(systemctl is-active docker-updater.service)" != activating ] || fail "an update is running. Try again when it is done."

install -d -m 755 /opt/docker-updater
install -d -m 700 /etc/docker-updater
install -m 755 docker_updater.py /opt/docker-updater/docker_updater.py
[ -e /etc/docker-updater/config.json ] || install -m 600 config.json /etc/docker-updater/config.json
install -m 644 systemd/docker-updater.service systemd/docker-updater-recover.service systemd/docker-updater.timer /etc/systemd/system/
ln -sfn /opt/docker-updater/docker_updater.py /usr/local/sbin/docker-updater
systemctl daemon-reload
systemctl enable -q docker-updater-recover.service

echo "Installed. No containers were changed."
echo "Settings: /etc/docker-updater/config.json"
echo "Next:     sudo docker-updater check"
