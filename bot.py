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
import math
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


def atr(bars: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder's Average True Range: the typical daily move, used to size stops and targets."""
    prev = bars["Close"].shift()
    tr = pd.concat([bars["High"] - bars["Low"], (bars["High"] - prev).abs(), (bars["Low"] - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


def net_daily_move(close: pd.Series, lookback: int = 60) -> float:
    """Typical *net* progress per day: median |5-day change| / 5 over recent history.

    Smaller than ATR because prices zig-zag; it is what actually gets you to a target.
    """
    moves = close.diff(5).abs().dropna().tail(lookback)
    return float(moves.median() / 5) if len(moves) else 0.0


def trade_levels(side: str, entry: float, atr_value: float, cfg: dict, net_daily: float = 0.0) -> dict:
    """Entry, stop-loss and take-profit levels sized by ATR, fitted to the holding window.

    Stop = entry -/+ atr_stop_mult x ATR (the "risk", 1R). Targets start at 1R/2R/3R.
    With fit_targets_to_hold (default on), any target this asset is unlikely to reach
    within max_hold_days (based on its typical net daily move) is pulled in: the
    reachable ones stay, the rest are spread out up to the furthest reachable price.
    Fast movers keep wide targets; slow movers get tighter ones. SELL is mirrored.
    """
    risk = cfg.get("atr_stop_mult", 1.5) * atr_value
    d = 1 if side == "BUY" else -1
    rs = cfg.get("take_profit_r", [1, 2, 3])
    lo, hi = cfg.get("min_hold_days", 2), cfg.get("max_hold_days", 10)
    speed = net_daily if net_daily > 0 else atr_value / 2
    reach = speed * hi  # how far price typically travels in the holding window

    dists = [r * risk for r in rs]
    fitted = False
    if cfg.get("fit_targets_to_hold", True) and dists[-1] > reach:
        fitted = True
        keep = [x for x in dists if x <= reach]
        base = keep[-1] if keep else 0.0
        extra = len(dists) - len(keep)
        dists = keep + [base + (reach - base) * (i + 1) / extra for i in range(extra)]

    days = [max(1, math.ceil(x / speed)) for x in dists]
    best_r = dists[-1] / risk if risk else 0
    return {
        "entry": entry,
        "stop": entry - d * risk,
        "targets": [entry + d * x for x in dists],
        "r_multiples": [x / risk if risk else 0 for x in dists],
        "atr": atr_value,
        "tp_days": days,                          # estimated trading days to reach each target
        "time_stop": max(lo, min(hi, days[-1])),  # exit by this day if no target/stop is hit
        "time_cap": hi,
        "fitted": fitted,
        "best_r": best_r,
        "low_reward": best_r < cfg.get("min_reward_r", 1.0),  # best target pays less than the risk
        "bounce_exit": cfg.get("show_bounce_exit", True),
    }


def evaluate(close: pd.Series, cfg: dict, bars: pd.DataFrame | None = None) -> list[dict]:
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

    if bars is not None and {"High", "Low", "Close"} <= set(bars.columns):
        atr_value = float(atr(bars.loc[: close.index[-1]], cfg.get("atr_period", 14)).iloc[-1])
    else:  # fall back to close-to-close moves
        atr_value = float(close.diff().abs().ewm(alpha=1 / cfg.get("atr_period", 14), adjust=False).mean().iloc[-1])
    for s in signals:
        s.update(price=float(close.iloc[-1]), rsi=float(r1), bar_time=close.index[-1].isoformat())
        s["levels"] = trade_levels(s["side"], s["price"], atr_value, cfg, net_daily_move(close))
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
    bars = fetch_bars(symbol, cfg, is_stock)
    return None if bars is None else bars["Close"]


def fetch_bars(symbol: str, cfg: dict, is_stock: bool = True) -> pd.DataFrame | None:
    """Daily (or configured) OHLC bars, trimmed to closed candles."""
    try:
        df = yf.Ticker(symbol).history(period=cfg["lookback"], interval=cfg["interval"], auto_adjust=True)
    except Exception as e:  # network errors, delisted tickers, Yahoo hiccups
        log.warning("%s: download failed: %s", symbol, e)
        return None
    if df is None or df.empty or "Close" not in df:
        log.warning("%s: no data returned", symbol)
        return None
    close = df[[c for c in ("High", "Low", "Close", "Volume") if c in df]].dropna(subset=["High", "Low", "Close"])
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


_NAMES: dict | None = None


def display_name(symbol: str) -> str:
    """How a symbol is shown in Discord: 'FDX (FedEx)' for stocks, 'AVAX' for crypto."""
    global _NAMES
    if symbol.upper().endswith("-USD"):
        return symbol[:-4]
    if _NAMES is None:
        p = HERE / "universe" / "sp500_names.json"
        _NAMES = json.loads(p.read_text()) if p.exists() else {}
    name = _NAMES.get(symbol)
    return f"{symbol} ({name})" if name else symbol


def fmt_price(p: float) -> str:
    if abs(p) >= 1:
        return f"{p:,.2f}"
    return f"{p:.6f}".rstrip("0").rstrip(".")


def fmt_days(n: int, cap: int = 10) -> str:
    return f"~{n}d" if n <= cap else f">{cap}d"


def pct(a: float, b: float) -> str:
    return f"{(b - a) / a * 100:+.1f}%"


def levels_text(lv: dict) -> str:
    """Entry / TP / SL block used by both the alerts and !scan."""
    e = lv["entry"]
    lines = [f"**Entry:** {fmt_price(e)}"]
    lines += [f"**TP{i}:** {fmt_price(t)} ({pct(e, t)}, {fmt_days(n, lv['time_cap'])})" for i, (t, n) in enumerate(zip(lv["targets"], lv["tp_days"]), 1)]
    lines.append(f"**Stop-loss:** {fmt_price(lv['stop'])} ({pct(e, lv['stop'])})")
    lines.append(f"**Hold:** up to {lv['time_stop']} trading days. Exit then if no TP or SL is hit.")
    if lv.get("bounce_exit"):
        side_word = "high" if lv["targets"][0] > lv["entry"] else "low"
        above = "above" if side_word == "high" else "below"
        lines.append(f"**Quick exit (backtested):** or sell at the close on the first day it closes {above} the previous day's {side_word}.")
    lines.append(f"**Reward:risk** up to 1:{lv['best_r']:.1f}" + (" (targets fitted to 10-day window)" if lv["fitted"] else ""))
    if lv.get("strength") == "strong":
        lines.append("⭐ **Strong setup:** the whole market is below its 200-day average. Backtest: these paid about 3x more. Use your full risk size.")
    elif lv.get("strength") == "normal":
        lines.append("**Normal setup:** market above its 200-day average. Consider half your usual risk.")
    if lv["low_reward"]:
        lines.append("⚠️ Slow mover: the best realistic target pays less than the risk. Consider skipping.")
    return "\n".join(lines)


def build_embed(symbol: str, asset: str, sig: dict, cfg: dict) -> dict:
    buy = sig["side"] == "BUY"
    lv = sig["levels"]
    return {
        "embeds": [{
            "title": f"{'🟢' if buy else '🔴'} {sig['side']} {display_name(symbol)}",
            "description": f"{sig['reason']}\n\n{levels_text(lv)}",
            "color": 0x2ECC71 if buy else 0xE74C3C,
            "fields": [
                {"name": "ATR (daily range)", "value": fmt_price(lv["atr"]), "inline": True},
                {"name": "RSI", "value": f"{sig['rsi']:.1f}", "inline": True},
                {"name": "Type", "value": asset, "inline": True},
                {"name": "Timeframe", "value": cfg["interval"], "inline": True},
            ],
            "footer": {"text": "SL = 1.5x ATR, TP = 1R/2R/3R, ~Nd = est. trading days. Not financial advice."},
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

def _trim_closed(df: pd.DataFrame, cfg: dict, is_stock: bool) -> pd.DataFrame | None:
    df = df[[c for c in ("High", "Low", "Close", "Volume") if c in df]].dropna(subset=["High", "Low", "Close"])
    if df.empty:
        return None
    if cfg.get("use_closed_bars_only", True) and len(df) > 1:
        if not bar_is_closed(df.index[-1], cfg["interval"], is_stock, pd.Timestamp.now(tz="UTC")):
            df = df.iloc[:-1]
    return df


def fetch_many(symbols: list[str], cfg: dict, is_stock: bool, batch: int = 100) -> dict[str, pd.DataFrame]:
    """Download many symbols in a few bulk requests (much faster and gentler on Yahoo)."""
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), batch):
        chunk = symbols[i:i + batch]
        try:
            df = yf.download(chunk, period=cfg["lookback"], interval=cfg["interval"], auto_adjust=True,
                             group_by="ticker", threads=True, progress=False)
        except Exception as e:
            log.warning("bulk download failed for %d symbols: %s", len(chunk), e)
            continue
        for sym in chunk:
            try:
                sub = df[sym] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            bars = _trim_closed(sub, cfg, is_stock)
            if bars is not None and len(bars) > cfg["ema_slow"] + 2:
                out[sym] = bars
        time.sleep(1)
    return out


def alert_kind(sig: dict, is_stock: bool) -> str:
    """e.g. 'RSI BUY Stock' or 'MA SELL Crypto', as used by filters.allowed in config.json."""
    rule = "RSI" if sig["reason"].startswith("RSI") else "MA"
    return f"{rule} {sig['side']} {'Stock' if is_stock else 'Crypto'}"


def passes_filters(sig: dict, bars: pd.DataFrame, cfg: dict, is_stock: bool) -> tuple[bool, str]:
    """Quality filters found by backtest.py (5 years, S&P 500 + FxPro crypto).

    Only RSI BUY alerts on stocks had a positive result after costs. Within those, the
    better ones came when the stock was clearly below its 200-day average (a real dip),
    volume was not spiking (no bad-news panic), and the stop was at least 3% away
    (so spread and swap don't eat the profit). Each can be switched off in config.json.
    """
    f = cfg.get("filters", {})
    if not f.get("enabled", False):
        return True, ""
    allowed = f.get("allowed")
    if allowed and alert_kind(sig, is_stock) not in allowed:
        return False, "alert type muted"
    close = bars["Close"]
    below = f.get("min_below_sma200_pct")
    if below is not None and len(close) >= 200:
        dist = (close.iloc[-1] / close.tail(200).mean() - 1) * 100
        if dist > -below:
            return False, f"only {dist:+.1f}% vs 200-day average"
    max_vol = f.get("max_volume_ratio")
    if max_vol and "Volume" in bars and len(bars) > 21:
        avg = bars["Volume"].iloc[-21:-1].mean()
        if avg > 0 and bars["Volume"].iloc[-1] / avg >= max_vol:
            return False, "volume spike"
    min_stop = f.get("min_stop_pct")
    lv = sig["levels"]
    if min_stop and abs(lv["entry"] - lv["stop"]) / lv["entry"] * 100 < min_stop:
        return False, "stop too tight for costs"
    return True, ""


RAW_RSI_BUYS: set[str] = set()  # stocks with an RSI BUY on the latest candle, before filters (for the market-dip alert)


def scan_symbols(symbols: list[str], cfg: dict, is_stock: bool) -> list[tuple[str, dict]]:
    """Return (symbol, signal) for every symbol whose latest closed candle fired a signal
    that passes the quality filters in config.json."""
    hits = []
    for sym, bars in fetch_many(symbols, cfg, is_stock).items():
        for sig in evaluate(bars["Close"], cfg, bars):
            if is_stock and sig["side"] == "BUY" and sig["reason"].startswith("RSI"):
                RAW_RSI_BUYS.add(sym)
            ok, why = passes_filters(sig, bars, cfg, is_stock)
            if ok:
                hits.append((sym, sig))
            else:
                log.debug("%s %s filtered out: %s", sym, sig["side"], why)
    return hits


def summary_embeds(title: str, hits: list[tuple[str, str, dict]], per_embed: int = 8) -> list[dict]:
    """Compact embeds listing many signals: (symbol, asset, signal)."""
    embeds = []
    for i in range(0, len(hits), per_embed):
        lines = []
        for sym, asset, sig in hits[i:i + per_embed]:
            lv = sig["levels"]
            tps = " / ".join(f"{fmt_price(t)} ({fmt_days(n, lv['time_cap'])})" for t, n in zip(lv["targets"], lv["tp_days"]))
            lines.append(f"{'🟢' if sig['side'] == 'BUY' else '🔴'} **{sig['side']} {display_name(sym)}** · {sig['reason']}\n"
                         f"Entry {fmt_price(lv['entry'])} · TP {tps} · SL {fmt_price(lv['stop'])} · Hold ≤{lv['time_stop']}d"
                         f" · R:R 1:{lv['best_r']:.1f}" + (" ⚠️ slow" if lv["low_reward"] else "")
                         + (f" · Quick exit: close {'above prior high' if sig['side'] == 'BUY' else 'below prior low'}"
                            if lv.get("bounce_exit") else "")
                         + (" · ⭐ strong setup" if lv.get("strength") == "strong" else
                            " · normal setup (half size)" if lv.get("strength") == "normal" else ""))
        embeds.append({
            "title": title if i == 0 else f"{title} (cont.)",
            "description": "\n\n".join(lines)[:4000],
            "color": 0x3498DB,
            "footer": {"text": "SL = 1.5x ATR, TP = 1R/2R/3R, ~Nd = est. trading days. Not financial advice."},
        })
    return embeds


_MARKET_WEAK: dict = {}


def market_is_weak(cfg: dict) -> bool | None:
    """True when SPY closes below its 200-day average. Cached per run."""
    if "v" not in _MARKET_WEAK:
        bars = fetch_bars("SPY", {**cfg, "lookback": "2y"}, is_stock=True)
        c = None if bars is None else bars["Close"]
        _MARKET_WEAK["v"] = None if c is None or len(c) < 200 else bool(c.iloc[-1] < c.tail(200).mean())
    return _MARKET_WEAK["v"]


def tag_setup_strength(hits: list, cfg: dict) -> None:
    """Mark stock BUY alerts as strong (market weak) or normal, for position sizing.

    5-year backtest: filtered RSI BUY alerts made +0.11R to +0.19R per trade when SPY was
    below its 200-day average, against 0.00R to +0.05R when above. Risking 1.5x on strong
    setups and 0.75x on normal ones lifted the simulated account from about +14% to +18%.
    """
    if not cfg.get("setup_strength", True):
        return
    weak = market_is_weak(cfg)
    if weak is None:
        return
    for _, asset, sig in hits:
        if asset == "Stock" and sig["side"] == "BUY":
            sig["levels"]["strength"] = "strong" if weak else "normal"


def market_dip_alert(cfg: dict, state: dict, webhook_url: str | None) -> int:
    """Post one US500 BUY when at least `min_stocks` stocks gave an RSI BUY today.

    index_dip.py (15 years, Dec 2011 to Dec 2026): with 40+ stocks, buying SPY at the next open
    and holding 10 trading days (bot's ATR stop) averaged +0.29R per trade after costs,
    about 4 signals a year. Random days averaged -0.01R.
    """
    md = cfg.get("market_dip", {})
    n = len(RAW_RSI_BUYS)
    RAW_RSI_BUYS.clear()
    if not md.get("enabled", False) or n < md.get("min_stocks", 40):
        return 0
    bars = fetch_bars(md.get("symbol", "SPY"), cfg, is_stock=True)
    if bars is None or len(bars) < 30:
        return 0
    key = "MARKET_DIP"
    bar_time = bars.index[-1].isoformat()
    if state.get(key) == bar_time:
        return 0
    hold = md.get("hold_days", 10)
    a = float(atr(bars, cfg.get("atr_period", 14)).iloc[-1])
    lv = trade_levels("BUY", float(bars["Close"].iloc[-1]), a, cfg, net_daily_move(bars["Close"]))
    name = md.get("broker_name", "US500")
    desc = (f"{n} S&P 500 stocks bounced from oversold (RSI back above {cfg['rsi_oversold']}) today: "
            f"a market-wide dip.\n\n**Instrument:** {name} (tracks the S&P 500; levels below use SPY prices, "
            f"so use the % moves on {name})\n**Entry:** next open\n"
            f"**Stop-loss:** {fmt_price(lv['stop'])} ({pct(lv['entry'], lv['stop'])})\n"
            f"**Plan:** hold {hold} trading days, then close. Exit early only if the stop is hit.\n\n"
            f"Backtest (15 years): about 4 signals a year, +0.29R per trade on average, 46% winners. "
            f"Profit comes from the big bounces, so stick to the plan.")
    payload = {"embeds": [{"title": f"🟢 MARKET DIP: BUY {name}", "description": desc, "color": 0x2ECC71,
                           "footer": {"text": "Not financial advice."},
                           "timestamp": datetime.now(timezone.utc).isoformat()}]}
    log.info("Market dip: %d RSI BUYs, posting %s alert", n, name)
    if not webhook_url:
        print(json.dumps(payload, indent=2))
        return 0
    try:
        post_to_discord(webhook_url, payload)
    except requests.RequestException as e:
        log.error("Discord post failed for market dip: %s", e)
        return 0
    state[key] = bar_time
    return 1


def run_once(cfg: dict, webhook_url: str | None, dry_run: bool) -> int:
    state = load_state()
    sent = 0
    can_post = bool(webhook_url) and not dry_run

    # 1) Your watchlist: one detailed alert per signal.
    watch_stocks, watch_crypto = cfg.get("stocks", []), cfg.get("crypto", [])
    watch_hits = [(s, "Stock", g) for s, g in scan_symbols(watch_stocks, cfg, True)] + \
                 [(s, "Crypto", g) for s, g in scan_symbols(watch_crypto, cfg, False)]
    tag_setup_strength(watch_hits, cfg)
    for symbol, asset, sig in watch_hits:
        key = f"{symbol}|{sig['side']}|{sig['reason']}"
        if state.get(key) == sig["bar_time"]:
            continue
        log.info("%s %s @ %.4f (%s)", sig["side"], symbol, sig["price"], sig["reason"])
        if not can_post:
            print(json.dumps(build_embed(symbol, asset, sig, cfg), indent=2))
            continue  # not posted, so don't mark it as sent
        try:
            post_to_discord(webhook_url, build_embed(symbol, asset, sig, cfg))
        except requests.RequestException as e:
            log.error("%s: Discord post failed: %s", symbol, e)
            continue
        state[key] = sig["bar_time"]
        sent += 1

    # 2) Wide scan (S&P 500 + top crypto): new signals grouped into summary messages.
    ws = cfg.get("wide_scan", {})
    if ws.get("enabled", False):
        from universe import wide_universe
        stocks, crypto = wide_universe(cfg)
        stocks = [s for s in stocks if s not in watch_stocks]
        crypto = [s for s in crypto if s not in watch_crypto]
        hits = [(s, "Stock", g) for s, g in scan_symbols(stocks, cfg, True)] + \
               [(s, "Crypto", g) for s, g in scan_symbols(crypto, cfg, False)]
        if ws.get("hide_slow_movers", True):
            hits = [h for h in hits if not h[2]["levels"]["low_reward"]]
        new = [(s, a, g) for s, a, g in hits if state.get(f"{s}|{g['side']}|{g['reason']}") != g["bar_time"]]
        new = new[: ws.get("max_alerts", 40)]
        tag_setup_strength(new, cfg)
        log.info("Wide scan: %d stocks + %d crypto, %d new signal(s)", len(stocks), len(crypto), len(new))
        if new:
            embeds = summary_embeds(f"Market scan: {len(new)} new signal(s)", new)
            if not can_post:
                print(json.dumps(embeds, indent=2))
            else:
                try:
                    for j in range(0, len(embeds), 10):  # Discord allows 10 embeds per message
                        post_to_discord(webhook_url, {"embeds": embeds[j:j + 10]})
                    for s, _, g in new:
                        state[f"{s}|{g['side']}|{g['reason']}"] = g["bar_time"]
                    sent += len(new)
                except requests.RequestException as e:
                    log.error("Discord post failed for market scan: %s", e)

    # 3) Market-dip alert: many S&P 500 stocks bouncing from oversold on the same day -> US500 BUY.
    sent += market_dip_alert(cfg, state, webhook_url if can_post else None)

    # Forget alerts older than 30 days so state.json stays small.
    cutoff = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=30)).isoformat()
    state = {k: v for k, v in state.items() if v >= cutoff}
    save_state(state)
    log.info("Done, %d new alert(s) sent", sent)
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
