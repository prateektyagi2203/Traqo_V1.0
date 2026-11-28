#!/usr/bin/env bash
# One-time EC2 setup for Traqo (Ubuntu 22.04/24.04). Run as a sudo-capable user.
set -euo pipefail
sudo timedatectl set-timezone Asia/Kolkata
sudo apt-get update && sudo apt-get install -y python3-venv python3-pip git sqlite3 awscli
sudo mkdir -p /opt/traqo && sudo chown "$USER" /opt/traqo
git clone https://github.com/prateektyagi2203/Traqo_V1.0.git /opt/traqo
cd /opt/traqo
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
touch .env && chmod 600 .env
echo "Next: copy paper_trades/, rag_documents_v2/, models/, feedback/ from your PC (see README.md),"
echo "fill .env, then: crontab deploy/aws/traqo.crontab"
