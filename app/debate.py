"""AI 分析页 V3：主分析 + 按需独立复核（用户 2026-12-21 改版）。

流程：保留原话 -> 提取原单参数 -> 程序确定性核算 -> 拉最新快照 ->
主模型一次判断（快照分片多条消息传输，防单条超长限流）-> 程序校验 ->
按风险决定是否独立复核一次（PASS/REVISE/REJECT）-> 返回前时效检查。
旧 V2 多角色辩论已删除。
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx

from . import binance, chart, config, indicators, llm, news, parser
from . import debate_prompts as P

log = logging.getLogger("signal-app.debate")
TZ = timezone(timedelta(hours=8))
JOBS = {}
HISTORY_PATH = os.path.join(config.DATA, "debate_history.json")
TIMEFRAMES = (("1h", "1H 背景"), ("15m", "15m 主方向"),
              ("5m", "5m 核心结构"), ("3m", "3m 形态层"),
              ("1m", "1m 脉冲层"))
TF_SECS = {"1h": 3600, "15m": 900, "5m": 300, "3m": 180, "1m": 60}
KNOWN_COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "LINK",
               "AVAX", "SUI", "PEPE", "HYPE", "LTC", "DOT", "NEAR", "ARB",
               "OP", "INJ", "TIA", "SEI", "WIF", "BONK", "FLOKI", "SHIB")
CN_COINS = {"比特币": "BTC", "以太坊": "ETH", "狗狗币": "DOGE",
            "瑞波": "XRP", "币安币": "BNB"}
INTENTS = ("market", "question", "plan_review", "position", "new_plan")
SCORE_NAMES = ("方向", "入场", "止损", "止盈", "风险收益", "执行时机")


def _now():
    return datetime.now(TZ)


def detect_coin(question, manual=""):
    coin = chart.normalize_coin(manual) if (manual or "").strip() else ""
    if coin and coin != "BTC":
        return coin
    if (manual or "").strip():
        return "BTC"
    q = question or ""
    for cn, code in CN_COINS.items():
        if cn in q:
            return code
    m = re.search(r"\b([A-Z0-9]{2,10})\s*(?:/|-|_)?\s*USDT\b", q.upper())
    if m:
        return chart.normalize_coin(m.group(1))
    for code in KNOWN_COINS:
        if re.search(r"(?<![A-Z])" + code + r"(?![A-Z])", q.upper()):
            return code
    return ""

def _fmt(x, digits=6):
    return indicators._fmt(x, digits)


def _closed_state(candles, interval, now_ts):
    """最后一根是否已收盘 + 进行进度。"""
    if not candles:
        return "[缺失]"
    last = candles[-1]
    secs = TF_SECS[interval]
    elapsed = now_ts - last["time"]
    if elapsed >= secs:
        return f"[已收盘 {_fmt(last['close'])}]"
    return f"[未收盘·进行中 {max(0,int(elapsed//60))}m/{secs//60}m]"


def _tf_text(label, interval, candles, now_ts):
    if not candles:
        return f"[{label}] K线拉取失败，[缺失]"
    s = indicators.summarize(candles)
    recent = candles[-8:]
    seq = " ".join(
        f"{_fmt(c['close'])}({'▲' if c['close']>=c['open'] else '▼'}"
        f"H{_fmt(c['high'])}/L{_fmt(c['low'])})" for c in recent)
    hi = max(c["high"] for c in candles[-50:])
    lo = min(c["low"] for c in candles[-50:])
    ema20 = indicators.ema_values([c["close"] for c in candles], 20)[-1]
    return (f"[{label}] 最新K线{_closed_state(candles, interval, now_ts)}；"
            f"{indicators.format_summary(label, s)}；EMA20 {_fmt(ema20)}；"
            f"近50根高低 {_fmt(hi)}/{_fmt(lo)}；最近8根收盘序列 {seq}")


async def _binance_klines(client, sym, interval, limit=200):
    r = await client.get(f"{binance.FAPI}/fapi/v1/klines",
                         params={"symbol": sym, "interval": interval,
                                 "limit": limit})
    if r.status_code != 200:
        return None
    rows = r.json()
    candles, taker = [], []
    for row in rows:
        candles.append({"time": int(row[0]) // 1000, "open": float(row[1]),
                        "high": float(row[2]), "low": float(row[3]),
                        "close": float(row[4]), "volume": float(row[5])})
        taker.append(float(row[9]))  # taker buy base volume
    return candles, taker


async def build_snapshot(coin, cfg):
    """统一快照：币安优先（微观数据齐全），无币安合约降级欧易/Bitget。
    返回 dict 或 None（核心行情拉不到）。"""
    proxy = cfg.get("proxy") or ""
    kwargs = {"timeout": 15, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    sym, divisor = binance.symbol_for(coin)
    snap = {"coin": coin, "exchange": "Binance", "symbol": sym,
            "contract_type": "USDT-M-PERP", "degraded": False,
            "missing": [], "at": _now()}
    snap["id"] = "snap_" + snap["at"].strftime("%Y%m%d_%H%M%S") + \
        "_" + sym.lower()
    async with httpx.AsyncClient(**kwargs) as client:
        results = await asyncio.gather(*(
            _binance_klines(client, sym, iv) for iv, _ in TIMEFRAMES),
            return_exceptions=True)
    klines = {}
    for (iv, _), res in zip(TIMEFRAMES, results):
        if isinstance(res, tuple) and res and res[0]:
            candles, taker = res
            if divisor != 1:
                for c in candles:
                    for k in ("open", "high", "low", "close"):
                        c[k] /= divisor
            klines[iv] = (candles, taker)
    if not klines.get("15m") or not klines.get("5m"):
        # 降级：欧易/Bitget K 线（无 CVD/盘口/ΔOI，标缺失）
        snap["degraded"] = True
        for iv, _ in TIMEFRAMES:
            try:
                res = await chart.fetch_klines(coin, "欧易", iv, proxy)
                klines[iv] = (res["candles"], None)
                snap["exchange"] = res["source"]
                snap["symbol"] = res["symbol"]
            except Exception:
                klines[iv] = (None, None)
        if not klines.get("15m", (None,))[0]:
            return None
        snap["missing"] += ["CVD/主动成交", "盘口深度", "ΔOI", "资金费率"]
    snap["klines"] = klines
    snap["price"] = klines["1m"][0][-1]["close"] if klines.get("1m", (None,))[0] \
        else klines["5m"][0][-1]["close"]
    atr5 = indicators.atr_values(klines["5m"][0])[-1]
    snap["atr5"] = atr5
    if not snap["degraded"]:
        snap["micro"] = await _micro(coin, sym, klines, cfg)
        snap["missing"] += snap["micro"].pop("missing", [])
    return snap


async def _micro(coin, sym, klines, cfg):
    """资金费率/ΔOI/盘口/CVD（币安公开接口，单次 REST）。"""
    proxy = cfg.get("proxy") or ""
    kwargs = {"timeout": 12, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    out = {"missing": []}
    async with httpx.AsyncClient(**kwargs) as client:
        async def get(path, params):
            try:
                r = await client.get(f"{binance.FAPI}{path}", params=params)
                return r.json() if r.status_code == 200 else None
            except Exception:
                return None
        premium, oi_hist, depth, fund_hist, fund_info = await asyncio.gather(
            get("/fapi/v1/premiumIndex", {"symbol": sym}),
            get("/futures/data/openInterestHist",
                {"symbol": sym, "period": "5m", "limit": 13}),
            get("/fapi/v1/depth", {"symbol": sym, "limit": 50}),
            get("/fapi/v1/fundingRate", {"symbol": sym, "limit": 21}),
            get("/fapi/v1/fundingInfo", {}))
    # 资金费率
    if premium:
        rate = float(premium["lastFundingRate"]) * 100
        info = next((x for x in (fund_info or [])
                     if x.get("symbol") == sym), {})
        interval_h = info.get("fundingIntervalHours", 8)
        cap = info.get("adjustedFundingRateCap")
        floor = info.get("adjustedFundingRateFloor")
        hist = [float(x["fundingRate"]) * 100 for x in (fund_hist or [])]
        pct = ""
        if len(hist) >= 5:
            rank = sum(1 for h in hist if h <= rate) / len(hist) * 100
            pct = f" | 近{len(hist)}期分位：{rank:.0f}%"
            pct += " | 近3期：" + " → ".join(f"{h:+.4f}%" for h in hist[-3:])
        limits = (f" | 上下限：{float(floor)*100:+.2f}%~{float(cap)*100:+.2f}%"
                  if cap is not None and floor is not None else "")
        out["funding"] = (f"资金费率：当前 {rate:+.4f}%（结算周期："
                          f"{interval_h}h{limits}{pct}）")
    else:
        out["funding"] = "资金费率：[缺失]"
        out["missing"].append("资金费率")
    # ΔOI 多窗口 + 同期价格
    closes5 = [c["close"] for c in klines["5m"][0]]
    if oi_hist and len(oi_hist) >= 2:
        vals = [float(x["sumOpenInterest"]) for x in oi_hist]
        parts = []
        for label, back in (("5m", 1), ("15m", 3), ("1h", 12)):
            if len(vals) > back and vals[-1 - back] > 0:
                doi = (vals[-1] / vals[-1 - back] - 1) * 100
                # 5m K线同期价格变化
                idx = back
                dp = ((closes5[-1] / closes5[-1 - idx] - 1) * 100
                      if len(closes5) > idx else 0)
                parts.append(f"{label} ΔOI: {doi:+.2f}%（同期价格 {dp:+.2f}%）")
        out["oi"] = (f"持仓量（OI）：当前 {_fmt(vals[-1])} {coin} | "
                     + " | ".join(parts) + " | 1m ΔOI: [缺失]")
    else:
        out["oi"] = "持仓量（OI）ΔOI：[缺失]（无法判断短线增减仓）"
        out["missing"].append("ΔOI")
    # Taker / CVD（K 线原生 taker_buy_volume）
    cvd_lines = []
    for iv in ("3m", "5m", "15m"):
        candles, taker = klines.get(iv, (None, None))
        if not candles or not taker:
            continue
        n = {"3m": 1, "5m": 1, "15m": 1}[iv]
        vol = sum(c["volume"] for c in candles[-n:])
        buy = sum(taker[-n:])
        if vol > 0:
            cvd_lines.append(
                f"· {iv} 窗口（最新一根）：Taker 买占比 {buy/vol*100:.1f}%"
                f"（净主动成交 {2*buy-vol:+.4g} {coin}）")
    # 15m CVD 趋势：近 4 根 15m 净主动成交累计方向
    candles, taker = klines.get("15m", (None, None))
    if candles and taker and len(candles) >= 4:
        nets = [2 * t - c["volume"] for c, t in zip(candles[-4:], taker[-4:])]
        cvd_lines.append(f"· 近4根15m净主动成交序列："
                         + " → ".join(f"{x:+.4g}" for x in nets))
    if cvd_lines:
        out["cvd"] = ("主动成交与分钟级 CVD（K 线原生 Taker Volume 计算）：\n  "
                      + "\n  ".join(cvd_lines))
    else:
        out["cvd"] = "主动成交/CVD：[缺失]"
        out["missing"].append("CVD/主动成交")
    # 盘口
    if depth and depth.get("bids") and depth.get("asks"):
        bids = [(float(p), float(q)) for p, q in depth["bids"]]
        asks = [(float(p), float(q)) for p, q in depth["asks"]]
        mid = (bids[0][0] + asks[0][0]) / 2
        spread = asks[0][0] - bids[0][0]
        band = mid * 0.003
        bq = sum(q for p, q in bids if p >= mid - band)
        aq = sum(q for p, q in asks if p <= mid + band)
        imb = (bq - aq) / (bq + aq) * 100 if bq + aq > 0 else 0
        big_bid = max(bids, key=lambda x: x[1])
        big_ask = max(asks, key=lambda x: x[1])
        out["book"] = (
            f"静态盘口快照（前 {len(bids)} 档 / ±0.30% 价格带）：\n"
            f"  · 买一/卖一：{_fmt(bids[0][0])} / {_fmt(asks[0][0])}"
            f"（Spread: {_fmt(spread)} USDT / {spread/mid*10000:.2f} bps）\n"
            f"  · ±0.30% 深度：买盘累计 {_fmt(bq)} vs 卖盘累计 {_fmt(aq)}"
            f" {coin}（Imbalance: {imb:+.1f}%；最大买单挂单 "
            f"{_fmt(big_bid[0])}×{_fmt(big_bid[1])}，最大卖单挂单 "
            f"{_fmt(big_ask[0])}×{_fmt(big_ask[1])}）\n"
            f"  · 动态撤补单监测 / 实时清算流：[缺失]")
    else:
        out["book"] = "静态盘口快照：[缺失]"
        out["missing"].append("盘口深度")
    # 成交额与 ATR 分位
    c15 = klines["15m"][0]
    vols = [c["volume"] * c["close"] for c in c15]
    vol_txt = ""
    if len(vols) >= 97:
        avg = sum(vols[-97:-1]) / 96
        if avg > 0:
            vol_txt = f"15m 成交额较近24h均值 {(vols[-1]/avg-1)*100:+.0f}% | "
    atrs = [a for a in indicators.atr_values(klines["5m"][0]) if a]
    atr_txt = ""
    if atrs:
        cur = atrs[-1]
        window = atrs[-288:]
        rank = sum(1 for a in window if a <= cur) / len(window) * 100
        atr_txt = f"5m ATR：{_fmt(cur)}（近24h分位：{rank:.0f}%）"
    out["vol_atr"] = "成交额与波动率：" + vol_txt + atr_txt
    return out


def _head(snap, intent):
    at = snap["at"]
    return (f"snapshot_id: {snap['id']}\n"
            f"当前时间：{at:%Y-%m-%d %H:%M:%S} UTC+8 | 行情采集时间："
            f"{at:%H:%M:%S} UTC+8（新鲜度：fresh）\n"
            f"标的：{snap['symbol']}（{snap['exchange']} 永续） | "
            f"统一快照现价：{_fmt(snap['price'])}\n"
            f"提问意图（程序预解析）：{INTENT_LABEL[intent]}")


def _quality(snap):
    miss = "、".join(snap["missing"]) if snap["missing"] else "无"
    return (f"数据质量摘要：交易所 {snap['exchange']}"
            + ("（降级源，微观数据缺失）" if snap["degraded"] else "")
            + f"；缺失项：{miss}；快照现价 {_fmt(snap['price'])}")



def model_cfg(cfg, which):
    """主分析/复核独立配置覆盖主接口；未配回退主配置。"""
    out = dict(cfg)
    rc = (cfg.get("debate_models") or {}).get(which) or {}
    if rc.get("model"):
        out["llm_model"] = rc["model"]
    if rc.get("base_url"):
        out["llm_base_url"] = rc["base_url"]
        out["llm_api_key"] = rc.get("api_key") or ""
    elif rc.get("api_key"):
        out["llm_api_key"] = rc["api_key"]
    return out


async def _call(cfg, which, system, user_parts):
    """分片多条 user 消息传输（防单条超长限流），非流式收集全文。"""
    rcfg = model_cfg(cfg, which)
    if not llm.configured(rcfg):
        raise RuntimeError("未配置模型（设置页配主模型或 AI 分析模型）")
    msgs = [{"role": "system", "content": system}]
    msgs += [{"role": "user", "content": p} for p in user_parts if p]
    return await llm.complete(rcfg, msgs, timeout=180), rcfg.get("llm_model", "")


def extract_plan(question):
    """确定性提取原单参数；提取不到返回 None，不伪造。"""
    q = question or ""
    p = parser.parse(q)
    entry = sorted(p.get("entry") or [])
    if not entry:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:附近)?\s*(?:做多|做空|多|空)", q)
        if m:
            entry = [float(m.group(1))]
    if entry:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:附近)?\s*[（(]?\s*±\s*(\d+(?:\.\d+)?)", q)
        if m and abs(float(m.group(1)) - entry[0]) < 1e-9:
            c, d = float(m.group(1)), float(m.group(2))
            entry = [c - d, c + d]
    if not p.get("direction") or not entry:
        return None
    tp = sorted(p.get("tp") or [])
    filled = bool(re.search(r"已成交|已经成交|已进|持仓|成本价|均价|我刚.{0,8}(进|开|买)",
                            question or ""))
    return {"side": p["direction"], "entry": entry,
            "stop": p.get("sl"),
            "target_range": [tp[0], tp[-1]] if tp else None,
            "filled": filled}


def calc_plan(plan):
    """区间盈亏比确定性核算；价格关系错误只报错不算比值。"""
    if not plan or not plan.get("stop") or not plan.get("target_range"):
        return None
    side, stop = plan["side"], plan["stop"]
    lo, hi = plan["entry"][0], plan["entry"][-1]
    mid = (lo + hi) / 2
    t_near, t_far = ((plan["target_range"][0], plan["target_range"][-1])
                     if side == "long" else
                     (plan["target_range"][-1], plan["target_range"][0]))

    def rr(entry, target):
        risk = entry - stop if side == "long" else stop - entry
        reward = target - entry if side == "long" else entry - target
        if risk <= 0 or reward <= 0:
            return None
        return round(reward / risk, 2)

    errors = []
    if side == "long" and stop >= lo:
        errors.append("止损不低于入场区间下沿，价格关系错误")
    if side == "short" and stop <= hi:
        errors.append("止损不高于入场区间上沿，价格关系错误")
    out = {"entry_ref": mid, "entry_range": [lo, hi], "stop": stop,
           "target_near": t_near, "target_far": t_far,
           "risk_at_mid": round(abs(mid - stop), 6),
           "rr_near": rr(mid, t_near), "rr_far": rr(mid, t_far),
           "rr_near_at_low": rr(lo, t_near), "rr_near_at_high": rr(hi, t_near),
           "errors": errors}
    return out


def extract_json(text):
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    for raw in reversed(blocks):
        try:
            return json.loads(raw)
        except Exception:
            continue
    m = re.search(r"\{.*\}", text or "", re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    return None


def validate_result(v):
    errs = []
    if not isinstance(v, dict):
        return ["结果不是 JSON 对象"]
    if v.get("intent") not in INTENTS:
        errs.append(f"intent 非法：{v.get('intent')}")
    for k in ("verdict", "answer"):
        if not isinstance(v.get(k), str) or not v[k].strip():
            errs.append(f"{k} 缺失")
    for k, cap in (("facts", 3), ("risks", 3), ("changes", 2),
                   ("evidence", 5)):
        if not isinstance(v.get(k), list) or len(v[k]) > cap:
            errs.append(f"{k} 应为不超过 {cap} 条的数组")
    if v.get("intent") == "plan_review":
        scores = v.get("scores") or []
        if [s.get("name") for s in scores if isinstance(s, dict)] != \
                list(SCORE_NAMES):
            errs.append("scores 须为六项固定顺序")
        for s in scores:
            val = s.get("value") if isinstance(s, dict) else None
            if val is not None and not (isinstance(val, int)
                                        and 1 <= val <= 10):
                errs.append("评分须为 1-10 整数或 null")
                break
        m = v.get("methods") or {}
        if m.get("preferred") not in ("挂单", "确认", "都不建议", "暂不选择"):
            errs.append("methods.preferred 非法")
    else:
        if v.get("scores") not in ([], None):
            errs.append("非审单 scores 应为空")
        if v.get("methods") is not None:
            errs.append("非审单 methods 应为 null")
    return errs


def need_review(result, plan, snap_ok, mode):
    if mode == "always":
        return True
    if mode == "never" or not snap_ok:
        return False
    intent = result.get("intent")
    if intent in ("plan_review", "position"):
        return True
    if intent == "new_plan" and result.get("facts"):
        return True
    return False


def _save_history(job):
    try:
        hist = []
        if os.path.exists(HISTORY_PATH):
            hist = json.load(open(HISTORY_PATH, encoding="utf-8"))
        hist = [h for h in hist if h.get("id") != job["id"]]
        hist.insert(0, {k: job.get(k) for k in (
            "id", "question", "coin", "created_at", "result", "review",
            "calc", "plan", "snapshot", "stale_note")})
        json.dump(hist[:20], open(HISTORY_PATH, "w", encoding="utf-8"),
                  ensure_ascii=False)
    except Exception as e:
        log.warning("debate history save failed: %s", e)


def history():
    try:
        if os.path.exists(HISTORY_PATH):
            return json.load(open(HISTORY_PATH, encoding="utf-8"))
    except Exception:
        pass
    return []


def start(question, coin="", review_mode="auto"):
    question = (question or "").strip()
    if not question:
        return None, "问题为空"
    job = {"id": uuid.uuid4().hex[:12], "question": question,
           "coin": detect_coin(question, coin), "status": "running",
           "stage": "准备中", "result": None, "review": None,
           "calc": None, "plan": None, "snapshot": None,
           "stale_note": "", "error": "",
           "created_at": _now().isoformat(timespec="seconds")}
    JOBS[job["id"]] = job
    asyncio.create_task(_run(job, config.load(),
                             review_mode if review_mode in
                             ("auto", "always", "never") else "auto"))
    return job, None


async def _snapshot_parts(job, cfg):
    """拉快照并切成多片文本（核心行情/资金微观/消息面），分条传输。"""
    coin = job["coin"]
    if not coin:
        return None, ["【行情快照】未识别到具体币种，无实时行情。"]
    snap = await build_snapshot(coin, cfg)
    if not snap:
        return None, [f"【行情快照】{coin} 核心行情拉取失败，无可信实时数据。"]
    now_ts = time.time()
    core = [f"【行情快照·核心】标的 {snap['symbol']}（{snap['exchange']} 永续）"
            f" 现价 {_fmt(snap['price'])} 采集 {snap['at']:%Y-%m-%d %H:%M:%S} UTC+8"
            f" 缺失项：{'、'.join(snap['missing']) or '无'}"]
    for iv, label in TIMEFRAMES:
        candles = (snap["klines"].get(iv) or (None,))[0]
        core.append(_tf_text(label, iv, candles, now_ts))
    parts = ["\n".join(core)]
    micro = snap.get("micro") or {}
    if micro:
        parts.append("【行情快照·资金与微观】\n" + "\n".join(
            str(micro[k]) for k in ("funding", "oi", "cvd", "book",
                                    "vol_atr") if micro.get(k)))
    try:
        (news_text, _fresh, _fetched), fg_text = await asyncio.gather(
            news.fetch_news(coin, cfg.get("proxy") or ""),
            news.fear_greed(cfg.get("proxy") or ""))
        parts.append("【行情快照·消息面 RSS】\n" +
                     (fg_text + "\n" if fg_text else "") + news_text)
    except Exception:
        parts.append("【行情快照·消息面 RSS】抓取失败，消息面缺失")
    job["snapshot"] = {"price": snap["price"], "exchange": snap["exchange"],
                       "symbol": snap["symbol"],
                       "at": snap["at"].isoformat(timespec="seconds"),
                       "missing": snap["missing"]}
    return snap, parts


async def _run(job, cfg, review_mode):
    try:
        await _pipeline(job, cfg, review_mode)
        job["status"] = "done"
        job["stage"] = "完成"
    except Exception as e:
        log.exception("debate job failed")
        job["status"] = "error"
        job["error"] = str(e)[:300]
        job["stage"] = "失败"
    _save_history(job)


async def _pipeline(job, cfg, review_mode):
    job["stage"] = "提取原单并核算"
    job["plan"] = extract_plan(job["question"])
    job["calc"] = calc_plan(job["plan"])
    job["stage"] = "拉取最新行情快照"
    snap, parts = await _snapshot_parts(job, cfg)
    head = {"question": job["question"], "plan": job["plan"],
            "calc": job["calc"]}
    user_parts = ["【用户输入与程序核算】\n" +
                  json.dumps(head, ensure_ascii=False)] + parts + [
                  "以上为全部输入。现在按系统提示词只返回一个 JSON 对象。"]
    job["stage"] = "主分析中"
    text, model = await _call(cfg, "main", P.MAIN, user_parts)
    job["model"] = model
    result = extract_json(text)
    if isinstance(result, dict):
        result = _sanitize(result)
    errs = validate_result(result)
    if errs:
        job["result"] = None
        job["review"] = {"status": "FORMAT_ERROR", "issues": errs}
        job["stage"] = "主结果格式异常"
        return
    job["result"] = result
    if need_review(result, job["plan"], bool(snap), review_mode):
        job["stage"] = "独立复核中"
        await _review(job, cfg, user_parts, result)
    # 返回前时效检查：价格跨过入场/止损/目标则提示刷新
    if snap and job["plan"] and job["result"]:
        try:
            latest = await _latest_price(job["coin"], cfg)
            if latest:
                p0 = snap["price"]
                marks = [job["plan"]["entry"][0], job["plan"]["entry"][-1]]
                if job["plan"].get("stop"):
                    marks.append(job["plan"]["stop"])
                if job["plan"].get("target_range"):
                    marks += job["plan"]["target_range"]
                crossed = [m for m in marks
                           if (p0 - m) * (latest - m) < 0]
                if crossed:
                    job["stale_note"] = (
                        f"生成期间现价已由 {_fmt(p0)} 变为 {_fmt(latest)}，"
                        f"跨过关键价 {', '.join(_fmt(c) for c in crossed)}，"
                        "时机判断可能已过期，请刷新重问")
        except Exception:
            pass


def _sanitize(v):
    """规整模型输出的小毛病：条数截断、评分顺序对齐、类型兜底。"""
    v = dict(v)
    for k, cap in (("facts", 3), ("risks", 3), ("changes", 2),
                   ("evidence", 5)):
        if isinstance(v.get(k), list):
            v[k] = v[k][:cap]
    if v.get("intent") == "plan_review" and isinstance(v.get("scores"), list):
        by_name = {s.get("name"): s for s in v["scores"]
                   if isinstance(s, dict)}
        fixed = []
        for name in SCORE_NAMES:
            s = by_name.get(name) or {"name": name, "value": None,
                                      "why": "依据不足"}
            val = s.get("value")
            if isinstance(val, float) and val == int(val):
                val = int(val)
            if not (isinstance(val, int) and 1 <= val <= 10):
                val = None
            fixed.append({"name": name, "value": val,
                          "why": str(s.get("why") or "")})
        v["scores"] = fixed
    return v


async def _review(job, cfg, user_parts, draft):
    parts = user_parts[:-1] + [
        "【待审回答 draft】\n" + json.dumps(draft, ensure_ascii=False),
        "以上为全部输入。现在按系统提示词只返回一个 JSON 对象。"]
    try:
        text, _ = await _call(cfg, "review", P.REVIEW, parts)
        rv = extract_json(text)
        if not isinstance(rv, dict) or rv.get("status") not in (
                "PASS", "REVISE", "REJECT"):
            raise ValueError("复核输出无法解析")
    except Exception as e:
        job["review"] = {"status": "INCOMPLETE",
                         "issues": [f"本次复核未完成：{str(e)[:120]}，"
                                    "已保留主分析原结果"]}
        job["result"] = draft
        return
    job["review"] = {"status": rv["status"],
                     "issues": (rv.get("issues") or [])[:3]}
    if rv["status"] == "REJECT":
        job["result"] = None
    elif rv["status"] == "REVISE":
        merged = dict(draft)
        for k, v in (rv.get("replace") or {}).items():
            if k in ("answer", "verdict", "scores", "facts", "methods",
                     "risks", "changes", "evidence"):
                merged[k] = v
        merged = _sanitize(merged)
        errs = validate_result(merged)
        if errs:
            # 修订不合格不清空：保留主分析原结果并标注
            job["review"] = {"status": "INCOMPLETE",
                             "issues": ["复核修订未通过校验（" +
                                        "；".join(errs[:2]) +
                                        "），已保留主分析原结果"]}
            job["result"] = draft
        else:
            job["result"] = merged


async def _latest_price(coin, cfg):
    prices = await binance.fetch_prices_with_source(
        [coin], cfg.get("proxy", ""), {})
    price, _src = prices.get(coin, (None, None))
    return price
