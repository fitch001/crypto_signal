"""AI 分析页：多级分析师 + 多空辩论 + 风险经理（V2 日内超短线）。

流水线：意图预解析 -> 统一快照（分片注入）-> 三分析师并行 ->
多空立论并行 -> 动态辩论 0..N 轮（[STATE] 早停）-> 风险经理裁决 ->
后端确定性校验（JSON/单调性/减仓闭合/盈亏比重算）-> 现价二次校准。
无币种/无行情走 D 类：跳过分析师与辩论，只跑风险经理。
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

from . import binance, chart, config, indicators, llm, news
from . import debate_prompts as P

log = logging.getLogger("signal-app.debate")
TZ = timezone(timedelta(hours=8))
JOBS = {}
HISTORY_PATH = os.path.join(config.DATA, "debate_history.json")
ROLES = (
    ("tech", "📐 技术分析师"), ("fund", "💰 资金与微观结构分析师"),
    ("news", "📰 消息面分析师"), ("bull", "🐂 多头研究员"),
    ("bear", "🐻 空头研究员"), ("risk", "🛡 最终风险经理"),
)
ROLE_LABEL = dict(ROLES)
TIMEFRAMES = (("1h", "1H 背景"), ("15m", "15m 主方向"),
              ("5m", "5m 核心结构"), ("3m", "3m 形态层"),
              ("1m", "1m 脉冲层"))
TF_SECS = {"1h": 3600, "15m": 900, "5m": 300, "3m": 180, "1m": 60}
KNOWN_COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "LINK",
               "AVAX", "SUI", "PEPE", "HYPE", "LTC", "DOT", "NEAR", "ARB",
               "OP", "INJ", "TIA", "SEI", "WIF", "BONK", "FLOKI", "SHIB")
CN_COINS = {"比特币": "BTC", "以太坊": "ETH", "狗狗币": "DOGE",
            "瑞波": "XRP", "币安币": "BNB"}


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


def detect_intent(question):
    """程序侧意图预解析：position/review/open，拿不准默认 open。"""
    q = question or ""
    if re.search(r"我(刚|已经|已|在|的).{0,12}(进|开|买|空|多|持仓|仓位)"
                 r"|持仓|成本价?|均价|要不要(跑|平|止损|止盈|减仓|离场)"
                 r"|该不该(跑|平|止损|离场)", q):
        return "position"
    if re.search(r"评判|核验|这个观点|这段分析|他说|老师说|带单|"
                 r"分析对不对|靠谱吗|怎么看这", q) and len(q) > 60:
        return "review"
    return "open"


INTENT_LABEL = {"open": "A 类 · 新开仓/短线方向与入场计划",
                "position": "B 类 · 盘中即时持仓去留",
                "review": "C 类 · 观点评判/盘面核验",
                "no_data": "D 类 · 无实时数据"}


def role_cfg(cfg, role):
    """角色独立配置覆盖主接口；未配字段回退主配置。"""
    out = dict(cfg)
    rc = (cfg.get("debate_roles") or {}).get(role) or {}
    if rc.get("model"):
        out["llm_model"] = rc["model"]
    if rc.get("base_url"):
        out["llm_base_url"] = rc["base_url"]
        out["llm_api_key"] = rc.get("api_key") or ""
    elif rc.get("api_key"):
        out["llm_api_key"] = rc["api_key"]
    return out


async def _call(cfg, role, system, user, on_delta=None):
    """流式调用：on_delta(全文) 实时回调，前端轮询即可看到逐字输出。"""
    rcfg = role_cfg(cfg, role)
    if not llm.configured(rcfg):
        raise RuntimeError(f"{ROLE_LABEL[role]} 未配置模型"
                           "（设置页配主模型或角色模型）")
    parts = []
    async for delta in llm.chat_stream(rcfg, [
            {"role": "system", "content": P.BASE + "\n\n" + system},
            {"role": "user", "content": user}]):
        parts.append(delta)
        if on_delta:
            on_delta("".join(parts))
    return "".join(parts)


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


def _parse_state(text, key):
    m = re.findall(r"\[STATE:[^\]]*" + key + r"=(true|false)", text or "")
    if not m:
        return None  # 解析失败：调用方按 true 处理（继续辩论）
    return m[-1] == "true"


def _strip_state(text):
    return re.sub(r"\n?\[STATE:[^\]]*\]\s*$", "", text or "").rstrip()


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


def validate_verdict(v, intent):
    """确定性校验：返回错误列表（空=通过），并原地重算盈亏比/强制锁。"""
    errs = []
    if not isinstance(v, dict):
        return ["JSON 不是对象"]
    exp_intent = {"open": "open", "position": "position",
                  "review": "review", "no_data": "no_data"}[intent]
    if v.get("intent") != exp_intent:
        errs.append(f"intent 应为 {exp_intent}，实际 {v.get('intent')}")
    action = v.get("action")
    allowed = {"open": ("long", "short", "wait"),
               "position": ("hold", "move_sl", "reduce", "exit"),
               "review": ("review_only",), "no_data": ("no_data",)}[intent]
    if action not in allowed:
        errs.append(f"action {action} 不在 {allowed} 内")
    conf = v.get("confidence")
    dq = v.get("data_quality") or {}
    veto = dq.get("veto_triggered") or []
    if intent == "open":
        if veto and action != "wait":
            errs.append("命中硬否决 veto_triggered 非空，action 必须 wait")
        if isinstance(conf, (int, float)) and conf < 50 and action != "wait":
            errs.append("confidence < 50，action 必须 wait")
        plan = v.get("execution_plan") or {}
        if action in ("long", "short"):
            entry, sl = plan.get("entry_ref_price"), plan.get("stop_loss")
            tps = [plan.get(f"tp{i}") for i in (1, 2, 3)]
            pcts = [plan.get(f"tp{i}_reduce_pct") for i in (1, 2, 3)]
            if not isinstance(entry, (int, float)) or \
                    not isinstance(sl, (int, float)):
                errs.append("entry_ref_price/stop_loss 必须为数字")
            else:
                seq = [sl, entry] + [t for t in tps if t is not None]
                mono = all(a < b for a, b in zip(seq, seq[1:])) \
                    if action == "long" else \
                    all(a > b for a, b in zip(seq, seq[1:]))
                if not mono:
                    errs.append("点位单调性不成立（SL/Entry/TP 顺序错误）")
                total_pct = sum(p for p, t in zip(pcts, tps)
                                if t is not None and isinstance(p, (int, float)))
                if abs(total_pct - 100) > 0.01:
                    errs.append(f"非空 TP 减仓比例之和 {total_pct} != 100")
                risk = abs(entry - sl)
                if risk > 0:
                    weighted = 0.0
                    for i, (t, p) in enumerate(zip(tps, pcts), 1):
                        if t is None:
                            plan[f"rr_tp{i}"] = None
                            continue
                        rr = abs(t - entry) / risk
                        plan[f"rr_tp{i}"] = round(rr, 2)
                        if isinstance(p, (int, float)):
                            weighted += rr * p / 100
                    plan["weighted_rr"] = round(weighted, 2)
                    if weighted < 1.5:
                        v["action"] = "wait"
                        dq.setdefault("veto_triggered", []).append("V2")
                        dq.setdefault("warnings", []).append(
                            f"后端重算加权盈亏比 {weighted:.2f} < 1.5，"
                            "自动追加 V2 否决降为 wait")
                        _clear_plan(plan)
                        ws = v.setdefault("watch_scenario", {})
                        ws["long_trigger"] = ws.get("long_trigger") or \
                            "盈亏比不足，等待更优入场区后重新分析"
            if not any(t is not None for t in tps):
                errs.append("long/short 至少需要一个 TP")
    return errs


def _clear_plan(plan):
    for k in list(plan):
        if k not in ("chase_allowed", "recheck_required"):
            plan[k] = None
    plan["chase_allowed"] = False
    plan["recheck_required"] = True


async def _latest_price(coin, cfg):
    try:
        prices = await binance.fetch_prices([coin], cfg.get("proxy") or "")
        return prices.get(coin)
    except Exception:
        return None


async def recalibrate(v, snap, cfg):
    """终审后现价二次校准：破止损/跑出入场区容差 -> wait。"""
    if not v or v.get("action") not in ("long", "short"):
        return v
    latest = await _latest_price(snap["coin"], cfg)
    if latest is None:
        return v
    plan = v.get("execution_plan") or {}
    sl, entry = plan.get("stop_loss"), plan.get("entry_ref_price")
    side = v["action"]
    dq = v.setdefault("data_quality", {})
    reason = None
    if isinstance(sl, (int, float)) and (
            (side == "long" and latest <= sl) or
            (side == "short" and latest >= sl)):
        reason = f"最新价 {_fmt(latest)} 已击穿止损 {_fmt(sl)}，计划到站失效"
    elif isinstance(entry, (int, float)):
        zone = str(plan.get("entry_zone") or "")
        nums = [float(x) for x in re.findall(r"[\d.]+", zone)]
        width = abs(nums[1] - nums[0]) if len(nums) >= 2 else 0
        tol = max(0.5 * (snap.get("atr5") or 0), width * 0.5)
        ran = (latest - entry) if side == "long" else (entry - latest)
        if tol > 0 and ran > tol:
            reason = (f"最新价 {_fmt(latest)} 已朝目标跑出入场区容差"
                      f"（容差 {_fmt(tol)}），禁止追单转观望")
    if reason:
        v["action"] = "wait"
        dq.setdefault("warnings", []).append(reason)
        ws = v.setdefault("watch_scenario", {})
        ws["downgraded_by_price_move"] = True
        ws["long_trigger" if side == "long" else "short_trigger"] = \
            "等待回踩/抽高重新进入合理入场区后重新分析"
        _clear_plan(plan)
    return v


def _save_history(job):
    try:
        hist = []
        if os.path.exists(HISTORY_PATH):
            hist = json.load(open(HISTORY_PATH, encoding="utf-8"))
        hist.insert(0, {k: job.get(k) for k in
                        ("id", "question", "coin", "intent", "rounds",
                         "created_at", "verdict", "cards", "error")})
        hist = hist[:20]
        tmp = HISTORY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hist, f, ensure_ascii=False)
        os.replace(tmp, HISTORY_PATH)
    except Exception as e:
        log.info("辩论历史保存失败：%s", e)


def history():
    try:
        return json.load(open(HISTORY_PATH, encoding="utf-8"))
    except Exception:
        return []


def start(question, coin="", rounds=None):
    question = (question or "").strip()
    if not question:
        return None, "先输入问题"
    cfg = config.load()
    if not llm.configured(cfg) and not any(
            llm.configured(role_cfg(cfg, r)) for r, _ in ROLES):
        return None, "大模型接口未配置，先去设置页配主模型"
    if rounds is None:
        rounds = cfg.get("debate_rounds", 1)
    rounds = max(0, min(5, int(rounds)))
    job = {"id": uuid.uuid4().hex[:12], "question": question,
           "coin": detect_coin(question, coin), "rounds": rounds,
           "status": "running", "stage": "准备数据快照",
           "created_at": _now().isoformat(timespec="seconds"),
           "cards": [], "verdict": None, "error": ""}
    JOBS[job["id"]] = job
    if len(JOBS) > 10:
        for k in list(JOBS)[:-10]:
            JOBS.pop(k, None)
    asyncio.get_event_loop().create_task(_run(job, cfg))
    return job, ""


def _card(job, role, title, text, model=""):
    card = {"role": role, "title": title, "text": text, "model": model,
            "at": _now().strftime("%H:%M:%S")}
    job["cards"].append(card)
    return card


async def _role(job, cfg, role, title, system, user):
    model = role_cfg(cfg, role).get("llm_model", "")
    card = _card(job, role, title, "", model)
    card["streaming"] = True

    def on_delta(full):
        card["text"] = _strip_state(full)

    try:
        text = await _call(cfg, role, system, user, on_delta=on_delta)
    except Exception as e:
        text = f"[本角色调用失败：{e}]"
        log.info("辩论角色 %s 失败：%s", role, e)
    card["text"] = _strip_state(text)
    card["streaming"] = False
    return text


async def _run(job, cfg):
    try:
        await _pipeline(job, cfg)
        job["status"] = "done"
        job["stage"] = "完成"
    except Exception as e:
        log.exception("辩论流水线失败")
        job["status"] = "error"
        job["error"] = str(e)[:300]
    _save_history(job)


async def _pipeline(job, cfg):
    q = job["question"]
    coin = job["coin"]
    snap = await build_snapshot(coin, cfg) if coin else None
    if snap is None:
        job["intent"] = "no_data"
        job["stage"] = "无实时数据（D 类），风险经理直接裁决"
        user = (f"[数据状态：未识别到具体币种或无实时市场数据]\n"
                f"提问意图：{INTENT_LABEL['no_data']}\n用户提问：{q}")
        text = await _role(job, cfg, "risk", ROLE_LABEL["risk"],
                           P.RISK, user)
        job["verdict"] = extract_json(text)
        return
    intent = detect_intent(q)
    job["intent"] = intent
    head = _head(snap, intent)
    now_ts = snap["at"].timestamp()
    # --- 三分析师并行（分片注入）---
    job["stage"] = "三位分析师并行分析中"
    tech_user = head + "\n" + "\n".join(
        _tf_text(label, iv, snap["klines"].get(iv, (None,))[0], now_ts)
        for iv, label in TIMEFRAMES) + f"\n用户提问：{q}"
    if snap["degraded"]:
        fund_user = (head + "\n资金费率/OI/CVD/盘口：[缺失]"
                     "（降级交易所无微观数据）\n用户提问：" + q)
    else:
        m = snap["micro"]
        fund_user = (head + f"\n{m['funding']}\n{m['oi']}\n{m['cvd']}\n"
                     f"{m['book']}\n{m['vol_atr']}\n用户提问：{q}")
    news_text, news_fresh, fetched = await news.fetch_news(
        coin, cfg.get("proxy") or "")
    fg = await news.fear_greed(cfg.get("proxy") or "")
    news_user = (f"当前时间：{_now():%Y-%m-%d %H:%M:%S} UTC+8\n"
                 f"RSS 抓取时间：{fetched:%Y-%m-%d %H:%M:%S} UTC+8"
                 f"（新鲜度：{news_fresh}）\n恐贪指数：{fg}\n"
                 f"RSS 新闻（两层过滤）：\n{news_text}\n用户提问：{q}")
    tech, fund, news_r = await asyncio.gather(
        _role(job, cfg, "tech", ROLE_LABEL["tech"], P.TECH, tech_user),
        _role(job, cfg, "fund", ROLE_LABEL["fund"], P.FUND, fund_user),
        _role(job, cfg, "news", ROLE_LABEL["news"], P.NEWS, news_user))
    reports = (f"【技术分析师报告】\n{tech}\n\n【资金与微观结构分析师报告】"
               f"\n{fund}\n\n【消息面分析师报告】\n{news_r}")
    base_user = f"{head}\n{_quality(snap)}\n用户提问：{q}\n\n{reports}"
    # --- 多空立论并行 ---
    job["stage"] = "多空立论中"
    bull, bear = await asyncio.gather(
        _role(job, cfg, "bull", ROLE_LABEL["bull"] + " · 立论",
              P.BULL, base_user),
        _role(job, cfg, "bear", ROLE_LABEL["bear"] + " · 立论",
              P.BEAR, base_user))
    debate_log = []
    rounds = job["rounds"]
    bull_edge = _parse_state(bull, "has_edge")
    bear_edge = _parse_state(bear, "has_edge")
    if rounds == 0 or (bull_edge is False and bear_edge is False):
        if rounds > 0:
            job["stage"] = "双方均无优势，跳过辩论"
    else:
        for rnd in range(1, rounds + 1):
            job["stage"] = f"辩论第 {rnd}/{rounds} 轮"
            ctx = base_user + f"\n\n【多头立论】\n{bull}\n\n【空头立论】\n{bear}"
            if debate_log:
                ctx += "\n\n【此前辩论记录】\n" + "\n\n".join(debate_log)
            if rnd == 1:
                b_sys, s_sys = P.BULL_R1, P.BEAR_R1
            else:
                b_sys = P.BULL_RN.replace("{round-1}", str(rnd - 1)) \
                    .replace("{round}", str(rnd))
                s_sys = P.BEAR_RN.replace("{round-1}", str(rnd - 1)) \
                    .replace("{round}", str(rnd))
            b_txt, s_txt = await asyncio.gather(
                _role(job, cfg, "bull",
                      f"{ROLE_LABEL['bull']} · 第{rnd}轮反驳", b_sys, ctx),
                _role(job, cfg, "bear",
                      f"{ROLE_LABEL['bear']} · 第{rnd}轮反驳", s_sys, ctx))
            debate_log.append(f"【第{rnd}轮多头反驳】\n{b_txt}")
            debate_log.append(f"【第{rnd}轮空头反驳】\n{s_txt}")
            b_new = _parse_state(b_txt, "new_evidence")
            s_new = _parse_state(s_txt, "new_evidence")
            if b_new is False and s_new is False:
                job["stage"] = "双方无新反证，辩论早停"
                break
    # --- 风险经理裁决 + 校验重试 ---
    job["stage"] = "风险经理裁决中"
    risk_user = base_user + f"\n\n【多头立论】\n{bull}\n\n【空头立论】\n{bear}"
    risk_user += ("\n\n【辩论记录】\n" + "\n\n".join(debate_log)
                  if debate_log else "\n\n[无辩论轮次]")
    text = await _role(job, cfg, "risk", ROLE_LABEL["risk"],
                       P.RISK, risk_user)
    verdict = extract_json(text)
    errs = validate_verdict(verdict, intent) if verdict else ["未输出 JSON"]
    if errs:
        job["stage"] = "裁决 JSON 校验未过，重试一次"
        retry_user = (risk_user + "\n\n【后端校验反馈】你上一次输出的 JSON "
                      "有以下问题，请修正后重新完整输出（含正文与 JSON）："
                      + "；".join(errs))
        text = await _role(job, cfg, "risk",
                           ROLE_LABEL["risk"] + " · 校验重试",
                           P.RISK, retry_user)
        verdict = extract_json(text)
        errs = validate_verdict(verdict, intent) if verdict else ["未输出 JSON"]
        if errs and verdict:
            verdict.setdefault("data_quality", {}).setdefault(
                "warnings", []).append(
                "后端校验仍未通过：" + "；".join(errs)
                + "；请以正文为准、谨慎参考")
            if intent == "open" and verdict.get("action") in ("long", "short"):
                verdict["action"] = "wait"
                _clear_plan(verdict.setdefault("execution_plan", {}))
    verdict = await recalibrate(verdict, snap, cfg)
    job["verdict"] = verdict
    job["snapshot"] = {"id": snap["id"], "price": snap["price"],
                       "exchange": snap["exchange"],
                       "missing": snap["missing"]}
