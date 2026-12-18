"""Public WebSocket price feeds for 币安 / 欧易 / Bitget (no account / key).

All three venues stream latest-trade price, matching the REST
verification口径 in binance.py:
  币安  wss://fstream.binance.com/market/ws        <symbol>@aggTrade, field "p"
        (100ms 逐笔) + <symbol>@miniTicker, field "c" 兜底冷门币
        (合约 miniTicker 官方 2s 一推, 单用它体感几秒一跳)
  欧易  wss://ws.okx.com:8443/ws/v5/public  tickers channel, field "last"
  Bitget wss://ws.bitget.com/v2/ws/public   ticker channel, field "lastPr"

Assignment follows the price-source priority 币安 > 欧易 > Bitget: a
coin is subscribed on exactly one venue — the one REST verification
confirmed as its source (unknown-source new coins start on 币安 and
move once REST confirms; the 2s watch loop re-derives the desired set
and sends subscribe/unsubscribe diffs). Multiplier coins reuse
binance.candidates (PEPE -> plain name first on 欧易/Bitget, then the
1000x name divided back; both subscribed, plain-name ticks win).

Heartbeat per venue protocol: 欧易/Bitget expect a text "ping" when
the connection is idle (server replies "pong"); 币安 uses protocol
ping frames via the websockets library. Proxy reuses the settings
proxy. Reconnects with backoff; the 20s REST loop in main stays as
fallback for whichever venue is disconnected.
"""
import asyncio, json, logging, time

from . import binance, config, db, state

log = logging.getLogger("signal-app.feed")
FLUSH_SECS = 0.2        # price flush to board/frontend at most 5/sec
WATCH_SECS = 2.0        # desired-symbol re-check interval
BACKOFF = (1, 2, 5, 10, 30)

BINANCE_URLS = ("wss://fstream.binance.com/market/ws",
                "wss://fstream.binancefuture.com/market/ws")
# 币安线路轮换: ack 成功却 0 tick 多半是代理节点对 fstream 数据流
# 黑洞/地区限制 (握手和订阅都通, 数据不流), 依次换线路试, 哪条
# 收到 tick 就粘住哪条。proxy=False 表示绕过设置代理直连。
# v4.9 根因更正 (官方文档核实): 币安 USD-M 合约 WS 已拆
# /public、/market、/private 三入口, aggTrade/miniTicker 属
# Market 类, 必须连 /market/ws (combined 为 /market/stream);
# 旧 /ws、/stream 自 2026-04-23 停推 Market 数据, 但连接与
# 订阅 ack 照常 —— 正是用户 ack 后 0 tick 的真因, 非代理黑洞。
# 现货流与 main 的 REST 1 秒轮询保留为次级兜底; 全线路失败
# 退避 5 分钟再试, 不再轮换锤击触发限流。
BINANCE_ROUTES = (
    {"name": "fstream.binance.com 经代理",
     "url": "wss://fstream.binance.com/market/ws", "proxy": True,
     "combined": False, "spot": False},
    {"name": "币安现货流 stream.binance.com 经代理",
     "url": "wss://stream.binance.com:9443/ws", "proxy": True,
     "combined": False, "spot": True},
    {"name": "fstream.binancefuture.com 经代理",
     "url": "wss://fstream.binancefuture.com/market/ws", "proxy": True,
     "combined": False, "spot": False},
    {"name": "fstream.binance.com 直连",
     "url": "wss://fstream.binance.com/market/ws", "proxy": False,
     "combined": False, "spot": False},
    {"name": "combined stream 经代理",
     "url": "wss://fstream.binance.com/market/stream", "proxy": True,
     "combined": True, "spot": False},
)
LONG_RETRY_SECS = 300   # 全线路失败一轮后退避再试 (期间 REST 1s 轮询)
ACK_TIMEOUT = 12.0      # 订阅后无 ack 且无 tick -> 判定假连接, 换线路重连
TICK_TIMEOUT = 30.0     # 已确认后无 tick (含 ack 后从未有首 tick) -> 换线路

