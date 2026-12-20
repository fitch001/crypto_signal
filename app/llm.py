"""OpenAI-compatible LLM analysis."""
import json, re
import httpx


def _base(cfg):
    return (cfg.get("llm_base_url") or "").rstrip("/")


def configured(cfg):
    return bool(_base(cfg) and cfg.get("llm_model"))


def semantic_active(cfg):
    """AI 语义识别是否真正在工作：开关开 + 接口已配置。"""
    return bool(cfg.get("llm_semantic_enabled", True)) and configured(cfg)


def recognizer_status(cfg):
    """当前 TG 信号识别模式（界面明示，避免以为 AI 在工作其实没配）。"""
    if semantic_active(cfg):
        return {"mode": "ai", "label": "AI 语义识别",
                "detail": f"大模型判断有效开单（{cfg.get('llm_model')}）"}
    if cfg.get("llm_semantic_enabled", True):
        return {"mode": "regex", "label": "正则识别（回退）",
                "detail": "AI 语义识别已开但大模型接口未配置，"
                          "当前用正则预筛+平仓播报过滤；去设置页配接口后自动切 AI"}
    return {"mode": "regex", "label": "正则识别",
            "detail": "AI 语义识别已关闭，当前用正则预筛+平仓播报过滤"}


async def list_models(cfg):
    headers = {}
    if cfg.get("llm_api_key"):
        headers["Authorization"] = f"Bearer {cfg['llm_api_key']}"
    kwargs = {"timeout": 15, "trust_env": False}
    if cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    async with httpx.AsyncClient(**kwargs) as c:
        r = await c.get(f"{_base(cfg)}/models", headers=headers)
        r.raise_for_status()
        data = r.json()
    return [m.get("id") for m in data.get("data", []) if m.get("id")]


async def test_connection(cfg):
    models = await list_models(cfg)
    return {"ok": True, "models": models[:50]}


def _signal_text(sig):
    d = {"long": "做多", "short": "做空"}.get(sig.get("direction"), "方向见原文")
    lines = [f"来源：{sig.get('source_name')}", f"币种：{sig.get('coin')} {d}",
             f"入场：{sig.get('entry') or '未提供'}",
             f"止损：{sig.get('sl') or '未提供'}",
             f"止盈：{sig.get('tp') or '未提供'}",
             f"{sig.get('price_source') or '币安'}现价：{sig.get('price') if sig.get('price') is not None else '无核验'}",
             f"距最近入场：{sig['dist_pct']:.2f}%" if sig.get("dist_pct") is not None else "距入场：未知"]
    for ev in sig.get("live_events") or []:
        lines.append(
            f"实盘动态：{ev.get('event')} 成交价{ev.get('price')} "
            f"仓位{ev.get('pos_from')}→{ev.get('pos_to')} "
            f"均价{ev.get('avg_price')} 盈亏{ev.get('pnl')}")
    if sig.get("raw_text"):
        lines.append("原文：" + sig["raw_text"][:800])
    return "\n".join(lines)


_ENUMS = {
    "side": ("左侧", "右侧"),
    "market_state": ("上涨趋势", "下跌趋势", "震荡", "突破", "衰竭", "未知"),
    "verdict": ("可行", "谨慎可行", "不可行"),
    "confidence": ("高", "中", "低"),
    "entry_status": ("正常", "轻微偏离", "严重偏离", "已经失效", "未知"),
    "rr_type": ("原始", "估算", "净盈亏比", "无法计算"),
}
_NUM_FIELDS = ("suggested_entry", "suggested_sl", "ref_tp", "tp2", "tp3", "rr")


def _norm_analysis(data):
    """新字段类型校验与钳制：score 0-100 整数、枚举外值降级、
    数值字段非数字置 null。旧格式（无新字段）原样兼容。"""
    if not isinstance(data, dict):
        return {"raw": str(data)}
    out = dict(data)
    for field, allowed in _ENUMS.items():
        v = out.get(field)
        if v is not None and v not in allowed:
            out[field] = "未知" if "未知" in allowed else None
    score = out.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        out.pop("score", None)
    else:
        out["score"] = max(0, min(100, int(round(score))))
    for field in _NUM_FIELDS:
        v = out.get(field)
        if v is not None and (isinstance(v, bool)
                              or not isinstance(v, (int, float))):
            nums = _num_list(v)
            out[field] = nums[0] if nums else None
    flags = out.get("analysis_flags")
    if flags is not None:
        out["analysis_flags"] = [str(f)[:120] for f in flags][:10] \
            if isinstance(flags, list) else [str(flags)[:120]]
    for field in ("reason", "risk"):
        if out.get(field) is not None:
            out[field] = str(out[field])[:2000]
    return out


async def analyze(cfg, sig, transport=None):
    """Returns dict analysis; on parse failure returns {'raw': text}.

    分析前自动附后端计算的多周期指标/资金费率/OI（indicators），
    拉取失败降级为缺失说明，不阻塞分析。"""
    from . import indicators
    try:
        context = await indicators.market_context(
            sig, cfg.get("proxy", ""), transport=transport)
    except Exception as e:  # 指标层任何异常都不许拖垮分析
        context = f"【指标数据】拉取异常（{e}），指标缺失，请降低置信度。"
    headers = {"Content-Type": "application/json"}
    if cfg.get("llm_api_key"):
        headers["Authorization"] = f"Bearer {cfg['llm_api_key']}"
    payload = {"model": cfg["llm_model"], "temperature": 0.2,
               "messages": [{"role": "system", "content": cfg.get("llm_prompt", "")},
                            {"role": "user",
                             "content": _signal_text(sig) + "\n\n" + context}]}
    kwargs = {"timeout": 120, "trust_env": False}
    if cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as c:
        r = await c.post(f"{_base(cfg)}/chat/completions",
                         headers=headers, json=payload)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content, re.S)
    if m:
        try:
            return _norm_analysis(json.loads(m.group(0)))
        except Exception:
            pass
    return {"raw": content}


