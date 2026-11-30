#!/usr/bin/env bash
# Install Traqo on a shared Lightsail box (Ubuntu 24.04). Run from /opt/traqo as the ubuntu user.
# Idempotent: safe to re-run after copying a new build. Does NOT touch the host timezone.
set -euo pipefail
cd /opt/traqo
D=deploy/lightsail

command -v sqlite3 >/dev/null && python3 -c 'import ensurepip' 2>/dev/null \
  || { sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv sqlite3; }

[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r $D/requirements-server.txt

mkdir -p paper_trades exports backups market_cache
[ -f .env ] || { touch .env; }
chmod 600 .env

sudo cp $D/traqo-slot@.service $D/traqo-api.service $D/traqo-export.service $D/traqo-backup.service $D/traqo-weekly.service \
  $D/traqo-manual.service $D/traqo-manual.path $D/traqo-exitwatch.service $D/traqo-morning.service /etc/systemd/system/
chmod +x $D/manual-slot.sh

# One timer per slot; times are IST regardless of the host clock (UTC).
timer() {  # name unit "OnCalendar" description
  sudo tee /etc/systemd/system/$1.timer >/dev/null <<EOF
[Unit]
Description=$4

[Timer]
OnCalendar=$3
Unit=$2
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF
}
for s in 09:20 12:45 13:45 14:45 15:10; do
  timer "traqo-slot-${s/:/}" "traqo-slot@$s.service" "Mon..Fri $s:00 Asia/Kolkata" "Traqo slot $s IST"
done
timer traqo-export traqo-export.service "Mon..Fri 17:45:00 Asia/Kolkata" "Traqo Excel export 17:45 IST"
timer traqo-backup traqo-backup.service "Mon..Fri 18:00:00 Asia/Kolkata" "Traqo DB backup 18:00 IST"
timer traqo-weekly traqo-weekly.service "Fri 18:30:00 Asia/Kolkata" "Traqo weekly report Fri 18:30 IST"
timer traqo-morning traqo-morning.service "Mon..Fri 09:00,02,04,06,08,10,12,14,16,18:00 Asia/Kolkata" "Traqo morning login/ready nudge 09:00-09:18 IST"
sudo systemctl daemon-reload
sudo systemctl enable --now traqo-api.service traqo-exitwatch.service traqo-manual.path traqo-export.timer traqo-backup.timer traqo-weekly.timer traqo-morning.timer \
  $(for s in 09:20 12:45 13:45 14:45 15:10; do echo "traqo-slot-${s/:/}.timer"; done)
sudo systemctl restart traqo-api.service traqo-exitwatch.service
systemctl list-timers 'traqo-*' --no-pager
