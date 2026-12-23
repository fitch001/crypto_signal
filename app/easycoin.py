"""EasyCoin 上架币种本地留档。

数据来源：官网行情页 SSR 内容里的交易对（XXXUSDT），无需 API Key。
留档 data/easycoin.json：{updated_at, coins:[...]}。
超过 24 小时自动刷新；也可手动刷新/清理（清理后下次查询重新拉取）。
拉取失败时用旧留档；无留档则返回 None（前端显示「EasyCoin 未知」）。
"""
import json
import os
import re
import threading
import time

import httpx

DATA = os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "data")
FILE = os.path.join(DATA, "easycoin.json")
URLS = [
    # 合约交易对（baseCurrency 全量）
    "https://www.easycoin.io/mapi/trade/public/v1/market/dynamic_symbol",
    # 现货交易对
    "https://www.easycoin.io/mapi/spot/public/v1/quote/market/tickers",
]
TTL = 24 * 3600
_lock = threading.Lock()
_cache = {"updated_at": 0, "coins": None}


def _load_file():
    try:
        with open(FILE, encoding="utf-8") as f:
            d = json.load(f)
        return float(d.get("updated_at") or 0), set(d.get("coins") or [])
    except Exception:
        return 0, None


def _save(coins):
    os.makedirs(DATA, exist_ok=True)
    with open(FILE, "w", encoding="utf-8") as f:
        json.dump({"updated_at": time.time(), "coins": sorted(coins)},
                  f, ensure_ascii=False)


def fetch():
    syms = set()
    for url in URLS:
        r = httpx.get(url, timeout=20, follow_redirects=True,
                      headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        syms |= set(re.findall(r'"baseCurrency"\s*:\s*"([A-Z0-9]{2,12})"',
                               r.text))
        syms |= set(re.findall(r'"symbol"\s*:\s*"([A-Z0-9]{2,12})USDT"',
                               r.text))
    syms.discard("USDT")
    if len(syms) < 50:  # 页面结构变了/被拦截，不覆盖旧留档
        raise ValueError(f"only {len(syms)} symbols parsed")
    return syms


def coins(force=False):
    """返回 (coins_set|None, updated_at)。过期自动刷新，失败用旧档。"""
    with _lock:
        if _cache["coins"] is None:
            ts, cs = _load_file()
            _cache["updated_at"], _cache["coins"] = ts, cs
        stale = time.time() - _cache["updated_at"] > TTL
        if force or stale or _cache["coins"] is None:
            try:
                cs = fetch()
                _cache["coins"] = cs
                _cache["updated_at"] = time.time()
                _save(cs)
            except Exception:
                pass  # 用旧档；无旧档则 None
        return _cache["coins"], _cache["updated_at"]


def listed(coin):
    """True 已上架 / False 未上架 / None 未知。"""
    if not coin:
        return None
    cs, _ = coins()
    if cs is None:
        return None
    return coin.upper().replace("USDT", "") in cs


def clear():
    with _lock:
        _cache["coins"] = None
        _cache["updated_at"] = 0
        try:
            os.remove(FILE)
        except OSError:
            pass


def status():
    cs, ts = coins()
    return {"count": len(cs) if cs else 0, "updated_at": ts}