def _num_list(v):
    if v is None:
        return []
    if isinstance(v, (int, float)):
        return [float(v)]
    if isinstance(v, str):
        return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", v)]
    if isinstance(v, (list, tuple)):
        out = []
        for x in v:
            out += _num_list(x)
        return out
    return []


def _norm_recognition(data):
    """校验并归一化模型识别结果；结构不对抛 ValueError（按无效丢弃）。"""
    if not isinstance(data, dict) or not isinstance(data.get("valid"), bool):
        raise ValueError("识别结果缺 valid 布尔字段")
    if not data["valid"]:
        return {"valid": False, "reason": str(data.get("reason") or "")[:200]}
    coin = data.get("coin")
    coin = str(coin).strip().upper().replace("/USDT", "").replace("USDT", "") \
        if coin else None
    direction = data.get("direction")
    direction = {"long": "long", "short": "short", "多": "long",
                 "做多": "long", "空": "short", "做空": "short"}.get(
                     str(direction).strip().lower()) if direction else None
    if not coin and not direction:
        raise ValueError("识别为有效但币种与方向都缺失")
    sl = _num_list(data.get("sl"))
    return {"valid": True, "coin": coin or None, "direction": direction,
            "entry": _num_list(data.get("entry")),
            "sl": sl[0] if sl else None, "tp": _num_list(data.get("tp")),
            "reason": str(data.get("reason") or "")[:200]}


async def recognize(cfg, text, source_name="", kind="channel", timeout=15):
    """语义识别一条 TG 消息是否为新的有效开单信号，并抽取字段。
    返回归一化 dict（valid True/False）；接口错误/超时/JSON 解析失败抛异常，
    调用方按无效丢弃并记日志，绝不误上板。"""
    from .config import DEFAULT_RECOGNIZE_PROMPT
    from .parser import live_position_event, strip_snapshot
    if live_position_event(text):
        # 实盘监控只把顶部事件段送识别，快照段不干扰抽取也省 token
        text = strip_snapshot(text)
    headers = {"Content-Type": "application/json"}
    if cfg.get("llm_api_key"):
        headers["Authorization"] = f"Bearer {cfg['llm_api_key']}"
    where = "交流群" if kind == "group" else "发单频道"
    payload = {"model": cfg["llm_model"], "temperature": 0,
               "messages": [
                   {"role": "system",
                    "content": cfg.get("llm_recognize_prompt")
                    or DEFAULT_RECOGNIZE_PROMPT},
                   {"role": "user",
                    "content": f"来源：{source_name}（{where}）\n消息：\n{text[:2000]}"}]}
    kwargs = {"timeout": timeout, "trust_env": False}
    if cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    async with httpx.AsyncClient(**kwargs) as c:
        r = await c.post(f"{_base(cfg)}/chat/completions",
                         headers=headers, json=payload)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
    m = re.search(r"\{.*\}", content or "", re.S)
    if not m:
        raise ValueError(f"识别响应无 JSON: {(content or '')[:120]}")
    return _norm_recognition(json.loads(m.group(0)))


def chat_context(sig):
    """System prompt for per-signal chat: signal + price + prior analysis."""
    lines = ["你是一名加密货币合约信号分析员，正在和用户讨论下面这条带单信号。",
             "回答要具体、简洁，引用点位和现价说话；不确定就说不确定，不要编造数据。",
             "", "【信号】", _signal_text(sig)]
    a = sig.get("analysis")
    if isinstance(a, dict) and a and not a.get("error"):
        lines += ["", "【已有 AI 分析】",
                  json.dumps(a, ensure_ascii=False)]
    return "\n".join(lines)


async def chat_stream(cfg, messages):
    """Yield text deltas from an OpenAI-compatible chat/completions stream.
    Falls back to yielding the full content if the endpoint ignores stream."""
    headers = {"Content-Type": "application/json"}
    if cfg.get("llm_api_key"):
        headers["Authorization"] = f"Bearer {cfg['llm_api_key']}"
    payload = {"model": cfg["llm_model"], "temperature": 0.3,
               "stream": True, "messages": messages}
    kwargs = {"timeout": 180, "trust_env": False}
    if cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    async with httpx.AsyncClient(**kwargs) as c:
        async with c.stream("POST", f"{_base(cfg)}/chat/completions",
                            headers=headers, json=payload) as r:
            r.raise_for_status()
            ctype = r.headers.get("content-type", "")
            if "text/event-stream" not in ctype:
                body = await r.aread()
                data = json.loads(body)
                yield data["choices"][0]["message"]["content"]
                return
            async for line in r.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                    delta = chunk["choices"][0].get("delta", {})
                    text = delta.get("content") or ""
                except Exception:
                    continue
                if text:
                    yield text


async def complete(cfg, messages, timeout=120):
    """非流式补全（辩论流水线用），收集 chat_stream 全文。"""
    parts = []
    async for delta in chat_stream(cfg, messages):
        parts.append(delta)
    return "".join(parts)
