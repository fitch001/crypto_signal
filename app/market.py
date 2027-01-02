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


def _derivatives(coins=("BTC", "ETH")):
    def fetch():
        out = {}
        for coin in coins:
            try:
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
                    ta = _get("https://www.okx.com/api/v5/rubik/stat/contracts/"
                              "long-short-account-ratio-contract-top-trader",
                              params={"instId": f"{coin}-USDT-SWAP", "period": "5m"})["data"]
                    d["top_ls_account"] = float(ta[0][1]) if ta else None
                    tp = _get("https://www.okx.com/api/v5/rubik/stat/contracts/"
                              "long-short-position-ratio-contract-top-trader",
                              params={"instId": f"{coin}-USDT-SWAP", "period": "5m"})["data"]
                    d["top_ls_position"] = float(tp[0][1]) if tp else None
                except Exception:
                    d["top_ls_account"] = d["top_ls_position"] = None
                try:
                    bg = _get("https://api.bitget.com/api/v2/mix/market/current-fund-rate",
                              params={"symbol": f"{coin}USDT", "productType": "USDT-FUTURES"})
                    d["funding_bitget"] = float(bg["data"][0]["fundingRate"]) * 100
                except Exception:
                    d["funding_bitget"] = None
                try:
                    bn = _get("https://fapi.binance.com/fapi/v1/premiumIndex",
                              params={"symbol": f"{coin}USDT"})
                    d["funding_binance"] = float(bn["lastFundingRate"]) * 100
                except Exception:
                    d["funding_binance"] = None
                try:
                    cd = _get("https://www.okx.com/api/v5/market/candles",
                              params={"instId": f"{coin}-USDT-SWAP", "bar": "1H", "limit": 2})["data"]
                    if len(cd) > 1 and float(cd[1][4]):
                        d["px_change_1h"] = (float(cd[0][4]) / float(cd[1][4]) - 1) * 100
                except Exception:
                    pass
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
                            ct_val = {"BTC": 0.01, "ETH": 0.1, "SOL": 1, "DOGE": 1000, "XRP": 100, "HYPE": 0.1}.get(coin, 1)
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
            except Exception:
                out[coin] = {}
        return out
    return _cached("derivatives:" + ",".join(coins), 60, fetch) if coins == ("BTC", "ETH") else fetch()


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
    return _cached(f"mempool:{min_usd}", _mempool_backoff[0], fetch)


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
    proxy = (config.load().get("proxy") or "").strip() or None
    result, err = scheduler.etherscan_get_json(
        "https://api.etherscan.io/v2/api",
        {"chainid": 1, "module": "account", "action": "tokentx",
         "contractaddress": "0xdAC17F958D2ee523a2206206994597C13D831ec7",
         "page": 1, "offset": 100, "sort": "desc", "apikey": key},
        proxy=proxy)
    if err:
        return [], err
    try:
        items = []
        for t in result or []:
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
    try:
        items = list(_mempool_whales(min_usd))
    except Exception:
        items = []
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


