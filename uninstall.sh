#!/usr/bin/env bash
# Removes the order-flow project's services. Leaves the desks untouched.
# Data in /home/flow is kept unless you add --delete-data.
set -eu
[ "$(id -u)" = 0 ] || { echo "Please run as root"; exit 1; }
for u in orderflow-signals.timer orderflow-signals.service orderflow-viewer.service orderflow-recorder.timer orderflow-recorder.service orderflow-token-copy.timer orderflow-token-copy.service; do
  systemctl disable --now "$u" 2>/dev/null || true
  rm -f "/etc/systemd/system/$u"
done
rm -f /usr/local/bin/orderflow-copy-token
systemctl daemon-reload
if [ "${1:-}" = "--delete-data" ]; then userdel -r flow 2>/dev/null || true; echo "flow user and data deleted"; fi
echo "Order-flow services removed."
