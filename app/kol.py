"""观潮 KOL polling + 自动登录 (direct from user's home network).

背景: POST /api/v1/auth/login 正确账密恒 401, 网页表单走另一条
认证路径。v4.18 起纯 HTTP 自动登录: 抓站点页面/JS 动态发现表单
登录接口候选路径 (不硬编码猜测为主), 逐个用设置页邮箱密码尝试,
成功取 observatory_session cookie 写回 config 并以 /auth/me 验证;
轮询遇 401 自动重新登录一次 (防并发 + 退避)。手动粘贴 cookie
保留为兜底。VM 机房 IP 被 EdgeOne 拦, 真实登录只能在用户电脑验证,
失败时尝试路径与状态码写日志 + 界面诊断摘要, 便于回传定位。
"""
import asyncio, logging, re, time
from datetime import datetime
from urllib.parse import urljoin, urlparse
import httpx
from . import config, db, state

log = logging.getLogger("signal-app.kol")

BASE = "https://kol.zhixing.icu"
_cookie = ""
_nickname = ""
_diag = []                    # 最近一次自动登录的尝试记录 (无密码/cookie)
_login_lock = asyncio.Lock()
_last_auto_attempt = 0.0      # monotonic, 自动续期退避用
AUTO_MIN_INTERVAL = 300       # 自动重新登录最短间隔 (秒), 测试按钮不受限

# 动态发现不到时的已知候选 (含恒 401 的旧接口, 排最后作对照)
_KNOWN_PATHS = [
    "/api/auth/login", "/api/v1/quant/auth/login",
    "/api/quant/auth/login", "/quant/api/auth/login",
    "/api/v1/auth/signin", "/api/auth/signin",
    "/api/v1/auth/login",
]
_PATH_RE = re.compile(r"""['"`](/(?:api|quant|auth)[\w\-./]*(?:login|signin|sign-in)[\w\-./]*)['"`]""", re.I)
_SCRIPT_RE = re.compile(r"""<script[^>]+src=['"]([^'"]+)['"]""", re.I)
_FORM_RE = re.compile(r"""<form[^>]+action=['"]([^'"]+)['"]""", re.I)


def _headers(cookie=None):
    # cookie=None 用当前会话 cookie; cookie="" 不带 (自动登录时旧
    # cookie 不能盖住 client jar 里新下发的 cookie)
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36",
         "Referer": BASE + "/"}
    use = _cookie if cookie is None else cookie
    if use:
        h["Cookie"] = use
    return h


def _client(cfg, transport=None):
    kwargs = {"timeout": 20, "follow_redirects": True, "trust_env": False}
    if transport is not None:
        kwargs["transport"] = transport
    elif cfg.get("proxy"):
        kwargs["proxy"] = cfg["proxy"]
    return httpx.AsyncClient(**kwargs)


def _set_kol(state_name, detail="", **extra):
    state.set_status("kol", state_name, detail)
    state.status["kol"].update(extra)


def _cookie_header(client):
    """从 client cookie jar 取会话 cookie 串 (优先 observatory_session)。"""
    jar = {}
    try:
        for c in client.cookies.jar:
            jar[c.name] = c.value
    except Exception:
        pass
    if "observatory_session" in jar:
        return f"observatory_session={jar['observatory_session']}"
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def _nickname_of(data):
    if not isinstance(data, dict):
        return ""
    for node in (data, data.get("data"), data.get("user"),
                 (data.get("data") or {}).get("user")
                 if isinstance(data.get("data"), dict) else None):
        if isinstance(node, dict):
            for k in ("nickname", "nick_name", "name", "username", "email"):
                if node.get(k):
                    return str(node[k])
    return ""


async def _me(client, cookie=None):
    """GET /auth/me 验证 cookie; 返回 (ok, nickname, status)。

    cookie="" 表示不显式带头, 用 client jar 里刚下发的 cookie。"""
    try:
        r = await client.get(f"{BASE}/api/v1/auth/me",
                             headers=_headers(cookie))
    except Exception as e:
        return False, "", str(e)[:120]
    if r.status_code != 200:
        return False, "", r.status_code
    try:
        return True, _nickname_of(r.json()), 200
    except Exception:
        return True, "", 200


