"""信号分析用指标数据：后端按图表同口径计算，喂给大模型。

口径与图表一致：EMA 首根收盘种子递推（k=2/(n+1)）、布林带
20/2 总体标准差、MACD(12,26,9) 标准 EMA 递推；RSI14 与
ATR14 用 Wilder 平滑。K 线复用 chart.fetch_klines（三家合约、
价格来源优先级同看板）；资金费率/OI 取币安合约公开接口。
任何一环拉不到都标注缺失，绝不阻塞分析、绝不编造。
"""
import asyncio
import logging
import math
import time
from datetime import datetime, timezone, timedelta

import httpx

from . import binance, chart

log = logging.getLogger("signal-app.indicators")

TIMEFRAMES = (("1d", "日线"), ("4h", "4H"), ("1h", "1H"), ("15m", "15m"))
_cache = {}          # (coin, source) -> (ts, text)
CACHE_SECS = 60


def ema_values(closes, n):
    k = 2 / (n + 1)
    out, e = [], None
    for c in closes:
        e = c if e is None else c * k + e * (1 - k)
        out.append(e)
    return out


def bollinger_values(closes, n=20, mult=2):
    up, mid, lo = [], [], []
    for i in range(len(closes)):
        if i < n - 1:
            up.append(None); mid.append(None); lo.append(None)
            continue
        w = closes[i - n + 1:i + 1]
        m = sum(w) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        mid.append(m); up.append(m + mult * sd); lo.append(m - mult * sd)
    return up, mid, lo


def rsi_values(closes, n=14):
    """Wilder 平滑 RSI；前 n 根为 None。"""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0); losses += max(-d, 0.0)
    avg_g, avg_l = gains / n, losses / n
    out[n] = 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (n - 1) + max(d, 0.0)) / n
        avg_l = (avg_l * (n - 1) + max(-d, 0.0)) / n
        out[i] = 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)
    return out


def macd_values(closes, fast=12, slow=26, signal=9):
    ef, es = ema_values(closes, fast), ema_values(closes, slow)
    dif = [a - b for a, b in zip(ef, es)]
    dea = ema_values(dif, signal)
    hist = [a - b for a, b in zip(dif, dea)]
    return dif, dea, hist


def atr_values(candles, n=14):
    """Wilder 平滑 ATR；前 n-1 根为 None。"""
    out = [None] * len(candles)
    if len(candles) < n:
        return out
    trs = []
    for i, cd in enumerate(candles):
        if i == 0:
            trs.append(cd["high"] - cd["low"])
        else:
            pc = candles[i - 1]["close"]
            trs.append(max(cd["high"] - cd["low"],
                           abs(cd["high"] - pc), abs(cd["low"] - pc)))
    atr = sum(trs[:n]) / n
    out[n - 1] = atr
    for i in range(n, len(candles)):
        atr = (atr * (n - 1) + trs[i]) / n
        out[i] = atr
    return out


def _fmt(x, digits=6):
    if x is None or not math.isfinite(x):
        return "—"
    return f"{x:.{digits}g}"


def summarize(candles):
    """一周期 K 线 -> 指标摘要 dict（数据不足的项为 None）。"""
    closes = [c["close"] for c in candles]
    vols = [c.get("volume") or 0 for c in candles]
    last = closes[-1]
    e65 = ema_values(closes, 65)[-1]
    e144 = ema_values(closes, 144)[-1]
    if last > e65 > e144:
        trend = "多头排列（价>EMA65>EMA144）"
    elif last < e65 < e144:
        trend = "空头排列（价<EMA65<EMA144）"
    elif last > e144:
        trend = "价在EMA144上方但均线未多头排列"
    elif last < e144:
        trend = "价在EMA144下方但均线未空头排列"
    else:
        trend = "均线纠缠"
    up, mid, lo = bollinger_values(closes)
    bb = None
    if mid[-1] is not None and up[-1] > lo[-1]:
        pos = (last - lo[-1]) / (up[-1] - lo[-1]) * 100
        bb = {"up": up[-1], "mid": mid[-1], "lo": lo[-1], "pos_pct": pos}
    rsi = rsi_values(closes)[-1]
    dif, dea, hist = macd_values(closes)
    atr = atr_values(candles)[-1]
    vol_chg = None
    if len(vols) >= 40:
        recent = sum(vols[-20:]) / 20
        prior = sum(vols[-40:-20]) / 20
        if prior > 0:
            vol_chg = (recent / prior - 1) * 100
    return {"close": last, "trend": trend, "ema65": e65, "ema144": e144,
            "bb": bb, "rsi": rsi,
            "macd": {"dif": dif[-1], "dea": dea[-1], "hist": hist[-1],
                     "hist_prev": hist[-2] if len(hist) > 1 else None},
            "atr": atr,
            "atr_pct": (atr / last * 100) if atr and last else None,
            "vol_chg_pct": vol_chg, "bars": len(candles)}


