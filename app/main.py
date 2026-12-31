"""Local signal board: TG + 观潮 -> Binance verify -> LLM analysis -> web board."""
import asyncio, time, hashlib, json, logging, os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from . import binance, chart, config, db, debate, easycoin, feed, kol, llm, logclean, market, notify, state, tg

log = logging.getLogger("signal-app.main")
STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


async def fill_estimated_entry(sig, cfg):
    """市价单无明确点位：入场默认按消息时间的交易所价估算并标注，
    后续补充消息可修正（db.apply_supplement）。拉不到价下轮重试。"""
    if sig.get("entry") or not sig.get("coin") or not sig.get("direction"):
        return sig
    price, source = await binance.price_at_time(
        sig["coin"], sig.get("signal_time"), cfg.get("proxy", ""))
    if price:
        db.update(sig["id"], entry=json.dumps([price]), entry_estimated=1)
        sig = {**sig, "entry": [price], "entry_estimated": 1}
        log.info("市价单入场估算 [%s] %s %s @ %s (%s 消息时刻价)",
                 sig.get("source_name"), sig["coin"], sig["direction"],
                 price, source)
    return sig


async def verify_signal(sid):
    sig = db.get(sid)
    if not sig:
        return
    cfg = config.load()
    sig = await fill_estimated_entry(sig, cfg)
    prices = await binance.fetch_prices_with_source(
        [sig.get("coin")], cfg.get("proxy", ""),
        known_sources={sig.get("coin"): sig.get("price_source")})
    price, source = prices.get(sig.get("coin"), (None, None))
    if price is None and source:
        return  # 本轮请求失败：保留现价与来源标注，下轮重试
    dist, verify, estate, estate_at = binance.evaluate(sig, price)
    db.update(sid, price=price, dist_pct=dist, verify=verify,
              price_source=source, entry_state=estate,
              entry_state_at=estate_at)


def _board_url(cfg):
    return f"http://127.0.0.1:{cfg.get('port', 8765)}"


async def maybe_notify(sid, phase, verdict=""):
    cfg = config.load()
    sig = db.get(sid)
    if sig and notify.should_notify(cfg, sig, phase, verdict):
        await asyncio.to_thread(notify.show, sig, _board_url(cfg), verdict)


async def analyze_signal(sid):
    cfg = config.load()
    if not llm.configured(cfg):
        db.update(sid, analysis_status="unconfigured")
        return
    db.update(sid, analysis_status="running")
    state.broadcast("update", {"id": sid})
    try:
        result = await llm.analyze(cfg, db.get(sid))
        db.update(sid, analysis=json.dumps(result, ensure_ascii=False),
                  analysis_status="done")
        await maybe_notify(sid, "analyzed", result.get("verdict", ""))
    except Exception as e:
        db.update(sid, analysis=json.dumps({"error": str(e)[:300]},
                                           ensure_ascii=False),
                  analysis_status="error")
    state.broadcast("update", {"id": sid})


async def on_new(sid):
    await verify_signal(sid)
    state.broadcast("new", {"id": sid})
    await maybe_notify(sid, "new")
    cfg = config.load()
    if cfg.get("llm_auto_analyze"):
        asyncio.create_task(analyze_signal(sid))
    elif not llm.configured(cfg):
        db.update(sid, analysis_status="unconfigured")


async def on_live_update(sid):
    """实盘动态（加仓/减仓/平仓）挂到原开仓卡：只刷新看板，
    不弹窗、不重新分析。"""
    state.broadcast("update", {"id": sid})