VENUES = {
    "币安": {"url": BINANCE_URLS[0], "urls": BINANCE_URLS,
             "ping_text": None,
             "ping_idle": None},          # protocol ping frames instead
    "欧易": {"url": "wss://ws.okx.com:8443/ws/v5/public",
             "ping_text": "ping", "ping_idle": 20},
    "Bitget": {"url": "wss://ws.bitget.com/v2/ws/public",
               "ping_text": "ping", "ping_idle": 25},
}


def desired_map(board=None, source="币安", include_watch=False):
    """{venue_symbol: [(coin, divisor, priority), ...]} for board coins
    assigned to `source`. Priority 0 = preferred name variant.
    include_watch 时把图表页当前币种也订上（逐秒 tick 更新 K 线）。"""
    if board is None:
        board = db.active_for_pricing()
    if include_watch and state.chart_watch.get("coin") \
            and state.chart_watch.get("source") == source:
        board = list(board) + [{"coin": state.chart_watch["coin"],
                                "price_source": source}]
    out = {}
    for sig in board:
        coin = sig.get("coin")
        if not coin:
            continue
        src = sig.get("price_source")
        # 未确认来源的新币先订币安；确认后由 watch 循环迁移到对应家
        if (src or "币安") != source:
            continue
        for prio, (sym, div) in enumerate(
                binance.candidates(coin).get(source, [])):
            entry = (coin, div, prio)
            if entry not in out.setdefault(sym, []):
                out[sym].append(entry)
    return out


def spot_symbol_map(desired):
    """合约 desired_map -> 现货订阅 map。现货同名符号 (PEPE 现货是
    PEPEUSDT 非 1000PEPEUSDT, 价格即信号口径 div=1); TradFi 品种
    (XAU 等) 现货无此符号, 订阅会被拒并隔离, 该币走 REST 轮询。"""
    coins = {coin for entries in desired.values()
             for coin, _div, _prio in entries}
    return {f"{coin}USDT": [(coin, 1, 0)] for coin in sorted(coins)}


def streams_for(symbols):
    # aggTrade 逐笔(100ms)为主; miniTicker(2s)双订兜底无成交冷门币
    out = []
    for s in sorted(symbols):
        out += [f"{s.lower()}@aggTrade", f"{s.lower()}@miniTicker"]
    return out


def combined_url(symbols, base="wss://fstream.binance.com/market/stream"):
    """combined stream URL: 订阅写进 URL, 绕开 SUBSCRIBE 消息路径。"""
    return base + "?streams=" + "/".join(streams_for(symbols))


def frame_kind(raw):
    """首帧诊断: 数据帧类型 aggTrade/miniTicker/ack/error/其他。"""
    if isinstance(raw, (str, bytes)):
        if raw in ("pong", b"pong"):
            return "pong"
        try:
            msg = json.loads(raw)
        except Exception:
            return "非JSON"
    else:
        msg = raw
    if not isinstance(msg, dict):
        return type(msg).__name__
    data = msg.get("data") if isinstance(msg.get("data"), dict) else msg
    if isinstance(msg.get("error"), dict):
        return "error"
    if "result" in msg and "id" in msg:
        return "ack"
    return data.get("e") or msg.get("stream") or "其他"


def _ticks(sym, raw_price, sym_map, out, kind="ticker"):
    if not sym or raw_price is None or sym not in sym_map:
        return
    try:
        raw_price = float(raw_price)
    except (TypeError, ValueError):
        return
    if raw_price <= 0:
        return
    for coin, div, prio in sym_map[sym]:
        price = raw_price / div
        if coin not in out or prio < out[coin][0] or \
                (prio == out[coin][0] and kind == "aggTrade"):
            out[coin] = (prio, price, kind)


def parse_ticks(source, raw, sym_map):
    """One WS frame -> {coin: (priority, price_in_signal_terms)}."""
    if isinstance(raw, (str, bytes)):
        if raw in ("pong", b"pong", "ping", b"ping"):
            return {}
        try:
            msg = json.loads(raw)
        except Exception:
            return {}
    else:
        msg = raw
    if not isinstance(msg, dict):
        return {}
    out = {}
    if source == "币安":
        data = msg.get("data") if isinstance(msg.get("data"), dict) else msg
        if data.get("e") == "aggTrade" or "p" in data and "c" not in data:
            _ticks(data.get("s"), data.get("p"), sym_map, out, "aggTrade")
        else:
            _ticks(data.get("s"), data.get("c"), sym_map, out)
    elif source == "欧易":
        for row in msg.get("data") or []:
            if isinstance(row, dict):
                _ticks(row.get("instId"), row.get("last"), sym_map, out)
    elif source == "Bitget":
        for row in msg.get("data") or []:
            if isinstance(row, dict):
                _ticks(row.get("instId"), row.get("lastPr"), sym_map, out)
    return out