def format_summary(label, s):
    bb = s["bb"]
    bb_txt = (f"布林上/中/下 {_fmt(bb['up'])}/{_fmt(bb['mid'])}/"
              f"{_fmt(bb['lo'])}，价位于带内 {bb['pos_pct']:.0f}% 处"
              if bb else "布林 数据不足")
    m = s["macd"]
    hist_dir = ""
    if m["hist_prev"] is not None:
        hist_dir = "（柱扩大）" if abs(m["hist"]) > abs(m["hist_prev"]) \
            else "（柱收缩）"
    vol = (f"近20根均量较前20根 {s['vol_chg_pct']:+.0f}%"
           if s["vol_chg_pct"] is not None else "量能 数据不足")
    return (f"{label}（{s['bars']}根）：收盘 {_fmt(s['close'])}，{s['trend']}，"
            f"EMA65 {_fmt(s['ema65'])}，EMA144 {_fmt(s['ema144'])}；"
            f"{bb_txt}；RSI14 {_fmt(s['rsi'], 4)}；"
            f"MACD DIF {_fmt(m['dif'])} DEA {_fmt(m['dea'])} "
            f"柱 {_fmt(m['hist'])}{hist_dir}；"
            f"ATR14 {_fmt(s['atr'])}"
            f"（约占价 {_fmt(s['atr_pct'], 3)}%）；{vol}")


async def _binance_funding_oi(coin, proxy="", transport=None):
    """币安合约资金费率 + OI 及 24h 变化；拉不到返回缺失说明。"""
    variants = binance.candidates(coin).get("币安", [])
    if not variants:
        return "资金费率/OI：无币安合约符号，缺失"
    sym = variants[0][0]
    kwargs = {"timeout": 10, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    if transport is not None:
        kwargs["transport"] = transport
    funding = oi = oi_chg = None
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(f"{binance.FAPI}/fapi/v1/premiumIndex",
                                 params={"symbol": sym})
            if r.status_code == 200:
                funding = float(r.json()["lastFundingRate"]) * 100
            r = await client.get(f"{binance.FAPI}/fapi/v1/openInterest",
                                 params={"symbol": sym})
            if r.status_code == 200:
                oi = float(r.json()["openInterest"])
            r = await client.get(
                f"{binance.FAPI}/futures/data/openInterestHist",
                params={"symbol": sym, "period": "1h", "limit": 25})
            if r.status_code == 200 and isinstance(r.json(), list) \
                    and len(r.json()) >= 2:
                rows = r.json()
                first = float(rows[0]["sumOpenInterest"])
                lastv = float(rows[-1]["sumOpenInterest"])
                if first > 0:
                    oi_chg = (lastv / first - 1) * 100
    except Exception as e:
        log.info("%s 资金费率/OI 拉取失败：%s", coin, e)
    parts = []
    parts.append(f"资金费率 {funding:+.4f}%" if funding is not None
                 else "资金费率 缺失")
    if oi is not None:
        parts.append(f"OI {_fmt(oi)}"
                     + (f"（24h {oi_chg:+.1f}%）" if oi_chg is not None
                        else "（24h变化缺失）"))
    else:
        parts.append("OI 缺失")
    return "币安合约 " + "，".join(parts)


async def market_context(sig, proxy="", transport=None):
    """信号 -> 指标数据文本（附在分析 user 消息）。无核验币种返回
    缺失说明；任何异常都降级为缺失说明，绝不抛。"""
    coin = (sig or {}).get("coin")
    source = (sig or {}).get("price_source")
    if not coin or source not in binance.SOURCES:
        return ("【指标数据】无核验价格来源，指标数据缺失；"
                "请仅按点位与现价评估并降低置信度，analysis_flags 注明。")
    key = (coin, source)
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_SECS:
        return hit[1]
    lines = []
    missing = []
    results = await asyncio.gather(*(
        chart.fetch_klines(coin, source, interval, proxy,
                           transport=transport)
        for interval, _ in TIMEFRAMES), return_exceptions=True)
    for (interval, label), res in zip(TIMEFRAMES, results):
        if isinstance(res, Exception) or not res.get("candles"):
            missing.append(label)
            lines.append(f"{label}：K线拉取失败，指标缺失")
        else:
            try:
                lines.append(format_summary(label,
                                            summarize(res["candles"])))
            except Exception as e:
                missing.append(label)
                lines.append(f"{label}：指标计算失败（{e}），缺失")
    lines.append(await _binance_funding_oi(coin, proxy, transport))
    tz = timezone(timedelta(hours=8))
    stamp = datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    head = (f"【指标数据】来源 {source} 合约 K 线（后端计算，口径："
            f"EMA首根种子/布林20,2总体标准差/RSI14与ATR14 Wilder/"
            f"MACD12,26,9），拉取时间 {stamp} 北京时间")
    if missing:
        head += f"；缺失周期：{'、'.join(missing)}"
    text = head + "\n" + "\n".join(lines)
    _cache[key] = (now, text)
    return text
