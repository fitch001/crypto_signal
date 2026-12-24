"""Thread-safe free-tier API scheduler & quota tracker for Market Wind / WhaleScope CN.

Design goals:
- 100% permanently free core API stack:
  - CoinGecko Demo API (`x-cg-demo-api-key`): active 60s / background 270s / keyless 30s fallback.
  - Etherscan V2: sustained 1 req/s token pacing, thread-safe cache, UTC 00:00 daily quota tracking,
    strict `status == "1"` and `isinstance(result, list)` validation.
  - Mempool.space: `wss://mempool.space/api/v1/ws` primary stream (using `websockets>=13`) +
    20s REST fallback + HTTP 429 exponential backoff up to 5 minutes.
- Whale Alert is optional advanced config only (not part of the free core loop).
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx


class BackoffState:
    def __init__(self, base_sec: float = 15.0, max_sec: float = 300.0):
        self.base_sec = base_sec
        self.max_sec = max_sec
        self.attempts = 0
        self.blocked_until = 0.0
        self.last_error = ""

    def record_success(self) -> None:
        self.attempts = 0
        self.blocked_until = 0.0
        self.last_error = ""

    def record_429(self, error: str = "HTTP 429") -> float:
        self.attempts += 1
        delay = min(self.max_sec, self.base_sec * (2 ** (self.attempts - 1)))
        self.blocked_until = time.time() + delay
        self.last_error = error
        return delay

    def remaining_sec(self) -> float:
        return max(0.0, self.blocked_until - time.time())


class FreeTierScheduler:
    """Thread-safe cache, rate limiter, and quota tracker shared across market fetchers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: dict[str, tuple[float, Any]] = {}

        self.cg_backoff = BackoffState(base_sec=30.0, max_sec=300.0)

        self._eth_last_call = 0.0
        self._eth_day = self._utc_day()
        self._eth_count_today = 0
        self._eth_daily_limit = 100_000
        self.eth_backoff = BackoffState(base_sec=10.0, max_sec=300.0)

        self.mempool_backoff = BackoffState(base_sec=20.0, max_sec=300.0)
        self.mempool_ws_connected = False
        self.mempool_ws_last_msg = 0.0
        self._mempool_ws_events: list[dict] = []
        self._mempool_ws_started = False

    @staticmethod
    def _utc_day() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def coingecko_ttl(self, has_key: bool, active_tab: bool) -> float:
        """CoinGecko Demo API: active tab 60s, background 270s; keyless fallback 30s."""
        if has_key:
            return 60.0 if active_tab else 270.0
        return 30.0

    def get_cached(self, key: str, ttl: float, loader: Callable[[], Any]) -> Any:
        now = time.time()
        with self._lock:
            entry = self._cache.get(key)
            if entry and (now - entry[0]) < ttl:
                return entry[1]
        data = loader()
        with self._lock:
            self._cache[key] = (time.time(), data)
        return data

    def _roll_eth_day(self) -> None:
        today = self._utc_day()
        if today != self._eth_day:
            self._eth_day = today
            self._eth_count_today = 0

    def etherscan_get_json(
        self,
        url: str,
        params: dict[str, Any],
        proxy: Optional[str] = None,
        timeout: float = 15.0,
    ) -> tuple[Optional[list], str]:
        """Thread-safe Etherscan V2 GET with 1 req/s pacing and strict response validation."""
        with self._lock:
            self._roll_eth_day()
            rem = self.eth_backoff.remaining_sec()
            if rem > 0:
                return None, f"Etherscan 退避中 ({int(rem)}s)"

            elapsed = time.time() - self._eth_last_call
            wait = max(0.0, 1.0 - elapsed)
            self._eth_last_call = time.time() + wait
            self._eth_count_today += 1
        if wait > 0:
            time.sleep(wait)

        try:
            client_kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
            if proxy:
                client_kwargs["proxy"] = proxy
            with httpx.Client(**client_kwargs) as client:
                r = client.get(url, params=params)
                if r.status_code == 429:
                    with self._lock:
                        delay = self.eth_backoff.record_429("Etherscan HTTP 429")
                    return None, f"Etherscan 429 限频，已退避 {int(delay)}s"
                r.raise_for_status()
                payload = r.json()
        except Exception as e:
            return None, f"Etherscan 请求异常: {e}"

        status = str(payload.get("status", ""))
        result = payload.get("result")
        if status != "1" or not isinstance(result, list):
            err_msg = result if isinstance(result, str) else payload.get("message", "unknown error")
            if "rate limit" in str(err_msg).lower():
                with self._lock:
                    delay = self.eth_backoff.record_429(str(err_msg))
                return None, f"Etherscan 限频 ({err_msg})，已退避 {int(delay)}s"
            return None, f"Etherscan API 返回错误: {err_msg}"

        with self._lock:
            self.eth_backoff.record_success()
        return result, ""

    def start_mempool_ws_once(self) -> None:
        """Start background daemon thread running Mempool.space WebSocket stream."""
        with self._lock:
            if self._mempool_ws_started:
                return
            self._mempool_ws_started = True

        t = threading.Thread(target=self._run_mempool_ws_thread, daemon=True, name="mempool-ws")
        t.start()

    def _run_mempool_ws_thread(self) -> None:
        asyncio.run(self._mempool_ws_loop())

    async def _mempool_ws_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            return

        uri = "wss://mempool.space/api/v1/ws"
        backoff = 5.0
        while True:
            try:
                async with websockets.connect(uri, ping_interval=25, ping_timeout=15) as ws:
                    await ws.send(json.dumps({"action": "want", "data": ["blocks", "mempool-blocks"]}))
                    with self._lock:
                        self.mempool_ws_connected = True
                    backoff = 5.0
                    async for raw in ws:
                        with self._lock:
                            self.mempool_ws_last_msg = time.time()
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        txs = msg.get("mempool-blocks")
                        if isinstance(txs, list):
                            with self._lock:
                                self._mempool_ws_events = self._mempool_ws_events[-50:]
                                self._mempool_ws_events.append(
                                    {"ts": time.time(), "block_count": len(txs)}
                                )
            except Exception:
                with self._lock:
                    self.mempool_ws_connected = False
                await asyncio.sleep(backoff)
                backoff = min(300.0, backoff * 2.0)

    def status_snapshot(self, has_cg_key: bool, has_eth_key: bool) -> dict[str, Any]:
        with self._lock:
            self._roll_eth_day()
            return {
                "coingecko": {
                    "mode": "demo_key" if has_cg_key else "keyless_fallback",
                    "ttl_active_sec": int(self.coingecko_ttl(has_cg_key, True)),
                    "ttl_bg_sec": int(self.coingecko_ttl(has_cg_key, False)),
                    "backoff_remaining_sec": int(self.cg_backoff.remaining_sec()),
                    "last_error": self.cg_backoff.last_error,
                },
                "etherscan": {
                    "configured": has_eth_key,
                    "utc_day": self._eth_day,
                    "calls_today": self._eth_count_today,
                    "daily_limit": self._eth_daily_limit,
                    "remaining_est": max(0, self._eth_daily_limit - self._eth_count_today),
                    "min_interval_sec": 1.0,
                    "backoff_remaining_sec": int(self.eth_backoff.remaining_sec()),
                    "last_error": self.eth_backoff.last_error,
                },
                "mempool": {
                    "mode": "websocket_primary_rest_fallback",
                    "ws_connected": self.mempool_ws_connected,
                    "ws_last_msg_sec_ago": (
                        round(time.time() - self.mempool_ws_last_msg, 1)
                        if self.mempool_ws_last_msg
                        else None
                    ),
                    "rest_fallback_sec": 20,
                    "backoff_remaining_sec": int(self.mempool_backoff.remaining_sec()),
                    "last_error": self.mempool_backoff.last_error,
                },
            }


scheduler = FreeTierScheduler()