async def refresh_prices():
    """Refresh prices (币安>欧易>Bitget) + 入场状态判定.
    Returns number of signals whose entry state advanced.
    v4.17 起已入场/已止盈/已止损只标注不下板; 12 小时过期仍
    由 db.board() 时间窗执行, 移除其余全由用户手动决定."""
    cfg = config.load()
    board = db.active_for_pricing()
    coins = sorted({s["coin"] for s in board if s.get("coin")})
    if not coins:
        return 0
    known = {}
    for s in board:
        if s.get("price_source"):
            known[s["coin"]] = s["price_source"]
    prices = await binance.fetch_prices_with_source(
        coins, cfg.get("proxy", ""), known_sources=known)
    advanced = 0
    for sig in board:
        if not sig.get("entry"):
            sig = await fill_estimated_entry(sig, cfg)
        price, source = prices.get(sig.get("coin"), (None, None))
        if price is None and source:
            continue  # 请求失败轮：现价/来源标注保持不动
        dist, verify, estate, estate_at = binance.evaluate(sig, price)
        if estate != (sig.get("entry_state") or "状态未知"):
            advanced += 1
        db.update(sig["id"], price=price, dist_pct=dist, verify=verify,
                  price_source=source, entry_state=estate,
                  entry_state_at=estate_at)
    state.broadcast("refresh", {})
    return advanced


async def price_loop():
    while True:
        try:
            await refresh_prices()   # 启动先跑一轮: 旧信号按现价判定状态
        except Exception:
            pass
        await asyncio.sleep(20)


async def binance_fast_loop():
    """币安 REST 1 秒准实时兜底 (v4.9)。

    用户代理出口对币安合约 WS 数据流受限 (ack 后 0 tick/1008),
    线路轮换救不了; REST fapi 正常。流无 tick 时币安负责币种
    (含图表页当前币) 改 1 秒批量轮询全市场价, 经 on_feed_prices
    广播, 卡片与图表 K 线每秒跳动。流恢复有 tick 后自动停高频
    轮询。429 退避 30 秒, 失败退避 5 秒, 只记状态变化日志。"""
    mode = None            # None | "rest" | "stream"
    while True:
        try:
            if feed.binance_stream_alive():
                if mode != "stream":
                    mode = "stream"
                    log.info("币安行情流有 tick，停 REST 1秒轮询")
                await asyncio.sleep(1)
                continue
            board = db.active_for_pricing()
            coins = {s["coin"] for s in board if s.get("coin")
                     and (s.get("price_source") or "币安") == "币安"}
            watch = state.chart_watch
            if watch.get("coin") and watch.get("source") == "币安":
                coins.add(watch["coin"])
            if not coins:
                await asyncio.sleep(1)
                continue
            cfg = config.load()
            prices, status = await binance.fetch_binance_prices_fast(
                sorted(coins), cfg.get("proxy", ""))
            if status == "ok" and prices:
                if mode != "rest":
                    mode = "rest"
                    log.info("币安流无 tick，REST 1秒轮询兜底 %d 币",
                             len(prices))
                await on_feed_prices(prices, "币安")
                await asyncio.sleep(1)
            elif status == "rate_limited":
                log.warning("币安 REST 轮询被限流，退避 30 秒")
                await asyncio.sleep(30)
            else:
                await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            await asyncio.sleep(5)


# 行情流状态确认：状态前进 (如已入场->已止损) 须同一候选状态
# 持续成立≥1 秒才落库（刷价 200ms 一刷，不能按次数计），避免
# 单笔插针把终态误判且只前进不回退；20 秒 REST 轮询兜底对账。
_feed_state_streak = {}    # id -> (candidate_state, first_monotonic)
_feed_db_write = {}        # id -> last db write monotonic (写库节流 1s)


