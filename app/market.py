"""市场风向数据聚合（全真实数据，无模拟）+ 限频调度。

限频规则（用户定）：
- CoinGecko：所有币种打包一次调用；有 Demo Key 时 270 秒拉一次
  （月约 9600 次，利用率 96%），前台看页面时加速 60 秒/次，
  切后台退回 270 秒；无 Key 公开模式 30 秒/次。
- Etherscan 免费版：持续 1 次/秒（日约 86400 次，利用率 86.4%），
  留缓冲给手动查询/重试；UTC 00:00 重置倒计时展示。
- Mempool.space：REST 20 秒/次，HTTP 429 指数退避（翻倍，最长 5 分钟）。
- 衍生品 OKX、稳定币 DefiLlama、恐贪：60 秒缓存。
- ETF 资金流：无稳定免费源，明确标未接入，不造数。
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx

from . import config
from .market_pkg import labels, verdict as verdict_pkg
from .market_pkg.scheduler import scheduler

UA = {"User-Agent": "Mozilla/5.0"}
_src = {}          # name -> {at, data}
_src_lock = threading.Lock()
_eth_last = [0.0]  # Etherscan 1 次/秒
_eth_day = ["", 0]  # [UTC日期, 当日次数]
_mempool_backoff = [20.0]


def _get(url, **kw):
    kw.setdefault("headers", UA)
    proxy = (config.load().get("proxy") or "").strip() or None
    with httpx.Client(timeout=15, follow_redirects=True,
                      proxy=proxy) as client:
        r = client.get(url, **kw)
    r.raise_for_status()
    return r.json()


def _cached(name, ttl, fn):
    now = time.time()
    with _src_lock:
        hit = _src.get(name)
        if hit and now - hit["at"] < ttl:
            return hit["data"]
    data = fn()
    with _src_lock:
        _src[name] = {"at": time.time(), "data": data}
    return data


def _derivatives():
    def fetch():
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
            try:
                oih = _get("https://www.okx.com/api/v5/rubik/stat/"
                           "contracts/open-interest-volume",
                           params={"ccy": coin, "period": "1H"})["data"]
                if len(oih) > 1 and float(oih[1][1]):
                    d["oi_change_1h"] = (float(oih[0][1])
                                         / float(oih[1][1]) - 1) * 100
            except Exception:
                pass
            try:
                liq = _get("https://www.okx.com/api/v5/public/"
                           "liquidation-orders",
                           params={"instType": "SWAP",
                                   "uly": f"{coin}-USDT",
                                   "state": "filled", "limit": 100})
                long_usd = short_usd = 0.0
                for row in liq.get("data") or []:
                    for det in row.get("details") or []:
                        ct_val = {"BTC": 0.01, "ETH": 0.1}.get(coin, 0.01)
                        usd = float(det.get("sz") or 0) * float(
                            det.get("bkPx") or 0) * ct_val
                        if det.get("posSide") == "long":
                            long_usd += usd
                        else:
                            short_usd += usd
                d["liq_long"] = long_usd
                d["liq_short"] = short_usd
            except Exception:
                pass
            out[coin] = d
        return out
    return _cached("derivatives", 60, fetch)


def _macro(cfg, active):
    def cg():
        key = (cfg.get("coingecko_key") or "").strip()
        g = _get("https://api.coingecko.com/api/v3/global",
                 headers={**UA, **({"x-cg-demo-api-key": key}
                                   if key else {})})["data"]
        return {"mcap": g["total_market_cap"]["usd"],
                "mcap_change_24h":
                g["market_cap_change_percentage_24h_usd"],
                "btc_dominance": g["market_cap_percentage"]["btc"]}
    key = (cfg.get("coingecko_key") or "").strip()
    cg_ttl = scheduler.coingecko_ttl(bool(key), active)
    out = dict(_cached("coingecko", cg_ttl, cg))
    out["cg_ttl"] = cg_ttl

    def stable_fear():
        st = _get("https://stablecoins.llama.fi/stablecoins"
                  "?includePrices=false")["peggedAssets"]
        total = sum((a.get("circulating") or {}).get("peggedUSD") or 0
                    for a in st)
        top = [{"symbol": a["symbol"],
                "cap": (a.get("circulating") or {}).get("peggedUSD") or 0}
               for a in sorted(st, key=lambda a: -(
                   (a.get("circulating") or {}).get("peggedUSD") or 0))[:5]]
        fg = _get("https://api.alternative.me/fng/?limit=1")["data"][0]
        return {"stable_total": total, "stable_top": top,
                "fear_greed": {"value": int(fg["value"]),
                               "label": fg["value_classification"]}}
    out.update(_cached("stable_fear", 300, stable_fear))
    return out


def _mempool_whales(min_usd):
    def fetch():
        try:
            price = _get("https://mempool.space/api/v1/prices")["USD"]
            txs = _get("https://mempool.space/api/mempool/recent")
            _mempool_backoff[0] = 20.0
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                _mempool_backoff[0] = min(300.0, _mempool_backoff[0] * 2)
            raise
        items = []
        for tx in txs:
            btc = (tx.get("value") or 0) / 1e8
            if btc * price >= min_usd:
                items.append({"chain": "BTC", "amount": btc,
                              "usd": btc * price, "txid": tx["txid"],
                              "source": "mempool.space"})
        return items
    return _cached("mempool", _mempool_backoff[0], fetch)


def _etherscan_whales(cfg, min_usd):
    key = (cfg.get("etherscan_key") or "").strip()
    if not key:
        return [], "未接入（设置页填 Etherscan Key 后启用 ETH/USDT 大额）"
    # 1 次/秒限频 + 当日计数（UTC 00:00 重置）
    wait = 1.0 - (time.time() - _eth_last[0])
    if wait > 0:
        time.sleep(wait)
    _eth_last[0] = time.time()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _eth_day[0] != today:
        _eth_day[0], _eth_day[1] = today, 0
    _eth_day[1] += 1
    reset_in = 86400 - (int(time.time()) % 86400)
    try:
        d = _get("https://api.etherscan.io/v2/api",
                 params={"chainid": 1, "module": "account",
                         "action": "tokentx",
                         "contractaddress":
                         "0xdAC17F958D2ee523a2206206994597C13D831ec7",
                         "page": 1, "offset": 100, "sort": "desc",
                         "apikey": key})
        items = []
        for t in d.get("result") or []:
            usd = int(t.get("value") or 0) / 1e6
            if usd >= min_usd:
                items.append({"chain": "USDT", "amount": usd, "usd": usd,
                              "txid": t.get("hash"), "source": "Etherscan",
                              "time": int(t.get("timeStamp") or 0)})
        return items, (f"已接入 · 今日已用 {_eth_day[1]} 次 · "
                       f"UTC 00:00 重置（{reset_in // 3600}h"
                       f"{reset_in % 3600 // 60}m 后）")
    except Exception as e:
        return [], f"拉取失败：{str(e)[:80]}"


def _whales(cfg):
    min_usd = float(cfg.get("whale_min_usd") or 1000000)
    items = list(_mempool_whales(min_usd))
    eth_items, etherscan = _etherscan_whales(cfg, min_usd)
    items += eth_items
    key = (cfg.get("whale_alert_key") or "").strip()
    whale_alert = "未接入（设置页填 Whale Alert Key 后启用）"
    if key:
        def fetch_wa():
            d = _get("https://api.whale-alert.io/v1/transactions",
                     params={"api_key": key, "min_value": int(min_usd),
                             "limit": 30})
            return [{"chain": (t.get("symbol") or "").upper(),
                     "amount": t.get("amount"), "usd": t.get("amount_usd"),
                     "txid": t.get("hash"), "source": "Whale Alert",
                     "from": (t.get("from") or {}).get("owner") or "未知钱包",
                     "to": (t.get("to") or {}).get("owner") or "未知钱包",
                     "time": t.get("timestamp")}
                    for t in d.get("transactions") or []]
        try:
            items += _cached("whale_alert", 120, fetch_wa)
            whale_alert = "已接入"
        except Exception as e:
            whale_alert = f"拉取失败：{str(e)[:80]}"
    items.sort(key=lambda x: -(x.get("usd") or 0))
    return {"items": items[:30], "min_usd": min_usd,
            "whale_alert": whale_alert, "etherscan": etherscan,
            "mempool_interval": _mempool_backoff[0]}


def snapshot(active=True, tf="1h"):
    scheduler.start_mempool_ws_once()
    cfg = config.load()
    data = {"at": time.time()}
    jobs = {"derivatives": _derivatives,
            "macro": lambda: _macro(cfg, active),
            "whales": lambda: _whales(cfg)}
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {n: ex.submit(fn) for n, fn in jobs.items()}
        for name, fut in futs.items():
            try:
                data[name] = fut.result(timeout=30)
            except Exception as e:
                if name == "whales":
                    data[name] = {"items": [], "min_usd": float(
                        cfg.get("whale_min_usd") or 1000000),
                        "error": str(e)[:120]}
                else:
                    data[name] = {"error": str(e)[:120]}
    data["etf"] = {"error": "未接入（无稳定免费数据源，不造数）"}
    w = data.get("whales") or {}
    inflow = outflow = 0.0
    for i in w.get("items") or []:
        flow = labels.classify_flow(i.get("from_addr"), i.get("to_addr"),
                                    i.get("from"), i.get("to"))
        i.update(flow)
        if not flow["is_noise"]:
            if flow["direction"] == "in":
                inflow += i.get("usd") or 0
            elif flow["direction"] == "out":
                outflow += i.get("usd") or 0
    dv = data.get("derivatives") or {}
    m = data.get("macro") or {}
    data["verdict"] = verdict_pkg.compute_verdict(
        inflow, outflow,
        btc_funding=(dv.get("BTC") or {}).get("funding"),
        eth_funding=(dv.get("ETH") or {}).get("funding"),
        btc_ls_ratio=(dv.get("BTC") or {}).get("ls_ratio"),
        stable_total_usd=m.get("stable_total"),
        fear_greed=(m.get("fear_greed") or {}).get("value"),
        has_exchange_labels=bool(inflow or outflow))
    data["verdict"]["whale_count"] = len(w.get("items") or [])
    data["verdict"]["whale_max"] = max(
        [i.get("usd") or 0 for i in w.get("items") or []], default=0)
    data["verdict"]["reasons"] = [
        f["note"] for f in data["verdict"]["factors"] if f["available"]]
    data["api_status"] = _api_status(cfg)
    return data


def _verdict(data):
    """总览研判：由真实指标合成吸筹强度分（0-100）+ 理由，不造数。"""
    score, reasons = 50.0, []
    m = data.get("macro") or {}
    dv = data.get("derivatives") or {}
    w = data.get("whales") or {}
    fg = (m.get("fear_greed") or {}).get("value")
    if fg is not None:
        score += (50 - fg) * 0.3
        reasons.append(f"恐贪 {fg}（越恐惧越偏吸筹）")
    for coin in ("BTC", "ETH"):
        x = dv.get(coin) or {}
        if x.get("funding") is not None:
            score -= x["funding"] * 200
            reasons.append(f"{coin} 资金费率 {x['funding']:.4f}%")
        if x.get("ls_ratio"):
            score -= (x["ls_ratio"] - 1) * 5
            reasons.append(f"{coin} 多空比 {x['ls_ratio']:.2f}")
    items = w.get("items") or []
    inflow = sum(i["usd"] for i in items
                 if i.get("to") and "未知" not in str(i["to"]))
    outflow = sum(i["usd"] for i in items
                  if i.get("from") and "未知" not in str(i["from"]))
    if inflow or outflow:
        score += 10 if outflow > inflow else -10
        reasons.append(f"巨鲸交易所净{'流出（偏吸筹）' if outflow>inflow else '流入（偏派发）'}")
    score = max(0, min(100, round(score)))
    label = ("强力吸筹" if score >= 75 else "偏多吸筹" if score >= 60
             else "中性" if score >= 40 else "派发抛压" if score >= 25
             else "强力派发")
    return {"score": score, "label": label, "reasons": reasons,
            "whale_count": len(items),
            "whale_max": max([i.get("usd") or 0 for i in items],
                             default=0)}


def _api_status(cfg):
    reset_in = 86400 - (int(time.time()) % 86400)
    return [
        {"name": "CoinGecko", "key": bool(cfg.get("coingecko_key")),
         "rule": "有 Key: 后台270s/前台60s; 无 Key: 30s"},
        {"name": "Etherscan", "key": bool(cfg.get("etherscan_key")),
         "rule": f"1次/秒 · 今日已用 {_eth_day[1]} 次 · UTC重置 "
                 f"{reset_in // 3600}h{reset_in % 3600 // 60}m 后"},
        {"name": "Mempool.space", "key": True,
         "rule": f"REST {_mempool_backoff[0]:.0f}s/次 · 429指数退避"},
        {"name": "OKX / DefiLlama / Alternative.me", "key": True,
         "rule": "公开接口 60-300s 缓存"},
        {"name": "Whale Alert", "key": bool(cfg.get("whale_alert_key")),
         "rule": "填 Key 启用交易所流入/流出"},
    ]
