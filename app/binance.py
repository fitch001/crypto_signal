"""USDT-perp public price verification, source priority 币安 > 欧易 > Bitget.

Binance first (REST here + WebSocket feed in feed.py); coins Binance
doesn't list fall back to OKX USDT-SWAP, then Bitget USDT-FUTURES,
both public REST. All three missing -> 无核验 (never guess a price).
Prices are latest-trade price on every venue, converted back to
signal terms for multiplier coins (1000PEPE etc.).
"""
import asyncio

import httpx

FAPI = "https://fapi.binance.com"
OKX = "https://www.okx.com"
BITGET = "https://api.bitget.com"
# coin -> (binance symbol, divisor to convert price back to signal terms)
MULT = {"PEPE": ("1000PEPEUSDT", 1000), "SHIB": ("1000SHIBUSDT", 1000),
        "FLOKI": ("1000FLOKIUSDT", 1000), "BONK": ("1000BONKUSDT", 1000),
        "LUNC": ("1000LUNCUSDT", 1000)}
# No hardcoded exclusions: TradFi perps (XAU/XAG/WTI, NVDA/TSLA/...)
# are listed on these venues now, so every coin is actually checked
# 币安 -> 欧易 -> Bitget; only all-three-missing means 无核验.
NO_VERIFY = {None, ""}
SOURCES = ("币安", "欧易", "Bitget")


def symbol_for(coin):
    if coin in NO_VERIFY:
        return None, 1
    coin = coin.upper()
    if coin in MULT:
        return MULT[coin]
    return f"{coin}USDT", 1


def candidates(coin):
    """{source: [(venue_symbol, divisor), ...]} in priority order.

    Multiplier coins try the plain name first on OKX/Bitget (their
    PEPE perp prices in PEPE terms), then the 1000x name divided back.
    Only exact-name variants are tried; nothing is approximated."""
    if coin in NO_VERIFY:
        return {}
    coin = coin.upper()
    sym, div = symbol_for(coin)
    okx = [(f"{coin}-USDT-SWAP", 1)]
    bitget = [(f"{coin}USDT", 1)]
    if coin in MULT:
        okx.append((f"1000{coin}-USDT-SWAP", 1000))
        bitget.append((f"1000{coin}USDT", 1000))
    return {"币安": [(sym, div)], "欧易": okx, "Bitget": bitget}


async def _try_binance(client, sym):
    r = await client.get(f"{FAPI}/fapi/v1/ticker/price",
                         params={"symbol": sym})
    if r.status_code != 200:
        return None
    return float(r.json()["price"])


async def _try_okx(client, inst):
    r = await client.get(f"{OKX}/api/v5/market/ticker",
                         params={"instId": inst})
    if r.status_code != 200:
        return None
    body = r.json()
    data = body.get("data") or []
    if str(body.get("code")) != "0" or not data:
        return None
    return float(data[0]["last"])


async def _try_bitget(client, sym):
    r = await client.get(f"{BITGET}/api/v2/mix/market/ticker",
                         params={"symbol": sym,
                                 "productType": "USDT-FUTURES"})
    if r.status_code != 200:
        return None
    body = r.json()
    data = body.get("data") or []
    if str(body.get("code")) != "00000" or not data:
        return None
    return float(data[0]["lastPr"])


_TRY = {"币安": _try_binance, "欧易": _try_okx, "Bitget": _try_bitget}


async def _fetch_one(client, coin):
    """(price_in_signal_terms, source) or (None, None). Priority order;
    a venue that errors or doesn't list the coin falls through."""
    for source in SOURCES:
        for sym, div in candidates(coin).get(source, []):
            try:
                raw = await _TRY[source](client, sym)
            except Exception:
                raw = None
            if raw and raw > 0:
                return raw / div, source
    return None, None


async def fetch_prices_with_source(coins, proxy="", transport=None):
    """Return {coin: (price or None, source or None)}."""
    coins = list(dict.fromkeys(coins))
    out = {c: (None, None) for c in coins}
    todo = [c for c in coins if candidates(c)]
    if not todo:
        return out
    kwargs = {"timeout": 10, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    if transport is not None:
        kwargs["transport"] = transport
    sem = asyncio.Semaphore(8)

    async with httpx.AsyncClient(**kwargs) as client:
        async def one(coin):
            async with sem:
                out[coin] = await _fetch_one(client, coin)
        await asyncio.gather(*(one(c) for c in todo))
    return out


async def fetch_prices(coins, proxy=""):
    """Return {coin: price_in_signal_terms or None} (source dropped)."""
    got = await fetch_prices_with_source(coins, proxy)
    return {c: price for c, (price, _src) in got.items()}


def evaluate(sig, price):
    """Return (dist_pct, verify_text, remove_reason or None, was_untriggered)."""
    if price is None:
        return None, "无核验", None, sig.get("was_untriggered", 0)
    entry = sig.get("entry") or []
    dist = None
    if entry:
        nearest = min(entry, key=lambda e: abs(e - price))
        dist = (price - nearest) / nearest * 100 if nearest else None
    direction, sl, tp = sig.get("direction"), sig.get("sl"), sig.get("tp") or []
    remove = None
    if direction == "long":
        if sl and price <= sl:
            remove = "stopped"
        elif tp and price >= min(tp):
            remove = "take_profit"
    elif direction == "short":
        if sl and price >= sl:
            remove = "stopped"
        elif tp and price <= max(tp):
            remove = "take_profit"
    # triggered: only remove if it was previously seen untriggered, so
    # market-entry signals don't vanish the moment they arrive.
    was = sig.get("was_untriggered", 0)
    if entry and direction in ("long", "short") and not remove:
        crossed = price <= max(entry) if direction == "long" else price >= min(entry)
        if crossed and was:
            remove = "triggered"
        elif not crossed:
            was = 1
    verify = {"stopped": "已过止损", "take_profit": "已到止盈",
              "triggered": "已触发"}.get(remove, "已核验")
    return dist, verify, remove, was
