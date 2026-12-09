# !scan bot: setup

The daily alerts keep running on GitHub Actions. This adds a Discord bot that answers `!scan` any time.
It must stay online, so it runs on a free always-on server (or your PC as a fallback).

## 1. Create the Discord bot (5 min)
1. Go to https://discord.com/developers/applications and click **New Application**. Name it (e.g. "Stock Scanner").
2. Open **Bot** on the left:
   - Click **Reset Token**, then **Copy**. Keep it somewhere private. **Never paste it in chat or commit it.**
   - Turn on **Message Content Intent** and click Save.
3. Open **OAuth2 → URL Generator**: tick scope **bot**, then permissions **Send Messages**, **Embed Links**, **Read Message History**.
   Open the generated URL and add the bot to your server.

## 2a. Free always-on server (recommended)
Both options are $0 forever if you stay inside the free tier, but **both ask for a card to verify your identity**.

**Oracle Cloud Always Free** (most generous):
1. Sign up at https://www.oracle.com/cloud/free/ and pick a home region near you.
2. **Compute → Instances → Create instance**. Image: **Ubuntu 24.04**. Shape: **VM.Standard.E2.1.Micro** or **Ampere A1** (both "Always Free eligible").
3. Download the SSH key it offers, create, then connect: `ssh -i key.pem ubuntu@<public-ip>`

**Google Cloud free e2-micro** (alternative):
1. Sign up at https://cloud.google.com/free.
2. **Compute Engine → Create instance**: region **us-central1 / us-east1 / us-west1**, machine **e2-micro**, boot disk **Ubuntu**, **Standard persistent disk** up to 30 GB.
3. Click **SSH** next to the instance to open a terminal.

Then on the server:
```
sudo apt-get update && sudo apt-get install -y git gh
gh auth login                            # choose GitHub.com > HTTPS > "Login with a web browser", enter the code it shows
gh repo clone mahgoubmohanad508-glitch/stock-alert-bot && cd stock-alert-bot
cp .env.example .env && nano .env        # paste your bot token after DISCORD_BOT_TOKEN=, save with Ctrl+O, exit Ctrl+X
bash deploy/install.sh
```
It now runs 24/7 and restarts by itself. Useful commands: `sudo systemctl restart scan-bot@$USER`, `journalctl -u scan-bot@$USER -f` (logs).
To update after changes: `git pull && sudo systemctl restart scan-bot@$USER`.

## 2b. Fallback: run on your PC
```
pip install -r requirements.txt
python discord_bot.py
```
Add `DISCORD_BOT_TOKEN=...` to `.env` first. The bot is online only while this window is open.

## Commands
- `!scan` scans everything in `config.json`
- `!scan TSLA BTC-USD` scans specific symbols

Not financial advice.
