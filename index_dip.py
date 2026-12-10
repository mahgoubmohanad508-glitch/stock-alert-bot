"""Backtest: buy the S&P 500 index (SPY, like FxPro's US500) when many stocks are oversold at once.

Idea from backtest.py: RSI BUY alerts on single stocks did far better when the whole market
was selling off. This tests trading the index itself at those moments: one trade, low
spread, no single-company risk.

Triggers tested (all BUY SPY at the next open, using the bot's own ATR stop and targets):
  breadthN   at least N S&P 500 stocks gave an RSI BUY (RSI back above 30) that day
  oversoldP  at least P% of S&P 500 stocks have RSI below 30 that day, and SPY's RSI turns up
  spy_rsi    SPY's own RSI climbs back above 30 / 35 / 40
  random     random days (baseline)
One trade at a time per trigger. Exits: TP1, quick exit (close above prior day's high),
and a fixed 5- and 10-day hold. Costs: 0.03% spread + 0.022% swap per night.

Usage: python index_dip.py --years 15
NOT FINANCIAL ADVICE.
"""

from __future__ import annotations

import argparse
import json
import logging
import random

import pandas as pd

import bot
from backtest import PLANS, download, simulate, simulate_exit_rule
from universe import sp500

SPREAD_PCT, SWAP_PCT = 0.03, 0.022


def trade(spy: pd.DataFrame, ind: pd.DataFrame, i: int, cfg: dict) -> dict | None:
    window = spy.iloc[max(0, i - 260): i + 1]
    atr_v = float(bot.atr(window, cfg.get("atr_period", 14)).iloc[-1])
    lv = bot.trade_levels("BUY", float(spy["Close"].iloc[i]), atr_v, cfg, bot.net_daily_move(window["Close"]))
    future = spy.iloc[i + 1:]
    if len(future) < 11:
        return None
    fill = float(future["Open"].iloc[0])
    risk = lv["entry"] - lv["stop"]
    out = {"date": spy.index[i].date().isoformat(), "risk_pct": risk / lv["entry"] * 100}

    def net(r: float, days: int) -> float:
        return r - (SPREAD_PCT + SWAP_PCT * days * 7 / 5) / 100 * fill / risk

    res = simulate("BUY", lv, future, PLANS["tp1"])
    out["tp1_r"], out["tp1_days"] = net(res["r"], res["days"]), res["days"]
    res = simulate_exit_rule("BUY", lv, future, ind, "high_close", 10)
    out["quick_r"], out["quick_days"] = net(res["r"], res["days"]), res["days"]
    for n in (5, 10):
        # fixed hold, but still honour the stop
        r, days = None, n
        for k in range(n):
            bar = future.iloc[k]
            if bar["Open"] <= lv["stop"]:
                r, days = (bar["Open"] - fill) / risk, k + 1; break
            if bar["Low"] <= lv["stop"]:
                r, days = (lv["stop"] - fill) / risk, k + 1; break
        if r is None:
            r = (float(future["Close"].iloc[n - 1]) - fill) / risk
        out[f"hold{n}_r"] = net(r, days)
        out[f"hold{n}_pct"] = out[f"hold{n}_r"] * risk / fill * 100
    out["days_max"] = max(out["tp1_days"], out["quick_days"])
    return out


def run_trigger(name: str, days: list[int], spy, ind, cfg, start) -> list[dict]:
    """One trade at a time: skip signals while a trade from this trigger is still open."""
    rows, busy_until = [], -1
    for i in days:
        if spy.index[i] < start or i <= busy_until:
            continue
        t = trade(spy, ind, i, cfg)
        if t:
            t["trigger"] = name
            rows.append(t)
            busy_until = i + t["days_max"]
    return rows


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--years", type=float, default=15)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    cfg = json.loads(bot.CONFIG_PATH.read_text())

    data = download(sp500() + ["SPY"], args.years)
    spy = data.pop("SPY")
    idx = spy.index
    start = idx[-1] - pd.DateOffset(years=args.years)
    # breadth: per day, how many stocks gave an RSI BUY and what share are oversold
    lo = cfg["rsi_oversold"]
    cross, over, count = pd.Series(0, index=idx), pd.Series(0, index=idx), pd.Series(0, index=idx)
    for sym, b in data.items():
        r = bot.rsi(b["Close"], cfg["rsi_period"])
        r.index = r.index.tz_convert(idx.tz) if r.index.tz is not None else r.index
        r = r.reindex(idx)
        cross = cross.add(((r.shift() < lo) & (r >= lo)).astype(int), fill_value=0)
        over = over.add((r < lo).astype(int), fill_value=0)
        count = count.add(r.notna().astype(int), fill_value=0)
    pct_over = over / count.replace(0, pd.NA) * 100
    spy_rsi = bot.rsi(spy["Close"], cfg["rsi_period"])
    ind = pd.DataFrame({"sma5": spy["Close"].rolling(5).mean(), "sma10": spy["Close"].rolling(10).mean(),
                        "rsi": spy_rsi, "prev_high": spy["High"].shift(), "prev_low": spy["Low"].shift()})
    pos = {d: i for i, d in enumerate(idx)}
    rows = []
    for n in (5, 10, 20, 40, 80):
        rows += run_trigger(f"breadth{n}", [pos[d] for d in cross.index[cross >= n]], spy, ind, cfg, start)
    for pc in (10, 20, 30):
        m = (pct_over.shift() >= pc) & (spy_rsi > spy_rsi.shift())
        rows += run_trigger(f"oversold{pc}", [pos[d] for d in m.index[m.fillna(False)]], spy, ind, cfg, start)
    for lvl in (30, 35, 40):
        m = (spy_rsi.shift() < lvl) & (spy_rsi >= lvl)
        rows += run_trigger(f"spy_rsi{lvl}", [pos[d] for d in m.index[m]], spy, ind, cfg, start)
    rng = random.Random(1)
    rand_days = sorted(rng.sample([i for i in range(len(idx) - 12) if idx[i] >= start], 400))
    rows += run_trigger("random", rand_days, spy, ind, cfg, start)

    df = pd.DataFrame(rows)
    df["half"] = df["date"] < (start + (idx[-1] - start) / 2).date().isoformat()
    df["half"] = df["half"].map({True: "first", False: "second"})
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 30)
    agg = {"n": ("tp1_r", "size")}
    for c in ("tp1_r", "quick_r", "hold5_r", "hold10_r"):
        agg[c] = (c, "mean")
        agg[c.replace("_r", "_win")] = (c, lambda s: (s > 0).mean() * 100)
    agg["hold10_pct"] = ("hold10_pct", "mean")
    print(f"SPY {start.date()} to {idx[-1].date()}, {len(data)} stocks for breadth")
    print(df.groupby("trigger").agg(**agg).round(3).to_string())
    print("\nBy half of the period (avg R):")
    print(df.pivot_table(index="trigger", columns="half", values=["tp1_r", "quick_r", "hold10_r"], aggfunc="mean").round(3).to_string())
    print("\nTRADES_CSV_BEGIN")
    print(df.to_csv(index=False))
    print("TRADES_CSV_END")


if __name__ == "__main__":
    main()