def _etf(cfg):
    key = (cfg.get("cryptoetf_key") or "").strip()
    if not key:
        return {"error": "未接入（设置页填 CryptoETF 免费 Key 后启用，"
                         "美股收盘后日更）"}
    def fetch():
        hdr = {"Authorization": f"Bearer {key}"}
        summ = _get("https://api.cryptoetf.today/v1/flows/summary",
                    headers={**UA, **hdr})
        out = {"assets": [a for a in summ.get("assets") or []
                          if a.get("symbol") in ("BTC", "ETH", "SOL")],
               "updated_at": summ.get("updatedAt")}
        for asset in ("bitcoin", "ethereum"):
            d = _get(f"https://api.cryptoetf.today/v1/flows/{asset}/funds",
                     headers={**UA, **hdr})
            days = d.get("days") or []
            if days:
                out[asset] = days[-1]
        # 本地留档攒历史（免费版只给 30 天）
        try:
            import json, os
            path = os.path.join(os.path.dirname(__file__), "..",
                                "data", "etf_archive.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            arch = {}
            if os.path.exists(path):
                arch = json.load(open(path, encoding="utf-8"))
            for a in out["assets"]:
                arch.setdefault(a["symbol"], {})[a["date"]] = a["netFlowUsdM"]
            json.dump(arch, open(path, "w", encoding="utf-8"),
                      ensure_ascii=False)
            out["archive_days"] = {k: len(v) for k, v in arch.items()}
        except Exception:
            pass
        return out
    return _cached("etf", 12 * 3600, fetch)


_SM_CACHE = {"at": 0, "data": None}


def _smartmoney(cfg):
    """web3smartmoney.com 聪明钱动向（个人站公开 JSON，1 小时缓存，只展示）。"""
    import time as _t
    if _SM_CACHE["data"] and _t.time() - _SM_CACHE["at"] < 600:
        return _SM_CACHE["data"]
    d = _get("https://web3smartmoney.com/hub/overview.json")
    src = d.get("traders") or d.get("activity") or []
    acts = []
    for a in src[:12]:
        reason = a.get("reason") or ""
        side = "多" if " 多 " in reason or reason.rstrip().endswith("多") else "空" if " 空 " in reason else ""
        acts.append({"name": (a.get("name") or a.get("handle") or "")[:24],
             "symbol": a.get("symbol") or a.get("context") or "", "reason": reason.replace("相对上一快照", ""),
             "side": side, "board": a.get("board") or "/".join(a.get("boards") or []),
             "at": str(a.get("at") or "")[:16]})
    import re as _re
    import datetime as _dt
    times = {}
    for ev in d.get("activity") or []:
        key = (ev.get("symbol") or "", _re.search(r"\$[\d.]+M", ev.get("reason") or ""))
        times[(ev.get("symbol") or "", key[1].group(0) if key[1] else "")] = ev.get("at")
    for a in acts:
        mm = _re.search(r"\b([A-Z]{2,10})\b", a["reason"])
        coin = (a["symbol"] or (mm.group(1) if mm else "")).upper()
        a["coin"] = coin
        amt = _re.search(r"\$[\d.]+M", a["reason"])
        at = times.get((coin, amt.group(0) if amt else ""))
        a["at"] = (at or "")[:16].replace("T", " ")
        a["px"] = None
        if coin and at:
            try:
                ts = int(_dt.datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() * 1000)
                cd = _get("https://api.bitget.com/api/v2/mix/market/history-candles",
                          params={"symbol": f"{coin}USDT", "productType": "USDT-FUTURES",
                                  "granularity": "15m", "startTime": ts - 900000, "endTime": ts + 900000})
                rows = cd.get("data") or []
                if rows:
                    best = min(rows, key=lambda r: abs(int(r[0]) - ts))
                    a["px"] = {"price": float(best[4])}
            except Exception:
                pass
    out = {"activity": acts, "hints": (d.get("hints") or [])[:1]}
    _SM_CACHE.update(at=_t.time(), data=out)
    return out


_EX_CACHE = {"at": 0, "data": None}


def _exflow(cfg):
    """Coin Metrics 社区版交易所净流向（免 Key 日频，12 小时缓存，只展示）。
    数据 CC BY-NC，页面标注来源。"""
    import datetime as _dt
    import time as _t
    if _EX_CACHE["data"] and _t.time() - _EX_CACHE["at"] < 43200:
        return _EX_CACHE["data"]
    start = (_dt.date.today() - _dt.timedelta(days=40)).isoformat()
    d = _get("https://community-api.coinmetrics.io/v4/timeseries/"
             "asset-metrics?assets=btc,eth&metrics=FlowInExNtv,"
             "FlowOutExNtv,SplyExNtv&frequency=1d&page_size=10000"
             f"&start_time={start}")
    rows = {}
    for r in d.get("data") or []:
        if not r.get("FlowInExNtv") or not r.get("FlowOutExNtv"):
            continue
        rows.setdefault(r["asset"], []).append({
            "date": r["time"][:10],
            "net": float(r["FlowInExNtv"]) - float(r["FlowOutExNtv"]),
            "supply": float(r.get("SplyExNtv") or 0)})
    assets = []
    for sym, label in (("btc", "BTC"), ("eth", "ETH")):
        rs = sorted(rows.get(sym) or [], key=lambda x: x["date"])
        if not rs:
            continue
        assets.append({
            "symbol": label, "date": rs[-1]["date"],
            "net1d": round(rs[-1]["net"], 1),
            "net7d": round(sum(x["net"] for x in rs[-7:]), 1),
            "net30d": round(sum(x["net"] for x in rs[-30:]), 1),
            "supply": round(rs[-1]["supply"]),
            "series": [round(x["net"], 1) for x in rs[-30:]]})
    out = {"assets": assets}
    _EX_CACHE.update(at=_t.time(), data=out)
    return out


_LIQ_CACHE = {}


def liquidation(coin="ETH"):
    """Blockmetric 清算地图+24h爆仓（免费 Key，免 Key 走试用额度）。
    真实仓位爆仓价汇总，只展示。30 分钟缓存/币种。"""
    import time as _t
    coin = (coin or "ETH").upper()[:12]
    hit = _LIQ_CACHE.get(coin)
    if hit and _t.time() - hit[0] < 1800:
        return hit[1]
    cfg = config.load()
    key = (cfg.get("blockmetric_key") or "").strip()
    hdr = {"Authorization": f"Bearer {key}"} if key else \
        {"X-Blockmetric-Access": "public"}
    lm = _get(f"https://api.blockmetric.io/v1/liqmap/{coin}", headers=hdr)
    d = lm.get("data") or {}
    mark = d.get("mark") or 0
    buckets = d.get("buckets") or []
    near = [b for b in buckets if mark and mark * 0.94 < b["px"] < mark * 1.06] or [b for b in buckets if mark and mark * 0.9 < b["px"] < mark * 1.1]
    above = sorted([b for b in near if b["px"] > mark],
                   key=lambda b: -b.get("shortUsd", 0))[:3]
    below = sorted([b for b in near if b["px"] < mark],
                   key=lambda b: -b.get("longUsd", 0))[:3]
    try:
        sm = _get("https://api.blockmetric.io/v1/liquidations/summary?hours=24",
                  headers=hdr)
        sd = sm.get("data") or {}
    except Exception:
        sd = {}
    by_coin = {c["coin"]: c for c in sd.get("byCoin") or []}
    c = by_coin.get(coin) or {}
    out = {"coin": coin, "mark": mark, "has_key": bool(key),
           "above": [{"px": b["px"], "usd": round(b.get("shortUsd", 0)), "dist": round((b["px"]/mark-1)*100,1) if mark else 0}
                     for b in above],
           "below": [{"px": b["px"], "usd": round(b.get("longUsd", 0)), "dist": round((b["px"]/mark-1)*100,1) if mark else 0}
                     for b in below],
           "liq24h": {"long": round(c.get("longUsd", 0)),
                      "short": round(c.get("shortUsd", 0))}}
    _LIQ_CACHE[coin] = (_t.time(), out)
    return out


_EF_CACHE = {"at": 0, "data": None}

def _exchange_flows(cfg):
    """Blockmetric 交易所资金流（需 Key，30 分钟缓存）。返回 (inflow_usd, outflow_usd)。"""
    import time as _t
    if _EF_CACHE["data"] and _t.time() - _EF_CACHE["at"] < 1800:
        return _EF_CACHE["data"]
    key = (cfg.get("blockmetric_key") or "").strip()
    if not key:
        return (0.0, 0.0)
    d = _get("https://api.blockmetric.io/v1/exchange-flows?hours=24",
             headers={"Authorization": f"Bearer {key}"})
    data = d.get("data") or d
    inflow = outflow = 0.0
    rows = []
    if isinstance(data, dict):
        rows = data.get("rows") or data.get("byExchange") or data.get("exchanges") or data.get("coins") or data.get("flows") or []
        inflow = float(data.get("inflowUsd") or data.get("inflow") or 0)
        outflow = float(data.get("outflowUsd") or data.get("outflow") or 0)
    elif isinstance(data, list):
        rows = data
    if isinstance(rows, dict):
        rows = list(rows.values())
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict):
            inflow += float(r.get("inflowUsd") or r.get("inflow") or r.get("inUsd") or 0)
            outflow += float(r.get("outflowUsd") or r.get("outflow") or r.get("outUsd") or 0)
    agg = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("exchange"):
            a = agg.setdefault(r["exchange"], {"exchange": r["exchange"], "inUsd": 0, "outUsd": 0, "assets": []})
            a["inUsd"] += float(r.get("inUsd") or 0); a["outUsd"] += float(r.get("outUsd") or 0)
            if r.get("asset") and r["asset"] not in a["assets"]:
                a["assets"].append(r["asset"])
    _EF_CACHE["exchanges"] = sorted(agg.values(), key=lambda x: -(x["inUsd"] + x["outUsd"]))
    out = (inflow, outflow)
    _EF_CACHE.update(at=_t.time(), data=out,
                     shape=("rows0:" + ",".join(list(rows[0].keys())[:10]) if rows and isinstance(rows[0], dict) else str(type(data))))
    return out