def parse_message(raw, sym_map):
    """Back-compat: 币安 frame -> {coin: price}."""
    # sym_map entries may be (coin, divisor) pairs from older callers
    norm = {sym: [(c, d, i) for i, (c, d) in enumerate(entries)]
            for sym, entries in sym_map.items()}
    return {coin: tick[1]
            for coin, tick in parse_ticks("币安", raw, norm).items()}


def _subscribe_payload(source, symbols, msg_id):
    if source == "币安":
        return {"method": "SUBSCRIBE", "params": streams_for(symbols),
                "id": msg_id}
    if source == "欧易":
        return {"op": "subscribe", "args": [
            {"channel": "tickers", "instId": s} for s in sorted(symbols)]}
    return {"op": "subscribe", "args": [
        {"instType": "USDT-FUTURES", "channel": "ticker", "instId": s}
        for s in sorted(symbols)]}


def parse_control_detail(source, raw):
    """-> dict(kind=ack|error|event, id, code, msg) or None."""
    if isinstance(raw, (str, bytes)):
        if raw in ("pong", b"pong", "ping", b"ping"):
            return None
        try:
            msg = json.loads(raw)
        except Exception:
            return None
    else:
        msg = raw
    if not isinstance(msg, dict):
        return None
    if source == "币安":
        if isinstance(msg.get("error"), dict):
            err = msg["error"]
            return {"kind": "error", "id": msg.get("id"),
                    "code": err.get("code"), "msg": err.get("msg", "")}
        if "result" in msg and "id" in msg:
            return {"kind": "ack", "id": msg.get("id")}
    elif msg.get("event") in ("subscribe", "unsubscribe", "error"):
        return {"kind": "error" if msg.get("event") == "error" else "ack",
                "id": None, "msg": str(msg.get("arg") or msg.get("msg") or "")}
    return None


def parse_control(source, raw):
    """订阅确认/报错帧 -> (level, message)；普通行情帧返回 None。
    以前这类帧被静默丢弃，订阅被拒时界面只看到价格不动、无从定位。"""
    if isinstance(raw, (str, bytes)):
        if raw in ("pong", b"pong", "ping", b"ping"):
            return None
        try:
            msg = json.loads(raw)
        except Exception:
            return None
    else:
        msg = raw
    if not isinstance(msg, dict):
        return None
    if source == "币安":
        if isinstance(msg.get("error"), dict):
            err = msg["error"]
            return ("warning", f"币安行情流订阅被拒 id={msg.get('id')} "
                               f"code={err.get('code')} {err.get('msg', '')}")
        if "result" in msg and "id" in msg:
            return ("info", f"币安行情流订阅确认 id={msg.get('id')}")
    elif msg.get("event") in ("subscribe", "unsubscribe", "error"):
        level = "warning" if msg.get("event") == "error" else "info"
        return (level, f"{source}行情流 {msg.get('event')} "
                       f"{str(msg.get('arg') or msg.get('msg') or '')[:120]}")
    return None


def _unsubscribe_payload(source, symbols, msg_id):
    if source == "币安":
        return {"method": "UNSUBSCRIBE", "params": streams_for(symbols),
                "id": msg_id}
    payload = _subscribe_payload(source, symbols, msg_id)
    payload["op"] = "unsubscribe"
    return payload


def _note_ticks(source, n, tick_times):
    now = time.time()
    tick_times.extend([now] * n)
    cutoff = now - 60
    while tick_times and tick_times[0] < cutoff:
        tick_times.pop(0)
    feeds = state.status.setdefault("feeds", {})
    entry = feeds.setdefault(source, {})
    entry["last_tick_at"] = int(now)
    entry["ticks_per_min"] = len(tick_times)
    venues = (state.status.get("feed") or {}).get("venues") or {}
    if source in venues:
        venues[source]["last_tick_at"] = int(now)
        venues[source]["ticks_per_min"] = len(tick_times)


