"""Discord buy/sell alert bot for stocks and crypto.

Signals (pick with "strategy" in config.json):
  ema_cross  BUY when the fast EMA crosses above the slow EMA, SELL when it crosses below.
             Skips a BUY if RSI is already overbought and a SELL if RSI is already oversold.
  rsi        BUY when RSI climbs back above the oversold line, SELL when it drops back
             below the overbought line.
  both       Either of the above.

Data comes from Yahoo Finance (yfinance), which is free and covers stocks and crypto
(crypto symbols look like BTC-USD). Alerts go to a Discord channel through a webhook.

Usage:
  python bot.py              run forever, checking every N minutes
  python bot.py --once       check once and exit (for cron / GitHub Actions)
  python bot.py --dry-run    print alerts instead of posting them
  python bot.py --test       post a test message to Discord

NOT FINANCIAL ADVICE. These are mechanical indicator signals for information only.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"

log = logging.getLogger("alert-bot")


# ---------------------------------------------------------------- indicators

def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI."""
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss
    return 100 - 100 / (1 + rs)


def evaluate(close: pd.Series, cfg: dict) -> list[dict]:
    """Return the signals that fired on the latest bar of `close`."""
    if len(close) < max(cfg["ema_slow"], cfg["rsi_period"]) + 2:
        return []

    fast = ema(close, cfg["ema_fast"])
    slow = ema(close, cfg["ema_slow"])
    r = rsi(close, cfg["rsi_period"])
    lo, hi = cfg["rsi_oversold"], cfg["rsi_overbought"]
    strategy = cfg.get("strategy", "both")

    f0, f1 = fast.iloc[-2], fast.iloc[-1]
    s0, s1 = slow.iloc[-2], slow.iloc[-1]
    r0, r1 = r.iloc[-2], r.iloc[-1]

    signals = []
    if strategy in ("ema_cross", "both"):
        if f0 <= s0 and f1 > s1 and r1 < hi:
            signals.append({"side": "BUY", "reason": f"EMA{cfg['ema_fast']} crossed above EMA{cfg['ema_slow']}"})
        elif f0 >= s0 and f1 < s1 and r1 > lo:
            signals.append({"side": "SELL", "reason": f"EMA{cfg['ema_fast']} crossed below EMA{cfg['ema_slow']}"})
    if strategy in ("rsi", "both"):
        if r0 < lo <= r1:
            signals.append({"side": "BUY", "reason": f"RSI recovered above {lo} (was oversold)"})
        elif r0 > hi >= r1:
            signals.append({"side": "SELL", "reason": f"RSI fell below {hi} (was overbought)"})

    for s in signals:
        s.update(price=float(close.iloc[-1]), rsi=float(r1), bar_time=close.index[-1].isoformat())
    return signals


# ---------------------------------------------------------------- data

INTERVAL_DELTAS = {
    "1m": pd.Timedelta(minutes=1), "5m": pd.Timedelta(minutes=5), "15m": pd.Timedelta(minutes=15),
    "30m": pd.Timedelta(minutes=30), "60m": pd.Timedelta(hours=1), "1h": pd.Timedelta(hours=1),
    "90m": pd.Timedelta(minutes=90), "1d": pd.Timedelta(days=1), "1wk": pd.Timedelta(weeks=1),
}


def bar_is_closed(bar_start: pd.Timestamp, interval: str, is_stock: bool, now: pd.Timestamp) -> bool:
    """True once the candle starting at `bar_start` has finished."""
    if interval == "1d" and is_stock:
        # US stock daily candle is final after the 4pm New York close (+15 min for data to settle).
        ny = bar_start.tz_convert("America/New_York") if bar_start.tzinfo else bar_start.tz_localize("America/New_York")
        end = ny.normalize() + pd.Timedelta(hours=16, minutes=15)
    else:
        delta = INTERVAL_DELTAS.get(interval)
        if delta is None:
            return True
        start = bar_start if bar_start.tzinfo else bar_start.tz_localize("UTC")
        end = start + delta
    return now >= end


