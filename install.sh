#!/usr/bin/env bash
# Order-flow project installer.  Run as root:
#   curl -fsSL https://raw.githubusercontent.com/yagnesh2428/orderflow/main/install.sh | bash
#
# What it does (and does NOT do):
#   * creates its own Linux user "flow" with its own home /home/flow
#   * puts code in /home/flow/orderflow, data in /home/flow/data
#   * adds its own services, all named orderflow-*
#   * READS the desks' Dhan key + client ID (copies them) - never edits anything of nifty-desk/equity-desk
# Safe to run again later to update: settings and data are kept.
set -euo pipefail

REPO="https://github.com/yagnesh2428/orderflow.git"
U=flow
H=/home/$U
APP=$H/orderflow
PORT=8080

say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "Please run as root"; exit 1; }

say "1/7 Creating user '$U' (separate from 'desk')"
id $U >/dev/null 2>&1 || useradd -m -s /usr/sbin/nologin $U
install -d -o $U -g $U -m 700 $H/secrets
install -d -o $U -g $U -m 755 $H/data

say "2/7 Getting the code"
if [ -d $APP/.git ]; then
  sudo -u $U git -C $APP pull --ff-only
else
  sudo -u $U git clone --depth 1 $REPO $APP
fi

say "3/7 Python environment (own .venv, desks' environments untouched)"
[ -x $APP/.venv/bin/python ] || sudo -u $U python3 -m venv $APP/.venv
sudo -u $U $APP/.venv/bin/pip install -q --upgrade pip
sudo -u $U $APP/.venv/bin/pip install -q -r $APP/requirements.txt

say "4/7 Settings file"
ENVF=$APP/.env
if [ ! -f $ENVF ]; then
  CID=$(grep -h -E '^(DHAN_)?CLIENT_ID=' /home/desk/equity-desk/.env /home/desk/nifty-desk/.env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
  [ -n "$CID" ] || { echo "Could not find DHAN_CLIENT_ID in the desks' .env files"; exit 1; }
  while ss -ltn | grep -q ":$PORT "; do PORT=$((PORT+1)); done
  PW=$(python3 -c 'import secrets;print(secrets.token_urlsafe(9))')
  cat > $ENVF <<EOF
DHAN_CLIENT_ID=$CID
OF_HOME=$H
OF_TICKS_DIR=$H/data/ticks
OF_SYMBOLS=RELIANCE,TCS
OF_STOP=15:35
OF_PORT=$PORT
OF_USER=flow
OF_PASSWORD=$PW
EOF
  chown $U:$U $ENVF; chmod 600 $ENVF
fi
PORT=$(grep -E '^OF_PORT=' $ENVF | cut -d= -f2)

say "5/7 Copying the Dhan key (read-only copy, every 5 minutes)"
cat > /usr/local/bin/orderflow-copy-token <<'EOF'
#!/bin/sh
# Copies (never changes) the desks' Dhan token for the order-flow project.
for f in /home/desk/nifty-data/secrets/dhan_token.json /home/desk/equity-data/secrets/dhan_token.json; do
  if [ -s "$f" ]; then
    install -o flow -g flow -m 600 "$f" /home/flow/secrets/dhan_token.json.tmp &&
      mv /home/flow/secrets/dhan_token.json.tmp /home/flow/secrets/dhan_token.json
    exit 0
  fi
done
echo "no desk token file found" >&2; exit 1
EOF
chmod 755 /usr/local/bin/orderflow-copy-token
cat > /etc/systemd/system/orderflow-token-copy.service <<'EOF'
[Unit]
Description=Order-flow: copy Dhan token from desks (read-only)
[Service]
Type=oneshot
ExecStart=/usr/local/bin/orderflow-copy-token
EOF
cat > /etc/systemd/system/orderflow-token-copy.timer <<'EOF'
[Unit]
Description=Order-flow: refresh Dhan token copy every 5 minutes
[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
EOF

say "6/7 Services: recorder (09:05-15:35 IST, Mon-Fri) and chart viewer (always on)"
cat > /etc/systemd/system/orderflow-recorder.service <<EOF
[Unit]
Description=Order-flow: record RELIANCE/TCS live data
After=network-online.target
[Service]
Type=simple
User=$U
WorkingDirectory=$APP
EnvironmentFile=$ENVF
ExecStartPre=+/usr/local/bin/orderflow-copy-token
ExecStart=$APP/.venv/bin/python recorder.py
Restart=on-failure
RestartSec=120
RestartPreventExitStatus=2 3
# Always give way to nifty-desk / equity-desk:
Nice=10
IOSchedulingClass=idle
CPUQuota=60%
MemoryMax=700M
EOF
cat > /etc/systemd/system/orderflow-recorder.timer <<'EOF'
[Unit]
Description=Order-flow: start recorder on weekdays at 09:05 IST
[Timer]
OnCalendar=Mon..Fri 09:05 Asia/Kolkata
[Install]
WantedBy=timers.target
EOF
cat > /etc/systemd/system/orderflow-signals.service <<EOF
[Unit]
Description=Order-flow: Telegram paper signals
After=network-online.target
[Service]
Type=simple
User=$U
WorkingDirectory=$APP
EnvironmentFile=$ENVF
ExecStart=$APP/.venv/bin/python signals.py
Restart=on-failure
RestartSec=60
Nice=10
IOSchedulingClass=idle
CPUQuota=40%
MemoryMax=500M
EOF
cat > /etc/systemd/system/orderflow-signals.timer <<'EOF'
[Unit]
Description=Order-flow: start signals on weekdays at 09:10 IST
[Timer]
OnCalendar=Mon..Fri 09:10 Asia/Kolkata
[Install]
WantedBy=timers.target
EOF
cat > /etc/systemd/system/orderflow-viewer.service <<EOF
[Unit]
Description=Order-flow: chart viewer
After=network-online.target
[Service]
Type=simple
User=$U
WorkingDirectory=$APP
EnvironmentFile=$ENVF
ExecStart=/usr/bin/python3 orderflow_viewer.py
Restart=always
RestartSec=5
Nice=10
IOSchedulingClass=idle
CPUQuota=40%
MemoryMax=500M
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now orderflow-token-copy.timer orderflow-recorder.timer orderflow-signals.timer >/dev/null
systemctl enable orderflow-viewer.service >/dev/null
systemctl restart orderflow-viewer.service
/usr/local/bin/orderflow-copy-token || true

# If we are inside market hours right now, start recording straight away.
NOW=$(TZ=Asia/Kolkata date +%H%M); DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$NOW" -ge 0905 ] && [ "$NOW" -lt 1530 ]; then
  systemctl restart orderflow-recorder.service
  systemctl restart orderflow-signals.service
fi

say "7/7 Opening port $PORT for the charts"
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow $PORT/tcp >/dev/null && echo "firewall: port $PORT opened"
else
  echo "firewall (ufw) not active - nothing to change"
fi

IP=$(curl -fsS -4 --max-time 5 https://ifconfig.me 2>/dev/null || hostname -I | awk '{print $1}')
PW=$(grep -E '^OF_PASSWORD=' $ENVF | cut -d= -f2-)
printf '\n\033[1;32mDONE.\033[0m\n'
echo "Open on laptop or iPhone:  http://$IP:$PORT"
echo "Username: flow"
echo "Password: $PW"
echo
systemctl --no-pager --plain list-timers 'orderflow-*' | head -6
grep -q '^TG_TOKEN=' $ENVF && echo 'Telegram: connected' || echo 'Telegram: NOT connected yet - run the setup step'
systemctl is-active orderflow-viewer.service
