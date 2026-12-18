"""Binance USDT-perp public WebSocket price feed (no account / no key).

Stream choice: <symbol>@miniTicker, field "c" = latest trade price.
That matches the existing REST verification口径 (/fapi/v1/ticker/price is
also the latest trade price), unlike markPrice which would drift from
the numbers the board has shown so far.

Dynamic subscription: the desired symbol set is derived from the board
every couple of seconds; SUBSCRIBE/UNSUBSCRIBE diffs are sent on the
live connection. Multiplier coins reuse binance.symbol_for (PEPE ->
1000PEPEUSDT, price divided back). Proxy reuses the settings proxy.
Reconnects with backoff; the 20s REST loop in main stays as fallback.
"""
import asyncio, json, logging, time

from . import binance, config, db, state

log = logging.getLogger("signal-app.feed")
WS_URL = "wss://fstream.binance.com/ws"
FLUSH_SECS = 1.0        # price flush to board/frontend at most 1/sec
WATCH_SECS = 2.0        # desired-symbol re-check interval
BACKOFF = (1, 2, 5, 10, 30)


def desired_map(board=None):
    """{binance_symbol: [(coin, divisor), ...]} for current board coins."""
    if board is None:
        board = db.active_for_pricing()
    out = {}
    # 币安没有的币种（REST 已确认走欧易/Bitget）不订行情流，靠 20 秒
    # REST 轮询；来源未知的新币先订上，确认后再退订。
    coins = {s["coin"] for s in board if s.get("coin")
             and s.get("price_source") not in ("欧易", "Bitget")}
    for coin in sorted(coins):
        sym, div = binance.symbol_for(coin)
        if sym:
            out.setdefault(sym, []).append((coin, div))
    return out


def streams_for(symbols):
    return [f"{s.lower()}@miniTicker" for s in sorted(symbols)]


def parse_message(raw, sym_map):
    """One WS frame -> {coin: price_in_signal_terms}. {} if not a tick."""
    try:
        msg = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except Exception:
        return {}
    data = msg.get("data") if isinstance(msg, dict) else None
    if not isinstance(data, dict):
        data = msg if isinstance(msg, dict) else {}
    sym, close = data.get("s"), data.get("c")
    if not sym or close is None or sym not in sym_map:
        return {}
    try:
        raw_price = float(close)
    except (TypeError, ValueError):
        return {}
    return {coin: raw_price / div for coin, div in sym_map[sym]}


def _set_feed(state_name, detail="", symbols=0):
    state.status["feed"] = {"state": state_name, "detail": detail,
                            "symbols": symbols,
                            "connected": state_name == "已连接"}


class PriceFeed:
    """Reconnecting feed; connect_factory/on_prices injectable for tests."""

    def __init__(self, on_prices, connect_factory=None,
                 desired_provider=None, proxy_provider=None):
        self.on_prices = on_prices          # async fn({coin: price})
        self.connect_factory = connect_factory or self._default_connect
        self.desired_provider = desired_provider or desired_map
        self.proxy_provider = proxy_provider or (
            lambda: config.load().get("proxy", ""))
        self._pending = {}                  # coin -> latest price
        self._last_flush = 0.0
        self._msg_id = 0
        self.subscribed = set()

    async def _default_connect(self, proxy):
        from websockets.asyncio.client import connect
        kwargs = {"ping_interval": 20, "ping_timeout": 20,
                  "close_timeout": 5}
        if proxy:
            kwargs["proxy"] = proxy
        return await connect(WS_URL, **kwargs)

    async def _send(self, ws, method, symbols):
        if not symbols:
            return
        self._msg_id += 1
        await ws.send(json.dumps(
            {"method": method, "params": streams_for(symbols),
             "id": self._msg_id}))

    async def _flush(self, force=False):
        now = time.monotonic()
        if not self._pending:
            return
        if not force and now - self._last_flush < FLUSH_SECS:
            return
        prices, self._pending = self._pending, {}
        self._last_flush = now
        await self.on_prices(prices)

    async def _session(self, ws, proxy):
        """One connection: subscribe, recv ticks, watch desired diffs.
        Returns when board empties or proxy changes; raises on drop."""
        self._sym_map = self.desired_provider()
        self.subscribed = set(self._sym_map)
        await self._send(ws, "SUBSCRIBE", self.subscribed)
        _set_feed("已连接", "币安行情流 · 最新价", len(self.subscribed))

        async def recv_loop():
            async for raw in ws:
                self._pending.update(parse_message(raw, self._sym_map))
                await self._flush()

        async def watch_loop():
            while True:
                await asyncio.sleep(WATCH_SECS)
                await self._flush()   # trailing tick even if stream quiet
                if self.proxy_provider() != proxy:
                    return            # settings proxy changed: reconnect
                self._sym_map = self.desired_provider()
                want = set(self._sym_map)
                if not want:
                    return            # board empty: idle, don't空转
                add, drop = want - self.subscribed, self.subscribed - want
                if add:
                    await self._send(ws, "SUBSCRIBE", add)
                if drop:
                    await self._send(ws, "UNSUBSCRIBE", drop)
                if add or drop:
                    self.subscribed = want
                    _set_feed("已连接", "币安行情流 · 最新价", len(want))

        tasks = [asyncio.create_task(recv_loop()),
                 asyncio.create_task(watch_loop())]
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
                _set_feed("待订阅", "看板无可核验币种，价格走 20 秒轮询", 0)
                await asyncio.sleep(WATCH_SECS)
                continue
            proxy = self.proxy_provider()
            try:
                ws = await self.connect_factory(proxy)
                attempt = 0
                async with ws:
                    await self._session(ws, proxy)
                # clean exit: board emptied or proxy changed -> re-evaluate
                continue
            except asyncio.CancelledError:
                raise
            except Exception as e:
                wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                attempt += 1
                _set_feed("已断开", f"行情流断开，{wait} 秒后重连"
                          f"（期间 20 秒轮询兜底）：{str(e)[:120]}",
                          len(self.subscribed))
                log.warning("行情流断开，%s 秒后重连：%s", wait, e)
                await asyncio.sleep(wait)