async def on_feed_prices(prices, source="币安"):
    """行情流刷价（≤5 次/秒）：更新现价/距入场/核验并广播前端跳动。

    只刷归该家负责的信号（来源已确认是别家的不碰，防迁移瞬间旧流
    残余 tick 覆盖来源标注）。"""
    board = [s for s in db.active_for_pricing()
             if s.get("coin") in prices
             and (s.get("price_source") or source) == source]
    updates = []
    state_changed = []
    for sig in board:
        price = prices[sig["coin"]]
        dist, verify, estate, estate_at = binance.evaluate(sig, price)
        prev = sig.get("entry_state") or "状态未知"
        if (binance.state_rank(estate) > binance.state_rank(prev)
                and not (prev == "状态未知" and estate == "未入场")):
            now = time.monotonic()
            streak = _feed_state_streak.get(sig["id"])
            if not streak or streak[0] != estate:
                streak = (estate, now)
                _feed_state_streak[sig["id"]] = streak
            if now - streak[1] >= 1.0:
                _feed_state_streak.pop(sig["id"], None)
                state_changed.append(sig["id"])
            else:
                estate, estate_at = prev, sig.get("entry_state_at")
        else:
            _feed_state_streak.pop(sig["id"], None)
        fields = {"price": price, "dist_pct": dist, "verify": verify,
                  "price_source": source, "entry_state": estate,
                  "entry_state_at": estate_at}
        # 广播 200ms 一刷，写库节流 1 秒（状态变更立即写）
        now = time.monotonic()
        if (sig["id"] in state_changed
                or now - _feed_db_write.get(sig["id"], 0) >= 1.0):
            _feed_db_write[sig["id"]] = now
            db.update(sig["id"], **fields)
        updates.append({"id": sig["id"], "price": price,
                        "dist_pct": dist, "verify": verify,
                        "price_source": source, "entry_state": estate,
                        "entry_state_at": estate_at})
    if updates or prices:
        # ticks: 原始币种价格，图表页用它逐秒更新当前 K 线
        state.broadcast("prices", {"updates": updates,
                                   "state_changed": state_changed,
                                   "source": source, "ticks": prices})


async def log_clean_loop():
    """启动时清一次，之后每天清一次过期轮转日志（保留天数见设置）。"""
    while True:
        try:
            cfg = config.load()
            await asyncio.to_thread(
                logclean.cleanup_logs, config.DATA,
                cfg.get("log_retention_days", 7))
        except Exception:
            pass
        await asyncio.sleep(24 * 3600)


@asynccontextmanager
async def lifespan(app):
    tasks = [asyncio.create_task(tg.run(on_new, on_live_update)),
             asyncio.create_task(kol.run(on_new)),
             asyncio.create_task(price_loop()),
             asyncio.create_task(binance_fast_loop()),
             asyncio.create_task(log_clean_loop())]
    # 三家行情流：币安/欧易/Bitget 各一条，币种按来源优先级分配
    tasks += [asyncio.create_task(f.run())
              for f in feed.all_feeds(on_feed_prices)]
    yield
    for t in tasks:
        t.cancel()
    await tg.shutdown()


app = FastAPI(title="本地信号看板", lifespan=lifespan)


@app.middleware("http")
async def lan_auth(request: Request, call_next):
    cfg = config.load()
    if cfg.get("lan_enabled") and cfg.get("lan_password"):
        loopback = request.client and request.client.host in ("127.0.0.1", "::1")
        if request.url.path not in ("/api/login",) and not (
                loopback and request.url.path.startswith("/api/webmon/")):
            token = hashlib.sha256(cfg["lan_password"].encode()).hexdigest()
            if request.cookies.get("auth") != token:
                return JSONResponse({"error": "需要密码"}, status_code=401)
    return await call_next(request)


@app.post("/api/login")
async def login(request: Request):
    cfg = config.load()
    body = await request.json()
    if body.get("password") == cfg.get("lan_password"):
        resp = JSONResponse({"ok": True})
        resp.set_cookie("auth", hashlib.sha256(
            cfg["lan_password"].encode()).hexdigest(), httponly=True)
        return resp
    return JSONResponse({"ok": False}, status_code=401)


@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC, "index.html"),
                        headers={"Cache-Control": "no-cache"})


def _sync_recognizer():
    state.status["recognizer"] = llm.recognizer_status(config.load())