def _etf_netflow_usd(etf):
    try:
        assets = (etf or {}).get("assets") or []
        vals = [a.get("netFlowUsdM") for a in assets[:2] if a.get("netFlowUsdM") is not None]
        return sum(vals) * 1e6 if vals else None
    except Exception:
        return None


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
    try:
        data["exflow"] = _exflow(cfg)
    except Exception as e:
        data["exflow"] = {"error": f"净流向拉取失败：{str(e)[:80]}"}
    try:
        data["smartmoney"] = _smartmoney(cfg)
    except Exception as e:
        data["smartmoney"] = {"error": f"聪明钱拉取失败：{str(e)[:80]}"}
    try:
        data["etf"] = _etf(cfg)
    except Exception as e:
        data["etf"] = {"error": f"ETF 拉取失败：{str(e)[:80]}"}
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
    if not (inflow or outflow):
        try:
            inflow, outflow = _exchange_flows(cfg)
        except Exception as e:
            data["ef_error"] = str(e)[:120]
    dv = data.get("derivatives") or {}
    m = data.get("macro") or {}
    data["verdict"] = verdict_pkg.compute_verdict(
        inflow, outflow,
        btc_funding=(dv.get("BTC") or {}).get("funding"),
        eth_funding=(dv.get("ETH") or {}).get("funding"),
        btc_ls_ratio=(dv.get("BTC") or {}).get("ls_ratio"),
        stable_total_usd=m.get("stable_total"),
        fear_greed=(m.get("fear_greed") or {}).get("value"),
        has_exchange_labels=bool(inflow or outflow),
        etf_netflow_usd=_etf_netflow_usd(data.get("etf")))
    data["verdict"]["whale_count"] = len(w.get("items") or [])
    data["verdict"]["whale_max"] = max(
        [i.get("usd") or 0 for i in w.get("items") or []], default=0)
    data["verdict"]["reasons"] = [
        f["note"] for f in data["verdict"]["factors"] if f["available"]]
    data["ef_shape"] = _EF_CACHE.get("shape", "")
    data["exchanges"] = _EF_CACHE.get("exchanges", [])
    data["api_status"] = _api_status(cfg)
    return data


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
