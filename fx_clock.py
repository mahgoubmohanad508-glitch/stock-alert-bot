"""Daily Discord plan for the forex clock strategy (USDJPY Tokyo fix + EURUSD London short).

Each weekday evening it posts the next day's trades: which ones are on (settlement day and
safety switch), the exact entry/exit times in your time zone, the stop, and the lot size for
your account. The rules and the safety switch come from research/fx_clock_backtest.py, so the
plan matches the backtest exactly.

Needs 5-minute bars in data/USDJPY.csv and data/EURUSD.csv (the fx_alerts workflow downloads
about 3 years from Dukascopy before running this).

Usage:
  python fx_clock.py              post tomorrow's plan to Discord
  python fx_clock.py --dry-run    print it instead
NOT FINANCIAL ADVICE.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "research"))
import fx_clock_backtest as rules  # noqa: E402

import bot  # noqa: E402

log = logging.getLogger("fx-clock")
NOTES = {
    "yen_buy": "Japanese companies buy dollars before the 9:55 Tokyo fix on settlement days",
    "yen_short": "the dollar tends to fall back after the 9:55 Tokyo fix",
    "euro_short": "the euro tends to weaken during European office hours",
}


def lots(pair: str, size_pct: float, account: float, price: float) -> float:
    units = account * size_pct / 100 / (1.0 if pair == "USDJPY" else price)
    return units / 100000


def plan(cfg: dict, data: dict, now: pd.Timestamp) -> tuple[str, list[dict]]:
    fx = cfg.get("fx_clock", {})
    times = float(fx.get("size_times", 1.0))
    account = float(fx.get("account_usd", 1000))
    user_tz = fx.get("timezone", "UTC")
    target = (now.tz_convert("Asia/Tokyo") + pd.Timedelta(hours=6)).normalize()  # the coming Tokyo trading day
    while target.weekday() > 4:
        target += pd.Timedelta(days=1)
    items = []
    for row in rules.TRADES:
        tag, pair, side, clock, en, ex, w, sd, settle_only, stop_pct = row
        if settle_only and not rules.settlement_day(target):
            continue
        hist = rules.run(data[pair], row)
        n = rules.SWITCH[settle_only]
        recent = hist["paper_file_bp"].tail(n)
        on = len(recent) < n or recent.sum() > 0
        tz = "Asia/Tokyo" if clock == "Tokyo" else "Europe/London"
        day = pd.Timestamp(target.date(), tz=tz)
        t_in = day + pd.Timedelta(hours=en[0], minutes=en[1])
        t_out = day + pd.Timedelta(hours=ex[0], minutes=ex[1])
        size_pct = w * 629.0 * times * 10 / sd
        price = float(data[pair]["close"].iloc[-1])
        lot = lots(pair, size_pct, account, price)
        items.append({"tag": tag, "pair": pair, "side": "BUY" if side > 0 else "SELL", "on": on,
                      "switch_sum": float(recent.sum()), "in": t_in.tz_convert(user_tz), "out": t_out.tz_convert(user_tz),
                      "in_local": t_in, "stop_pct": stop_pct, "lots": lot, "note": NOTES[tag],
                      "min_account": 0.01 / lot * account if lot > 0 else math.inf})
    return target.date().isoformat(), items


def embed(day: str, items: list[dict], cfg: dict) -> dict:
    fx = cfg.get("fx_clock", {})
    tzname = fx.get("timezone", "UTC")
    lines = []
    for it in items:
        if not it["on"]:
            lines.append(f"⏸️ **{it['side']} {it['pair']}** ({it['tag']}): skipped, the safety switch is off "
                         f"(recent results {it['switch_sum']:+.0f} bp).")
            continue
        size = f"{math.floor(it['lots'] * 100) / 100:.2f} lots" if it["lots"] >= 0.01 else \
            f"⚠️ {it['lots']:.4f} lots, below the 0.01 minimum (needs about ${it['min_account']:,.0f} to size correctly). Skip it or use a demo."
        stop_dir = "below" if it["side"] == "BUY" else "above"
        lines.append(
            f"{'🟢' if it['side'] == 'BUY' else '🔴'} **{it['side']} {it['pair']}** ({it['tag']})\n"
            f"Open: **{it['in']:%a %H:%M}** · Close: **{it['out']:%H:%M}** ({tzname})\n"
            f"Stop-loss: {it['stop_pct']}% {stop_dir} your entry price · No take-profit, close at the time\n"
            f"Size: {size}\n_Why: {it['note']}._")
    if not items:
        lines.append("Only the euro trade runs on non-settlement days, and nothing is scheduled.")
    return {"embeds": [{
        "title": f"📅 Forex clock plan for {day}",
        "description": "\n\n".join(lines)[:4000],
        "color": 0x3498DB,
        "footer": {"text": f"Size {fx.get('size_times', 1.0)}x for a ${fx.get('account_usd', 1000):,.0f} account. "
                           "Backtest 2021-2026 (FxPro Raw): about 8% a year at 1.0x, 16% worst drop. Not financial advice."},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }]}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--data", default=str(HERE / "data"))
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv(HERE / ".env")
    load_dotenv(HERE / "secrets.env")
    cfg = json.loads(bot.CONFIG_PATH.read_text())
    if not cfg.get("fx_clock", {}).get("enabled", False):
        log.info("fx_clock is disabled in config.json")
        return
    data = {p_: rules.load(Path(args.data) / f"{p_}.csv") for p_ in ("USDJPY", "EURUSD")}
    day, items = plan(cfg, data, pd.Timestamp.now(tz="UTC"))
    payload = embed(day, items, cfg)
    url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if args.dry_run or not url:
        print(json.dumps(payload, indent=2, default=str))
        return
    state = bot.load_state()
    if state.get("FX_PLAN") == day:
        log.info("plan for %s already posted", day)
        return
    bot.post_to_discord(url, payload)
    state["FX_PLAN"] = day
    bot.save_state(state)
    log.info("posted plan for %s", day)


if __name__ == "__main__":
    main()
