"""观潮 KOL polling (direct from user's home network)."""
import asyncio, time
from datetime import datetime
import httpx
from . import config, db, state

BASE = "https://kol.zhixing.icu"
_cookie = ""


def _headers():
    h = {"User-Agent": "Mozilla/5.0"}
    if _cookie:
        h["Cookie"] = _cookie
    return h


def _client(cfg):
    kwargs = {"timeout": 20, "follow_redirects": True, "trust_env": False}
    if cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    return httpx.AsyncClient(**kwargs)


async def login(cfg):
    """Form/API login: POST /api/v1/auth/login, keep session cookie.
    Fallback: user pastes cookie value in settings."""
    global _cookie
    if cfg.get("kol_cookie"):
        _cookie = (cfg["kol_cookie"] if "=" in cfg["kol_cookie"]
                   else f"observatory_session={cfg['kol_cookie']}")
        return await _check(cfg)
    if not (cfg.get("kol_email") and cfg.get("kol_password")):
        state.set_status("kol", "未登录", "请在设置页填观潮邮箱密码或 Cookie")
        return False
    try:
        async with _client(cfg) as c:
            r = await c.post(f"{BASE}/api/v1/auth/login",
                             json={"email": cfg["kol_email"],
                                   "password": cfg["kol_password"]})
            cookies = r.headers.get_list("set-cookie") if hasattr(r.headers, "get_list") else []
            if cookies:
                _cookie = "; ".join(x.split(";")[0] for x in cookies)
            if r.status_code == 200 and _cookie:
                state.set_status("kol", "已连接")
                return True
            state.set_status("kol", "登录失败",
                             f"HTTP {r.status_code}：接口登录未通过，可在浏览器登录观潮后把 observatory_session Cookie 粘到设置页")
            return False
    except Exception as e:
        state.set_status("kol", "连接失败", str(e)[:200])
        return False


async def _check(cfg):
    try:
        async with _client(cfg) as c:
            r = await c.get(f"{BASE}/api/v1/auth/me", headers=_headers())
        if r.status_code == 200:
            state.set_status("kol", "已连接")
            return True
        state.set_status("kol", "登录失效", f"/auth/me HTTP {r.status_code}，请重新登录或更新 Cookie")
        return False
    except Exception as e:
        state.set_status("kol", "连接失败", str(e)[:200])
        return False


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


def to_signal(item):
    entry = [float(x) for x in (item.get("entry_price") or []) if x is not None]
    tp = [float(x) for x in (item.get("take_profit") or []) if x is not None]
    sl = item.get("stop_loss")
    return {
        "id": f"kol:{item['id']}", "source": "kol",
        "source_name": item.get("kol_name") or "观潮KOL",
        "coin": (item.get("coin") or "").upper() or None,
        "direction": item.get("direction"),
        "entry": entry, "sl": float(sl) if sl not in (None, "") else None,
        "tp": tp, "raw_text": "",
        "signal_time": _ts(item.get("published_at") or item.get("created_at")),
    }


async def poll_once(cfg, on_new):
    async with _client(cfg) as c:
        r = await c.get(f"{BASE}/api/v1/signals",
                        params={"limit": 30, "offset": 0}, headers=_headers())
        if r.status_code == 401:
            state.set_status("kol", "登录失效", "会话过期，请在设置页重新登录")
            return 0
        r.raise_for_status()
        data = r.json()
    items = data if isinstance(data, list) else (
        data.get("items") or data.get("data") or data.get("signals") or [])
    state.set_status("kol", "已连接")
    new = 0
    for item in items:
        if item.get("status") not in (None, "open"):
            continue
        if item.get("entry_triggered"):
            continue
        sig = to_signal(item)
        if not sig["entry"]:
            continue
        if db.insert(sig):
            db.supersede_kol(sig["source_name"], sig["coin"],
                             sig["direction"], sig["id"])
            state.mark_signal("kol")
            new += 1
            await on_new(sig["id"])
    return new


async def run(on_new):
    while True:
        cfg = config.load()
        if state.is_paused():
            state.set_status("kol", "已暂停", "托盘菜单恢复监控后继续")
            await asyncio.sleep(5)
            continue
        try:
            if not _cookie:
                await login(cfg)
            if _cookie:
                await poll_once(cfg, on_new)
        except Exception as e:
            state.set_status("kol", "轮询出错", str(e)[:200])
        await asyncio.sleep(max(10, int(cfg.get("kol_poll_secs") or 30)))