def _set_feed(source, state_name, detail="", symbols=0, mode=None):
    feeds = state.status.setdefault("feeds", {})
    prev = feeds.get(source) or {}
    feeds[source] = {"state": state_name, "detail": detail,
                     "symbols": symbols,
                     "mode": mode if mode is not None
                             else prev.get("mode", ""),
                     "connected": state_name == "已连接",
                     "last_tick_at": prev.get("last_tick_at"),
                     "ticks_per_min": prev.get("ticks_per_min", 0)}
    # 顶栏汇总（兼容旧 feed 字段）：任一家连上即 connected，symbols 求和
    total = sum(f.get("symbols", 0) for f in feeds.values())
    any_conn = any(f.get("connected") for f in feeds.values())
    any_down = any(f.get("state") == "已断开" for f in feeds.values())
    any_connecting = any(f.get("state") == "连接中"
                         for f in feeds.values())
    summary_state = "已连接" if any_conn else \
        "已断开" if any_down else \
        "连接中" if any_connecting else "待订阅"
    state.status["feed"] = {
        "state": summary_state, "symbols": total, "connected": any_conn,
        "detail": "；".join(
            f"{src} {feeds[src]['state']}"
            + (f"（{feeds[src]['detail']}）" if feeds[src].get("detail")
               else "")
            for src in VENUES if src in feeds),
        "venues": {src: dict(feeds[src]) for src in VENUES if src in feeds},
    }


def binance_stream_alive(max_age=10):
    """币安流 (合约或现货) 近期真有 tick; main 的 REST 1 秒轮询
    据此决定是否兜底 (流活着就不高频轮询)。"""
    st = (state.status.get("feeds") or {}).get("币安") or {}
    return bool(st.get("connected") and st.get("last_tick_at")
                and time.time() - st["last_tick_at"] <= max_age)


