"""Independent backtest of the "three forex trades by the clock and the calendar" strategy.

Re-implements its rules from the description (not its code) on Dukascopy 5-minute bid bars:
  yen_buy     buy USDJPY 9:30 -> 9:55 Tokyo, settlement days (5/10/15/20/25/30, or Friday before a weekend one)
  yen_short   sell USDJPY 9:55 -> 10:30 Tokyo, settlement days
  euro_short  sell EURUSD 9:00 -> 13:00 London, every weekday
Entry at the open of the entry bar, exit at the open of the first bar at/after the exit time.
Stop 0.5% (yen trades) or 1% (euro) from the last close before entry, checked on bar highs/lows.
Skip if any of the 12 bars in the hour before entry is missing.
Safety switch: trade only while the sum of the last 140 (yen) / 500 (euro) paper results, after the
strategy file's own costs, is above zero.

Costs scenarios (round trip, applied per trade):
  file      the strategy file's: 0.1 pip spread + $3.50 per lot once
  raw       FxPro Raw+: 0.3 pip spread + $7 per lot round trip
  standard  FxPro Standard: 1.4 pip spread, no commission

Usage: python fx_clock_backtest.py USDJPY.csv EURUSD.csv
NOT FINANCIAL ADVICE.
"""
import sys
import numpy as np
import pandas as pd

TRADES = [("yen_buy", "USDJPY", +1, "Tokyo", (9, 30), (9, 55), 1.0, 8.28, True, 0.5),
          ("yen_short", "USDJPY", -1, "Tokyo", (9, 55), (10, 30), 0.5, 9.89, True, 0.5),
          ("euro_short", "EURUSD", -1, "London", (9, 0), (13, 0), 1.0, 21.98, False, 1.0)]
SWITCH = {True: 140, False: 500}
PIP = {"USDJPY": 0.01, "EURUSD": 0.0001}
COSTS = {  # (spread in pips, commission $ per 100k round trip)
    "file": (0.1, 3.5), "raw": (0.3, 7.0), "standard": (1.4, 0.0)}
SETTLE = (5, 10, 15, 20, 25, 30)


def cost_bp(pair, price, scen):
    spread, comm = COSTS[scen]
    spread_px = spread * PIP[pair]
    if pair == "USDJPY":
        return spread_px / price * 1e4 + comm / 100000 * 1e4
    return (spread_px + comm / 100000) / price * 1e4


def load(path):
    df = pd.read_csv(path)
    ts = df.columns[0]
    df.index = pd.to_datetime(df[ts], unit="ms", utc=True)
    return df[["open", "high", "low", "close"]].astype(float).sort_index()


def settlement_day(d):
    if d.day in SETTLE:
        return True
    if d.weekday() == 4:
        return (d + pd.Timedelta(days=1)).day in SETTLE or (d + pd.Timedelta(days=2)).day in SETTLE
    return False


def run(bars, row):
    tag, pair, side, clock, en, ex, w, sd, settle_only, stop_pct = row
    tz = "Asia/Tokyo" if clock == "Tokyo" else "Europe/London"
    idx = bars.index
    pos = pd.Series(np.arange(len(idx)), index=idx)
    o, h, l, c = (bars[k].values for k in ("open", "high", "low", "close"))
    days = pd.date_range(idx[0].tz_convert(tz).normalize(), idx[-1].tz_convert(tz).normalize(), freq="D")
    out = []
    for d in days:
        if d.weekday() > 4 or (settle_only and not settlement_day(d)):
            continue
        t_in = (d + pd.Timedelta(hours=en[0], minutes=en[1])).tz_convert("UTC")
        t_out = (d + pd.Timedelta(hours=ex[0], minutes=ex[1])).tz_convert("UTC")
        i = pos.get(t_in)
        if i is None or i < 600:
            continue
        if not (idx[i - 12:i] == pd.date_range(t_in - pd.Timedelta(minutes=60), periods=12, freq="5min")).all():
            continue
        j = idx.searchsorted(t_out)
        if j >= len(idx) or (idx[j] - t_out) > pd.Timedelta(hours=1):
            continue
        p_in, p_out = o[i], o[j]
        last = c[i - 1]
        stop = last * (1 - side * stop_pct / 100)
        stopped, exit_px = False, p_out
        for k in range(i, j):
            if side > 0 and l[k] <= stop:
                exit_px, stopped = min(o[k], stop) if k > i else min(p_in, stop), True; break
            if side < 0 and h[k] >= stop:
                exit_px, stopped = max(o[k], stop) if k > i else max(p_in, stop), True; break
        gross = side * 1e4 * np.log(exit_px / p_in)
        paper = side * 1e4 * np.log(p_out / p_in)  # switch ignores the stop, as the file does
        out.append({"tag": tag, "date": d.date().isoformat(), "year": d.year, "gross_bp": gross,
                    "paper_file_bp": paper - cost_bp(pair, p_in, "file"), "stopped": stopped,
                    **{f"net_{s}_bp": gross - cost_bp(pair, p_in, s) for s in COSTS},
                    "size_pct_1x": w * 629.0 * 10 / sd})
    df = pd.DataFrame(out)
    n = SWITCH[settle_only]
    hist = df["paper_file_bp"].shift().rolling(n, min_periods=n).sum()
    df["switch_on"] = hist.isna() | (hist > 0)
    return df


