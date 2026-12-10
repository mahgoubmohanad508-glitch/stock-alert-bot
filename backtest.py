"""Backtest the bot's exact alert rules on past daily candles.

For every day in the test period it feeds the bot's own `evaluate()` the same one-year
window of candles the live bot would have seen that evening, so every signal, entry,
stop-loss, take-profit and hold time here is what the bot would have posted.

Each alert is then traded forward on the following days' candles:
  * entry at the NEXT day's open (the alert arrives after the close)
  * stop-loss and targets are the alert's prices
  * if a stop and a target are both touched on the same day, the stop is assumed first
  * a gap past the stop fills at the open (worse than the stop)
  * anything still open is closed at the close of the alert's "Hold" day

Four ways of taking profit are tested side by side:
  tp1    close everything at TP1
  tp2    close everything at TP2
  tp3    close everything at TP3
  thirds close 1/3 at each TP, and move the stop to entry once TP1 is hit

Results are in R: +1R means you made what you risked, -1R means the stop was hit.
Costs: an estimated round-trip spread/commission (as % of price) is taken off each trade.

Usage:
  python backtest.py                     S&P 500 + broker crypto + watchlist, last 2 years
  python backtest.py --years 1 --symbols AAPL BTC-USD
  python backtest.py --out results       folder for trades.csv, summary.json, report.md

NOT FINANCIAL ADVICE. Past results do not guarantee future results.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

import bot
from universe import wide_universe

log = logging.getLogger("backtest")

PLANS = {
    "tp1": {"fills": [(1.0, 0)], "breakeven": False},
    "tp2": {"fills": [(1.0, 1)], "breakeven": False},
    "tp3": {"fills": [(1.0, 2)], "breakeven": False},
    "thirds": {"fills": [(1 / 3, 0), (1 / 3, 1), (1 / 3, 2)], "breakeven": True},
}
PLAN_NAMES = {
    "tp1": "All out at TP1",
    "tp2": "All out at TP2",
    "tp3": "All out at TP3",
    "thirds": "1/3 at each TP, stop to entry after TP1",
}
# Alternative stop/target settings, tested on the same alerts (exit plans tp1 and thirds)
VARIANTS = {
    "stop1": {"atr_stop_mult": 1.0},
    "stop2": {"atr_stop_mult": 2.0},
    "nofit": {"fit_targets_to_hold": False},
    "stop2_nofit": {"atr_stop_mult": 2.0, "fit_targets_to_hold": False},
    "hold5": {"max_hold_days": 5},
    "hold15": {"max_hold_days": 15},
}
COST_PCT = {"Stock": 0.10, "Crypto": 0.30}  # estimated round-trip spread + commission, % of price
SWAP_PCT_PER_NIGHT = 0.022  # estimated FxPro overnight financing, % of price per calendar night held


# ---------------------------------------------------------------- data

def download(symbols: list[str], years: float, batch: int = 100) -> dict[str, pd.DataFrame]:
    """Daily OHLC for the test period plus one year of warm-up (the live bot's lookback)."""
    import yfinance as yf

    period = f"{math.ceil(years) + 1}y"
    out: dict[str, pd.DataFrame] = {}
    for i in range(0, len(symbols), batch):
        chunk = symbols[i:i + batch]
        for attempt in range(3):
            try:
                df = yf.download(chunk, period=period, interval="1d", auto_adjust=True,
                                 group_by="ticker", threads=True, progress=False)
                break
            except Exception as e:
                log.warning("download failed (%s), retrying", e)
                time.sleep(5)
        else:
            continue
        for sym in chunk:
            try:
                sub = df[sym] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            sub = sub[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open", "High", "Low", "Close"])
            if len(sub) > 300:
                out[sym] = sub
        log.info("downloaded %d/%d", min(i + batch, len(symbols)), len(symbols))
        time.sleep(1)
    return out


def earnings_dates(symbols: list[str], workers: int = 8) -> dict[str, list[pd.Timestamp]]:
    """Past and upcoming earnings dates per stock (best effort; Yahoo sometimes refuses)."""
    import yfinance as yf
    from concurrent.futures import ThreadPoolExecutor

    def one(sym):
        for attempt in range(2):
            try:
                df = yf.Ticker(sym).get_earnings_dates(limit=40)
                if df is not None and len(df):
                    return sym, sorted(pd.Timestamp(x).tz_localize(None).normalize() if pd.Timestamp(x).tzinfo is None
                                       else pd.Timestamp(x).tz_convert("America/New_York").tz_localize(None).normalize()
                                       for x in df.index)
            except Exception:
                time.sleep(2)
        return sym, []

    with ThreadPoolExecutor(workers) as ex:
        out = dict(ex.map(one, symbols))
    log.info("earnings dates found for %d/%d stocks", sum(bool(v) for v in out.values()), len(symbols))
    return out


def features(bars: pd.DataFrame) -> pd.DataFrame:
    """Extra context per day, used to test filters. Only uses data up to that day."""
    c = bars["Close"]
    sma200, sma50 = c.rolling(200).mean(), c.rolling(50).mean()
    vol = bars["Volume"] if "Volume" in bars else pd.Series(float("nan"), index=bars.index)
    return pd.DataFrame({
        "dist_sma200": c / sma200 - 1,
        "dist_sma50": c / sma50 - 1,
        "sma50_slope": sma50 / sma50.shift(10) - 1,
        "sma200_slope": sma200 / sma200.shift(20) - 1,
        "vol_ratio": vol / vol.shift(1).rolling(20).mean(),
        "ret_20d": c / c.shift(20) - 1,
    }, index=bars.index)


# ---------------------------------------------------------------- simulation

def simulate(side: str, lv: dict, future: pd.DataFrame, plan: dict) -> dict | None:
    """Trade one alert forward. `future` = candles after the signal day."""
    if future.empty:
        return None
    d = 1 if side == "BUY" else -1
    fill = float(future["Open"].iloc[0])
    risk = abs(lv["entry"] - lv["stop"])
    if risk <= 0:
        return None
    stop = lv["stop"]
    targets = lv["targets"]
    hold = int(lv["time_stop"])
    left = 1.0
    pnl = 0.0  # in price units, per 1 unit of position
    hit = [False] * len(targets)
    outcome = "time"
    days = 0
    pending = sorted(plan["fills"], key=lambda f: f[1])

    if len(future) < hold:
        return None  # too close to the end of the data to finish the trade
    for days, (_, bar) in enumerate(future.iloc[:hold].iterrows(), 1):
        o, h, l, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
        # stop: a gap through it fills at the open, otherwise at the stop price
        if d * (o - stop) <= 0 or d * ((l if d == 1 else h) - stop) <= 0:
            px = o if d * (o - stop) <= 0 else stop
            pnl += left * d * (px - fill)
            left = 0.0
            outcome = "stop" if not any(hit) else "TP then stop"
            break
        extreme = h if d == 1 else l
        for k, t in enumerate(targets):
            if not hit[k] and d * (extreme - t) >= 0:
                hit[k] = True
        moved = False
        for frac, k in list(pending):
            if hit[k]:
                take = min(frac, left)
                pnl += take * d * (targets[k] - fill)
                left -= take
                pending.remove((frac, k))
                if plan["breakeven"] and not moved:
                    stop, moved = fill, True
        if left <= 1e-9:
            outcome = "target"
            break
    else:  # held to the time limit: close what is left at that day's close
        pnl += left * d * (float(future["Close"].iloc[hold - 1]) - fill)
    return {"r": pnl / risk, "outcome": outcome, "days": days,
            "hit_tp1": hit[0], "hit_tp2": hit[1] if len(hit) > 1 else False,
            "hit_tp3": hit[2] if len(hit) > 2 else False}


EXIT_RULES = ("ma5", "ma10", "rsi50", "tp1_or_ma5", "high_close")


def simulate_exit_rule(side: str, lv: dict, future: pd.DataFrame, ind: pd.DataFrame, rule: str, cap: int) -> dict | None:
    """Indicator-based exits: keep the alert's stop, but sell on a signal instead of a fixed TP.

    ma5 / ma10  close back above the 5- / 10-day average (the bounce has happened)
    rsi50       RSI(14) back above 50
    tp1_or_ma5  whichever comes first: TP1 touched, or close above the 5-day average
    high_close  close above the previous day's high
    Exits on a signal happen at that day's close. Still open after `cap` days: exit at the close.
    """
    if len(future) < cap:
        return None
    d = 1 if side == "BUY" else -1
    fill = float(future["Open"].iloc[0])
    risk = abs(lv["entry"] - lv["stop"])
    stop, tp1 = lv["stop"], lv["targets"][0]
    for days in range(1, cap + 1):
        bar = future.iloc[days - 1]
        o, h, l, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
        if d * (o - stop) <= 0:
            return {"r": d * (o - fill) / risk, "days": days, "outcome": "stop"}
        if d * ((l if d == 1 else h) - stop) <= 0:
            return {"r": d * (stop - fill) / risk, "days": days, "outcome": "stop"}
        if rule == "tp1_or_ma5" and d * ((h if d == 1 else l) - tp1) >= 0:
            return {"r": d * (tp1 - fill) / risk, "days": days, "outcome": "target"}
        x = ind.loc[future.index[days - 1]]
        sig = {"ma5": d * (c - x["sma5"]) > 0, "ma10": d * (c - x["sma10"]) > 0,
               "rsi50": d * (x["rsi"] - 50) > 0, "tp1_or_ma5": d * (c - x["sma5"]) > 0,
               "high_close": d * (c - (x["prev_high"] if d == 1 else x["prev_low"])) > 0}[rule]
        if sig:
            return {"r": d * (c - fill) / risk, "days": days, "outcome": "signal"}
    return {"r": d * (float(future["Close"].iloc[cap - 1]) - fill) / risk, "days": cap, "outcome": "time"}


def random_baseline(sym: str, side: str, bars: pd.DataFrame, cfg: dict, start, rng: random.Random) -> dict:
    """Same symbol, same side, same stop/target rules, but entered on a random day with no signal.

    If the real alerts do no better than this, the signal itself adds no edge.
    """
    days = [i for i in range(len(bars) - 12) if bars.index[i] >= start]
    if not days:
        return {}
    i = rng.choice(days)
    t = bars.index[i]
    window = bars.loc[t - pd.DateOffset(years=1): t]
    a = float(bot.atr(window, cfg.get("atr_period", 14)).iloc[-1])
    lv = bot.trade_levels(side, float(window["Close"].iloc[-1]), a, cfg, bot.net_daily_move(window["Close"]))
    future = bars.iloc[i + 1:]
    out = {}
    for name in ("tp1", "thirds"):
        res = simulate(side, lv, future, PLANS[name])
        if res is None:
            return {}
        cost_r = COST_PCT["Crypto" if sym.endswith("-USD") else "Stock"] / 100 * float(future["Open"].iloc[0]) / abs(lv["entry"] - lv["stop"])
        out[f"random_{name}_r"] = res["r"] - cost_r
    out["random_slow_mover"] = lv["low_reward"]
    return out


def backtest_symbol(args) -> list[dict]:
    sym, asset, bars, cfg, start, regime, earn = args
    feat = features(bars)
    ind = pd.DataFrame({"sma5": bars["Close"].rolling(5).mean(), "sma10": bars["Close"].rolling(10).mean(),
                        "rsi": bot.rsi(bars["Close"], cfg.get("rsi_period", 14)),
                        "prev_high": bars["High"].shift(), "prev_low": bars["Low"].shift()})
    earn_days = pd.DatetimeIndex(earn) if earn else None
    rng = random.Random(sym)  # repeatable
    trades = []
    idx = bars.index
    for i in range(len(bars) - 1):
        t = idx[i]
        if t < start:
            continue
        window = bars.loc[t - pd.DateOffset(years=1): t]  # what the live bot sees (lookback 1y)
        for sig in bot.evaluate(window["Close"], cfg, window):
            lv = sig["levels"]
            future = bars.iloc[i + 1:]
            row = {"symbol": sym, "asset": asset, "date": t.date().isoformat(), "side": sig["side"],
                   "rule": "MA cross" if "EMA" in sig["reason"] else "RSI", "reason": sig["reason"],
                   "entry_alert": lv["entry"], "stop": lv["stop"], "tp1": lv["targets"][0],
                   "tp2": lv["targets"][1], "tp3": lv["targets"][2], "best_r": lv["best_r"],
                   "fitted": lv["fitted"], "slow_mover": lv["low_reward"], "hold": lv["time_stop"],
                   "risk_pct": abs(lv["entry"] - lv["stop"]) / lv["entry"] * 100}
            if future.empty:
                continue
            row["rsi"] = sig["rsi"]
            row["bot_filter_pass"] = bot.passes_filters(sig, window, {**cfg, "filters": {**cfg.get("filters", {}), "enabled": True}},
                                                        asset == "Stock")[0]
            row.update({k: float(v) for k, v in feat.iloc[i].items()})
            day = pd.Timestamp(t.date())
            row["market_dist_sma200"] = regime.get(day.date().isoformat())  # SPY (stocks) or BTC (crypto) vs its 200-day
            if earn_days is not None and len(earn_days):
                nxt = earn_days[earn_days > day]
                prv = earn_days[earn_days <= day]
                row["days_to_earnings"] = int(((nxt[0] - day).days)) if len(nxt) else None
                row["days_since_earnings"] = int(((day - prv[-1]).days)) if len(prv) else None
            row["entry_fill"] = float(future["Open"].iloc[0])
            cost_r = COST_PCT[asset] / 100 * row["entry_fill"] / abs(lv["entry"] - lv["stop"])
            ok = True
            for name, plan in PLANS.items():
                res = simulate(sig["side"], lv, future, plan)
                if res is None:
                    ok = False; break
                row[f"{name}_r_gross"] = res["r"]
                nights = res["days"] * (7 / 5 if asset == "Stock" else 1)  # trading days -> calendar nights
                swap_r = SWAP_PCT_PER_NIGHT / 100 * nights * row["entry_fill"] / abs(lv["entry"] - lv["stop"])
                row[f"{name}_r"] = res["r"] - cost_r - swap_r
                row[f"{name}_outcome"] = res["outcome"]
                row[f"{name}_days"] = res["days"]
                if name == "tp3":  # TP3-only run never exits early on a target, so it shows how far price got
                    row.update(reached_tp1=res["hit_tp1"], reached_tp2=res["hit_tp2"], reached_tp3=res["hit_tp3"])
            if ok:
                nd = bot.net_daily_move(window["Close"])
                for vname, over in VARIANTS.items():
                    vlv = bot.trade_levels(sig["side"], lv["entry"], lv["atr"], {**cfg, **over}, nd)
                    vcost = COST_PCT[asset] / 100 * row["entry_fill"] / abs(vlv["entry"] - vlv["stop"])
                    for pname in ("tp1", "tp3", "thirds"):
                        res = simulate(sig["side"], vlv, future, PLANS[pname])
                        row[f"v_{vname}_{pname}_r"] = None if res is None else res["r"] - vcost
                        if res is not None and pname == "thirds":
                            row[f"v_{vname}_days"] = res["days"]
                cap = int(cfg.get("max_hold_days", 10))
                for rule in EXIT_RULES:
                    res = simulate_exit_rule(sig["side"], lv, future, ind, rule, cap)
                    if res is None:
                        continue
                    nights = res["days"] * (7 / 5 if asset == "Stock" else 1)
                    swap_r = SWAP_PCT_PER_NIGHT / 100 * nights * row["entry_fill"] / abs(lv["entry"] - lv["stop"])
                    row[f"x_{rule}_r"] = res["r"] - cost_r - swap_r
                    row[f"x_{rule}_days"] = res["days"]
                # wait-for-confirmation entry: first close above the alert close within 3 days, enter next open
                d_ = 1 if sig["side"] == "BUY" else -1
                for k in range(1, 4):
                    if len(future) <= k:
                        break
                    ck = float(future["Close"].iloc[k - 1])
                    if d_ * (ck - lv["stop"]) <= 0:
                        break  # stopped before confirming: no trade
                    if d_ * (ck - lv["entry"]) > 0:
                        fut2 = future.iloc[k:]
                        f2 = float(fut2["Open"].iloc[0]) if len(fut2) else None
                        if f2 is None or d_ * (f2 - lv["targets"][0]) >= 0:
                            break
                        lv2 = {**lv, "time_stop": max(1, int(lv["time_stop"]) - k)}
                        res = simulate(sig["side"], lv2, fut2, PLANS["tp1"])
                        if res is not None:
                            c2 = COST_PCT[asset] / 100 * f2 / abs(lv["entry"] - lv["stop"])
                            sw2 = SWAP_PCT_PER_NIGHT / 100 * res["days"] * (7 / 5 if asset == "Stock" else 1) * f2 / abs(lv["entry"] - lv["stop"])
                            row["confirm_tp1_r"] = res["r"] - c2 - sw2
                            row["confirm_wait"] = k
                        break
                row.update(random_baseline(sym, sig["side"], bars, cfg, start, rng))
                row["exit_date"] = future.index[min(row["thirds_days"], len(future)) - 1].date().isoformat()
                trades.append(row)
    return trades


# ---------------------------------------------------------------- stats

def stats(df: pd.DataFrame, plan: str) -> dict:
    if df.empty:
        return {"trades": 0}
    r = df[f"{plan}_r"]
    wins, losses = r[r > 0], r[r <= 0]
    # equity curve in R, trades booked on the day they close
    curve = df.assign(_r=r).sort_values(["exit_date", "date"])["_r"].cumsum()
    dd = float((curve.cummax().clip(lower=0) - curve).max())
    return {
        "trades": int(len(r)),
        "win_rate": round(float((r > 0).mean() * 100), 1),
        "avg_win_r": round(float(wins.mean()), 2) if len(wins) else 0.0,
        "avg_loss_r": round(float(losses.mean()), 2) if len(losses) else 0.0,
        "expectancy_r": round(float(r.mean()), 3),
        "total_r": round(float(r.sum()), 1),
        "profit_factor": round(float(wins.sum() / -losses.sum()), 2) if losses.sum() < 0 else None,
        "max_drawdown_r": round(dd, 1),
        "avg_days": round(float(df[f"{plan}_days"].mean()), 1),
    }


def group_table(df: pd.DataFrame, by: str | list[str], plan: str) -> dict:
    return {(" / ".join(map(str, k)) if isinstance(k, tuple) else str(k)): stats(g, plan)
            for k, g in df.groupby(by)}


def build_summary(df: pd.DataFrame, meta: dict) -> dict:
    shown = df[~((df["slow_mover"]) & (~df["watchlist"]))]  # what actually reaches Discord
    out = {"meta": meta, "plans": PLAN_NAMES, "all_alerts": {}, "hidden_slow_movers": {}, "with_bot_filters": {}}
    for plan in PLANS:
        out["all_alerts"][plan] = {
            "overall": stats(shown, plan),
            "by_rule": group_table(shown, "rule", plan),
            "by_asset": group_table(shown, "asset", plan),
            "by_side": group_table(shown, "side", plan),
            "by_rule_side": group_table(shown, ["rule", "side"], plan),
            "by_asset_side": group_table(shown, ["asset", "side"], plan),
            "by_rule_asset": group_table(shown, ["rule", "asset"], plan),
            "by_year": group_table(shown.assign(year=shown["date"].str[:4]), "year", plan),
        }
        out["with_bot_filters"][plan] = stats(shown[shown["bot_filter_pass"]], plan)
        out["hidden_slow_movers"][plan] = stats(df[df["slow_mover"] & ~df["watchlist"]], plan)
    out["tp_reach_pct"] = {
        k: round(float(shown[f"reached_{k}"].mean() * 100), 1) for k in ("tp1", "tp2", "tp3")
    }
    out["tp_reach_by_asset"] = {
        a: {k: round(float(g[f"reached_{k}"].mean() * 100), 1) for k in ("tp1", "tp2", "tp3")}
        for a, g in shown.groupby("asset")
    }
    out["gross_vs_net_expectancy"] = {
        p: {"gross": round(float(shown[f"{p}_r_gross"].mean()), 3), "net": round(float(shown[f"{p}_r"].mean()), 3)}
        for p in PLANS
    }
    if "random_tp1_r" in shown:
        base = shown.dropna(subset=["random_tp1_r"])
        out["random_entry_baseline"] = {
            g: {"alerts_tp1": round(float(x["tp1_r"].mean()), 3), "random_tp1": round(float(x["random_tp1_r"].mean()), 3),
                "alerts_thirds": round(float(x["thirds_r"].mean()), 3), "random_thirds": round(float(x["random_thirds_r"].mean()), 3),
                "alerts_win": round(float((x["tp1_r"] > 0).mean() * 100), 1), "random_win": round(float((x["random_tp1_r"] > 0).mean() * 100), 1)}
            for g, x in [("All", base)] + [(f"{a} / {sd}", x) for (a, sd), x in base.groupby(["asset", "side"])]
        }
    out["median_risk_pct"] = {a: round(float(g["risk_pct"].median()), 2) for a, g in shown.groupby("asset")}
    return out


def fmt_row(name: str, s: dict) -> str:
    if not s.get("trades"):
        return f"| {name} | 0 | | | | | |"
    return (f"| {name} | {s['trades']} | {s['win_rate']}% | {s['expectancy_r']:+.3f}R | {s['avg_win_r']:+.2f}R / "
            f"{s['avg_loss_r']:+.2f}R | {s['max_drawdown_r']}R | {s['avg_days']} |")


def report(summary: dict) -> str:
    m = summary["meta"]
    lines = [f"# Backtest: {m['start']} to {m['end']}",
             f"{m['symbols']} symbols, {summary['all_alerts']['tp1']['overall']['trades']} alerts that would have "
             f"reached Discord before filters. Entry at next open, costs {COST_PCT} % round trip plus "
             f"{SWAP_PCT_PER_NIGHT}% swap per night.", ""]
    head = "| Group | Trades | Win rate | Expectancy | Avg win / loss | Max DD | Avg days |\n|---|---|---|---|---|---|---|"
    for plan, name in PLAN_NAMES.items():
        a = summary["all_alerts"][plan]
        lines += [f"## {name}", head, fmt_row("**All**", a["overall"])]
        for key in ("by_rule", "by_asset", "by_side", "by_rule_side", "by_asset_side", "by_rule_asset", "by_year"):
            for g, s in a[key].items():
                lines.append(fmt_row(g, s))
        lines.append(fmt_row("Hidden slow movers", summary["hidden_slow_movers"][plan]))
        lines.append(fmt_row("**Only alerts passing config.json filters**", summary["with_bot_filters"][plan]))
        lines.append("")
    lines += ["## How often price reached each target (before the stop or the hold limit)",
              f"All: {summary['tp_reach_pct']}", ""]
    for a, v in summary["tp_reach_by_asset"].items():
        lines.append(f"{a}: {v}")
    lines += ["", f"Gross vs net expectancy: {summary['gross_vs_net_expectancy']}",
              f"Random-entry baseline (same symbol, side and levels, random day): {json.dumps(summary.get('random_entry_baseline'), indent=1)}",
              f"Median stop distance (% of price): {summary['median_risk_pct']}"]
    return "\n".join(lines)


# ---------------------------------------------------------------- main

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--years", type=float, default=2.0, help="test period length (default 2)")
    p.add_argument("--symbols", nargs="*", help="only these symbols (crypto as BTC-USD)")
    p.add_argument("--out", default="backtest_results", help="output folder")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="override a config.json value for this run, e.g. --set rsi_oversold=25")
    p.add_argument("--no-earnings", action="store_true", help="skip downloading earnings dates")
    p.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    cfg = json.loads(bot.CONFIG_PATH.read_text())
    for kv in args.set:
        k, v = kv.split("=", 1)
        cfg[k] = json.loads(v)
        log.info("override %s = %r", k, cfg[k])
    watch = set(cfg.get("stocks", [])) | set(cfg.get("crypto", []))
    if args.symbols:
        syms = args.symbols
    else:
        stocks, crypto = wide_universe(cfg)
        syms = list(dict.fromkeys(cfg.get("stocks", []) + stocks + cfg.get("crypto", []) + crypto))
    data = download(syms, args.years)
    earn = {} if args.no_earnings else earnings_dates([s for s in data if not s.endswith("-USD")])

    def regime_of(sym: str) -> dict:
        if sym not in data:
            return {}
        f = features(data[sym])["dist_sma200"].dropna()
        return {d.date().isoformat(): float(v) for d, v in f.items()}
    regimes = {"Stock": regime_of("SPY"), "Crypto": regime_of("BTC-USD")}
    end = max(b.index[-1] for b in data.values())
    start = end - pd.DateOffset(years=args.years)
    log.info("backtesting %d symbols from %s to %s", len(data), start.date(), end.date())

    jobs = []
    for s, b in data.items():
        asset = "Crypto" if s.endswith("-USD") else "Stock"
        tz_start = start.tz_convert(b.index.tz) if b.index.tz is not None and start.tzinfo else start
        jobs.append((s, asset, b, cfg, tz_start, regimes[asset], earn.get(s, [])))
    trades = []
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        for n, rows in enumerate(ex.map(backtest_symbol, jobs, chunksize=4), 1):
            trades += rows
            if n % 50 == 0:
                log.info("%d/%d symbols done, %d trades so far", n, len(jobs), len(trades))

    df = pd.DataFrame(trades)
    if df.empty:
        raise SystemExit("No trades found.")
    df["watchlist"] = df["symbol"].isin(watch)
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    df.to_csv(out / "trades.csv", index=False)
    meta = {"start": str(start.date()), "end": str(end.date()), "symbols": len(data),
            "config": {k: cfg[k] for k in ("ema_fast", "ema_slow", "rsi_period", "rsi_oversold", "rsi_overbought",
                                            "atr_stop_mult", "take_profit_r", "min_hold_days", "max_hold_days")}}
    summary = build_summary(df, meta)
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    md = report(summary)
    (out / "report.md").write_text(md)
    print(md)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(md + "\n")


if __name__ == "__main__":
    main()