@app.get("/api/board")
async def get_board():
    _sync_recognizer()
    sigs = db.board()
    for sg in sigs:
        sg["easycoin"] = easycoin.listed(sg.get("coin"))
    return {"signals": sigs, "status": state.status,
            "easycoin": easycoin.status()}


@app.get("/static/lightweight-charts.js")
async def chart_lib():
    """本地打包的图表库（TradingView 开源 lightweight-charts，不走 CDN）。"""
    return FileResponse(os.path.join(STATIC, "lightweight-charts.js"),
                        media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/static/technicalindicators.js")
async def indicators_lib():
    """本地打包的指标库（technicalindicators MIT，不走 CDN）。"""
    return FileResponse(os.path.join(STATIC, "technicalindicators.js"),
                        media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/static/drawing.js")
async def drawing_lib():
    """本地打包的绘图工具库（lightweight-charts-drawing MIT，不走 CDN）。"""
    return FileResponse(os.path.join(STATIC, "drawing.js"),
                        media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/api/klines")
async def klines(coin: str = "BTC", source: str = "币安",
                 interval: str = "15m"):
    """自建图表历史 K 线：直连对应交易所合约公开接口。"""
    cfg = config.load()
    try:
        return await chart.fetch_klines(coin, source, interval,
                                        cfg.get("proxy", ""))
    except chart.ChartError as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/chart-watch")
async def chart_watch(request: Request):
    """图表页当前币种：行情流额外订阅它，tick 逐秒推前端。"""
    body = await request.json()
    coin = chart.normalize_coin(body.get("coin") or "")
    return {"ok": True,
            "watch": state.set_chart_watch(coin, body.get("source") or "币安")}


@app.get("/api/status")
async def get_status():
    _sync_recognizer()
    return state.status


@app.get("/api/events")
async def events(request: Request):
    q = state.subscribe()

    async def gen():
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=25)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            state.unsubscribe(q)
    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/api/dismiss/{sid:path}")
async def dismiss(sid: str):
    db.dismiss(sid)
    state.broadcast("refresh", {})
    return {"ok": True}


@app.post("/api/dismiss-batch")
async def dismiss_batch(request: Request):
    """勾选批量删除：传 {"ids": [...]}，软删除保留去重不回抓。"""
    body = await request.json()
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        return JSONResponse({"error": "ids 必须是列表"}, status_code=400)
    deleted = db.dismiss_batch(ids[:1000])
    state.broadcast("refresh", {})
    return {"ok": True, "deleted": deleted}


@app.post("/api/dismiss-infeasible")
async def dismiss_infeasible():
    """移除不可行：一键软删除看板全部 AI 结论为「不可行」的信号。"""
    deleted = db.dismiss_infeasible()
    state.broadcast("refresh", {})
    return {"ok": True, "deleted": deleted}


@app.get("/static/market.css")
async def market_css():
    return FileResponse(os.path.join(STATIC, "market.css"),
                        media_type="text/css", headers={"Cache-Control": "no-cache"})


@app.get("/static/market.js")
async def market_js():
    return FileResponse(os.path.join(STATIC, "market.js"),
                        media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/api/market")
async def get_market(active: int = 1, tf: str = "1h"):
    import asyncio
    return await asyncio.to_thread(
        market.snapshot, bool(active), tf if tf in ("1h", "24h") else "1h")


@app.get("/api/market/summary")
async def api_market_summary(active: int = 1, tf: str = "1h"):
    import asyncio
    snap = await asyncio.to_thread(
        market.snapshot, bool(active), tf if tf in ("1h", "24h") else "1h")
    return {"tf": tf, "verdict": snap.get("verdict"),
            "macro": snap.get("macro")}


@app.get("/api/market/whales")
async def api_market_whales(active: int = 1, tf: str = "1h",
                            filter_noise: int = 1):
    import asyncio
    snap = await asyncio.to_thread(
        market.snapshot, bool(active), tf if tf in ("1h", "24h") else "1h")
    items = (snap.get("whales") or {}).get("items") or []
    if filter_noise:
        items = [x for x in items if not x.get("is_noise")]
    return {"tf": tf, "count": len(items), "items": items}


@app.get("/api/market/deriv")
async def api_market_deriv(coin: str = "SOL"):
    import asyncio
    coin = (coin or "SOL").upper()[:12]
    try:
        d = await asyncio.to_thread(market._derivatives, (coin,))
        return {"coin": coin, **(d.get(coin) or {})}
    except Exception as e:
        return {"error": f"衍生品数据拉取失败（OKX 可能没这个合约）：{str(e)[:60]}"}


@app.get("/api/market/liq")
async def api_market_liq(coin: str = "ETH"):
    import asyncio
    try:
        return await asyncio.to_thread(market.liquidation, coin)
    except Exception as e:
        has_key = bool((config.load().get("blockmetric_key") or "").strip())
        if "401" in str(e) or "403" in str(e):
            msg = ("Blockmetric Key 被拒（401）：检查设置页 Key 是否填对/已保存，或去 blockmetric.io 重新创建" if has_key
                   else "免Key试用额度已用完，去设置页填 Blockmetric Key 后可用")
        else:
            msg = f"清算数据拉取失败：{str(e)[:80]}"
        return {"error": msg}


@app.get("/api/market/status")
async def api_market_status():
    from .market_pkg.scheduler import scheduler
    cfg = config.load()
    return scheduler.status_snapshot(
        has_cg_key=bool((cfg.get("coingecko_key") or "").strip()),
        has_eth_key=bool((cfg.get("etherscan_key") or "").strip()))


@app.post("/api/easycoin/refresh")
async def easycoin_refresh():
    easycoin.coins(force=True)
    return {"ok": True, **easycoin.status()}


@app.post("/api/easycoin/clear")
async def easycoin_clear():
    easycoin.clear()
    return {"ok": True, **easycoin.status()}


@app.post("/api/clear")
async def clear_board():
    """一键清空看板全部信号（TG+观潮，软删除保留去重）。"""
    cleared = db.clear_board()
    state.broadcast("refresh", {})
    return {"ok": True, "cleared": cleared}


@app.post("/api/analyze/{sid:path}")
async def analyze(sid: str):
    asyncio.create_task(analyze_signal(sid))
    return {"ok": True}


_refresh_lock = asyncio.Lock()


@app.post("/api/refresh")
async def manual_refresh():
    """立刻刷新: TG 历史补抓 + 观潮立即轮询 + 价格刷新/入场状态判定。"""
    if _refresh_lock.locked():
        return {"ok": True, "busy": True, "new_tg": 0, "new_kol": 0,
                "new_signals": 0}
    async with _refresh_lock:
        cfg = config.load()
        # TG catch-up (same client/session as the realtime listener)
        try:
            new_tg, tg_error = await tg.catch_up()
        except Exception as e:
            new_tg, tg_error = 0, str(e)[:200]
        # 观潮 poll
        new_kol = 0
        kol_error = ""
        if state.is_paused():
            kol_error = "监控已暂停"
        else:
            try:
                if not kol._cookie:
                    await kol.login(cfg)
                if kol._cookie:
                    new_kol = await kol.poll_once(cfg, on_new) or 0
                else:
                    kol_error = state.status["kol"].get("detail", "观潮未登录")
            except Exception as e:
                kol_error = str(e)[:200]
                state.set_status("kol", "轮询出错", kol_error)
        advanced = 0
        try:
            advanced = await refresh_prices()
        except Exception:
            pass
        state.broadcast("refresh", {})
        return {"ok": True, "new_tg": new_tg, "new_kol": new_kol,
                "new_signals": new_tg + new_kol, "state_advanced": advanced,
                "tg_error": tg_error, "kol_error": kol_error,
                "status": state.status}


@app.post("/api/monitor/{action}")
async def monitor(action: str):
    if action not in ("pause", "resume"):
        return JSONResponse({"error": "未知操作"}, status_code=400)
    paused = state.set_paused(action == "pause")
    return {"ok": True, "paused": paused, "status": state.status}


@app.get("/api/chat/{sid:path}")
async def get_chat(sid: str):
    sig = db.get(sid)
    if not sig:
        return JSONResponse({"error": "信号不存在"}, status_code=404)
    return {"signal": sig, "messages": db.chat_list(sid),
            "llm_configured": llm.configured(config.load())}


@app.delete("/api/chat/{sid:path}")
async def clear_chat(sid: str):
    db.chat_clear(sid)
    return {"ok": True}


@app.post("/api/chat/{sid:path}")
async def post_chat(sid: str, request: Request):
    sig = db.get(sid)
    if not sig:
        return JSONResponse({"error": "信号不存在"}, status_code=404)
    cfg = config.load()
    if not llm.configured(cfg):
        return JSONResponse(
            {"error": "未配置大模型接口，请先到设置页填写接口地址和模型"},
            status_code=400)
    body = await request.json()
    text = (body.get("message") or "").strip()
    if not text:
        return JSONResponse({"error": "消息为空"}, status_code=400)
    history = db.chat_list(sid)[-20:]
    db.chat_add(sid, "user", text)
    messages = [{"role": "system", "content": llm.chat_context(sig)}]
    messages += [{"role": m["role"], "content": m["content"]} for m in history]
    messages.append({"role": "user", "content": text})

    async def gen():
        full = ""
        try:
            async for delta in llm.chat_stream(cfg, messages):
                full += delta
                yield f"data: {json.dumps({'delta': delta}, ensure_ascii=False)}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)[:300]}, ensure_ascii=False)}\n\n"
        if full:
            db.chat_add(sid, "assistant", full)
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/settings")
async def get_settings():
    cfg = config.load()
    for k in ("llm_api_key", "tg_api_hash", "kol_password", "lan_password", "whale_alert_key", "coingecko_key", "etherscan_key", "cryptoetf_key", "blockmetric_key"):
        cfg[k] = "********" if cfg.get(k) else ""
    # v4.16: 旧 config.json 里的旧分析提示词不自动覆盖，设置页
    # 提供「恢复默认提示词（V2）」一键换新；这里下发默认文本与
    # 当前是否已是默认，供前端提示。
    roles = {}
    for role, rc in (cfg.get("debate_models") or {}).items():
        rc = dict(rc or {})
        rc["api_key"] = "********" if rc.get("api_key") else ""
        roles[role] = rc
    cfg["debate_models"] = roles
    cfg["default_llm_prompt"] = config.DEFAULT_PROMPT
    cfg["llm_prompt_is_default"] = \
        cfg.get("llm_prompt") == config.DEFAULT_PROMPT
    return cfg


@app.post("/api/settings")
async def save_settings(request: Request):
    body = await request.json()
    body = {k: v for k, v in body.items() if v != "********"}
    if isinstance(body.get("debate_models"), dict):
        old_roles = config.load().get("debate_models") or {}
        for role, rc in body["debate_models"].items():
            if isinstance(rc, dict) and rc.get("api_key") in ("", "********"):
                rc["api_key"] = (old_roles.get(role) or {}).get("api_key", "")
    # 用户在设置页手动改了观潮 cookie -> 来源标记手动 (自动登录写回不走这里)
    if body.get("kol_cookie") and \
            body["kol_cookie"] != config.load().get("kol_cookie"):
        body["kol_cookie_source"] = "manual"
    config.save(body)
    _sync_recognizer()
    state.broadcast("refresh", {})
    return {"ok": True, "note": "端口/局域网开关需重启程序生效",
            "recognizer": state.status["recognizer"]}


@app.post("/api/llm/test")
async def llm_test(request: Request):
    body = await request.json()
    cfg = config.load()
    cfg.update({k: v for k, v in body.items() if v and v != "********"})
    try:
        return await llm.test_connection(cfg)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=400)


@app.post("/api/tg/send_code")
async def tg_send_code():
    try:
        return await tg.send_code(config.load())
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=400)


@app.post("/api/tg/sign_in")
async def tg_sign_in(request: Request):
    body = await request.json()
    try:
        return await tg.sign_in(config.load(), body.get("code", ""),
                                body.get("password", ""))
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=400)


