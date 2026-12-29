#!/bin/bash
# Removes Docker Container Updater for Pi. Run it with: sudo ./uninstall.sh
# It leaves your containers, your backups and your settings in place.
set -euo pipefail
fail() { echo "Not removed: $1" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run it with sudo: sudo ./uninstall.sh"
[ "$(systemctl is-active docker-updater.service)" != activating ] || fail "an update is running. Try again when it is done."
if grep -q '"in_progress"' /var/lib/docker-updater/state.json 2>/dev/null; then
  fail "an update was cut short. Run 'sudo docker-updater recover' first."
fi

systemctl disable -q --now docker-updater.timer docker-updater-recover.service 2>/dev/null || true
rm -f /etc/systemd/system/docker-updater.service /etc/systemd/system/docker-updater-recover.service /etc/systemd/system/docker-updater.timer
rm -f /usr/local/sbin/docker-updater
rm -rf /opt/docker-updater
systemctl daemon-reload

echo "Removed. Still on this Pi, delete them yourself if you no longer need them:"
echo "  /etc/docker-updater          settings and alert token"
echo "  /var/backups/docker-updater  backups of your containers' data"
echo "  /var/lib/docker-updater      logs of failed updates"