def discover_paths(html_texts):
    """从页面/JS 源码动态发现登录接口候选路径 (去重保序)。"""
    found = []
    for text in html_texts:
        if not text:
            continue
        for m in _FORM_RE.findall(text) + _PATH_RE.findall(text):
            path = urlparse(urljoin(BASE + "/", m)).path
            low = path.lower()
            if any(x in low for x in ("logout", "register", ".js", ".css")):
                continue
            if path not in found:
                found.append(path)
    return found


async def _discover(client):
    """抓首页/登录页 + 其 JS, 返回动态发现的候选路径。"""
    texts, scripts = [], []
    for page in ("/", "/login"):
        try:
            r = await client.get(BASE + page, headers=_headers())
            _diag.append(f"GET {page} -> {r.status_code}")
            if r.status_code == 200:
                texts.append(r.text)
                for src in _SCRIPT_RE.findall(r.text):
                    url = urljoin(BASE + page, src)
                    if urlparse(url).netloc == urlparse(BASE).netloc \
                            and url not in scripts:
                        scripts.append(url)
        except Exception as e:
            _diag.append(f"GET {page} -> 异常 {str(e)[:80]}")
    for url in scripts[:8]:
        try:
            r = await client.get(url, headers=_headers())
            if r.status_code == 200:
                texts.append(r.text[:2_000_000])
        except Exception:
            pass
    paths = discover_paths(texts)
    _diag.append(f"动态发现候选路径: {paths or '无'}")
    return paths


async def _try_auto_login(cfg, transport=None):
    """逐个候选路径尝试表单登录; 成功写回 cookie 并返回 True。"""
    global _cookie, _nickname, _diag
    _diag = []
    email, password = cfg.get("kol_email"), cfg.get("kol_password")
    async with _client(cfg, transport) as c:
        discovered = await _discover(c)
        candidates = discovered + [p for p in _KNOWN_PATHS
                                   if p not in discovered]
        attempts = []
        for path in candidates:
            attempts.append((path, "json"))
        for path in discovered:      # 表单路径再试 form 编码
            attempts.append((path, "form"))
        for path, kind in attempts[:16]:
            try:
                if kind == "json":
                    r = await c.post(BASE + path, headers=_headers(""),
                                     json={"email": email,
                                           "password": password})
                else:
                    r = await c.post(BASE + path, headers=_headers(""),
                                     data={"email": email,
                                           "password": password})
            except Exception as e:
                _diag.append(f"POST {path} ({kind}) -> 异常 {str(e)[:80]}")
                continue
            cookie = _cookie_header(c)
            _diag.append(f"POST {path} ({kind}) -> {r.status_code}"
                         + ("，已下发 cookie" if cookie else ""))
            if r.status_code >= 400 and not cookie:
                continue
            ok, nick, me_status = await _me(c, cookie="")
            _diag.append(f"  /auth/me 验证 -> {me_status}")
            if ok and cookie:
                _cookie = cookie
                _nickname = nick
                now = int(time.time())
                config.save({"kol_cookie": cookie,
                             "kol_cookie_source": "auto",
                             "kol_last_login_at": now})
                _set_kol("已连接",
                         f"自动登录成功（{nick or email}）",
                         cookie_source="auto", last_login_at=now,
                         nickname=nick, diag="\n".join(_diag))
                log.info("观潮自动登录成功 path=%s kind=%s nickname=%s",
                         path, kind, nick)
                return True
            # 该路径下发的 cookie 无效, 清掉避免污染下一次尝试
            try:
                c.cookies.clear()
            except Exception:
                pass
    log.warning("观潮自动登录失败, 尝试记录:\n%s", "\n".join(_diag))
    return False