@app.post("/api/kol/login")
async def kol_login():
    # 设置页「测试登录」: 强制走一次自动登录 (不受续期退避限制),
    # 回显昵称 / cookie 来源 / 诊断摘要 (尝试路径与状态码)。
    await kol.login(config.load(), force=True)
    return kol.login_info()


# ---- SafeXTM 网页监控接入（浏览器脚本 -> 本地程序）----
# 只监控钻石VIP+禁言发单两群，交流群不碰（2026-12-19 临时测试已摘除）
WEBMON_ALLOW = ("钻石VIP", "禁言发单")
WEBMON_DENY = ("交流群",)


def _webmon_allowed(chat):
    chat = chat or ""
    return (any(k in chat for k in WEBMON_ALLOW)
            and not any(k in chat for k in WEBMON_DENY))


@app.post("/api/webmon/heartbeat")
async def webmon_heartbeat(request: Request):
    body = await request.json()
    st = state.status["webmon"]
    st["state"] = "已连接"
    st["last_seen"] = time.time()
    st["detail"] = str(body.get("detail") or "")[:120]
    return {"ok": True}


@app.post("/api/webmon/diag")
async def webmon_diag(request: Request):
    body = await request.json()
    path = os.path.join(config.DATA, "webmon_diag.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(body, f, ensure_ascii=False)
    return {"ok": True, "saved": "data/webmon_diag.json"}


@app.post("/api/webmon/messages")
async def webmon_messages(request: Request):
    body = await request.json()
    chat = str(body.get("chat") or "")
    if not _webmon_allowed(chat):
        return JSONResponse({"ok": False, "error": "不在白名单"}, status_code=403)
    st = state.status["webmon"]
    st["state"] = "已连接"
    st["last_seen"] = time.time()
    inserted = []
    results = []
    for m in (body.get("messages") or [])[:50]:
        text = str(m.get("text") or "").strip()
        if not text:
            continue
        sender = str(m.get("sender") or "").strip()
        full = f"{sender}: {text}" if sender and sender not in text[:40] else text
        key = str(m.get("key") or hashlib.sha256(
            (chat + full).encode()).hexdigest()[:24])
        st["received"] = st.get("received", 0) + 1
        sid = await tg.ingest_web(chat, full, key, m.get("ts"))
        results.append(st.get("last_result") or "")
        if sid:
            inserted.append(sid)
            if tg._on_new is None:  # TG 监听未起时自己触发核价/分析
                await on_new(sid)
    if inserted:
        state.broadcast("refresh", {})
    return {"ok": True, "inserted": inserted, "results": results}


# ---- AI 分析页 V3：主分析 + 独立复核 ----
@app.post("/api/debate")
async def debate_start(request: Request):
    body = await request.json()
    job, err = debate.start(body.get("question", ""), body.get("coin", ""),
                            body.get("review_mode", "auto"))
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    return {"ok": True, "job": job}


@app.get("/api/debate-history")
async def debate_history():
    return {"ok": True, "history": debate.history()}


@app.get("/api/debate/{job_id}")
async def debate_get(job_id: str):
    job = debate.JOBS.get(job_id)
    if not job:
        return JSONResponse({"ok": False, "error": "任务不存在（程序重启后清）"},
                            status_code=404)
    return {"ok": True, "job": job}