class VenueFeed:
    """One venue's reconnecting feed; connect_factory/on_prices injectable.

    on_prices: async fn({coin: price}, source)."""

    def __init__(self, source, on_prices, connect_factory=None,
                 desired_provider=None, proxy_provider=None,
                 ping_idle=None):
        assert source in VENUES
        self.source = source
        self.on_prices = on_prices
        self.connect_factory = connect_factory or self._default_connect
        self.desired_provider = desired_provider or (
            lambda: desired_map(source=source, include_watch=True))
        self.proxy_provider = proxy_provider or (
            lambda: config.load().get("proxy", ""))
        self.ping_idle = VENUES[source]["ping_idle"] \
            if ping_idle is None else ping_idle
        self._pending = {}                  # coin -> (priority, price, kind)
        self._last_agg = {}                 # coin -> monotonic of last aggTrade
        self._tick_times = []               # monotonic times, last 60s
        self._last_flush = 0.0
        self._last_recv = 0.0
        self._msg_id = 0
        self._sym_map = {}
        self.subscribed = set()
        self._endpoint_idx = 0
        self._route_idx = 0         # 币安当前线路 (收到 tick 后粘住)
        self._ack_mono = 0.0        # 首个 ack 时间 (看门狗基准)
        self._first_frame_logged = False
        self._route_had_tick = False  # 当前线路收到过 tick 则粘住
        self._confirmed = False     # ack 或首个 tick 后才算已连接
        self._ack_wait = {}         # msg_id -> (kind, {symbols})
        self._bad_symbols = set()   # 订阅被拒的币种 (隔离, 不连累其他)
        self._session_start = 0.0
        self._last_tick_mono = 0.0
        self._route_failures = 0    # 连续无 tick 失败线路数 (全失败退避)
        self._ack_logged = False    # 每会话只记一次 ack 汇总, 防刷屏

    def _route(self):
        return BINANCE_ROUTES[self._route_idx % len(BINANCE_ROUTES)]

    async def _default_connect(self, proxy):
        from websockets.asyncio.client import connect
        kwargs = {"close_timeout": 5}
        if self.source == "币安":
            kwargs.update(ping_interval=20, ping_timeout=20)
            route = self._route()
            url = route["url"]
            if route["combined"]:
                url = combined_url(set(self.desired_provider()), url)
            use_proxy = proxy if route["proxy"] else ""
            # websockets>=13: proxy=str URI; 空显式传 None 禁用环境变量代理
            kwargs["proxy"] = use_proxy or None
            log.info("币安行情流连接线路[%d] %s%s", self._route_idx,
                     route["name"],
                     "" if route["proxy"] else "（绕过设置代理）")
            return await connect(url, **kwargs)
        # 欧易/Bitget 用文本 ping 心跳，关掉协议层 ping 防双重保活干扰
        kwargs.update(ping_interval=None)
        kwargs["proxy"] = proxy or None
        url = VENUES[self.source]["url"]
        log.info("%s行情流连接 %s%s", self.source, url,
                 "（经代理）" if proxy else "")
        return await connect(url, **kwargs)

    async def _send(self, ws, payload_fn, symbols):
        if not symbols:
            return
        if self.source == "币安":
            # 逐币种单独订阅: 一个无效 stream 被拒只影响该币,
            # 整批订阅时币安可能整批拒绝 -> 全体 0 tick 且无报错可见
            kind = "sub" if payload_fn is _subscribe_payload else "unsub"
            for sym in sorted(symbols):
                self._msg_id += 1
                payload = payload_fn(self.source, {sym}, self._msg_id)
                self._ack_wait[self._msg_id] = (kind, {sym})
                await ws.send(json.dumps(payload))
            return
        self._msg_id += 1
        payload = payload_fn(self.source, symbols, self._msg_id)
        await ws.send(json.dumps(payload))

    def _desired_session(self):
        """当前会话空间的 desired map (现货线路换现货符号)。"""
        desired = self.desired_provider()
        if self.source == "币安" and self._route().get("spot"):
            return spot_symbol_map(desired)
        return desired

    def _confirm(self, detail=""):
        if not self._confirmed:
            self._confirmed = True
            log.info("%s行情流已确认（订阅 ack/tick）", self.source)
        bad = len(self._bad_symbols & self.subscribed)
        note = f"，{bad} 个币种订阅被拒走轮询" if bad else ""
        mode = ""
        if self.source == "币安":
            mode = "spot" if self._route().get("spot") else "futures"
            if not detail:
                detail = ("币安现货流 · 现货价（与合约价细微差）"
                          if mode == "spot"
                          else "币安行情流 · 最新价") + note
        _set_feed(self.source, "已连接",
                  detail or f"{self.source}行情流 · 最新价{note}",
                  len(self.subscribed), mode=mode)

    async def _flush(self, force=False):
        now = time.monotonic()
        if not self._pending:
            return
        if not force and now - self._last_flush < FLUSH_SECS:
            return
        pending, self._pending = self._pending, {}
        self._last_flush = now
        await self.on_prices(
            {coin: tick[1] for coin, tick in pending.items()},
            self.source)

    async def _session(self, ws, proxy):
        """One connection: subscribe, recv ticks, watch desired diffs,
        heartbeat when idle. Returns when board empties for this venue
        or proxy changes; raises on drop."""
        self._sym_map = self._desired_session()
        self.subscribed = set(self._sym_map)
        self._ack_logged = False
        self._last_recv = time.monotonic()
        self._session_start = self._last_recv
        self._last_tick_mono = 0.0
        self._ack_mono = 0.0
        self._first_frame_logged = False
        self._route_had_tick = False  # 当前线路收到过 tick 则粘住
        self._confirmed = False
        self._ack_wait = {}
        self._bad_symbols = set()
        _set_feed(self.source, "连接中",
                  f"{self.source}行情流连接/订阅中，等待确认",
                  len(self.subscribed))
        if self.source == "币安" and self._route()["combined"]:
            # combined 线路订阅已写进 URL, 不再发 SUBSCRIBE;
            # 确认靠首个 tick, 无 tick 由看门狗换线路
            log.info("币安 combined stream 已带订阅 %s",
                     sorted(self.subscribed))
        else:
            await self._send(ws, _subscribe_payload, self.subscribed)

        async def recv_loop():
            async for raw in ws:
                self._last_recv = time.monotonic()
                if not self._first_frame_logged:
                    self._first_frame_logged = True
                    log.info("%s行情流首帧类型 %s%s", self.source,
                             frame_kind(raw),
                             f"（线路 {self._route()['name']}）"
                             if self.source == "币安" else "")
                ticks = parse_ticks(self.source, raw, self._sym_map)
                if not ticks:
                    ctl = parse_control_detail(self.source, raw)
                    if ctl:
                        kind, syms = self._ack_wait.pop(ctl.get("id"),
                                                         (None, set()))
                        if ctl["kind"] == "ack":
                            if not self._ack_mono:
                                self._ack_mono = self._last_recv
                            if not self._ack_logged:
                                self._ack_logged = True
                                log.info("%s行情流订阅确认 %s 等",
                                         self.source, sorted(syms) or ctl)
                            self._confirm()
                        else:
                            self._bad_symbols |= syms
                            log.warning(
                                "%s行情流订阅被拒 %s code=%s %s",
                                self.source, sorted(syms),
                                ctl.get("code"), ctl.get("msg"))
                            if self.subscribed and \
                                    self._bad_symbols >= self.subscribed:
                                raise ConnectionError(
                                    f"订阅全部被拒 code={ctl.get('code')} "
                                    f"{ctl.get('msg')}")
                            self._confirm(
                                f"{self.source}行情流 · 最新价，"
                                f"{len(self._bad_symbols & self.subscribed)}"
                                " 个币种订阅被拒走轮询")
                if ticks:
                    self._last_tick_mono = self._last_recv
                    if not self._route_had_tick:
                        self._route_had_tick = True
                        if self.source == "币安":
                            log.info("币安行情流线路[%d] %s 收到 tick，粘住此线路",
                                     self._route_idx, self._route()["name"])
                    if not self._confirmed:
                        self._confirm()
                    _note_ticks(self.source, len(ticks), self._tick_times)
                for coin, tick in ticks.items():
                    kind = tick[2] if len(tick) > 2 else "ticker"
                    if kind == "aggTrade":
                        self._last_agg[coin] = self._last_recv
                    elif self._last_recv - self._last_agg.get(coin, 0) < 5:
                        continue  # aggTrade 新鲜时 miniTicker 旧价不覆盖
                    if coin not in self._pending or \
                            tick[0] < self._pending[coin][0] or \
                            (tick[0] == self._pending[coin][0]
                             and kind == "aggTrade"):
                        self._pending[coin] = (tick[0], tick[1], kind)
                await self._flush()

        async def watch_loop():
            while True:
                await asyncio.sleep(WATCH_SECS)
                await self._flush()   # trailing tick even if stream quiet
                if self.proxy_provider() != proxy:
                    return            # settings proxy changed: reconnect
                self._sym_map = self._desired_session()
                want = set(self._sym_map)
                if not want:
                    return            # no coins for this venue: idle
                add, drop = want - self.subscribed, self.subscribed - want
                if add:
                    await self._send(ws, _subscribe_payload, add)
                if drop:
                    await self._send(ws, _unsubscribe_payload, drop)
                if add or drop:
                    self.subscribed = want
                    if self._confirmed:
                        self._confirm()
                now = time.monotonic()
                if not self._confirmed and \
                        now - self._session_start > ACK_TIMEOUT:
                    raise TimeoutError(
                        f"订阅后 {int(ACK_TIMEOUT)} 秒无确认无 tick"
                        "（假连接/订阅被吞），切换域名重连")
                if self._confirmed:
                    # 基准: 最近 tick, 从未有 tick 时用 ack/会话开始时间。
                    # 旧判定要求 _last_tick_mono 非 0, ack 后 0 tick 时
                    # 恒假 -> 假连接永远不重连 (用户 v4.7 实测)。
                    baseline = self._last_tick_mono or self._ack_mono \
                        or self._session_start
                    if now - baseline > TICK_TIMEOUT:
                        route = f"，切换线路重连（当前 {self._route()['name']}）" \
                            if self.source == "币安" else "，判定断流重连"
                        raise TimeoutError(
                            f"已确认后 {int(TICK_TIMEOUT)} 秒无"
                            f"{'首个 ' if not self._last_tick_mono else ''}"
                            f"tick{route}")

        async def heartbeat_loop():
            ping_text = VENUES[self.source]["ping_text"]
            if not ping_text or not self.ping_idle:
                await asyncio.sleep(3600)
                return
            while True:
                await asyncio.sleep(max(0.05, self.ping_idle / 2))
                if time.monotonic() - self._last_recv >= self.ping_idle:
                    await ws.send(ping_text)
                    # 等 pong 期间不重复发；无回应则由连接层报错重连
                    self._last_recv = time.monotonic()

        tasks = [asyncio.create_task(recv_loop()),
                 asyncio.create_task(watch_loop()),
                 asyncio.create_task(heartbeat_loop())]
        try:
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for t in done:
                if t.exception():
                    raise t.exception()
        finally:
            for t in tasks:
                t.cancel()
            self.subscribed = set()
            await self._flush(force=True)

    async def run(self):
        attempt = 0
        while True:
            if not self.desired_provider():
                _set_feed(self.source, "待订阅",
                          f"看板无{self.source}负责的币种", 0)
                await asyncio.sleep(WATCH_SECS)
                continue
            proxy = self.proxy_provider()
            try:
                ws = await self.connect_factory(proxy)
                async with ws:
                    await self._session(ws, proxy)
                # clean exit: venue coins emptied or proxy changed
                continue
            except asyncio.CancelledError:
                raise
            except Exception as e:
                wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                if self.source == "币安" and not self._route_had_tick:
                    self._route_failures += 1
                elif self.source == "币安":
                    self._route_failures = 0
                if self.source == "币安":
                    # 失败才换下一条线路; 收到过 tick 的线路在 _session
                    # 正常运行期间粘住, 断流后也先重试同线路一轮再轮换
                    # 由 attempt 控制: 首败重试同线路, 再败才轮换。
                    if not self._route_had_tick or attempt >= 2:
                        self._route_idx = (self._route_idx + 1) \
                            % len(BINANCE_ROUTES)
                        self._endpoint_idx = self._route_idx
                        self._route_had_tick = False
                        attempt = 0
                        log.warning("币安行情流切换到线路[%d] %s",
                                    self._route_idx, self._route()["name"])
                if self.source == "币安" and \
                        self._route_failures >= len(BINANCE_ROUTES):
                    # 全线路黑洞一轮: 停锤击, 退避 5 分钟再试;
                    # 期间 main 的 REST 1 秒轮询兜底刷价
                    self._route_failures = 0
                    wait = LONG_RETRY_SECS
                    _set_feed("币安", "REST轮询",
                              "币安合约/现货流均受限，REST 1秒轮询中"
                              "（5分钟后重试行情流）",
                              len(self.subscribed), mode="rest")
                    log.warning("币安行情流全线路失败，REST 1秒轮询兜底，"
                                "%d 秒后重试行情流：%s", wait, e)
                elif self.source == "币安":
                    _set_feed("币安", "REST轮询",
                              f"币安流重试中，REST 1秒轮询兜底"
                              f"（{wait} 秒后换线路）：{str(e)[:80]}",
                              len(self.subscribed), mode="rest")
                    log.warning("币安行情流断开，%s 秒后重连：%s", wait, e)
                else:
                    _set_feed(self.source, "已断开",
                              f"{self.source}行情流异常，{wait} 秒后重连"
                              f"（期间 20 秒轮询兜底）：{str(e)[:100]}",
                              len(self.subscribed))
                    log.warning("%s行情流断开，%s 秒后重连：%s",
                                self.source, wait, e)
                await asyncio.sleep(wait)


class PriceFeed(VenueFeed):
    """Back-compat alias: 币安 feed, on_prices({coin: price}) 旧签名。"""

    def __init__(self, on_prices, **kwargs):
        async def _adapt(prices, _source):
            await on_prices(prices)
        super().__init__("币安", _adapt, **kwargs)


def all_feeds(on_prices):
    """三家行情流任务列表；on_prices({coin: price}, source)。"""
    return [VenueFeed(source, on_prices) for source in VENUES]