async def _try_manual_cookie(cfg, transport=None):
    """手动粘贴 cookie 兜底验证。"""
    global _cookie, _nickname
    raw = (cfg.get("kol_cookie") or "").strip()
    if not raw:
        return False
    _cookie = raw if "=" in raw else f"observatory_session={raw}"
    async with _client(cfg, transport) as c:
        ok, nick, me_status = await _me(c)
    if ok:
        _nickname = nick
        source = cfg.get("kol_cookie_source") or "manual"
        _set_kol("已连接", f"Cookie 登录有效（{nick or '观潮'}）",
                 cookie_source=source,
                 last_login_at=cfg.get("kol_last_login_at") or None,
                 nickname=nick, diag="\n".join(_diag))
        return True
    _set_kol("登录失效",
             f"观潮登录失败，请检查账密或手动粘贴 cookie"
             f"（/auth/me HTTP {me_status}）",
             cookie_source=cfg.get("kol_cookie_source") or "manual",
             last_login_at=cfg.get("kol_last_login_at") or None,
             nickname="", diag="\n".join(_diag))
    return False


async def login(cfg, transport=None, force=False):
    """自动登录优先 (有账密时), 失败回退手动 cookie。

    force=True 为设置页「测试登录」手动触发, 不受退避限制;
    自动续期 (轮询 401) 走退避, 防频繁重试打爆登录接口。
    """
    global _last_auto_attempt
    async with _login_lock:
        has_cred = bool(cfg.get("kol_email") and cfg.get("kol_password"))
        if has_cred:
            now = time.monotonic()
            if force or now - _last_auto_attempt >= AUTO_MIN_INTERVAL:
                _last_auto_attempt = now
                if await _try_auto_login(cfg, transport):
                    return True
            else:
                wait = int(AUTO_MIN_INTERVAL - (now - _last_auto_attempt))
                log.info("观潮自动登录退避中, %s 秒后才可再试", wait)
                if _cookie:
                    return True
            # 自动失败: 有手动 cookie 再兜底验一次
            if cfg.get("kol_cookie"):
                return await _try_manual_cookie(cfg, transport)
            _set_kol("登录失败",
                     "观潮登录失败，请检查账密或手动粘贴 cookie",
                     cookie_source=cfg.get("kol_cookie_source") or "",
                     last_login_at=cfg.get("kol_last_login_at") or None,
                     nickname="", diag="\n".join(_diag))
            return False
        if cfg.get("kol_cookie"):
            return await _try_manual_cookie(cfg, transport)
        _set_kol("未登录", "请在设置页填观潮邮箱密码（自动登录）或 Cookie",
                 cookie_source="", last_login_at=None, nickname="",
                 diag="")
        return False


def login_info():
    """设置页/接口回显: cookie 来源、最近登录时间、昵称、诊断摘要。"""
    st = state.status["kol"]
    return {"ok": st.get("state") == "已连接", "status": dict(st),
            "nickname": st.get("nickname", _nickname),
            "cookie_source": st.get("cookie_source", ""),
            "last_login_at": st.get("last_login_at"),
            "diag": st.get("diag", "\n".join(_diag))}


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


async def _fetch_signals(cfg, transport=None):
    async with _client(cfg, transport) as c:
        return await c.get(f"{BASE}/api/v1/signals",
                           params={"limit": 30, "offset": 0},
                           headers=_headers())


async def poll_once(cfg, on_new, transport=None, _retried=False):
    r = await _fetch_signals(cfg, transport)
    if r.status_code == 401:
        if not _retried:
            # 会话过期: 自动重新登录一次 (退避防并发在 login 内),
            # 成功后重试本轮轮询; 手动 cookie 失效且无账密则明示。
            log.warning("观潮轮询 401, 尝试自动重新登录")
            if await login(cfg, transport=transport):
                return await poll_once(cfg, on_new, transport=transport,
                                       _retried=True)
        _set_kol("登录失效",
                 "观潮登录失败，请检查账密或手动粘贴 cookie",
                 cookie_source=cfg.get("kol_cookie_source") or "",
                 last_login_at=cfg.get("kol_last_login_at") or None,
                 nickname="", diag="\n".join(_diag))
        return 0
    r.raise_for_status()
    data = r.json()
    items = data if isinstance(data, list) else (
        data.get("items") or data.get("data") or data.get("signals") or [])
    _set_kol("已连接", state.status["kol"].get("detail", "")
             if state.status["kol"].get("state") == "已连接" else "")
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
