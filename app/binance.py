"""USDT-perp public price verification, source priority 币安 > 欧易 > Bitget.

Binance first (REST here + WebSocket feed in feed.py); coins Binance
doesn't list fall back to OKX USDT-SWAP, then Bitget USDT-FUTURES,
both public REST. All three missing -> 无核验 (never guess a price).
Prices are latest-trade price on every venue, converted back to
signal terms for multiplier coins (1000PEPE etc.).
"""
import asyncio
import logging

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


log = logging.getLogger("signal-app.price")

# Sticky source state per coin. A venue is only abandoned when it
# explicitly says the symbol does not exist, several rounds in a row;
# network/timeout/5xx/rate-limit failures keep the confirmed source
# (price just pauses a round) instead of flapping the label to the
# next venue. {coin: {"source", "invalid_streak", "rounds"}}
_sticky = {}
DEMOTE_AFTER = 3        # consecutive explicit-invalid rounds to demote
PROMOTE_EVERY = 15      # rounds between re-probes of higher venues


def reset_sticky():
    _sticky.clear()


# (status, price): status in ok | invalid (symbol does not exist) |
# failed (network/timeout/5xx/rate-limit: no information about listing)
async def _try_binance(client, sym):
    r = await client.get(f"{FAPI}/fapi/v1/ticker/price",
                         params={"symbol": sym})
    if r.status_code == 200:
        return "ok", float(r.json()["price"])
    try:
        code = r.json().get("code")
    except Exception:
        code = None
    if code == -1121:            # Invalid symbol
        return "invalid", None
    return "failed", None


async def _try_okx(client, inst):
    r = await client.get(f"{OKX}/api/v5/market/ticker",
                         params={"instId": inst})
    if r.status_code != 200:
        return "failed", None
    body = r.json()
    code = str(body.get("code"))
    data = body.get("data") or []
    if code == "0" and data:
        return "ok", float(data[0]["last"])
    if code == "51001":          # Instrument ID doesn't exist
        return "invalid", None
    return "failed", None        # e.g. 50011 rate limit


async def _try_bitget(client, sym):
    r = await client.get(f"{BITGET}/api/v2/mix/market/ticker",
                         params={"symbol": sym,
                                 "productType": "USDT-FUTURES"})
    try:
        body = r.json()
    except Exception:
        body = {}
    code = str(body.get("code"))
    data = body.get("data") or []
    if r.status_code == 200 and code == "00000" and data:
        return "ok", float(data[0]["lastPr"])
    if code in ("40034", "40768"):   # symbol does not exist
        return "invalid", None
    return "failed", None


_TRY = {"币安": _try_binance, "欧易": _try_okx, "Bitget": _try_bitget}


async def _try_venue(client, coin, source):
    """Try a venue's name variants: ok wins; invalid only when every
    variant is explicitly invalid; any failure makes it failed."""
    saw_failed = False
    for sym, div in candidates(coin).get(source, []):
        try:
            status, raw = await _TRY[source](client, sym)
        except Exception:
            status, raw = "failed", None
        if status == "ok" and raw and raw > 0:
            return "ok", raw / div
        if status == "failed":
            saw_failed = True
    return ("failed", None) if saw_failed else ("invalid", None)


