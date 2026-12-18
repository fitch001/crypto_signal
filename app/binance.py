"""Binance USDT perpetual public price verification."""
import httpx

FAPI = "https://fapi.binance.com"
# coin -> (binance symbol, divisor to convert price back to signal terms)
MULT = {"PEPE": ("1000PEPEUSDT", 1000), "SHIB": ("1000SHIBUSDT", 1000),
        "FLOKI": ("1000FLOKIUSDT", 1000), "BONK": ("1000BONKUSDT", 1000),
        "LUNC": ("1000LUNCUSDT", 1000)}
NO_VERIFY = {"XAU", "XAG", "WTI", "NVDA", "TSLA", "AAPL", "MSFT", "AMZN",
             "GOOGL", "META", "MU", "AMD", "COIN", "MSTR", None, ""}


def symbol_for(coin):
    if coin in NO_VERIFY:
        return None, 1
    coin = coin.upper()
    if coin in MULT:
        return MULT[coin]
    return f"{coin}USDT", 1


async def fetch_prices(coins, proxy=""):
    """Return {coin: price_in_signal_terms or None}."""
    want = {}
    for c in coins:
        sym, div = symbol_for(c)
        if sym:
            want.setdefault(sym, []).append((c, div))
    out = {c: None for c in coins}
    if not want:
        return out
    kwargs = {"timeout": 10, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**kwargs) as client:
        # one request per symbol keeps it simple and robust to bad symbols
        for sym, targets in want.items():
            try:
                r = await client.get(f"{FAPI}/fapi/v1/ticker/price",
                                     params={"symbol": sym})
                if r.status_code == 200:
                    raw = float(r.json()["price"])
                    for coin, div in targets:
                        out[coin] = raw / div
            except Exception:
                pass
    return out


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
