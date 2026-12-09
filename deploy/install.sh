#!/usr/bin/env bash
# Run on the server from inside the repo folder:  bash deploy/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."
sudo apt-get update -y && sudo apt-get install -y python3-venv python3-pip
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
if ! grep -q '^DISCORD_BOT_TOKEN=.\+' .env 2>/dev/null; then
  echo "Put your bot token in .env first:  cp .env.example .env && nano .env"; exit 1
fi
chmod 600 .env
sudo cp deploy/scan-bot@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now "scan-bot@$USER"
sleep 3; systemctl --no-pager status "scan-bot@$USER" | head -5
echo "Done. Type !scan in your Discord channel."