async def _fetch_one(client, coin, known_source=None):
    """(price, source) with sticky source. price None + source set
    means: keep last price/label, this round just failed. (None, None)
    only when every venue explicitly lacks the coin."""
    st = _sticky.setdefault(coin, {"source": None, "invalid_streak": 0,
                                    "rounds": 0})
    if st["source"] is None and known_source in SOURCES:
        st["source"] = known_source     # seed from board after restart
    st["rounds"] += 1
    cur = st["source"]
    if cur is None:
        # Unconfirmed: walk priority order, but a failed (not invalid)
        # venue stops the walk -- falling through on a network blip is
        # exactly what made labels flap to 欧易/Bitget.
        for source in SOURCES:
            status, price = await _try_venue(client, coin, source)
            if status == "ok":
                st.update(source=source, invalid_streak=0)
                return price, source
            if status == "failed":
                log.info("%s %s 请求失败（未确认来源），本轮不降级",
                         coin, source)
                return None, None
        return None, None               # all explicitly invalid
    # Confirmed source: low-frequency re-probe of higher venues so a
    # coin newly listed on 币安 can be promoted back.
    idx = SOURCES.index(cur)
    if idx > 0 and st["rounds"] % PROMOTE_EVERY == 0:
        for source in SOURCES[:idx]:
            status, price = await _try_venue(client, coin, source)
            if status == "ok":
                log.info("%s 来源回升 %s -> %s（高优先级已上线）",
                         coin, cur, source)
                st.update(source=source, invalid_streak=0)
                return price, source
            if status == "failed":
                break                   # no info; stay put
    status, price = await _try_venue(client, coin, cur)
    if status == "ok":
        st["invalid_streak"] = 0
        return price, cur
    if status == "failed":
        log.info("%s %s 请求失败，保留来源等下轮", coin, cur)
        return None, cur
    # Explicitly invalid at the confirmed venue: require consecutive
    # rounds before demoting (delisting vs venue-side glitch).
    st["invalid_streak"] += 1
    if st["invalid_streak"] < DEMOTE_AFTER:
        log.info("%s %s 明确无效 %d/%d 轮，暂保留来源",
                 coin, cur, st["invalid_streak"], DEMOTE_AFTER)
        return None, cur
    for source in SOURCES[idx + 1:]:
        status, price = await _try_venue(client, coin, source)
        if status == "ok":
            log.info("%s 来源迁移 %s -> %s（连续 %d 轮明确无效）",
                     coin, cur, source, st["invalid_streak"])
            st.update(source=source, invalid_streak=0)
            return price, source
        if status == "failed":
            return None, cur            # keep label, retry next round
    log.info("%s 三家均明确无效（原来源 %s 连续 %d 轮），标无核验",
             coin, cur, st["invalid_streak"])
    st.update(source=None, invalid_streak=0)
    return None, None


async def fetch_prices_with_source(coins, proxy="", transport=None,
                                   known_sources=None):
    """Return {coin: (price or None, source or None)}; known_sources
    seeds sticky state from the board (restart continuity)."""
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
    known_sources = known_sources or {}

    async with httpx.AsyncClient(**kwargs) as client:
        async def one(coin):
            async with sem:
                out[coin] = await _fetch_one(
                    client, coin, known_sources.get(coin))
        await asyncio.gather(*(one(c) for c in todo))
    return out


def parse_ticker_price_list(data, coins):
    """全市场 ticker/price 列表 -> {coin: price(信号口径)}。"""
    by_sym = {}
    if isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and row.get("symbol"):
                try:
                    by_sym[row["symbol"]] = float(row["price"])
                except (TypeError, ValueError, KeyError):
                    pass
    out = {}
    for coin in coins:
        for sym, div in candidates(coin).get("币安", []):
            if sym in by_sym and by_sym[sym] > 0:
                out[coin] = by_sym[sym] / div
                break
    return out


