"""Symbol lists for the wide scan: the S&P 500 and the top crypto coins.

S&P 500 comes from universe/sp500.txt (bundled). Run `python universe.py --refresh`
to re-download it. Top crypto comes from CoinGecko's free API (by market cap,
stablecoins removed) and is cached for a day in universe/crypto_cache.json, with a
built-in fallback list if CoinGecko can't be reached.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sys
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent / "universe"
SP500_PATH = HERE / "sp500.txt"
CRYPTO_CACHE = HERE / "crypto_cache.json"
SP500_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/markets"

STABLECOINS = {
    "USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "USDS", "PYUSD", "USDD", "BUSD", "FRAX",
    "USD1", "RLUSD", "USDX", "GUSD", "LUSD", "USDP", "EURC", "USD0", "USDTB", "BFUSD", "SUSDE",
}
# Pegged / tokenized assets and thin exchange tokens: they barely move, so signals are meaningless.
NOT_WORTH_SCANNING = {
    "USDG", "USDY", "USYC", "BUIDL", "OUSD", "USDF", "EURSAFO", "U", "XAUT", "PAXG", "LEO", "OKB", "HTX", "WBT",
    "USDL", "USDB", "USTB", "OUSG", "BENJI", "SYRUPUSDC", "XSGD", "EURS",
}
WRAPPED_OR_STAKED = {"WBTC", "WETH", "STETH", "WSTETH", "WEETH", "CBBTC", "RETH", "BTCB", "WBETH", "LBTC", "SOLVBTC", "JITOSOL", "MSOL", "BNSOL"}
CRYPTO_FALLBACK = [
    "BTC", "ETH", "XRP", "BNB", "SOL", "DOGE", "ADA", "TRX", "LINK", "AVAX", "XLM", "HBAR", "SHIB",
    "DOT", "LTC", "BCH", "NEAR", "ICP", "ETC", "AAVE", "ATOM", "FIL", "ALGO", "VET", "XMR", "INJ",
    "OP", "SEI", "WLD", "LDO", "ONDO", "KAS", "RENDER", "FET", "QNT", "CRO", "ENA", "TAO", "SUI", "TON",
]

log = logging.getLogger("universe")


def sp500() -> list[str]:
    lines = SP500_PATH.read_text().splitlines()
    return [s.strip() for s in lines if s.strip() and not s.startswith("#")]


def refresh_sp500() -> int:
    rows = list(csv.DictReader(io.StringIO(requests.get(SP500_URL, timeout=30).text)))
    syms = sorted({r["Symbol"].strip().replace(".", "-") for r in rows if r.get("Symbol")})
    if len(syms) < 400:
        raise RuntimeError(f"S&P 500 download looks wrong ({len(syms)} symbols)")
    SP500_PATH.write_text("# S&P 500 constituents (Yahoo format)\n" + "\n".join(syms) + "\n")
    return len(syms)


def top_crypto(n: int = 50) -> list[str]:
    """Top-n coins by market cap as Yahoo symbols (e.g. BTC-USD)."""
    if CRYPTO_CACHE.exists():
        cached = json.loads(CRYPTO_CACHE.read_text())
        if time.time() - cached.get("ts", 0) < 86400 and len(cached.get("symbols", [])) >= n:
            return cached["symbols"][:n]
    try:
        resp = requests.get(COINGECKO_URL, params={"vs_currency": "usd", "order": "market_cap_desc", "per_page": 150, "page": 1}, timeout=20)
        resp.raise_for_status()
        skip = STABLECOINS | WRAPPED_OR_STAKED | NOT_WORTH_SCANNING
        coins = []
        for c in resp.json():
            sym = c["symbol"].upper()
            price = c.get("current_price") or 0
            name = (c.get("name") or "").lower()
            if sym in skip or not sym.isalnum():
                continue
            move = abs(c.get("price_change_percentage_24h") or 0)
            pegged = 0.97 <= price <= 1.03 and move < 0.5  # sits at $1 and doesn't move
            if pegged or "usd" in name or "dollar" in name or "treasury" in name or "gold" in name:
                continue  # catches new stablecoins / tokenized funds by price or name
            coins.append(sym)
        coins = list(dict.fromkeys(coins))
        symbols = [f"{c}-USD" for c in coins]
        HERE.mkdir(exist_ok=True)
        CRYPTO_CACHE.write_text(json.dumps({"ts": time.time(), "symbols": symbols}))
        return symbols[:n]
    except Exception as e:
        log.warning("CoinGecko unavailable (%s); using built-in crypto list", e)
        return [f"{c}-USD" for c in CRYPTO_FALLBACK[:n]]


def wide_universe(cfg: dict) -> tuple[list[str], list[str]]:
    """(stocks, crypto) for the wide scan, based on config['wide_scan']."""
    ws = cfg.get("wide_scan", {})
    stocks = sp500() if ws.get("sp500", True) else []
    broker = cfg.get("broker_crypto")  # coins your broker actually lists; overrides the CoinGecko top list
    if broker:
        crypto = [c if c.upper().endswith("-USD") else f"{c.upper()}-USD" for c in broker]
    else:
        crypto = top_crypto(ws.get("top_crypto", 50)) if ws.get("top_crypto", 50) else []
    return stocks, crypto


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if "--refresh" in sys.argv:
        print(f"S&P 500 refreshed: {refresh_sp500()} symbols")
    print(f"Top crypto: {', '.join(top_crypto())}")
