"""Discord bot with a !scan command, for on-demand checks.

  !scan              scan the whole watchlist in config.json
  !scan TSLA BTC-USD scan just these symbols
  !scan all          scan the S&P 500 + top 50 crypto, list only signals
  !scan stocks       / !scan crypto: just one side

Shows each symbol's price, RSI and EMA trend, and any BUY/SELL signal on the
latest closed daily candle. The automatic daily alerts still come from
bot.py (GitHub Actions); this bot only answers commands.

Needs DISCORD_BOT_TOKEN in .env (see SETUP_SERVER.md). Never share the token.
NOT FINANCIAL ADVICE.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

import discord
from discord.ext import commands
from dotenv import load_dotenv

import bot as core

log = logging.getLogger("scan-bot")
MAX_SYMBOLS = 25


def scan_symbol(symbol: str, cfg: dict) -> dict:
    is_stock = not symbol.upper().endswith(("-USD", "-USDT", "-EUR"))
    bars = core.fetch_bars(symbol, cfg, is_stock=is_stock)
    close = None if bars is None else bars["Close"]
    if close is None or len(close) < cfg["ema_slow"] + 2:
        return {"symbol": symbol, "error": "no data"}
    fast = core.ema(close, cfg["ema_fast"]).iloc[-1]
    slow = core.ema(close, cfg["ema_slow"]).iloc[-1]
    r = core.rsi(close, cfg["rsi_period"]).iloc[-1]
    return {
        "symbol": symbol,
        "price": float(close.iloc[-1]),
        "rsi": float(r),
        "trend": "up" if fast > slow else "down",
        "signals": core.evaluate(close, cfg, bars),
    }


def format_line(res: dict) -> str:
    if "error" in res:
        return f"⚪ **{core.display_name(res['symbol'])}**: no data (check the symbol)"
    trend = "📈" if res["trend"] == "up" else "📉"
    line = f"{trend} **{core.display_name(res['symbol'])}** {core.fmt_price(res['price'])} · RSI {res['rsi']:.0f}"
    for s in res["signals"]:
        lv = s["levels"]
        e = lv["entry"]
        tps = " / ".join(f"{core.fmt_price(t)} ({core.fmt_days(n, lv['time_cap'])})" for t, n in zip(lv["targets"], lv["tp_days"]))
        line += (f"\n  {'🟢' if s['side'] == 'BUY' else '🔴'} **{s['side']}** ({s['reason']})"
                 f"\n  Entry {core.fmt_price(e)} · TP {tps} · SL {core.fmt_price(lv['stop'])} · Hold ≤{lv['time_stop']}d"
                 f" · R:R 1:{lv['best_r']:.1f}" + (" ⚠️ slow" if lv["low_reward"] else ""))
    return line


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    load_dotenv(core.HERE / ".env")
    load_dotenv(core.HERE / "secrets.env")
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set DISCORD_BOT_TOKEN in .env first (see SETUP_SERVER.md).")
    allowed_channel = os.getenv("DISCORD_CHANNEL_ID", "").strip()

    intents = discord.Intents.default()
    intents.message_content = True  # needed for "!" commands; enable it in the Developer Portal too
    client = commands.Bot(command_prefix="!", intents=intents, help_command=None)

    @client.event
    async def on_ready():
        log.info("Logged in as %s", client.user)

    @client.command(name="scan")
    async def scan(ctx: commands.Context, *symbols: str):
        if allowed_channel and str(ctx.channel.id) != allowed_channel:
            return
        cfg = json.loads(core.CONFIG_PATH.read_text())
        if [x.lower() for x in symbols] in (["all"], ["stocks"], ["crypto"]):
            await scan_wide(ctx, cfg, symbols[0].lower())
            return
        watch = [s.upper() for s in symbols] or cfg.get("stocks", []) + cfg.get("crypto", [])
        watch = watch[:MAX_SYMBOLS]
        async with ctx.typing():
            results = await asyncio.gather(*(asyncio.to_thread(scan_symbol, s, cfg) for s in watch))
        hits = sum(len(r.get("signals", [])) for r in results)
        embed = discord.Embed(
            title=f"Scan: {hits} signal(s) on the latest {cfg['interval']} candle",
            description="\n".join(format_line(r) for r in results)[:4000],
            color=0x3498DB,
        )
        embed.set_footer(text="📈/📉 = EMA trend. SL = 1.5x ATR, TP = 1R/2R/3R, ~Nd = est. trading days. Not financial advice.")
        await ctx.reply(embed=embed, mention_author=False)

    async def scan_wide(ctx: commands.Context, cfg: dict, which: str):
        """!scan all / stocks / crypto: S&P 500 and/or top crypto, only symbols with signals."""
        from universe import wide_universe
        stocks, crypto = await asyncio.to_thread(wide_universe, cfg)
        stocks = stocks if which in ("all", "stocks") else []
        crypto = crypto if which in ("all", "crypto") else []
        await ctx.reply(f"Scanning {len(stocks)} stocks and {len(crypto)} coins, this takes a minute or two...", mention_author=False)
        async with ctx.typing():
            hits = [(s, "Stock", g) for s, g in await asyncio.to_thread(core.scan_symbols, stocks, cfg, True)]
            hits += [(s, "Crypto", g) for s, g in await asyncio.to_thread(core.scan_symbols, crypto, cfg, False)]
        if cfg.get("wide_scan", {}).get("hide_slow_movers", True):
            hits = [h for h in hits if not h[2]["levels"]["low_reward"]]
        if not hits:
            await ctx.reply("No worthwhile signals on the latest daily candle.", mention_author=False)
            return
        hits.sort(key=lambda h: (h[2]["side"], h[0]))
        embeds = core.summary_embeds(f"Market scan: {len(hits)} signal(s)", hits)
        for j in range(0, len(embeds), 10):
            await ctx.reply(embeds=[discord.Embed.from_dict(e) for e in embeds[j:j + 10]], mention_author=False)

    @client.command(name="help")
    async def help_cmd(ctx: commands.Context):
        await ctx.reply("`!scan` scans your watchlist. `!scan TSLA BTC-USD` scans specific symbols. "
                        "`!scan all` scans the S&P 500 + top 50 crypto and lists only signals "
                        "(`!scan stocks` / `!scan crypto` for one side).", mention_author=False)

    client.run(token, log_handler=None)


if __name__ == "__main__":
    main()
