"""自建实时图表 K 线数据：直连币安 / 欧易 / Bitget 合约公开接口。

历史 K 线走 REST（无账号无 Key，代理复用设置），当前 K 线由前端用
现有行情流 SSE tick 逐秒更新。币种命名与倍数币换算沿用
binance.candidates（PEPE 币安 1000PEPEUSDT 除 1000，欧易/Bitget
先 plain 名后 1000x 名），价格口径与看板现价一致（最新成交价、
信号计价）。指标（布林带/EMA）在前端计算。
"""
import httpx

from . import binance

INTERVALS = ("1m", "3m", "5m", "15m", "1h", "4h", "1d")
# 各家周期参数写法
_VENUE_INTERVAL = {
    "币安": {"1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m",
             "1h": "1h", "4h": "4h", "1d": "1d"},
    "欧易": {"1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m",
             "1h": "1H", "4h": "4H", "1d": "1Dutc"},
    "Bitget": {"1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m",
               "1h": "1H", "4h": "4H", "1d": "1D"},
}
# 欧易 /market/candles 上限 300 根，其余两家取 500 根
_LIMIT = {"币安": 500, "欧易": 300, "Bitget": 500}


class ChartError(Exception):
    """K 线拉取失败，message 直接给前端提示。"""


def normalize_coin(coin):
    coin = str(coin or "").strip().upper()
    for suffix in ("/USDT", "-USDT", "USDT"):
        if coin.endswith(suffix) and len(coin) > len(suffix):
            coin = coin[:-len(suffix)]
            break
    if coin.startswith("1000") and len(coin) > 4 \
            and coin[4:] in binance.MULT:
        coin = coin[4:]
    return coin or "BTC"


def _candle(ts_ms, o, h, l, c, vol, divisor):
    return {"time": int(ts_ms) // 1000,
            "open": float(o) / divisor, "high": float(h) / divisor,
            "low": float(l) / divisor, "close": float(c) / divisor,
            "volume": float(vol or 0)}


def _clean(candles):
    """按时间升序去重（同时间保留最后一根），丢掉价格非正的脏数据。"""
    by_time = {}
    for cd in candles:
        if cd["close"] > 0 and cd["high"] >= cd["low"]:
            by_time[cd["time"]] = cd
    return [by_time[t] for t in sorted(by_time)]


def parse_binance_klines(rows, divisor=1):
    # [[openTime, o, h, l, c, volume, closeTime, ...], ...] 升序
    return _clean([_candle(r[0], r[1], r[2], r[3], r[4], r[5], divisor)
                   for r in rows or []])


def parse_okx_candles(rows, divisor=1):
    # [[ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm], ...] 降序
    return _clean([_candle(r[0], r[1], r[2], r[3], r[4], r[5], divisor)
                   for r in rows or []])


def parse_bitget_candles(rows, divisor=1):
    # [[ts, o, h, l, c, baseVol, quoteVol], ...]
    return _clean([_candle(r[0], r[1], r[2], r[3], r[4], r[5], divisor)
                   for r in rows or []])


_PARSERS = {"币安": parse_binance_klines, "欧易": parse_okx_candles,
            "Bitget": parse_bitget_candles}


async def _try_klines(client, source, symbol, interval):
    """(status, candles): ok | invalid（交易对不存在）| failed（网络等）。"""
    bar = _VENUE_INTERVAL[source][interval]
    limit = _LIMIT[source]
    if source == "币安":
        r = await client.get(f"{binance.FAPI}/fapi/v1/klines", params={
            "symbol": symbol, "interval": bar, "limit": limit})
        if r.status_code == 200:
            return "ok", parse_binance_klines(r.json())
        try:
            code = r.json().get("code")
        except Exception:
            code = None
        return ("invalid" if code == -1121 else "failed"), None
    if source == "欧易":
        r = await client.get(f"{binance.OKX}/api/v5/market/candles",
                             params={"instId": symbol, "bar": bar,
                                     "limit": limit})
        if r.status_code != 200:
            return "failed", None
        body = r.json()
        code = str(body.get("code"))
        if code == "0":
            return "ok", parse_okx_candles(body.get("data"))
        return ("invalid" if code == "51001" else "failed"), None
    r = await client.get(f"{binance.BITGET}/api/v2/mix/market/candles",
                         params={"symbol": symbol,
                                 "productType": "USDT-FUTURES",
                                 "granularity": bar, "limit": limit})
    try:
        body = r.json()
    except Exception:
        body = {}
    code = str(body.get("code"))
    if r.status_code == 200 and code == "00000":
        return "ok", parse_bitget_candles(body.get("data"))
    return ("invalid" if code in ("40034", "40768") else "failed"), None


async def fetch_klines(coin, source="币安", interval="15m", proxy="",
                       transport=None):
    """拉一页历史 K 线。返回 {coin, source, symbol, interval, candles}。

    指定交易所请求失败（网络/代理/限流）时自动换另外两家兜底，
    返回的 source 为实际来源；指定交易所明确没有该合约时不换家，
    直接报错让用户决定。"""
    coin = normalize_coin(coin)
    if source not in binance.SOURCES:
        source = "币安"
    if interval not in INTERVALS:
        interval = "15m"
    if not binance.candidates(coin).get(source, []):
        raise ChartError(f"无法识别币种 {coin}")
    kwargs = {"timeout": 15, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    if transport is not None:
        kwargs["transport"] = transport
    order = [source] + [s for s in binance.SOURCES if s != source]
    async with httpx.AsyncClient(**kwargs) as client:
        for src in order:
            saw_failed = False
            for symbol, divisor in binance.candidates(coin).get(src, []):
                try:
                    status, candles = await _try_klines(
                        client, src, symbol, interval)
                except Exception:
                    status, candles = "failed", None
                if status == "ok" and candles:
                    if divisor != 1:
                        for cd in candles:
                            for k in ("open", "high", "low", "close"):
                                cd[k] /= divisor
                    return {"coin": coin, "source": src, "symbol": symbol,
                            "interval": interval, "candles": candles,
                            "requested_source": source}
                if status == "failed":
                    saw_failed = True
            if src == source and not saw_failed:
                raise ChartError(
                    f"{source}没有 {coin} 的 USDT 永续合约，换一家交易所试试")
    raise ChartError(
        f"{source} K 线接口请求失败（网络/代理/限流），另外两家也未拉到；"
        f"稍后重试，若持续失败检查设置里的代理是否放行交易所域名")
