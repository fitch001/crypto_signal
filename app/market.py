"""市场风向数据聚合（全真实数据，无模拟）。

- 衍生品拥挤度：OKX 公开接口（资金费率/持仓量/多空账户比），BTC/ETH
- 宏观资金：DefiLlama 稳定币供应、Alternative.me 恐贪、CoinGecko 全球市值
- 巨鲸流：mempool.space 大额 BTC 交易（免费）+ Whale Alert（设置页填 Key 后启用）
- ETF 资金流：无稳定免费源，明确标未接入，不造数
结果缓存 market_refresh_sec 秒（设置页可调），单模块失败只标该模块。
"""
import threading
import time

import httpx

from . import config

_lock = threading.Lock()
_cache = {"at": 0, "data": None}
UA = {"User-Agent": "Mozilla/5.0"}


def _get(url, **kw):
    r = httpx.get(url, timeout=15, headers=UA, follow_redirects=True, **kw)
    r.raise_for_status()
    return r.json()


def _derivatives():
    out = {}
    for coin in ("BTC", "ETH"):
        d = {}
        fr = _get("https://www.okx.com/api/v5/public/funding-rate",
                  params={"instId": f"{coin}-USDT-SWAP"})["data"][0]
        d["funding"] = float(fr["fundingRate"]) * 100
        oi = _get("https://www.okx.com/api/v5/public/open-interest",
                  params={"instId": f"{coin}-USDT-SWAP"})["data"][0]
        d["oi_usd"] = float(oi.get("oiUsd") or 0)
        ls = _get("https://www.okx.com/api/v5/rubik/stat/contracts/"
                  "long-short-account-ratio",
                  params={"ccy": coin, "period": "1H"})["data"]
        d["ls_ratio"] = float(ls[0][1]) if ls else None
        out[coin] = d
    return out


def _macro(cfg):
    out = {}
    st = _get("https://stablecoins.llama.fi/stablecoins"
              "?includePrices=false")["peggedAssets"]
    total = sum((a.get("circulating") or {}).get("peggedUSD") or 0
                for a in st)
    out["stable_total"] = total
    out["stable_top"] = [
        {"symbol": a["symbol"],
         "cap": (a.get("circulating") or {}).get("peggedUSD") or 0}
        for a in sorted(st, key=lambda a: -(
            (a.get("circulating") or {}).get("peggedUSD") or 0))[:5]]
    fg = _get("https://api.alternative.me/fng/?limit=1")["data"][0]
    out["fear_greed"] = {"value": int(fg["value"]),
                         "label": fg["value_classification"]}
    cg_key = (cfg.get("coingecko_key") or "").strip()
    g = _get("https://api.coingecko.com/api/v3/global",
             headers={**UA, **({"x-cg-demo-api-key": cg_key}
                               if cg_key else {})})["data"]
    out["mcap"] = g["total_market_cap"]["usd"]
    out["mcap_change_24h"] = g["market_cap_change_percentage_24h_usd"]
    out["btc_dominance"] = g["market_cap_percentage"]["btc"]
    return out


def _whales(cfg):
    min_usd = float(cfg.get("whale_min_usd") or 1000000)
    items = []
    # BTC 大额交易（mempool.space，免费）
    price = _get("https://mempool.space/api/v1/prices")["USD"]
    for tx in _get("https://mempool.space/api/mempool/recent"):
        btc = (tx.get("value") or 0) / 1e8
        usd = btc * price
        if usd >= min_usd:
            items.append({"chain": "BTC", "amount": btc, "usd": usd,
                          "txid": tx["txid"], "source": "mempool.space"})
    # Whale Alert（填 Key 后启用，含交易所流入/流出标注）
    key = (cfg.get("whale_alert_key") or "").strip()
    whale_alert = "未接入（设置页填 Whale Alert Key 后启用）"
    if key:
        try:
            d = _get("https://api.whale-alert.io/v1/transactions",
                     params={"api_key": key, "min_value": int(min_usd),
                             "limit": 30})
            for t in d.get("transactions") or []:
                items.append({
                    "chain": (t.get("symbol") or "").upper(),
                    "amount": t.get("amount"), "usd": t.get("amount_usd"),
                    "txid": t.get("hash"), "source": "Whale Alert",
                    "from": (t.get("from") or {}).get("owner") or "未知钱包",
                    "to": (t.get("to") or {}).get("owner") or "未知钱包",
                    "time": t.get("timestamp")})
            whale_alert = "已接入"
        except Exception as e:
            whale_alert = f"拉取失败：{str(e)[:80]}"
    eth_key = (cfg.get("etherscan_key") or "").strip()
    etherscan = "未接入（设置页填 Etherscan Key 后启用 ETH/USDT 大额）"
    if eth_key:
        try:
            d = _get("https://api.etherscan.io/v2/api",
                     params={"chainid": 1, "module": "account",
                             "action": "tokentx",
                             "contractaddress":
                             "0xdAC17F958D2ee523a2206206994597C13D831ec7",
                             "page": 1, "offset": 100, "sort": "desc",
                             "apikey": eth_key})
            for t in d.get("result") or []:
                usd = int(t.get("value") or 0) / 1e6
                if usd >= min_usd:
                    items.append({"chain": "USDT", "amount": usd,
                                  "usd": usd, "txid": t.get("hash"),
                                  "source": "Etherscan",
                                  "time": int(t.get("timeStamp") or 0)})
            etherscan = "已接入"
        except Exception as e:
            etherscan = f"拉取失败：{str(e)[:80]}"
    items.sort(key=lambda x: -(x.get("usd") or 0))
    return {"items": items[:30], "min_usd": min_usd,
            "whale_alert": whale_alert, "etherscan": etherscan}


def snapshot(force=False):
    cfg = config.load()
    ttl = max(15, int(cfg.get("market_refresh_sec") or 60))
    with _lock:
        if not force and _cache["data"] and \
                time.time() - _cache["at"] < ttl:
            return _cache["data"]
    data = {"at": time.time()}
    from concurrent.futures import ThreadPoolExecutor
    jobs = {"derivatives": _derivatives, "macro": lambda: _macro(cfg),
            "whales": lambda: _whales(cfg)}
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {n: ex.submit(fn) for n, fn in jobs.items()}
        for name, fut in futs.items():
            try:
                data[name] = fut.result(timeout=30)
            except Exception as e:
                data[name] = {"error": str(e)[:120]}
    data["etf"] = {"error": "未接入（无稳定免费数据源，不造数）"}
    with _lock:
        _cache["at"] = time.time()
        _cache["data"] = data
    return data
