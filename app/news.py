"""RSS 新闻 + 恐贪指数（AI 分析消息面数据源，只用 RSS）。

6 家源并行抓取、10 分钟缓存；两层过滤：币种相关 / 宏观高冲击。
任何一家失败不影响其他；全失败返回空列表并标注抓取失败。
"""
import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

log = logging.getLogger("signal-app.news")
TZ = timezone(timedelta(hours=8))
FEEDS = (
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("PANews", "https://www.panewslab.com/rss.xml"),
    ("ME News", "https://me.news/rss.xml"),
    ("TechFlow", "https://www.techflowpost.com/api/client/rss"),
)
CACHE_SECS = 600
_cache = {"at": 0.0, "items": [], "ok": False}

MACRO_WORDS = (
    "CPI", "非农", "PCE", "FOMC", "美联储", "利率决议", "鲍威尔", "SEC",
    "监管", "执法", "起诉", "黑客", "被盗", "漏洞", "脱锚", "停提",
    "宕机", "下架", "hack", "exploit", "stolen", "depeg", "outage",
    "halt", "lawsuit", "regulation", "Fed", "inflation", "jobs report",
)
COIN_NAMES = {
    "BTC": ("比特币", "Bitcoin"), "ETH": ("以太坊", "Ethereum"),
    "SOL": ("Solana",), "XRP": ("瑞波", "Ripple"), "DOGE": ("狗狗币",),
    "BNB": ("币安币",), "ADA": ("Cardano",), "LINK": ("Chainlink",),
    "AVAX": ("Avalanche",), "SUI": (), "PEPE": (), "HYPE": ("Hyperliquid",),
}


def _strip_html(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def _parse_time(s):
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except Exception:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ)


def parse_feed(xml_text, source):
    items = []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return items
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        fields = {}
        for child in node:
            ctag = child.tag.rsplit("}", 1)[-1]
            if ctag in ("title", "description", "summary", "pubDate",
                        "published", "updated", "link"):
                fields.setdefault(ctag, (child.text or "").strip())
        title = _strip_html(fields.get("title"))
        if not title:
            continue
        desc = _strip_html(fields.get("description")
                           or fields.get("summary"))[:300]
        when = _parse_time(fields.get("pubDate") or fields.get("published")
                           or fields.get("updated"))
        items.append({"source": source, "title": title, "desc": desc,
                      "ts": when.timestamp() if when else None})
    return items


async def _fetch_all(proxy=""):
    kwargs = {"timeout": 12, "trust_env": False,
              "headers": {"User-Agent": "Mozilla/5.0 signal-app"}}
    if proxy:
        kwargs["proxy"] = proxy
    items, ok = [], 0
    async with httpx.AsyncClient(**kwargs) as client:
        async def one(name, url):
            try:
                r = await client.get(url, follow_redirects=True)
                if r.status_code == 200:
                    return parse_feed(r.text, name)
            except Exception as e:
                log.info("RSS %s 抓取失败：%s", name, e)
            return []
        for res in await asyncio.gather(*(one(n, u) for n, u in FEEDS)):
            if res:
                ok += 1
                items.extend(res)
    items.sort(key=lambda x: x["ts"] or 0, reverse=True)
    return items, ok


async def fetch_news(coin, proxy="", transport=None):
    """返回 (文本块, 新鲜度标签)。两层过滤后最多 15 条。"""
    now = time.time()
    if now - _cache["at"] > CACHE_SECS or not _cache["items"]:
        items, ok = await _fetch_all(proxy)
        if items:
            _cache.update(at=now, items=items, ok=ok > 0)
        elif not _cache["items"]:
            _cache.update(at=now, items=[], ok=False)
    items = _cache["items"]
    fetched = datetime.fromtimestamp(_cache["at"], TZ)
    age = now - _cache["at"]
    fresh = "fresh" if age < CACHE_SECS else "delayed"
    if not items:
        return ("RSS 抓取失败（全部源无数据），消息面数据缺失。",
                "unavailable", fetched)
    names = [coin] + list(COIN_NAMES.get(coin, ()))
    picked, seen = [], set()
    for it in items:
        text = it["title"] + " " + it["desc"]
        tag = None
        if any(re.search(r"(?<![A-Za-z])" + re.escape(n) + r"(?![A-Za-z])",
                         text, re.I) if n.isascii() else n in text
               for n in names if n):
            tag = "币种"
        elif any(w.lower() in text.lower() for w in MACRO_WORDS):
            tag = "宏观/系统性"
        if tag and it["title"] not in seen:
            seen.add(it["title"])
            picked.append((tag, it))
        if len(picked) >= 15:
            break
    lines = []
    for tag, it in picked:
        when = (datetime.fromtimestamp(it["ts"], TZ).strftime("%m-%d %H:%M")
                if it["ts"] else "时间未知")
        desc = f"（摘要：{it['desc']}）" if it["desc"] else "（摘要：[仅标题]）"
        lines.append(f"- [发布: {when} UTC+8 · {it['source']} · {tag}] "
                     f"{it['title']}{desc}")
    if not lines:
        lines = ["（两层过滤后无相关条目：无该币种直接相关消息，"
                 "也无宏观高冲击条目，属消息清淡）"]
    return "\n".join(lines), fresh, fetched


async def fear_greed(proxy=""):
    kwargs = {"timeout": 10, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get("https://api.alternative.me/fng/",
                                 params={"limit": 1})
            d = r.json()["data"][0]
            day = datetime.fromtimestamp(int(d["timestamp"]), TZ)
            return f"{d['value']}（{d['value_classification']}，" \
                   f"日期：{day:%Y-%m-%d}）"
    except Exception as e:
        log.info("恐贪指数拉取失败：%s", e)
        return "[缺失]"