def fetch_closes(symbol: str, cfg: dict, is_stock: bool = True) -> pd.Series | None:
    try:
        df = yf.Ticker(symbol).history(period=cfg["lookback"], interval=cfg["interval"], auto_adjust=True)
    except Exception as e:  # network errors, delisted tickers, Yahoo hiccups
        log.warning("%s: download failed: %s", symbol, e)
        return None
    if df is None or df.empty or "Close" not in df:
        log.warning("%s: no data returned", symbol)
        return None
    close = df["Close"].dropna()
    if cfg.get("use_closed_bars_only", True) and len(close) > 1:
        now = pd.Timestamp.now(tz="UTC")
        if not bar_is_closed(close.index[-1], cfg["interval"], is_stock, now):
            close = close.iloc[:-1]  # last candle is still forming
    return close


# ---------------------------------------------------------------- discord

def post_to_discord(webhook_url: str, payload: dict) -> None:
    for attempt in range(3):
        resp = requests.post(webhook_url, json=payload, timeout=15)
        if resp.status_code == 429:  # rate limited
            wait = float(resp.json().get("retry_after", 2))
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return
    log.error("Discord rate limit: gave up after retries")


def build_embed(symbol: str, asset: str, sig: dict, cfg: dict) -> dict:
    buy = sig["side"] == "BUY"
    return {
        "embeds": [{
            "title": f"{'🟢' if buy else '🔴'} {sig['side']} {symbol}",
            "description": sig["reason"],
            "color": 0x2ECC71 if buy else 0xE74C3C,
            "fields": [
                {"name": "Price", "value": f"{sig['price']:,.4f}".rstrip("0").rstrip("."), "inline": True},
                {"name": "RSI", "value": f"{sig['rsi']:.1f}", "inline": True},
                {"name": "Type", "value": asset, "inline": True},
                {"name": "Timeframe", "value": cfg["interval"], "inline": True},
            ],
            "footer": {"text": "Indicator signal only. Not financial advice."},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }]
    }


# ---------------------------------------------------------------- state

def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            pass
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2))


# ---------------------------------------------------------------- main loop

def run_once(cfg: dict, webhook_url: str | None, dry_run: bool) -> int:
    state = load_state()
    sent = 0
    watch = [(s, "Stock") for s in cfg.get("stocks", [])] + [(s, "Crypto") for s in cfg.get("crypto", [])]

    for symbol, asset in watch:
        close = fetch_closes(symbol, cfg, is_stock=(asset == "Stock"))
        if close is None:
            continue
        for sig in evaluate(close, cfg):
            key = f"{symbol}|{sig['side']}|{sig['reason']}"
            if state.get(key) == sig["bar_time"]:
                continue  # already alerted on this bar
            log.info("%s %s @ %.4f (%s)", sig["side"], symbol, sig["price"], sig["reason"])
            if dry_run or not webhook_url:
                print(json.dumps(build_embed(symbol, asset, sig, cfg), indent=2))
                continue  # not posted, so don't mark it as sent
            else:
                try:
                    post_to_discord(webhook_url, build_embed(symbol, asset, sig, cfg))
                except requests.RequestException as e:
                    log.error("%s: Discord post failed: %s", symbol, e)
                    continue
            state[key] = sig["bar_time"]
            sent += 1

    save_state(state)
    log.info("Checked %d symbols, %d new alert(s)", len(watch), sent)
    return sent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="check once and exit")
    parser.add_argument("--dry-run", action="store_true", help="print alerts, don't post")
    parser.add_argument("--test", action="store_true", help="send a test message to Discord")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    load_dotenv(HERE / ".env")
    load_dotenv(HERE / "secrets.env")  # same format; handy on Windows where ".env" is awkward to create
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip() or None
    cfg = json.loads(CONFIG_PATH.read_text())

    if not webhook_url and not args.dry_run:
        log.warning("DISCORD_WEBHOOK_URL is not set; alerts will be printed only. See .env.example.")

    if args.test:
        if not webhook_url:
            sys.exit("Set DISCORD_WEBHOOK_URL in .env first.")
        post_to_discord(webhook_url, {"content": "✅ Alert bot is connected. (Not financial advice.)"})
        print("Test message sent.")
        return

    if args.once:
        run_once(cfg, webhook_url, args.dry_run)
        return

    every = max(1, int(cfg.get("check_every_minutes", 15))) * 60
    while True:
        try:
            run_once(cfg, webhook_url, args.dry_run)
        except Exception:
            log.exception("Check failed; will retry next cycle")
        time.sleep(every)


if __name__ == "__main__":
    main()