def equity(df, col, times, use_switch=True):
    x = df[df["switch_on"]] if use_switch else df
    r = (x[col] / 1e4 * x["size_pct_1x"] * times / 100).groupby(x["date"]).sum().sort_index()
    eq = (1 + r).cumprod()
    dd = (1 - eq / eq.cummax()).max() * 100
    yrs = (pd.Timestamp(r.index[-1]) - pd.Timestamp(r.index[0])).days / 365.25
    cagr = (eq.iloc[-1] ** (1 / yrs) - 1) * 100 if eq.iloc[-1] > 0 else -100
    return cagr, dd, (eq.iloc[-1] - 1) * 100


def main():
    data = {"USDJPY": load(sys.argv[1]), "EURUSD": load(sys.argv[2])}
    for p, b in data.items():
        print(p, b.index[0], b.index[-1], len(b), "bars")
    df = pd.concat([run(data[r[1]], r) for r in TRADES], ignore_index=True)
    df["period"] = np.where(df["year"] <= 2020, "2012-2020 (file's training years)", "2021-2026")
    pd.set_option("display.width", 250)
    print("\nPer trade, basis points (1 bp = 0.01%), switch applied:")
    on = df[df["switch_on"]]
    agg = on.groupby(["tag", "period"]).agg(n=("gross_bp", "size"), gross=("gross_bp", "mean"),
                                            file=("net_file_bp", "mean"), raw=("net_raw_bp", "mean"),
                                            standard=("net_standard_bp", "mean"),
                                            win_raw=("net_raw_bp", lambda s: (s > 0).mean() * 100),
                                            stopped=("stopped", "mean"))
    print(agg.round(2).to_string())
    print("\nWithout the switch:")
    print(df.groupby(["tag", "period"]).agg(n=("gross_bp", "size"), gross=("gross_bp", "mean"),
                                            raw=("net_raw_bp", "mean"), standard=("net_standard_bp", "mean")).round(2).to_string())
    print("\nBy year, raw costs, switch applied (mean bp per trade / switch-on share):")
    print(df.assign(v=np.where(df.switch_on, df.net_raw_bp, np.nan)).pivot_table(index="year", columns="tag", values="v", aggfunc="mean").round(2).to_string())
    print(df.pivot_table(index="year", columns="tag", values="switch_on", aggfunc="mean").round(2).to_string())
    print("\nAccount (CAGR %, max drawdown %, total %), sizing as in the file:")
    for times in (2.26, 1.0, 0.5):
        for scen in COSTS:
            for per, x in [("all", df), ("2012-2020", df[df.year <= 2020]), ("2021-2026", df[df.year >= 2021])]:
                cg, dd, tot = equity(x, f"net_{scen}_bp", times)
                print(f"  SIZE_TIMES={times:<4} costs={scen:8s} {per:10s} CAGR {cg:6.1f}%  maxDD {dd:5.1f}%  total {tot:8.1f}%")
    print("\nTRADES_CSV_BEGIN")
    print(df.round(3).to_csv(index=False))
    print("TRADES_CSV_END")


if __name__ == "__main__":
    main()