async def fetch_binance_prices_fast(coins, proxy="", transport=None):
    """币安 REST 准实时兜底: 一次拉全市场价 (权重低, 1 秒一轮安全)。
    -> ({coin: price}, status) status: ok|failed|rate_limited。
    合约 WS 被代理出口限制时用它每秒刷价, 图表/卡片同受益。"""
    coins = [c for c in dict.fromkeys(coins) if candidates(c)]
    if not coins:
        return {}, "ok"
    kwargs = {"timeout": 5, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    if transport is not None:
        kwargs["transport"] = transport
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(f"{FAPI}/fapi/v1/ticker/price")
    except Exception:
        return {}, "failed"
    if r.status_code == 429 or r.status_code == 418:
        return {}, "rate_limited"
    if r.status_code != 200:
        return {}, "failed"
    try:
        return parse_ticker_price_list(r.json(), coins), "ok"
    except Exception:
        return {}, "failed"


async def fetch_prices(coins, proxy=""):
    """Return {coin: price_in_signal_terms or None} (source dropped)."""
    got = await fetch_prices_with_source(coins, proxy)
    return {c: price for c, (price, _src) in got.items()}



# 入场状态机 (v4.17): 只前进不回退; 已止盈/已止损为终态, 先到者胜。
# 状态只作卡片标注, 不再触发自动下板 (移除由用户手动决定);
# 12 小时过期仍由 db.board() 的时间窗执行。
ENTRY_STATES = ("状态未知", "未入场", "已入场", "已止盈", "已止损")
_STATE_RANK = {"状态未知": 0, "未入场": 1, "已入场": 2,
               "已止盈": 3, "已止损": 3}


def state_rank(state):
    return _STATE_RANK.get(state, 0)


def evaluate(sig, price, now=None):
    """Return (dist_pct, verify_text, entry_state, entry_state_at).

    限价单现价触及入场价/区间边缘=已入场 (做多 price<=区间上沿,
    做空 price>=区间下沿); 市价单 (无入场价) 默认已入场; 入场后
    触及第一止盈=已止盈、触及止损=已止损。未入场过不进终态：价格在止盈上方但没触及入场=未入场。无核验价且从未判定过=状态未知;
    已有状态时无价不回退。"""
    import time as _time
    now = now or _time.time()
    prev = sig.get("entry_state") or "状态未知"
    prev_at = sig.get("entry_state_at")
    if price is None:
        return None, "无核验", prev, prev_at
    entry = [e for e in (sig.get("entry") or []) if e]
    dist = None
    if entry:
        nearest = min(entry, key=lambda e: abs(e - price))
        dist = (price - nearest) / nearest * 100 if nearest else None
    direction, sl, tp = sig.get("direction"), sig.get("sl"), \
        [t for t in (sig.get("tp") or []) if t]
    cand = "状态未知"
    entered_before = state_rank(prev) >= 2
    text = sig.get("raw_text") or sig.get("text") or ""
    if direction == "long":
        # 突破多：价格涨破入场价才算入场（与限价多相反）
        touched = not entry or sig.get("entry_estimated") or \
            (price >= min(entry) if "突破" in text else price <= max(entry))
        if entered_before and sl and price <= sl:
            cand = "已止损"
        elif entered_before and tp and price >= min(tp):
            cand = "已止盈"
        elif touched:
            cand = "已入场"
        else:
            cand = "未入场"
    elif direction == "short":
        # 跌破空：价格跌破入场价才算入场（与限价空相反）
        touched = not entry or sig.get("entry_estimated") or \
            (price <= max(entry) if "跌破" in text else price >= min(entry))
        if entered_before and sl and price >= sl:
            cand = "已止损"
        elif entered_before and tp and price <= max(tp):
            cand = "已止盈"
        elif touched:
            cand = "已入场"
        else:
            cand = "未入场"
    if state_rank(cand) > state_rank(prev):
        return dist, "已核验", cand, now
    return dist, "已核验", prev, prev_at


async def price_at_time(coin, ts, proxy="", transport=None):
    """消息时刻的交易所价（1 分钟 K 线收盘价），币安>欧易>Bitget。

    市价单无明确点位时入场估算用。返回 (price, source)，
    三家都拉不到返回 (None, None)，不猜价。"""
    if not coin or not ts:
        return None, None
    minute = int(ts // 60 * 60)
    kwargs = {"timeout": 10, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        for source in SOURCES:
            for sym, div in candidates(coin).get(source, []):
                try:
                    if source == "币安":
                        r = await client.get(
                            f"{FAPI}/fapi/v1/klines",
                            params={"symbol": sym, "interval": "1m",
                                    "startTime": minute * 1000,
                                    "endTime": (minute + 60) * 1000 - 1,
                                    "limit": 1})
                        rows = r.json() if r.status_code == 200 else []
                        if rows:
                            return float(rows[0][4]) / div, source
                    elif source == "欧易":
                        r = await client.get(
                            f"{OKX}/api/v5/market/history-candles",
                            params={"instId": sym, "bar": "1m",
                                    "after": (minute + 60) * 1000,
                                    "before": (minute - 60) * 1000,
                                    "limit": 3})
                        body = r.json() if r.status_code == 200 else {}
                        for row in body.get("data") or []:
                            if int(row[0]) // 1000 == minute:
                                return float(row[4]) / div, source
                    else:
                        r = await client.get(
                            f"{BITGET}/api/v2/mix/market/candles",
                            params={"symbol": sym,
                                    "productType": "USDT-FUTURES",
                                    "granularity": "1m",
                                    "startTime": minute * 1000,
                                    "endTime": (minute + 60) * 1000 - 1,
                                    "limit": 1})
                        body = r.json() if r.status_code == 200 else {}
                        rows = body.get("data") or []
                        if rows:
                            return float(rows[0][4]) / div, source
                except Exception:
                    continue
    return None, None
