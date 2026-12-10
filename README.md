# Discord stock & crypto alert bot

Posts BUY / SELL alerts to a Discord channel when simple technical signals fire.

> **Not financial advice.** These are mechanical indicator signals. They are wrong often. Do your own research.

## Forex clock strategy (current mode)
Every weekday evening (21:00 UTC) the "Forex clock plan" workflow posts the next day's trades to Discord:
- **BUY USDJPY** 9:30 to 9:55 Tokyo and **SELL USDJPY** 9:55 to 10:30 Tokyo, on settlement days (5th, 10th, 15th, 20th, 25th, 30th, or the Friday before one that falls on a weekend)
- **SELL EURUSD** 9:00 to 13:00 London, every weekday

Each trade has a stop (0.5% for the yen trades, 1% for the euro trade), no take-profit, and closes at its time.
A safety switch skips a trade while its recent paper results are negative. Set your balance,
size and time zone in `config.json` under `fx_clock`. The independent backtest is
`research/fx_clock_backtest.py` (workflow "Forex clock strategy backtest").

The stock and crypto alerts below are paused (their schedule is commented out in `alerts.yml`).

## How it works
- **Data:** Yahoo Finance via `yfinance` (free, no API key). Stocks use normal tickers (`AAPL`), crypto uses `BTC-USD` style symbols.
- **Signals** (`strategy` in `config.json`):
  - `ema_cross`: BUY when EMA 9 crosses above EMA 21, SELL when it crosses below (skipped if RSI is already at an extreme).
  - `rsi`: BUY when RSI(14) climbs back above 30, SELL when it drops back below 70.
  - `both` (default): either one.
- **Trade levels:** every alert includes an **entry** (the signal candle's close), a **stop-loss** at 1.5 x ATR(14) away, and **TP1/TP2/TP3** at 1R, 2R and 3R (1x, 2x, 3x the stop distance). ATR is the average daily range, so levels scale with each asset's volatility and fit 2 to 10 day swings. SELL alerts show mirrored short levels. Tune with `atr_period`, `atr_stop_mult`, `take_profit_r`.
- **Holding time:** each TP shows an estimated number of trading days to reach it (distance to target / the asset's typical net daily move over the last 60 days). `>10d` means it's unlikely within a 10-day swing. **Hold** is a time exit: if neither a TP nor the SL is hit by then, close the trade. Tune with `min_hold_days` / `max_hold_days`.
- **Targets fitted per asset:** if a target is unlikely within `max_hold_days`, it is pulled in to what that asset typically moves in 10 days (fast movers keep 1R/2R/3R). Each signal shows its best reward:risk; setups under 1:1 are flagged "slow mover" and hidden from the market scan (`wide_scan.hide_slow_movers`).
- **Delivery:** a Discord **webhook**, so there is no bot token and no bot account to manage.
- **No duplicates:** `state.json` remembers what was already sent for each bar.

## Setup
1. Install Python 3.10+, then in this folder:
   ```
   python -m venv .venv
   .venv\Scripts\activate        # Windows
   source .venv/bin/activate     # macOS / Linux
   pip install -r requirements.txt
   ```
2. In Discord: **Server Settings → Integrations → Webhooks → New Webhook**, pick the channel, **Copy Webhook URL**.
3. Copy `.env.example` to `.env` and paste the URL after `DISCORD_WEBHOOK_URL=`. Keep this file private.
4. `python bot.py --test` sends a test message to the channel.
5. `python bot.py --dry-run --once` prints any current signals without posting.
6. `python bot.py` runs forever, checking every `check_every_minutes`.

## Config (`config.json`)
| Key | Meaning |
|---|---|
| `stocks`, `crypto` | Symbols to watch |
| `interval` | Candle size: `15m`, `1h`, `1d`, … |
| `lookback` | History to download (`60d` max for intraday on Yahoo) |
| `check_every_minutes` | How often to check |
| `strategy` | `ema_cross`, `rsi`, or `both` |
| `ema_fast`, `ema_slow`, `rsi_*` | Indicator settings |
| `use_closed_bars_only` | Ignore the still-forming candle (fewer false alerts) |
| `show_bounce_exit` | Add the backtested quick exit to each alert: sell at the close on the first day it closes above the previous day's high (5-year test: 70% wins, about 2.5 days held) |
| `setup_strength` | Mark stock BUY alerts "strong" when SPY is below its 200-day average (they paid about 3x more in the 5-year test) and "normal" otherwise, as a sizing hint |
| `market_dip` | When at least `min_stocks` S&P 500 stocks give an RSI BUY on the same day, post one US500 BUY (hold `hold_days`). 15-year test: about 4 a year, +0.29R per trade (`index_dip.py`) |
| `filters` | Quality filters from the backtest (see below). Set `"enabled": false` to get every alert again |

### Quality filters (`filters`)
A 5-year backtest (`python backtest.py`, or Actions > Backtest alert rules) showed that only
RSI BUY alerts on stocks made money after spreads and swaps. The filters keep those, and only when:
- `allowed`: alert types to post, e.g. `"RSI BUY Stock"`, `"MA SELL Crypto"`
- `min_below_sma200_pct`: the stock is at least this % below its 200-day average (a real dip)
- `max_volume_ratio`: today's volume is under this multiple of its 20-day average (no panic news)
- `min_stop_pct`: the stop is at least this % from entry, so costs stay small next to the risk

`!scan AAPL` (naming symbols) still shows raw signals for the symbols you ask about.

## Timeframe
Set up for **swing trading (2 to 10 day holds)**: daily candles, one year of history. A stock's daily candle counts as closed after 4:15pm New York time; a crypto daily candle closes at 00:00 UTC. Signals only fire on closed candles, so each alert is final for that day.

## Run it free, always on: GitHub Actions
GitHub runs the bot on a schedule for you, no server or PC needed.
1. Create a **private** repo on GitHub and upload everything in this folder (including the hidden `.github` folder and `state.json`, but **not** `.env`).
2. In the repo: **Settings → Secrets and variables → Actions → New repository secret**. Name it `DISCORD_WEBHOOK_URL` and paste your webhook URL.
3. Go to the **Actions** tab, enable workflows if asked, open **Stock & crypto alerts** and click **Run workflow** to test it.

It then runs by itself after the US stock close (weekdays) and after the crypto daily close (every day). Each run takes about a minute, well inside the free 2,000 minutes a month for private repos. `state.json` is committed back after each run so you never get the same alert twice.

## Or run it on your PC
`python bot.py` checks every `check_every_minutes` (4 hours by default) while the PC is on.

## On-demand `!scan` command
`discord_bot.py` is a Discord bot that answers `!scan` (whole watchlist) or `!scan TSLA BTC-USD`. See **SETUP_SERVER.md** for creating the bot and hosting it free.

## Wide market scan
With `wide_scan.enabled` in `config.json`, every run also scans the **S&P 500** and the **top 50 crypto coins** (by market cap, from CoinGecko, stablecoins removed) and posts only the symbols with a new signal, grouped into summary messages (max `max_alerts` per run). Your `stocks` / `crypto` watchlist still gets detailed individual alerts.
In Discord: `!scan all`, `!scan stocks` or `!scan crypto`. Refresh the S&P 500 list with `python universe.py --refresh`.

## Matching your broker
`broker_crypto` in `config.json` limits the crypto scan to coins your broker lists (set up for FxPro by default; edit it to match the Crypto list in your app). Remove the key to scan CoinGecko's top 50 instead. Stock alerts show the company name so you can search for it in your app.
